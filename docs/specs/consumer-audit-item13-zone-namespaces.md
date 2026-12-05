# Spec: consumer-audit-item13-zone-namespaces

**Status:** IN REVIEW
**Zone:** Infrastructure (cross-cutting)
**Created:** 2026-10-24
**Source:** `docs/technical-audit-2026-09-08.md` §10 Phase 1 item 13, with evidence in §1 (row 13) and §3 (P0 zone gate)
**Related Specs:** `consumer-audit-phase0-silent-failures.md`, `medallion-rename.md`, `headless-pipeline-runner.md`

---

## Problem

The DQ gate decides which rules belong to a zone by the namespace of the tables
they touch, and only `bronze`, `silver`, `gold` and `mcp` counted as namespaces
(`dq_runner._KNOWN_NAMESPACES`). futureproof-data keeps its tables in `raw`,
`base` and `consumable` as well, so the gate ran zero of its rules and passed
every zone. The fix shipped for this in 0.5.0 was a migration script that
rewrote rule text from `consumable.x` to `gold.x` without renaming any table, so
running it would have pointed every rule at a table that does not exist.

futureproof-data cannot move its pin to 0.5.0 until this is fixed.

## Work packages

| WP | Change | Behaviour after |
|---|---|---|
| 13.1 | `brightsmith.infra.zones`: `namespace_zones()` / `zone_namespaces(zone)` read the manifest. A zone owns its own name, each source `namespace:` (bronze), and the namespace of each step `target_table:` in that zone (comma-separated targets, both manifest shapes) | `consumable.*` is gold when a gold step targets it |
| 13.2 | `run.py` rule and contract matching, relocation preflight and `pipeline_gate._validate_warehouse_population` use 13.1 | The gate, contract checks and warehouse check cover every namespace of the zone |
| 13.3 | `_KNOWN_NAMESPACES` deleted. `run_rules` recognises `ns.table` only when the table is in the catalog (shadow tables under their real namespace) or declared in a rule's `tables` | Any catalog namespace works; a subquery alias named like a namespace is not a table |
| 13.4 | Namespace assigned to two zones → `ZoneNamespaceConflictError` → `CONFIG_ERROR` (exit 4) before anything runs | No rule runs in the wrong gate |
| 13.5 | Rules whose tables belong to no zone are listed in `PipelineResult.unassigned_rules` and the summary | No rule is silently never run |
| 13.6 | `migrate_zone_aliases.py` renames catalog tables with the text, blocks on collisions, lists alias names in project code and blocks `--apply` on them unless `--ignore-code`; documented as optional | The migration cannot leave rules and tables disagreeing |
| 13.7 | `get_catalog` warns when opening a catalog other than `config.CATALOG_PATH` | A stray second catalog is visible in logs |

## Decisions

- **D1 — The manifest declares zone membership; no alias table is built in.**
  The audit offered "rename the tables, or keep the aliases". Renaming is
  impossible for futureproof-data: it has `consumable.career_transitions` and
  `gold.career_transitions` side by side (three such collisions). Keeping a
  hardcoded `raw→bronze` map would be the same kind of built-in list the audit
  asked to delete. The manifest already names every step's target table, so it
  is the source.
- **D2 — Unassigned rules are reported, not failed.** Making them fail the run
  belongs with audit item 12 ("zero matched rules on a populated zone is a
  failure"), which redefines what a passing gate means.
- **D3 — A rule touching two zones runs in both.** futureproof-data's
  `CON-AUR-021` reads `base.*` and `consumable.*`; it is a check on both.

## Success criteria

- [x] The audit's reproduction (a failing P0 on `consumable.*` passing every zone) fails the gold gate: `test_p0_on_non_medallion_namespace_fails_its_zone`, which fails before the change
- [x] Migration script renames, blocks on collisions, blocks on code references: `tests/test_migrate_zone_aliases.py`
- [x] `ruff check src tests`, `pyright`, `pytest` green
- [x] Verified on a copy of futureproof-data's real warehouse (below)
- [ ] @governance-reviewer and @staff-engineer reviews

## Implementation log

2026-10-24.

Verification on a copy of futureproof-data (`brightsmith.run --validate-only`):
before, the silver and gold gates ran zero rules and passed. After, silver runs
333 rules and gold 354. They fail on P0s that were always there. Silver: six
`SLV-GAE-*` rules query `base_gemma_ai_exposure`, the DuckDB view name, not the
table. Gold: 17 P0 failures. Some look like real data findings
(`GLD-CO-012`: 3,279 rows with a debt-to-earnings ratio but missing inputs);
others pair `SELECT COUNT(*)` with `result_count = 0`, which can never pass
(item 12's evaluator contract). These are futureproof-data's to triage, and an
upgrade will surface them.

The dry run of the migration script on the same copy found 30 renames, 3
collisions and 784 code lines naming alias namespaces, and refused `--apply`.

Two framework bugs were found by that verification and fixed here:
- A subquery alias named `silver` or `raw` (`SLV-CS-028`) was read as a table.
  Fixed by WP-13.3's table-level matching; test
  `test_subquery_alias_named_like_a_namespace_is_not_a_table`.
- A rule file without `category` crashed the governance write after the rules
  ran (`None` into a required column), reporting the zone as a transform error.
  `write_dq_rule_results` and `write_dq_rules` default the optional rule fields;
  test `test_rule_without_category_still_records_its_result`.

Each new test was run against the pre-change code and failed.
