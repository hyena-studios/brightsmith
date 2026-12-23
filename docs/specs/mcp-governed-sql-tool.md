# Spec: mcp-governed-sql-tool

**Status:** FRAMEWORK PART COMPLETE (WP-1 to WP-3, 2026-12-21; staff-engineer review 5 APPROVED). WP-4 (the SEC server) not started: it runs in brightsmith-example-sec through /bs:serve. Proposed from the SEC example's evaluation, 2026-12-21.
**Zone:** MCP (framework) + SEC example adoption
**Primary Agent:** Claude Code (implementer), @mcp-engineer (agent guidance), @staff-engineer (final review)
**Created:** 2026-12-21
**Source:** SEC example evaluation, follow-up C-20 (`brightsmith-example-sec/docs/eval/results.md`, section "Follow-up: SQL over the gold tables")
**Related Specs:** `ai-ready-mcp-server.md`, `osi-semantic-model-export.md`, `data-contracts.md`

---

## Claude Code Prompt

```
Read docs/specs/mcp-governed-sql-tool.md in its entirety.

Implement WP-1 to WP-3 in this repo (the framework), in order. WP-4 is
adoption in the SEC example and runs there, through /bs:serve, after the
user records the decision listed under "Decisions for the user".

After every work package: uv run ruff check src tests && uv run pyright &&
uv run python -m pytest tests/ -q. A red suite blocks the next work package.
Completion requires a staff-engineer review before the spec is marked COMPLETE.
```

---

## Problem Statement

Brightsmith's MCP servers answer through fixed, domain-designed tools. The SEC
example's evaluation tested three setups on the same 200 questions with six
models (Claude Haiku, Sonnet and Opus; GPT-6 Luna, GPT-6.2 Sol and GPT-6.2
Astra): raw data with SQL, the governed gold tables through the fixed tools,
and the same governed gold tables with a read-only SQL tool plus the four
governance tools.

Governed data with SQL was the most accurate setup on five of the six models
(85.5% to 88.8% right), 2 to 5 points ahead of the fixed tools, and kept the
tools' honesty (every unanswerable question declined, on five of six models).
The fixed tools set a ceiling: a model can only answer what the tools were
built to calculate. The one model that did better with the fixed tools was the
smallest (GPT-6 Luna: 83.2% with the tools, 79.7% with SQL).

| Model | Raw + SQL | Governed, fixed tools | Governed + SQL |
|---|---|---|---|
| Haiku | 79.8 | 82.2 | 85.5 |
| Sonnet | 82.8 | 83.3 | 88.2 |
| Opus | 87.8 | 84.5 | 86.8 |
| GPT-6 Luna | 57.3 | 83.2 | 79.7 |
| GPT-6.2 Sol | 87.8 | 84.3 | 88.8 |
| GPT-6.2 Astra | 86.3 | 84.5 | 88.7 |

The value is in the governed data (cleaned, checked, modeled, described), not
in the fixed tools. The framework should serve that data through SQL as well
as through the fixed tools, and keep the tools as the paved road for common
questions and small models.

`BaseMCPServer` already has the hard part: `query_iceberg(sql)` with a
statement allowlist and `enable_external_access=false`. It is a method, not a
tool. The framework's `query_table` tool takes filters, not SQL.

Prior art: the evaluation's implementation,
`brightsmith-example-sec/docs/eval/gold_sql_tool.py` (144 lines). It loads the
gold tables into DuckDB, attaches every table and column description from the
semantic model as a `COMMENT`, caps results at 500 rows, locks the
configuration after loading, and forwards the four governance tools unchanged.
Read it for the approach; do not import it (it is evaluation code, not
framework code).

## Decisions for the user (REQUIRE_HUMAN_APPROVAL)

Ask through the normal approval flow and record each answer in
`governance/audit-trail/` before the work package that depends on it.

1. **Default.** Is the SQL tool on by default for every domain server, or
   opt-in per domain in `domain/manifest.yaml`? Recommendation: on by default,
   with an opt-out, since the evaluation found it the most accurate setup.
2. **Tool name.** Recommendation: `query_sql`, to keep it distinct from the
   filter-based `query_table`.
3. **Row cap.** Recommendation: 500 rows, as in the evaluation, with a clear
   "truncated" flag.
4. **SEC example (WP-4).** The SEC server deliberately lists domain tools only
   (its user decisions 5 and 33 excluded `query_table` and `list_tables`).
   Adopting the SQL tool there supersedes those decisions for SQL. The user
   decides, in the SEC project, and the decision is recorded there.

## Work packages

### WP-1: `query_sql` framework tool

