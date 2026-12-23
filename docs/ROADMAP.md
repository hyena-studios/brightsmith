# Brightsmith Roadmap

Brightsmith is a deliberate stress test of one question: how much of a regulated
enterprise's data-governance apparatus can a team of AI agents run for you? Not a
demo subset. The whole org chart: data stewards, a change advisory board, BCBS 239
and adversarial auditors, CDE and PII taggers, data contracts, column lineage,
golden datasets, human approval gates. Twenty-six roles, each with a written
mandate, enforced step by step by a pipeline state machine.

The proving ground is [FutureProof](https://futureproof.hyenastudios.com), a
production education and career-outcomes product built on Brightsmith across eight
federal data sources. Running the full apparatus against a real product, through
real source refreshes and table rebuilds, is what this roadmap is built from.

The central lesson: **governance that is checked once, as a document, drifts.
Governance that runs on every write holds.** An approval file, a frozen scorecard,
or a lineage table nobody reads looks rigorous and protects nothing once the
underlying table changes. So the direction from here is not fewer controls. It is
making every control load-bearing, enforced by the executor rather than by an
agent remembering to run a script.

## Principles

- **Nothing fails silently.** A wrong result must never look like a correct one.
- **Protection runs on the write path.** Every write runs the target table's rules
  before readers can see the data.
- **Done means the warehouse validates now**, not that an artifact existed once.
- **Every governance role gates something real.** A control whose output nothing
  reads is either wired into the executor or folded into a role that is.

Item numbers below are stable and are cited by specs and the CHANGELOG.

## Versions and the road to 1.0

Brightsmith is pre-1.0 and follows semantic versioning: until 1.0, a minor
release (0.6, 0.7, …) may change behavior or file formats, and the CHANGELOG
marks every such change **BREAKING** with a migration note.

- **0.6.0: the P0 gate protects the data, not just the run.** Items 11 and 13.
  A failing P0 rule stops a write before any reader can see it, and a rule on a
  table outside the four zones is refused rather than skipped.
- **1.0.0: the formats you write are frozen.** Most of what a Brightsmith user
  authors is files: DQ rules, the manifest and source YAML, data contracts,
  golden datasets. 1.0 ships when those stop changing, which means items 12
  (structured rule expectations), 14 (contract-enforced schema changes), 15 (one
  golden-dataset schema), 19 (`source_version` and `expected_rows` in source YAML)
  and 24 (rules keyed by table). After 1.0, changing any of them requires a major
  version.

Everything else on this page can land before or after 1.0 without breaking a
user's files.

## Contributing to the roadmap

Each open item has a GitHub issue labelled `roadmap`; the smaller, well-scoped
ones are also labelled `good first issue`. Comment on the issue before starting
anything that changes a file format, so the design can be agreed before the code.
See [CONTRIBUTING.md](../CONTRIBUTING.md) for setup and the test bar.

---

## Shipped in 0.5: silent failures made loud

Each of these used to report a wrong result exactly like a correct one.
Spec: [`silent-failures-made-loud.md`](specs/silent-failures-made-loud.md).

1. **Relocation guard keys on the baked path prefix.** A copied project can no
   longer read or write its original's warehouse.
2. **`promote()` detects corrections.** A changed value for an existing grain
   raises `PromoteConflictError` by default (or skips/replaces on request) and is
   counted separately from identical skips.
3. **`dedup_grain` is required**, and null grain ids are rejected. Silent double
   loads end.
4. **Promote lineage is actually written**, to the table's own catalog, with a
   round-trip test.
5. **Golden-dataset mismatches change the exit code** (exit 5), and verification
   errors are recorded rather than escaping.
6. **DQ results carry a mode** (`real` / `shadow` / `imported`); only real runs
   move a spec's score or P0 status, and scorecards trust the priority on each
   result row.
7. **Read-only commands never create tables** in a consumer's catalog.
8. **The no-swallowed-exceptions meta-test closes its bypass forms**, and the
   catch-and-warn sites that gates depend on now raise.
9. **`relocate --check` is provable in CI** against a committed fixture warehouse
   with a foreign path.
10. **Release hygiene:** remediation merged to `main`, `v0.5.0` tagged,
    `__version__` exported and checked for agreement.

## In progress: protection on the write path (11 and 13 ship in 0.6.0)

11. **DQ on write, keyed by table and snapshot.** `promote()`, `append_data()` and
    `BaseIngestor` run every active rule that references the target table against
    the table as it *would* be after the write (current snapshot plus the staged
    batch), and commit only if no P0 fails. Results record the table and snapshot
    id. `dq_runner stale` lists tables whose current snapshot has no real run.
    This closes the main gap today: the zone gate runs after the commit, so it
    blocks the run but not the rows.
12. **One evaluator contract.** A structured `expect`
    (`{"of": "scalar"|"rows", "op", "value"|"min"/"max"}`) replaces the threshold
    string grammar. NULL and unparseable results are errors, never passes. The
    runner, chaos reconciliation and contract `dq_p0` checks share one evaluator,
    and zero matched rules on a populated zone is a failure.
13. **The namespace is the zone.** *(Implemented, in review.)* Pipeline tables
    live only in `bronze`, `silver`, `gold` and `mcp`. A source, pipeline step or
    DQ rule that names any other namespace is a config error naming the rename,
    so no rule can be silently left out of every gate. Rule table references come
    from DuckDB's parser, so a subquery named like a zone is never a table. The
    MCP server serves gold and governance tables only.
    Spec: [`zone-namespaces.md`](specs/zone-namespaces.md).
14. **`validate` checks the table, not the paperwork.** For each output table:
    contract schema match, grain, and row count; a schema change without a
    contract version bump fails. The per-spec output-hash freeze is retired.
15. **One golden-dataset schema**, validated at load, with string equality
    supported.
16. **A drift baseline.** Every real run stores row count, per-column null rate
    and each rule's raw value; runs are compared with the previous one and moves
    beyond a band are flagged. Thresholds fitted to a single snapshot are not
    allowed at P0.

## Next: abstractions for every consumer

17. **`ZoneTransformer` base** for Silver and Gold: declares inputs, target,
    grain and schema; resolves per-zone warehouses from config; exposes inputs as
    rows or as DuckDB views; stamps ids; promotes; emits lineage with real inputs.
    Measured against FutureProof, this removes roughly 2,800 lines of consumer
    scaffolding.
18. **`HttpSource` / `FetchHelper`** for Bronze: retry with backoff, cached
    offline fallback, magic-byte validation, zip/xlsx, chunked CSV, sentinel
    coercion, required columns, vintage stamping.
19. **Refresh and rebuild as supported operations.** `source_version` in the
    grain contract with a replace-by-vintage promote mode; an atomic
    `rebuild(table, records)`; scheduled snapshot expiry and orphan cleanup;
    `expected_rows {min, max}` in source YAML honoured by ingest and contracts.
20. **A query layer consumers keep** in `BaseMCPServer`: bound parameters, cached
    per-table governance metadata, and `ToolDef.from_contract()`.
21. **`read_with_duckdb(limit=)` honours the limit** without materializing the
    table.
22. **Manifest check**: sources vs ingestors on disk vs catalog namespaces vs zone
    targets, run as a preflight and in the consumer's CI.

## Then: enterprise controls that enforce themselves

The 26-role roster is the experiment's most useful finding. Roughly a third of
the roles produce output that the runtime reads. The rest produce documents:
correct, thorough, and inert. The enterprise functions are worth keeping. Their
implementation as standalone personas writing files is what goes.

23. **Done is executable.** "Done" means `brightsmith.run --validate-only` is green
    on the current warehouse and golden values verify. The only reported number is
    the last full validation and its P0 count; per-spec checklists and
    artifact-count summaries are retired.
24. **Rules are keyed by table, not by spec.** A rule in
    `dq-rules/<namespace.table>.json` runs on every write to that table. The
    PROPOSED/APPROVED/ACTIVE lifecycle collapses to "in the file, or in git
    history".
25. **Every enterprise role becomes a gate or folds into one.**
    - *Change advisory board:* a MAJOR contract diff blocks the promote that
      caused it until a human approves.
    - *CDE tagging:* a column tagged critical must have P0 coverage, checked at
      validate.
    - *PII scanning:* tagged columns are masked or refused by the MCP server.
    - *BCBS 239:* completeness, accuracy and timeliness principles run as
      executable checks against the warehouse, not as a review document.
    - *Lineage:* column-level lineage is emitted by the executor and verified,
      not hand-written by an agent.
    - *Chaos testing:* every rule is proven against an injected corruption it
      must catch.

    The agent roster consolidates around these gates (setup, analyst, DQ author,
    documentation, tagging, MCP, document extraction, reviewer), with the
    enterprise functions running as code the executor calls.
26. **One state store.** The warehouse plus governance rows written by the
    executor. File-to-Iceberg sync, export round-trips and duplicated state are
    removed. Two human gates remain, where a human adds real information: choosing
    golden anchor values per table, and approving a MAJOR contract change.
27. **An executable glossary.** Each derived business term carries `formula_sql`
    or a function reference, verified by a test against the table it describes.
28. **`/bs:refresh <source>` and `/bs:rebuild`** skills: bump the vintage, ingest,
    run everything, diff contracts, verify golden values, regenerate the scorecard
    from the run.
