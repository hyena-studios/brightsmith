# Chaos monkey reads and writes in Arrow batches

**Status:** COMPLETE (2026-12-23). Staff review: CHANGES REQUESTED, then APPROVED on re-review (`docs/reviews/chaos-monkey-streaming-staff-review.md`).
**Zone:** infra (chaos monkey)
**Builds on:** a7229a8 (one shadow run at a time, with a free-memory floor)

## Problem

A single chaos run can still exhaust the machine. `chaos_monkey inject` reads the whole source table into
Python with `read_with_duckdb(source)` (one dict per row), `ChaosInjector._inject` copies every row
(`dict(record)`) into a second list, and `append_data` converts that list back to an Arrow table to write the
shadow table. That is three copies of the table at once, two of them as Python objects, which are roughly ten
times the size of the same rows in Arrow: about 3-4 GB per process for a 139k-row table.

The guard from a7229a8 stops parallel runs and checks free memory once, before the read. It cannot stop one run
over a large enough table, because the memory is spent after the check.

## What changes

1. **`ChaosInjector.inject_table(namespace, table, batch_rows=...)`** reads the source table as a stream of Arrow
   record batches, corrupts each batch, and writes each to the shadow table, all inside one Iceberg transaction,
   so the shadow rows commit together or not at all. At most one batch is held as Python rows at a time, and
   data files are read one at a time: PyIceberg's own batch reader schedules every file at once, so its memory
   grows with the table. Corrupted batches are buffered in Arrow and appended about `write_rows` (250,000) rows
   at a time, because each append is a snapshot and hundreds of snapshots in one transaction made a 400-file
   table take over a minute to commit. Memory is therefore bounded by the largest data file plus the write
   buffer, not by the table's size. It takes
   the same safety gate and shadow-run slot as `inject`, and returns the manifest.
2. **The same seed corrupts the same rows.** The rows to corrupt are drawn from the table's row count, taken from
   the planned files' record counts (a counting pass over the batches if any file has delete files), with the
   same random calls in the same order as `inject`. For a table read in the same row order, `inject_table` and
   `inject` produce the same manifest and the same shadow rows.
3. **The CLI uses `inject_table`**, so `chaos_monkey inject` no longer reads the table into Python.
4. **`inject(records)` stays** for callers that already hold the rows; its behaviour is unchanged.
5. **Batch size** defaults to 10,000 rows, overridable with `BRIGHTSMITH_CHAOS_BATCH_ROWS`.

## Out of scope

- The shadow DQ run (`dq_runner.run_rules(shadow=True)`): it reads tables into DuckDB as Arrow, not Python rows.
- Memory caps enforced by the operating system.

## Acceptance

- [x] On a generated multi-file table with a batch size smaller than the table, `inject_table` never holds more
      than one batch of Python rows (asserted by instrumenting the batch-to-rows conversion, not by measuring
      memory).
- [x] Same table and seed: `inject_table` and `inject(read_with_duckdb(table))` give identical manifests and
      identical shadow-table contents.
- [x] A failure while writing leaves the shadow table without any of the call's rows (one transaction).
- [x] `inject_table` is refused by the safety gate and the shadow-run slot exactly as `inject` is.
- [x] Zero corruptible columns, an empty table, a batch size of 1, and a batch size larger than the table each
      behave as `inject` does.
- [x] The CLI calls `inject_table` and never `read_with_duckdb`.
- [x] Data files are handed to the reader one task at a time.
- [x] Small batches are buffered: a 40-file table gets one shadow snapshot; `write_rows` sets the append size.
- [x] `_row_count` counts rows when a file carries deletes; a rate below one row still corrupts one row; the
      shadow table's DQ status is cleared; `batch_rows=0` is refused.
- [x] Full suite, ruff and pyright pass; CHANGELOG entry.

## Measured (2026-12-23)

Peak memory of one `inject` run, generated six-column table, 7% corruption rate (ru_maxrss; Python with the
framework imported is about 127 MB on its own):

| Rows | Old path (`inject` after `read_with_duckdb`) | `inject_table` |
|---|---|---|
| 150,000 | 344 MB | 198 MB |
| 600,000 | 880 MB | 279 MB (246 MB before the write buffer) |
| 80,000 in 400 files | 252 MB, 0.5 s | 178 MB, 0.8 s (74 s before the write buffer) |

At a 0.01% rate `inject_table` peaks at 210 MB and 220 MB: flat in table size. What remains of its growth at 7%
is the manifest, which records every corruption by design. A first version read through PyIceberg's batch
reader and grew from 217 MB to 292 MB at the 0.01% rate; reading one file at a time removed that.