- Add a framework tool to `BaseMCPServer._all_tools()` that runs read-only SQL
  over the **served** consumable tables only, through the existing
  `query_iceberg` protections (allowlist, external access off). Tables outside
  the served set are not visible, not merely refused.
- Attach the semantic model's table and column descriptions to the query
  views as DuckDB comments, so `DESCRIBE`, `duckdb_columns()` and
  `duckdb_tables()` return them. Source them from the OSI export; never from a
  hand-maintained list.
- Enforce the row cap and return `{"columns": [...], "rows": [...],
  "row_count": n, "truncated": bool}`. Errors return the same shape as
  `query_iceberg` errors, with the DuckDB message (it helps the model fix its
  query) and never a stack trace.
- The tool description says what the tables are, that descriptions are in the
  catalog comments, that `get_semantic_model` gives joins and metric
  definitions, and that results are read-only. It must not tell the model to
  prefer SQL over domain tools or the reverse; WP-2 handles that wording.
- Honour the opt-out from decision 1.

### WP-2: tool guidance and the semantic-model description

- Domain tool descriptions and the system prompt should say when to use which:
  the domain tools for the questions they were designed for (they carry
  formatting, refusals and caveats); SQL for anything they cannot answer.
- Remove any framework wording that tells the model to answer only with the
  domain tools when a SQL tool is present. (In the evaluation one sentence of
  the SEC server's `get_semantic_model` description had to be dropped for
  this reason.)
- Update `agents/mcp-engineer.md`: a domain server ships the SQL tool alongside
  its fixed tools; fixed tools are for the common questions and small models;
  when designing a fixed tool, check that every value it refuses or cannot
  compute is reachable through SQL over the served tables.

### WP-3: tests and docs

- Tests with synthetic fixture tables only: comments are visible; tables
  outside the served set are invisible; writes, `COPY`, `ATTACH`, `INSTALL`,
  file-reading functions and `SET` are rejected; the cap truncates and flags;
  a malformed query returns the error shape; the opt-out removes the tool.
- Update `docs/specs/ai-ready-mcp-server.md` (tool list) and `CHANGELOG.md`.

### WP-4: adoption in the SEC example (runs in the SEC project)

Only after decision 4 is recorded. Through `/bs:serve` in
`brightsmith-example-sec`: include `query_sql` in the SEC server's
`_all_tools()` (it currently keeps only the four governance tools from the
framework list), scoped to `SERVED_TABLES`, and review the domain tool
descriptions under WP-2's guidance.

## Acceptance

- WP-1 to WP-3 complete with the full suite green, ruff and pyright clean.
- A domain server built from `BaseMCPServer` lists `query_sql`, and a model can
  read every served table's and column's description from the catalog.
- No path from `query_sql` reads a file, a non-served table, or writes.

## Evaluation rules (must be kept)

- Never open, list, grep or summarise anything under
  `brightsmith-example-sec/docs/eval/questions/` or `docs/eval/references/`.
- Do not change anything under `brightsmith-example-sec/docs/eval/` or its
  frozen gold build (`docs/eval/data/gold/`).
- The evaluation's 200 questions cannot be used to prove this change: the
  design came from their results. Any claim that the shipped tool matches the
  evaluation's result needs new held-out questions.

## Out of scope

Row-level security and entitlements (deferred, decision D5 of the
audit-remediation spec); writing or caching query results; a natural-language
to SQL layer.

## Decisions recorded

`governance/audit-trail/mcp-governed-sql-tool-user-decisions.md` (2026-12-21):
1. **Opt-in per domain** (against the recommendation): off unless
   `domain/manifest.yaml` sets `mcp: {sql_tool: true}`.
2. **`query_sql`**.
3. **No row cap: all rows, paged by cursor, 500 a page.**
4. Not asked here; it belongs to the SEC project (WP-4).
5. **Untrusted SQL runs in a worker process** the server kills at the
   deadline (asked after staff-engineer review 3).

## Implementation log

| Item | Status |
|------|--------|
| WP-1 `query_sql` | Done: `src/brightsmith/mcp/sql_tool.py` (limits, parse-tree check, descriptions from the OSI export, bounded fetch, cursor pager); `src/brightsmith/mcp/sql_worker.py` (the worker process, its locked connection and statement runner); `BaseMCPServer` (`sql_tool` flag, `served_sql_tables()`, its own locked connection, `_handle_query_sql`) |
| WP-2 guidance | Done: "Choosing a Tool" system-prompt section when `query_sql` is listed; `get_semantic_model` description made neutral; `agents/mcp-engineer.md` "Fixed tools and SQL" and tool table |
| WP-3 tests and docs | Done: `tests/mcp/test_query_sql.py` (116 tests, synthetic fixtures only); `ai-ready-mcp-server.md` tool list; `skills/serve/SKILL.md`; `CHANGELOG.md` |
| WP-4 SEC adoption | Not started: runs in `brightsmith-example-sec` through `/bs:serve`, after decision 4 |

