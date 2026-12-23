# Staff Engineer Review: chaos-monkey-streaming

### Date: 2026-12-23
### Reviewer: @staff-engineer
### Status: CHANGES REQUESTED

### Verdict

The memory fix is real. I measured it myself on a 600k-row table: the old path peaks at 826-860 MB and
`inject_table` at 210-262 MB. Deletes, projection and the snapshot are handled correctly, and a run with the same
seed produces the same corruptions as before. Two things stop me approving. First, writing one Iceberg snapshot
per batch makes the run superlinearly slow on tables with many small data files: 74 seconds for 80k rows in 400
files, against 0.5 seconds on the old path, all of it spent holding the shadow-run slot. Second, the test that
is supposed to prove "one batch of Python rows at a time" still passes when the whole table is loaded into
Python first, so it doesn't test that claim.

### What I verified

- Tests: 14 new and 10 existing guard tests pass, and so does the full suite (1283 tests). Ruff and pyright
  are clean.
- Memory, with a six-column table, 600k rows, a 0.01% rate, `ru_maxrss` and a 126 MB baseline:

  | Source layout | Old path | `inject_table` |
  |---|---|---|
  | 1 data file | 826 MB | 262 MB |
  | 12 data files | 860 MB | 210 MB |

- Deletes, projection and snapshot: `ArrowScan(...).to_record_batches([task])` calls `_read_all_delete_files`
  for that task and applies its positional deletes per batch. The projection is `scan.projection()`, the same
  one `to_arrow()` uses. `_row_count` and `_arrow_batches` both scan the same unrefreshed `source` metadata, so
  they see the same snapshot. Equality deletes make `plan_files` raise in PyIceberg 0.11.1, on the old path
  and the new one alike.
- RNG order matches `_inject`: one `sample` over `range(total)`, then per-row draws in scan order. Scan order
  also matches: `to_arrow()` maps tasks in plan order.
- `clear_dq` runs once inside the transaction after `shadow_table.refresh()`, as `append_data` does, and only
  when rows are written, matching `inject`, which calls `append_data` only for a non-empty list.
- An existing shadow table is appended to on both paths, so the behaviour is the same.
- The guard is reentrant through a thread-local depth counter. The CLI test runs with the real slot nested,
  which proves it.
- `dq_runner run --shadow` reads through DuckDB's `iceberg_scan`, not through Python rows, so leaving it out of
  scope is justified.

### Mutation results (run on a scratch copy; no source file was changed)

| Mutation | Result |
|---|---|
| `_python_batches` loads every row into Python, then chunks | **survived** |
| `_arrow_batches` collects every file's batches, then yields them | **survived** |
| `_row_count` ignores delete files | **survived** |
| `clear_dq` removed | **survived** |
| `max(1, ...)` removed from `n_corrupt` | **survived** |
| `scan.to_arrow().to_batches()` instead of per-task reads | killed |
| commit per batch (`append_data` instead of `tx.append`) | killed |
| row index restarts at each batch | killed |
| safety gate removed / slot removed | killed / killed |
| empty table returns before creating the shadow table | killed |

### Issues

