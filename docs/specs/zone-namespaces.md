# Spec: zone-namespaces

**Status:** COMPLETE (2026-12-05; redesigned after review, approved on the third round; see Revision)
**Zone:** Infrastructure (cross-cutting)
**Created:** 2026-10-24
**Source:** `docs/ROADMAP.md` item 13
**Related Specs:** `silent-failures-made-loud.md`, `medallion-rename.md`, `headless-pipeline-runner.md`

---

## Problem

The zone DQ gate decides which rules belong to a zone by the namespace of the
tables they read. A project that kept its tables in other namespaces (`raw`,
`base`, `consumable`) had every one of those rules skipped, and every zone gate
passed. On the field consumer's warehouse that was about 690 silver and gold
rules that never ran.

## Decision

**The namespace is the zone.** Pipeline tables live only in `bronze`, `silver`,
`gold` and `mcp`. Anything else is refused as a config error, so a rule can no
longer be silently left out of every gate.

The first implementation (2026-10-24) went the other way: the manifest mapped
extra namespaces to zones. Review found that this flexibility was the source of
most of its defects (see Revision). 0.5.0 had already made the medallion names
the only zone identifiers; this spec finishes that decision instead of reopening
it.

## Work packages

| WP | Change | Behaviour after |
|---|---|---|
| 13.1 | `brightsmith.infra.zones`: `zone_namespaces(zone)` is `{zone}`. `check_table_namespace`, `check_pipeline_section` and `check_rule_tables` raise `ZoneNamespaceError` naming the table, where it was found and the rename | One rule, one place |
| 13.2 | `domain_loader.load_manifest` refuses a source whose namespace is not `bronze`, a pipeline key that is not a zone (both manifest shapes), and a step `target_table` outside its step's zone (comma-separated or list) | A typo'd zone or a stray namespace stops at load, for every entry point |
| 13.3 | `run_pipeline` maps `ZoneNamespaceError` (and a missing source file) to `CONFIG_ERROR` (exit 4) with the reason on stderr, in the summary and in `--output json`. An executable DQ rule or a data contract on a table outside the zones (governance, `shadow_<zone>` and DuckDB system schemas excepted) is refused before any zone runs | No rule is silently never run; no contract silently never verified |
| 13.4 | Rule table references come from DuckDB's parser (`json_serialize_sql`, one shared connection, cached). SQL it cannot serialize falls back to a regex that counts only zone, governance and shadow namespaces. Used for zone matching and the namespace check | A subquery or CTE named like a zone (`) silver` then `silver.cnt`) is not a table, and `alias.column` in unparseable SQL never refuses a run |
| 13.5 | Rules that read no zone table are listed in `PipelineResult.unassigned_rules`, computed before the zones run | A failed run still names them |
| 13.6 | `_KNOWN_NAMESPACES` deleted; `scripts/migrate_zone_aliases.py` removed | A project with other namespaces renames its tables once, in its own repo |
| 13.7 | `get_catalog` warns when opening a catalog other than `config.CATALOG_PATH` | A stray second catalog is visible in logs |
| 13.8 | The MCP server serves `gold.*` and the governance namespaces only: `list_tables`, SQL views, `query_iceberg_simple`, and file access (DuckDB `allowed_directories` holds only the served tables' directories) | Bronze and silver are pipeline internals, never served to AI clients, by name or by path |

## Success criteria

- [x] A P0 rule on `consumable.*` is a config error naming the rule and the table, not a pass: `test_p0_on_non_zone_namespace_is_refused_not_skipped`
- [x] Sources outside bronze, steps outside their zone, unknown zone keys and missing source files fail at manifest load: `tests/infra/test_zones.py`
- [x] Subquery and CTE aliases named like zones do not move a rule between gates: `test_rule_zone_matching_ignores_subquery_and_cte_aliases`
- [x] MCP lists and queries gold and governance tables only, and `iceberg_scan`/`read_parquet`/`glob` cannot reach bronze or silver by path: `tests/mcp/test_base_mcp_server.py::TestServedNamespaces`, and the smoke test checks bronze is not served
- [x] Unparseable rule SQL does not refuse the run; a missing source file exits 4 naming it under a full run, `--validate-only` and `--dry-run`: `tests/infra/test_zones.py`
- [x] `ruff check src tests`, `pyright`, `pytest` green; `scripts/consumer_journey_smoke.sh` passes
- [x] @governance-reviewer and @staff-engineer reviews of the redesign: both APPROVED on 2026-12-05 after a confirmation pass

## Revision (2026-12-05)

Both reviews of the first implementation requested changes. The blocking findings and where each went:

- Unknown keys under `pipeline.zones` owned namespaces no gate runs → refused at load (13.2).
- A missing source YAML was read as "no manifest" and zones shrank silently → zone membership no longer reads the manifest; the load error propagates.
- Zone assignment matched namespace names anywhere in the SQL, so an alias put a rule in the wrong gate → parser-based references (13.4).
- The alias migration script crashed without a catalog, could stop half-renamed, and rewrote aliases as tables → removed (13.6).
- Behaviour changes were not marked BREAKING → the CHANGELOG entry is.
- No tests for the relocation preflight on other namespaces or the `get_catalog` warning → the preflight now only ever sees the zone's own namespace, and `test_get_catalog_warns_on_a_catalog_other_than_the_project_one` covers the warning.

Two non-blocking findings are fixed: unassigned rules are computed before the
zones run, and rules with a non-string `sql` no longer escape as a traceback from
that list.

### Second review (2026-12-05)

Both reviewers requested changes on the redesign. Fixed:

- MCP opened the whole warehouse directory to client SQL, so `iceberg_scan`, `read_parquet` and `glob` read bronze and silver by path. Only the served tables' directories are allowed now (`test_file_functions_cannot_reach_bronze_or_silver`, which fails on the old allowlist).
- The regex fallback reported `alias.column` as a table, so one unparseable rule (a typo, or valid PIVOT) refused the whole run with advice to rename a column. The fallback now counts only zone, governance and shadow namespaces.
- The missing-source bug had moved into `run.py`, which still caught every `FileNotFoundError`. Only a missing manifest leaves the registry empty now; the earlier Revision note claiming the error propagated was true only of `load_manifest` itself.
- A new DuckDB connection per parse cost ~10 ms; at the field consumer's 901 rules, about two minutes a run. One connection is shared behind a lock, and results are cached by SQL text.

Also fixed from the non-blocking findings: case-insensitive namespaces; only executable rules are namespace-checked; contracts on non-zone tables are refused; the shadow exemption covers only `shadow_<zone>`; `--validate-only` on an empty project exits 4; `init --example` refuses to overwrite any of its files; `Dedup summary` goes to stderr; the multi-part namespace unpack; a test for the unassigned-rules warning text; the script removal is marked BREAKING with a manual rename recipe.

Not changed: `_rewrite_sql` is still regex-based, so a quoted or three-part table name parses but is not rewritten and the rule errors when run (loudly). The 0.5.0 CHANGELOG entry still names the removed script; it is history, and the Unreleased entry says it is gone.

### Confirmation (2026-12-05)

Both reviewers approved after reproducing each earlier finding. Fixed from their notes: `BRONZE.x` passed the namespace check but was not rewritten to its view (the rewrite compared case exactly); deprecated contracts no longer block a run; a rule file that is not valid JSON exits 4 naming it. Left as noted: in SQL the parser cannot serialize, an alias named like a zone can add the rule to that zone's gate too (an extra run, never a skipped one); DuckDB's own `.tmp/` spill directory stays in its allowed directories.
