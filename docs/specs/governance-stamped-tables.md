# Spec: governance-stamped-tables

**Status:** COMPLETE (2026-12-21; staff-engineer review 2 APPROVED)
**Zone:** Infrastructure (cross-cutting) + MCP
**Primary Agent:** Claude Code (implementer), @governance-reviewer (post-implementation check), @staff-engineer (final review)
**Created:** 2026-12-21
**Related Specs:** `cde-pii-governance-refactor.md`, `governance-contract-columns.md`, `data-contracts.md`, `osi-semantic-model-export.md`, `mcp-governed-sql-tool.md`

---

## Claude Code Prompt

```
Read docs/specs/governance-stamped-tables.md in its entirety.

Ask the user each item under "Decisions for the user", with your
recommendation, before the work package that depends on it. Record the
answers in governance/audit-trail/governance-stamped-tables-user-decisions.md.

Implement WP-1 to WP-4 in order. After every work package:
uv run ruff check src tests && uv run pyright && uv run python -m pytest tests/ -q.
A red suite blocks the next one. Tests use synthetic fixtures only.
Completion requires a staff-engineer review before the spec is marked COMPLETE.
```

---

## Problem Statement

A Brightsmith table knows what its columns mean, but nothing about how they are
governed. Since commit 931a24e, `promote()` copies each column's description
from the data contract into the Iceberg column `doc`. Everything else (which
business term a column carries, whether it is a critical data element, whether
it holds personal data, who owns the table, which contract version it was built
against, whether its DQ rules last passed) lives only in governance files and
the governance database.

So the table is only governed when the reader goes looking. An engine opening
`gold.x` with Spark, Trino, DuckDB or PyIceberg sees a schema and descriptions.
It cannot tell that `email` is PII or that `revenue` is a CDE. An agent using
`query_sql` (spec `mcp-governed-sql-tool`) sees descriptions as comments and
nothing else. The SEC evaluation measured how rarely agents go looking: in the
Claude A3 sessions, 2,686 query calls against 8 `get_contract`,
2 `get_data_quality` and 2 `get_lineage` calls. Governance that is not on the
table is, in practice, not read.

## Principle

**The files stay the source of truth. The table carries a copy.**

The data contract, business glossary and DQ results are where governance is
authored, reviewed and versioned, and CAB, the pipeline gate and the OSI export
read them there. This spec does not move anything out of them. It copies a
fixed set of facts onto the table, in the same way and at the same moments as
the descriptions are copied today, and it refreshes and removes those copies so
they never disagree with the source.

**Lineage stays off the table.** It is a graph across tables and runs, it
changes on every write, and it already has a home in the governance database.
A table property naming "the inputs" would be either wrong after the next run
or a second lineage store.

## What is stamped

Per column, from the table's data contract (`schema.columns[]`):

| Fact | Source field | Notes |
|---|---|---|
| business term id | `business_term_id` | the glossary link |
| CDE flag | `is_cde` | stamped only when true |
| PII flag | `is_pii` | stamped only when true; see decision 3 for a class |

Per table:

| Fact | Source |
|---|---|
| owner | contract `metadata.owner` |
| contract name and version | contract `metadata.name`, `metadata.version` |
| DQ status | latest real `dq_runner run` for the table (decision 2) |

Rationale fields (`cde_rationale`, `pii_rationale`) are not stamped. They are
prose for a reviewer, they are long, and the contract is one call away.

## Where it goes

Iceberg gives each column a `doc` string and each table a string-to-string
`properties` map. There is no per-column property map.