Deviations from the text above:

- **Paging instead of a cap** (decision 3). A response is `{columns, rows,
  row_count, offset, next_cursor}`; `row_count` is the whole result and
  `next_cursor` is null on the last page. A query runs once and its result is
  held as Arrow, so pages agree even without ORDER BY, and a page can be asked
  for again until its result expires. Held results: at most 16 and 1 GiB in
  all, each kept 15 minutes after its last page was read.
- **Opt-in instead of opt-out** (decision 1).
- **Tables are copies, not views.** WP-1 said "query views" and "through the
  existing `query_iceberg` protections". Views over `iceberg_scan` need the
  tables' directories open to DuckDB, and the staff-engineer review showed
  that open directory is reachable by any SQL: `FROM '<path>'`, a quoted
  `"read_parquet"(...)`, or a comment before the parenthesis read a served
  table's raw data files and old snapshots. So the served tables are read
  through PyIceberg (the guarded `load_table` path, trusted warehouses only)
  and copied into an in-memory connection that never opens a directory:
  external access off, no allowed directories, no temp directory, no
  extension loading, no Python replacement scans, configuration locked. No
  spelling of a file read works, and the tests try them on served, non-served
  and silver tables. The cost is memory proportional to the served tables,
  paid again when the catalog changes. The statement allowlist is unchanged.
- **Statements are checked on DuckDB's parse tree** (`json_serialize_sql`:
  parsed, not bound or run, so quoting, comments, case, CTEs, subqueries and
  lambdas hide nothing). Refused: more than one statement; any function that
  takes a raw pointer (read from `duckdb_functions()`: `pandas_scan`,
  `python_map_function`, `arrow_scan`, `arrow_scan_dumb`, which the second
  review showed segfault the process on NULL); and any table function outside
  an allowlist of catalog functions (`duckdb_columns`, `duckdb_tables`, ...)
  and value generators (`range`, `unnest`, ...). The allowlist keeps out the
  functions that run a SQL string (`query`, `query_table`,
  `json_execute_serialized_sql`) or change state (`checkpoint`,
  `enable_logging`), and whatever a later DuckDB adds. The crash cases are
  tested in a child process.
- **Untrusted SQL runs in a worker process** (decision 5). Staff-engineer
  review 3 showed that about 30 nested scalar subqueries make DuckDB's planner
  run for minutes, and an interrupt cannot stop a statement before execution
  starts. The served-table copies and the locked connection live in a spawned
  child; the server waits for the deadline plus 5 seconds, then kills it, and
  the next call starts a fresh one and reloads the copies. A crash in the
  child, from anything the parse-tree check missed, fails that call and leaves
  the server running. `query_sql` has its own lock, so a slow query never
  blocks `query_iceberg` or the domain tools, and every tool call now runs off
  the MCP event loop (`asyncio.to_thread`), so one slow call does not stall
  the session. The server process no longer holds the copies. Cost: about
  0.3 s to start a worker, plus a reload after each kill.