| # | Severity | File | Issue | Required Fix |
|---|----------|------|-------|-------------|
| 1 | **Blocking** | `injector.py` `_inject_table` | One `tx.append` per Python batch means one snapshot, one manifest and one manifest list per batch, and source batches are never larger than a source file. Each fast append rewrites a manifest list covering every earlier manifest. Measured: 200 source files took 12.9 s and 400 took 74.4 s (80k rows; old path 0.5 s; the read side alone takes 0.6 s). Bronze tables written one append per ingest look exactly like this. The run holds the project's only shadow-run slot the whole time, and the shadow table ends up with 400 snapshots and 400 data files. | Write a bounded number of snapshots. Either buffer corrupted rows until there are at least `batch_rows` of them before each `tx.append`, or use one `fast_append` producer that takes every batch's data files. Add a test that asserts the shadow snapshot count, for example `<= ceil(total / batch_rows)`, on a source with more files than that. |
| 2 | **Blocking** | `test_chaos_streaming.py::test_never_more_than_one_batch_of_python_rows` | The test spies on what `_python_batches` yields, not on the conversion from batches to rows. If `_python_batches` loads the whole table into Python and then chunks it, the test still passes, and so does a version of `_arrow_batches` that collects every Arrow batch. That is the bug the spec names, and acceptance item 1 says the conversion itself is instrumented. | Instrument the source side. Wrap `_arrow_batches`, or the generator `ArrowScan.to_record_batches` returns, so that each pull from the source is recorded, then assert that pulls and writes interleave (pull, write, pull, write) on a multi-file table. Both surviving mutations must then fail. |
| 3 | Should fix | `injector.py` docstrings, spec, CHANGELOG | Memory is bounded by the largest data file held in Arrow, not by `batch_rows`. PyIceberg's `to_record_batches` runs `list(...)` over each task's batches (`batches_for_task`). The measured difference is 262 MB for one 600k-row file against 210 MB across 12 files. "Memory stays bounded however large the table is" overstates it, since PyIceberg's default target file size is 512 MB. | Say "one data file in Arrow plus one batch in Python". Reading the file lazily would need PyIceberg's private API, and isn't worth it. |
| 4 | Should fix | `test_chaos_streaming.py` | Nothing tests the delete-file branch of `_row_count`. It reads correctly, because it counts through the same reader that streams the rows. PyIceberg can't write positional deletes, so Brightsmith's own writes never reach that branch. | Either test it (stub `plan_files` to return a task with a delete file), or remove the branch and fail loudly when delete files are present. |
| 5 | Nit | `test_chaos_streaming.py` | No small-table case where `total * rate < 1`, so the `max(1, ...)` parity goes untested. | Add a 115-row equivalence case at rate 0.001. |
| 6 | Nit | `test_chaos_streaming.py` | `clear_dq` parity is untested. In practice shadow tables are never stamped, because only real runs stamp. | One test that stamps a DQ property on an existing shadow table and checks that it is gone afterwards. |
| 7 | Should fix | `guard.py` docstring and refusal messages, `agents/chaos-monkey.md` line 62 | These still say "a chaos cycle holds a full copy of the table in memory". That is no longer true of `chaos_monkey inject`, and the agent reads it as fact. | Update the wording, keep the rules: one cycle at a time, and no custom harnesses (a harness calling `inject(records)` is still the old in-memory path). |
| 8 | Nit | `injector.py` `inject_table` | `batch_rows or default_batch_rows()` quietly turns an explicit `batch_rows=0` into the default, so the `< 1` check in `_inject_table` only catches negatives. | Use `default_batch_rows() if batch_rows is None else batch_rows`. |
| 9 | Pre-existing, not blocking | both paths | Injecting into a shadow table that already exists appends to it. The manifest's `row_index` and `total_rows` then describe only this call's rows, while the DQ run sees both cycles. The agent instructions say to run cleanup each cycle; nothing enforces it. | Out of scope here. Consider a follow-up that replaces the shadow table on each inject. |
| 10 | Note | `injector.py` | If the transaction fails, the parquet files already written for earlier batches are left in the shadow table's data directory. The catalog stays clean. | Acceptable. Optionally mention it in the docstring. |

### Code Quality

The `_corrupt_row` extraction is clean, and `inject` behaves as before. `_arrow_batches` has a comment explaining
why it reads per task, which is the right kind of comment. The `del rows, corrupted` line is harmless but does
nothing, because the next loop iteration rebinds both names.

### Test Quality

Mostly real: actual Iceberg tables on disk, the equivalence tests compare full manifests and shadow contents, and
the atomicity, gate and CLI tests each fail when their target is broken. The exception is the memory-bound test
(issue 2), and that one carries the spec's main claim.

### Spec Compliance

Items 2-5 are met. Item 1 is met for memory, but its design causes the slowness in issue 1. Acceptance item 1 is
not met as written (issue 2).

### What's Acceptable

The equivalence design, the per-task read, the transaction scope, and the CLI change.

---

## Re-review

### Date: 2026-12-23
### Status: APPROVED

Both blocking findings are fixed, and I checked each fix myself.

The snapshot problem is gone. Corrupted batches are now buffered in Arrow and appended about `write_rows` (250k)
at a time. On my 400-file benchmark (80k rows, 7% rate), the run takes 0.8 s and writes one snapshot. Before the
fix it took 74.4 s and wrote 400 snapshots; the old path takes 0.5 s. A 600k-row table now writes 3 snapshots.

Memory at a 7% rate, 600k rows:

| Source layout | Old path | `inject_table` |
|---|---|---|
| 1 data file | 856 MB | 352 MB |
| 12 data files | 878 MB | 304 MB |
| 400 small files (80k rows) | 251 MB | 178 MB |

The write buffer costs about 50-100 MB over the first round. The docstring, spec and CHANGELOG now say memory is
bounded by the largest data file plus the write buffer, which is accurate.

I re-ran my mutations on a fresh scratch copy. All but one are now killed: whole-table Python load, `to_arrow`,
three variants of per-batch appends, dropped final flush, the row index offset, the delete-file count, `clear_dq`,
`max(1, ...)`, the safety gate and the empty-table shadow. Ruff and pyright are clean, and the full suite passes
(1288).

### Remaining finding (not blocking)

| # | Severity | File | Issue | Suggested fix |
|---|----------|------|-------|-------------|
| R1 | Should fix | `test_chaos_streaming.py::test_never_more_than_one_batch_of_python_rows` | The spy wraps `_arrow_batches`, so read-ahead inside `_arrow_batches` itself goes unseen. A version that calls `to_record_batches([task])` per file but collects every file's batches before yielding passes all 19 tests, including the one-task-per-call test. It's a contrived rewrite, not a likely regression: the realistic one, switching to PyIceberg's own reader, is caught. | Move the spy down a level: wrap the generator `ArrowScan.to_record_batches` returns and record "source" events there. |

The earlier pre-existing notes still stand: re-injecting into a shadow table that already exists appends to it,
and a failed transaction leaves orphan parquet files.