- **Table properties, under a reserved `brightsmith.` prefix** (decision 1).
  For example: `brightsmith.owner`, `brightsmith.contract`,
  `brightsmith.contract.version`, `brightsmith.dq.status`,
  `brightsmith.dq.run_id`, `brightsmith.dq.run_at`,
  `brightsmith.column.<name>.term`, `brightsmith.column.<name>.cde = true`,
  `brightsmith.column.<name>.pii = true`. Spark (`SHOW TBLPROPERTIES`), Trino
  (`$properties`), PyIceberg and the Iceberg REST catalog can all read these,
  and DuckDB can through `iceberg_table_properties()` on an attached catalog.
  They are in the table's metadata file itself, so they travel with the table.
- **The column `doc` keeps the description.** Whether the flags are also put
  in the doc, so they reach engines that show only docs, is decision 4.
- **`query_sql` comments** (spec `mcp-governed-sql-tool`) are built from the
  OSI export, which already carries `is_cde`, `is_pii` and `contract_version`.
  Whether those are added to the comments is part of decision 4.

## Keeping the copy honest

- **Full sync of the prefix.** Each stamp computes the complete set of
  `brightsmith.*` properties from the source and makes the table match:
  setting changed keys and removing keys the source no longer supports. A flag
  removed from the contract disappears from the table on the next stamp.
  Properties outside the prefix are never touched.
- **No source, no stamp.** A table with no contract gets no contract-derived
  properties, and any it had are removed. An unreadable contract fails the
  stamp loudly, as the schema docs do today, rather than leaving stale values.
- **Commit only on change.** Properties are compared first, and a metadata
  commit is made only when something differs. Each commit is a metadata-only
  snapshot change; no data files are written.
- **Zones.** Stamped on every table `promote()` writes: silver, gold and MCP.
  Bronze tables are stamped only if they have a contract. Governance
  namespaces are not stamped.

## Decisions for the user (REQUIRE_HUMAN_APPROVAL)

1. **Property layout.**
   (a) one key per fact (`brightsmith.column.email.pii = true`), readable with
   any engine's property listing and filterable in SQL; or (b) one
   `brightsmith.governance` key holding a JSON document, which is compact but
   opaque to anything that does not parse JSON.
   *Recommendation: (a).* Engines show properties as rows; a JSON blob is one
   unreadable cell.

2. **DQ status.** It changes when DQ runs, not when data is promoted, so a
   value stamped at promote is stale as soon as the next DQ run lands.
   (a) stamp DQ status at the end of `dq_runner run` (status, run id, run
   time), and clear it at promote, since new data has not been checked yet; or
   (b) stamp it at the end of `dq_runner run` and leave it in place across
   promotes, with the run time showing its age; or (c) do not stamp DQ status.
   *Recommendation: (a).* A table that says "passed" for data that was never
   checked is the one stale value that would mislead.

3. **PII class.** Contracts record `is_pii` (true or false) and a free-text
   rationale. There is no class (email, national id, health, and so on).
   (a) stamp the boolean only; or (b) add an optional `pii_class` to the
   contract column format and stamp it when present. (b) is a contract-format
   change: it touches `contract.py` and the @cde-tagger agent, and it needs a
   CAB classification.
   *Recommendation: (a) now,* and (b) as its own spec if a consumer needs it.

4. **Flags in the column doc and in `query_sql` comments.** Table properties
   reach engines that read properties. Docs and comments reach everything,
   including an agent's `DESCRIBE`-style lookups.
   (a) append a short, fixed suffix to the doc and comment, such as
   `[CDE] [PII] [term: BT-014]`; or (b) keep docs and comments as pure
   descriptions and expose the flags through properties, plus the `query_sql`
   tool description naming them.
   *Recommendation: (a) for `query_sql` comments only,* and leave the Iceberg
   doc as the pure description. The evaluation shows agents read comments and
   rarely call governance tools. The Iceberg doc is also read by other tools
   that render it as the column description, and a suffix there is noise.

5. **Stamping mode.** (a) on every `promote()` plus a
   `python -m brightsmith.infra.governance_stamp sync` command (the pattern
   schema docs use); or (b) the command only, run by a pipeline step.
   *Recommendation: (a).* A table promoted without a stamp is exactly the
   drift this spec exists to remove.

