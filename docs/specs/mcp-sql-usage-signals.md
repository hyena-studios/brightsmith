# Spec: mcp-sql-usage-signals

**Status:** DRAFT (2026-12-24). The user chose the recommended option for SU1 to SU6 (2026-12-24). Next: the
staff-engineer design review before WP-1, then implementation.
**Zone:** MCP (framework) + SEC example adoption
**Primary Agent:** Claude Code (implementer), @mcp-engineer (agent guidance), @staff-engineer (final review)
**Created:** 2026-12-24
**Source:** SEC example, governed-arm re-run C-21 (`brightsmith-example-sec/docs/eval/changes.md`): the 82
`query_sql` calls in that run, read from the session transcripts.
**Related Specs:** `mcp-governed-sql-tool.md` (the `query_sql` tool this observes),
`iceberg-authoritative-governance-and-zone-names.md` (the governance database it writes to).

---

## Problem Statement

A governed MCP server offers fixed domain tools plus `query_sql` over the served tables. When a caller
writes SQL instead of calling a tool, that is evidence about the tools. Either the question needs
something no tool offers, or a tool offers it badly. Today the evidence is thrown away: `query_sql` logs
only rejections and errors. The only place to see it is a transcript, and only the evaluation keeps those.

In the SEC example's latest governed run, 2 of the 82 SQL calls came right after a tool refused. The
other 80 followed tool calls that worked. The SQL fell into four kinds:
- concepts gold does not carry (dividends, store counts): a data gap, which no tool fixes;
- calculations no tool does (return on equity from net income and equity): a tool gap;
- many figures in one statement (several businesses and years at once): a convenience gap;
- browsing the schema: the tool descriptions do not say what is served.

One model made 69 of the 82 calls, so one caller's habits must not count as a gap.

Tool design today comes from reading evaluation answers. That is slow, and the evaluation's own questions
are then spent: each fix built from them can no longer be proved on them. Real use is a better source, and
it never runs out.

## What this builds

1. **A usage record for every `query_sql` statement** (WP-1). The framework server writes, for each
   statement:
   - its hash and normalised shape (WP-2);
   - the served tables, columns and filter values it touches;
   - the domain-tool calls earlier in the same server session, with each one's outcome (served, gap or
     refused, and the refusal or reason code);
   - the row count and whether it failed.
   The SQL text is kept only under SU2's rule. No caller identity is recorded beyond SU3's.
2. **A shape for each statement** (WP-2). The parsed statement is reduced to what it asks for, with
   literal values replaced by the concepts and entity ids they name: the tables, the grouped and filtered
   columns, the aggregates, and any arithmetic between columns. Two statements that ask the same thing of
   different businesses or years get the same shape. Each shape is sorted into one of the four kinds
   above, by rule from the semantic model and the served tool list (WP-2). No domain term appears in the
   framework's code.
3. **Signals** (WP-3). A shape seen in at least N distinct sessions, from at least M distinct callers or
   models, inside a window, becomes a signal (SU4). A signal is written to the governance database as an
   agent finding (`log_agent_finding`), with the shape, the kind, the counts, the outcomes of the
   preceding tool calls and up to five example statements. It is a proposal, never a change: it may start
   a spec, and the user decides.
4. **A report** (WP-4). `python -m brightsmith.mcp.sql_signals report` lists open signals by kind and
   count, and what the preceding tool calls returned. The `@mcp-engineer` guidance gains a step to read it
   before proposing a tool.
5. **SEC adoption** (WP-5, in brightsmith-example-sec). The SEC server inherits the record. The eval
   harness can replay saved transcripts into the same record (SU6), so the existing runs seed the first
   signals.

## Out of scope

- Building any tool from a signal. Every new tool goes through its own spec and the user.
- Changing `query_sql`'s results, limits or validation.
- Recording domain-tool calls for their own sake. They are recorded only as the context of a SQL
  statement.

## Decisions (user, 2026-12-24: each the recommended option)

- **SU1 (chosen: recommended). Where the record lives.** *Recommended:* a new governance table `governance_product.mcp_sql_usage`
  (Iceberg, one row per statement), with signals as agent findings. Alternative: a JSON-lines file per
  server under `governance/`, which is simpler but not queryable alongside the rest of governance.
- **SU2 (chosen: recommended). The SQL text.** *Recommended:* store the full text, because examples make a signal readable, unless
  any served column is tagged PII, in which case filter values on it are masked. Alternative: store the shape and
  hash only.
- **SU3 (chosen: recommended). Who the caller is.** *Recommended:* the MCP client name and version and the model name when the
  client sends them, and a random id per server session. No user identity. Alternative: the session id
  only.
- **SU4 (chosen: recommended). When a shape becomes a signal.** *Recommended:* 3 or more distinct sessions and 2 or more distinct
  callers or models within 30 days, configurable per project. Alternative: sessions only, with no spread
  across callers.
- **SU5 (chosen: recommended). On by default?** *Recommended:* on, with a project setting to turn it off and a retention period
  (90 days), since the record holds statements and not people. Alternative: off until a project turns it
  on.
- **SU6 (chosen: recommended). Seeding from evaluation transcripts.** *Recommended:* yes, as a separate source tag (`eval`) that
  the report shows apart from real use, so the evaluation never stands in for use. Alternative: real use
  only.

## Work packages

- **WP-1, the record.** `base_mcp_server.py` writes one row per `query_sql` statement after it runs,
  through a governance writer, best-effort (`strict=False`): a write failure is logged and never fails the
  query. The session context comes from an in-process list of this session's domain-tool calls and their
  outcomes, kept in memory and capped.
- **WP-2, shapes and kinds.** A parser built on DuckDB's own parse output (`json_serialize_sql`), not
  regular expressions. Literals are mapped to the concepts and entity ids they name through the semantic
  model. The kind rules:
  - a filter value that names no served concept is a data gap;
  - arithmetic between columns that no tool's declared output covers is a tool gap;
  - more businesses or periods than any one tool call accepts is a convenience gap;
  - a statement over catalog views is browsing.
  Tools declare what they compute in their `ToolDef` (a new optional field), so the rule needs no domain
  knowledge.
- **WP-3, signals.** A job (`sql_signals scan`) groups rows by shape inside the window, applies SU4 and
  writes or updates one finding per shape. Re-running with no new rows writes nothing.
- **WP-4, the report and the guidance.** The CLI report, and a paragraph in `agents/mcp-engineer.md`.
- **WP-5, SEC adoption,** in brightsmith-example-sec: the server picks the record up, the SEC tools declare
  their computed outputs, and (SU6) a replay script feeds the saved runs in under the `eval` tag. The first
  report's signals come to the user.

## Tests (synthetic only)

At least 10, with made-up tables and tools:
- a statement is recorded with its preceding calls and their outcomes;
- a failed write does not fail the query;
- two statements that differ only in literals get one shape;
- each kind's rule, with one positive case and one negative case;
- SU4's thresholds, including one caller repeating itself (no signal);
- the window;
- the scan is idempotent;
- the SQL text is kept or dropped as SU2 decides;
- retention deletes old rows;
- no domain literal appears in the framework code (the no-hardcoding test).

## Acceptance

- Every `query_sql` statement on a framework server leaves one record. A write failure never changes a
  query's result.
- Replaying the SEC run C-21 (if SU6) produces shapes that put the 82 statements into the four kinds, and
  the report shows which shapes reach SU4's thresholds.
- No signal changes a tool. Each one is a finding that a person reads.

After every work package: `uv run ruff check src tests && uv run pyright && uv run python -m pytest tests/ -q`.
The spec is COMPLETE only after the staff-engineer review approves it.