- **The worker is cut off from the MCP stream and from outliving the server**
  (staff-engineer review 4). Its fd 1 goes to devnull and DuckDB's progress
  bar is off (on `query_iceberg`'s connection too): the server's stdout is the
  JSON-RPC stream. A watcher thread exits the worker as soon as the server
  process is gone, however it died.
- **Repeated kills pause `query_sql`.** Three deadline kills within five
  minutes refuse new statements for 60 seconds, so a client cannot make the
  server re-copy the served tables over and over.
- **Domain server modules must not start a server at import time**: the
  worker is spawned and re-imports them. Stated in `agents/mcp-engineer.md`
  and `skills/serve/SKILL.md`.
- **Untrusted SQL is bounded.** Interrupted after 30 seconds, whether it is
  still executing or streaming rows (killed if it is still planning); DuckDB memory capped at the served
  tables' size plus 1 GiB, with no spill directory; 4 threads; a result over
  256 MiB is refused with a message to filter or aggregate. Known limit: a
  large join or sort over multi-GB gold tables fails with an out-of-memory
  error where `query_iceberg` would spill. Check the SEC gold set at WP-4; if
  it bites, make `QUERY_MEMORY_BYTES` a per-domain setting.
- **PIVOT is not supported** (DuckDB cannot serialize it for the parse-tree
  check); the refusal says to use conditional aggregation, and the tool
  description says so too, along with `SELECT * FROM (SUMMARIZE ...)` for
  column statistics.
- **`gold` is the default schema** when it is served, so `SHOW TABLES` lists
  the served tables and unqualified names resolve.
- **Copies reload only when a served table changes** or the semantic model
  does; a DQ run, lineage write or bronze load elsewhere in the catalog does
  not, and a `query_iceberg` refresh no longer drops them
  (`close_query_connection(keep_sql=True)` on that path).
- **`DESCRIBE` does not show comments.** DuckDB 1.5.0's `DESCRIBE` has no
  comment column. Descriptions are in `duckdb_columns()` and `duckdb_tables()`,
  and the tool description says so.
- **Error shape.** `{"error": "..."}` with `query_iceberg`'s messages
  (`SQL rejected: ...`, `query failed: <DuckDB message>`), as a dict like the
  other tools return rather than `query_iceberg`'s one-item list.
- **Added: `served_sql_tables()`.** Defaults to every `gold` table; a domain
  server narrows it. A name outside the served namespaces raises.
- **A malformed semantic model fails loudly**: a dataset with an unparseable
  `source`, a non-list `fields` or a field with no name raises, every call
  says `query_sql` is unavailable, and the tool description says the model
  is unreadable (not "not generated").
- **Framework wording.** No framework text told the model to answer only with
  the domain tools; that sentence was in the SEC server, which WP-4 covers.
  `get_semantic_model`'s "call this BEFORE writing queries" assumed a SQL tool
  and is gone. The system prompt says to use SQL for what the domain tools
  cannot answer, and, when a domain tool refused or withheld a value, to carry
  its reason into any answer taken from SQL.
- **Also fixed: two tests wrote `data/.shadow-run.lock` into the repo's own
  `data/`** (`test_dq_runner.py`, `test_dq_run_modes.py`; from a7229a8). They
  now point `PROJECT_ROOT` at their temporary folder.

## Verification

```
uv run ruff check src tests
uv run pyright
uv run python -m pytest tests/ -q
```

2026-12-21, after the fourth staff-engineer review, rebased onto
`origin/main` (the mcp 2.x SDK port, 64dbeee, and the fixes after it): ruff
clean, pyright 0 errors, 1221 passed, pytest exit 0 (no writes into `data/`,
no worker processes left running). 116 tests in
`tests/mcp/test_query_sql.py`, one of them over stdio through
`python -m brightsmith.serve`. The suite takes about 2 minutes, up from 1,
because those tests start real workers. The no-swallowed-exceptions and
connection-leak meta-tests pass.

## Reviews

1. CHANGES REQUESTED: the read-only check could be bypassed and files read; no limits; prompt wording. Fixed by copying the tables into a connection with no open directory, plus limits.
2. CHANGES REQUESTED: `pandas_scan(NULL)` crashed the process; a timeout while streaming; reloads on any catalog write. Fixed with the parse-tree check, the timeout event, and reloads keyed on the served tables.
3. CHANGES REQUESTED: nested scalar subqueries hang the planner beyond the reach of an interrupt. Fixed by the worker process (decision 5).
4. CHANGES REQUESTED: the worker wrote DuckDB's progress bar to the MCP stdout; a worker could outlive a killed server. Fixed, along with the non-blocking items: tool calls off the event loop, the kill cooldown, the `__main__` guard note.
5. APPROVED. Two non-blocking points, both fixed: concurrent first use of a new catalog raced PyIceberg's table creation (`get_catalog` now locks; `tests/infra/test_catalog_concurrency.py` fails without the lock), and `agents/mcp-engineer.md` now says domain handlers run concurrently and must lock shared state.

## Post-approval fix (2026-12-22)

The SEC example's staff-engineer review of its adoption found that `current_setting()` read the host's
configuration past the `duckdb_settings()` refusal: `current_setting('secret_directory')` gave the OS
user's home path, and `current_setting('TimeZone')` the machine's zone. The user chose to fix it here
before the next SEC spec. `statement_problem` now refuses `DENIED_SCALAR_FUNCTIONS` (`current_setting`,
`getvariable`, `getenv`, `which_secret`) by name, wherever the parse tree has them, and the worker sets
`TimeZone = 'UTC'`. Tests: `TestHostConfiguration` (seven statement shapes, and `now()` in UTC with the
process zone forced elsewhere); both fail without the fix. The two tests that read the worker's
settings through `query_sql` now read them on its connection directly. Ruff and pyright clean; 1262
passed.