## Decisions recorded

Answered by the user on 2026-12-21, recorded in
`governance/audit-trail/governance-stamped-tables-user-decisions.md`:

1. One key per fact.
2. Stamped at the end of a real DQ run; cleared by a promote that writes new rows.
3. The PII boolean only.
4. The flag suffix goes in both the `query_sql` comments and the Iceberg column
   doc (against the recommendation).
5. Every promote, plus a sync command.

## Work packages

### WP-1: the stamp

`src/brightsmith/infra/governance_stamp.py` (grow `schema_docs.py` into it, or
sit beside it, at the implementer's choice, recorded in Deviations):

- `stamp_properties(table_name, contract, glossary, dq) -> dict[str, str]`: the
  complete `brightsmith.*` set, a pure function.
- `apply_properties(table, wanted) -> (set, removed)`: one transaction that
  sets changed keys and removes stale `brightsmith.*` keys; a no-op when
  nothing differs.
- `sync_table(table)` and `sync_all(...)`, with the CLI from decision 5.
- Validates column names against the table's schema; a contract column the
  table lacks is skipped with a warning, as schema docs do.

### WP-2: wiring

- `promote()` calls the stamp next to `sync_table_docs`, under decision 5.
- `dq_runner run` stamps (or clears) DQ status under decision 2, only for a
  real run against the project warehouse, never a shadow run.
- An unreadable contract fails the promote, as it already does for docs.

### WP-3: MCP surface

- Under decision 4, `query_sql` comments gain the flags from the OSI export.
- `get_contract`'s description and the system prompt's tool-choice section
  say where the flags can be found (`duckdb_columns()` comments, or table
  properties).
- `list_tables` gains no new fields; this spec is about the table, not the
  tool surface.

### WP-4: tests and docs

- Tests, synthetic fixtures only:
  - every fact is stamped, and only true flags are written;
  - the prefix is fully synced: a removed flag, a removed term or a deleted
    contract removes the key, and non-prefix properties are untouched;
  - a second identical stamp commits nothing (snapshot and metadata location
    unchanged);
  - promote stamps;
  - a real DQ run stamps, a shadow run does not, and a promote clears or keeps
    DQ status as decided;
  - an unreadable contract fails loudly;
  - the properties are in the metadata file itself (readable cold, through
    PyIceberg's `StaticTable`);
  - the `query_sql` comment suffix (if decision 4 is (a)).
- Infrastructure minimum: 15 tests.
- `CHANGELOG.md`; `docs/workflows/silver-gold-pipeline.md` (what the table
  carries and that the files stay authoritative); `agents/governance-reviewer.md`
  (check that the stamp matches the contract).

## Acceptance

- A gold table promoted with a contract carries the stamped facts, and they
  match the contract exactly. Changing the contract and re-promoting changes
  the table; removing a flag removes the key.
- Re-promoting the same data with the same contract makes no data commit and no
  property commit.
- DQ status on the table follows decision 2 and never claims a pass for data
  that the latest run did not check.
- Lineage is not stamped. Governance tables are not stamped.
- The governance files remain the only place governance is authored; nothing
  reads governance back from table properties.

## Out of scope

- Reading governance back from tables (the files stay the source).
- Lineage on tables.
- A `pii_class` field in contracts (decision 3 (b) would be its own spec).
- Stamping governance onto the governance namespaces.
- Catalog-level tagging (for example Unity or Polaris tags); properties are
  the portable Iceberg mechanism.

## Implementation log

| Work package | State |
|---|---|
| WP-1 the stamp | Done: `src/brightsmith/infra/governance_stamp.py` (beside `schema_docs.py`, which now calls into it for the flag suffix and the contract lookup). |
| WP-2 wiring | Done: `promote()` stamps next to the schema docs and clears DQ status in its write transaction; `append_data` and the concept-map publish clear DQ status too; a real `dq_runner run` stamps it. |
| WP-3 MCP surface | Done: `query_sql` comments carry the flags (read from the OSI export's brightsmith extension); the `query_sql` and `get_contract` descriptions and the system prompt say where they are. |
| WP-4 tests and docs | Done: `tests/infra/test_governance_stamp.py` (33 tests); `CHANGELOG.md`, `docs/workflows/silver-gold-pipeline.md`, `agents/governance-reviewer.md`. |

## Deviations

- **DQ status is cleared by every framework writer, not only `promote()`.**
  `append_data` (bronze ingestion and others) and the concept-map publish
  clear it too, in the same transaction as the write. Each writer refreshes
  the table first: PyIceberg applies a property removal to the writer's own
  copy of the metadata, and a copy loaded before the DQ run would not have the
  key.
- **A promote that writes no new rows keeps the DQ status.** The data the run
  checked is still the data in the table.
- **DQ status is stamped only if the table is at the snapshot the run read**,
  and the stamp commit itself requires that snapshot (`AssertRefSnapshotId`,
  added through PyIceberg's private `Transaction._apply`, since there is no
  public way to put a requirement on a properties-only commit), so a write
  that lands just before the stamp makes it refuse. The other order stays
  open: a stamp that commits after a writer refreshed but before its append
  commits survives the append. The stamp records its snapshot
  (`brightsmith.dq.snapshot_id`), and readers (and @governance-reviewer) trust
  the status only while that id is the current snapshot.
- **The DQ status is the latest real run's verdict**, which may be another
  spec's rules on the same table (`brightsmith.dq.spec` says which). The
  workflow doc and @governance-reviewer say so.
- **`governance_stamp sync --check`** reports drift without changing
  anything and exits 1 when there is any; @governance-reviewer uses it.
  `sync` skips, with a warning, a contracted table that is not in the catalog;
  a table named with `--table` that is not there exits 1.
- **Per-table DQ status comes from the rules whose SQL reads the table.** A
  rule reading two tables counts for both. Status is `errored` if any rule
  errored, else `passed` if all passed, else `failed`; `p0_passed` is
  separate. A run filtered by priority stamps the result of that subset.
- **A contract whose `schema.table` names another table is not used.**
  Contracts are found by table name alone, so `silver.x` and `gold.x` share a
  file name; the stamp, and the schema docs with it, now ignore a contract
  declared for the other namespace. Before this, the schema docs would have
  copied its descriptions.
- **Governance namespaces are guarded in `stamp_contract` itself**, not only
  in the DQ runner: a contract whose file name matches a governance table
  does not stamp it.
- **Every stamp refreshes the table first**, so removals are computed from the
  catalog's current properties; PyIceberg raises `KeyError` when a writer
  holding an older copy removes a key another writer already removed.
- **DuckDB reads the properties only through an attached catalog**
  (`iceberg_table_properties()` refuses a metadata path). The properties are
  in the metadata file, so PyIceberg, Spark, Trino and a REST catalog read
  them directly.

## Verification

2026-12-21, after staff-engineer review 2: ruff clean, pyright 0 errors, 1254 passed, pytest exit 0.

## Reviews

1. CHANGES REQUESTED. BLOCKING: `promote()` through an out-of-date table
   object crashed with `KeyError` when another writer had removed a key.
   Fixed by refreshing in `stamp_contract`; the test fails without the fix.
   Non-blocking, all fixed: the stamp-side race (snapshot requirement on the
   commit), governance tables stamped by a name match, `sync` stopping at an
   unbuilt table (now skipped, plus `--check`), the namespace mismatch logged
   at INFO (now WARNING), the latest-run caveat documented, and tests for the
   replace and concept-map paths.
2. APPROVED. One non-blocking note, fixed: `sync --check --table <missing>`
   exited 0, which reads as "no drift"; a named table that is not in the
   catalog now exits 1.
