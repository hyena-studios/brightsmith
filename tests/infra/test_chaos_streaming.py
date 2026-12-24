"""The chaos monkey streams tables in Arrow batches (spec chaos-monkey-streaming).

A single chaos run used to hold three copies of the table, two as Python dicts. These tests
use real Iceberg tables on disk and check the streaming path holds one batch at a time, gives
the same corruptions as the in-memory path for the same seed, and writes atomically.
"""

from __future__ import annotations

import datetime
from argparse import Namespace
from unittest.mock import patch

import pytest
from pyiceberg.schema import Schema
from pyiceberg.types import DateType, DoubleType, LongType, NestedField, StringType

import brightsmith.config as cfg
from brightsmith.infra.chaos_monkey import guard, injector
from brightsmith.infra.chaos_monkey.guard import ShadowRunRefused
from brightsmith.infra.chaos_monkey.injector import ChaosInjector, InjectionConfig
from brightsmith.infra.iceberg_setup import (
    append_data,
    get_catalog,
    get_or_create_table,
    read_with_duckdb,
)

SCHEMA = Schema(
    NestedField(1, "entity", StringType(), required=True),
    NestedField(2, "metric", StringType(), required=False),
    NestedField(3, "value", DoubleType(), required=False),
    NestedField(4, "count", LongType(), required=False),
    NestedField(5, "as_of", DateType(), required=False),
)
FILES, ROWS_PER_FILE = 5, 23  # 115 rows across 5 data files


@pytest.fixture
def env(tmp_path, monkeypatch):
    saved = cfg.get_config()
    cfg.configure(project_root=tmp_path)
    monkeypatch.setattr(guard, "available_mb", lambda: 64_000)
    monkeypatch.setenv("CHAOS_MONKEY_ENABLED", "true")
    monkeypatch.setenv("BRIGHTSMITH_ENV", "dev")
    monkeypatch.delenv("BRIGHTSMITH_CHAOS_BATCH_ROWS", raising=False)
    catalog = get_catalog(tmp_path / "warehouse", tmp_path / "catalog.db")
    yield catalog
    cfg.configure(
        project_root=saved.project_root,
        project_name=saved.project_name,
        require_human_approval=saved.require_human_approval,
    )


def _source(catalog, files: int = FILES, rows: int = ROWS_PER_FILE):
    table = get_or_create_table(catalog, "silver", "facts", SCHEMA)
    for f in range(files):
        append_data(table, [
            {"entity": f"E{f}-{r}", "metric": "revenue" if r % 2 else "assets", "value": f * 100.0 + r,
             "count": f * 10 + r, "as_of": datetime.date(2020 + f, 1 + r % 12, 1)}
            for r in range(rows)
        ])
    return table


def _shadow_rows(catalog):
    """The shadow table's rows, sorted: Iceberg defines no row order across data files."""
    return sorted(repr(r) for r in read_with_duckdb(catalog.load_table("shadow_silver.facts")))  # repr: NaN != NaN


def _drop_shadow(catalog):
    catalog.drop_table("shadow_silver.facts")


def _manifest_rows(manifest):
    return [(c.row_index, c.column, c.original_value, c.corrupted_value, c.strategy)
            for c in manifest.corruptions]


def test_same_seed_gives_the_same_corruptions_as_the_in_memory_path(env):
    source = _source(env)
    config = InjectionConfig(rate=0.2, seed=7)
    _, old = ChaosInjector(env, config).inject("silver", "facts", read_with_duckdb(source))
    old_rows = _shadow_rows(env)
    _drop_shadow(env)

    new = ChaosInjector(env, InjectionConfig(rate=0.2, seed=7)).inject_table("silver", "facts", batch_rows=10)

    assert new.total_rows == old.total_rows == FILES * ROWS_PER_FILE
    assert _manifest_rows(new) == _manifest_rows(old)
    assert len(_manifest_rows(new)) > 0
    assert _shadow_rows(env) == old_rows


@pytest.mark.parametrize("batch_rows", [1, 10, 23, 10_000])
def test_any_batch_size_gives_the_same_result(env, batch_rows):
    source = _source(env)
    _, old = ChaosInjector(env, InjectionConfig(rate=0.1, seed=3)).inject(
        "silver", "facts", read_with_duckdb(source))
    old_rows = _shadow_rows(env)
    _drop_shadow(env)

    new = ChaosInjector(env, InjectionConfig(rate=0.1, seed=3)).inject_table(
        "silver", "facts", batch_rows=batch_rows)

    assert _manifest_rows(new) == _manifest_rows(old)
    assert _shadow_rows(env) == old_rows


def test_never_more_than_one_batch_of_python_rows(env, monkeypatch):
    """Spied on the source side: every source batch is turned into Python rows, at most
    batch_rows at a time, before the next source batch is read, and nothing else reads the table."""
    from pyiceberg.io.pyarrow import ArrowScan
    from pyiceberg.table import DataScan

    _source(env)
    events: list[tuple[str, int]] = []
    real_batches = ArrowScan.to_record_batches

    def spy_record_batches(self, tasks):
        # Spied below the injector's own helpers, so read-ahead anywhere above PyIceberg shows.
        for batch in real_batches(self, tasks):
            events.append(("source", batch.num_rows))
            yield batch

    import brightsmith.infra.iceberg_setup as iceberg_setup
    real_to_arrow = iceberg_setup.records_to_arrow

    def spy_to_arrow(table, records, strict=True):
        events.append(("rows", len(records)))
        return real_to_arrow(table, records, strict=strict)

    monkeypatch.setattr(ArrowScan, "to_record_batches", spy_record_batches)
    monkeypatch.setattr(iceberg_setup, "records_to_arrow", spy_to_arrow)
    whole = AssertionError("whole-table read")
    with patch.object(iceberg_setup, "read_with_duckdb", side_effect=whole), \
         patch.object(DataScan, "to_arrow", side_effect=whole), \
         patch.object(DataScan, "to_arrow_batch_reader", side_effect=whole):
        ChaosInjector(env, InjectionConfig(rate=0.1, seed=1)).inject_table("silver", "facts", batch_rows=10)

    sources = [n for k, n in events if k == "source"]
    assert len(sources) == FILES and sum(sources) == FILES * ROWS_PER_FILE
    assert max(n for k, n in events if k == "rows") <= 10
    # Between two source reads, that source batch's rows were all converted: no read-ahead.
    pending = 0
    for kind, n in events:
        if kind == "source":
            assert pending == 0, "a source batch was read before the previous one was converted"
            pending = n
        else:
            pending -= n
    assert pending == 0


def test_small_batches_are_buffered_into_few_shadow_snapshots(env):
    """One append per small batch made a 400-file table take over a minute to commit."""
    _source(env, files=40, rows=5)
    shadow = get_or_create_table(env, "shadow_silver", "facts", SCHEMA)
    before = len(shadow.snapshots())

    ChaosInjector(env, InjectionConfig(rate=0.1, seed=1)).inject_table("silver", "facts", batch_rows=10)
    shadow.refresh()
    assert len(shadow.snapshots()) - before == 1

    _drop_shadow(env)
    ChaosInjector(env, InjectionConfig(rate=0.1, seed=1)).inject_table(
        "silver", "facts", batch_rows=10, write_rows=60)
    shadow = env.load_table("shadow_silver.facts")
    assert len(shadow.snapshots()) == 4  # 200 rows in appends of at least 60
    assert len(_shadow_rows(env)) == 200


def test_row_count_reads_the_rows_when_files_carry_deletes(monkeypatch):
    """Record counts overstate a file with deletes, so the rows are counted instead."""
    from types import SimpleNamespace as NS

    tasks = [NS(delete_files=set(), file=NS(record_count=10)),
             NS(delete_files={"pos-delete"}, file=NS(record_count=10))]
    table = NS(scan=lambda: NS(plan_files=lambda: iter(tasks)))
    monkeypatch.setattr(injector, "_arrow_batches", lambda t: iter([NS(num_rows=10), NS(num_rows=7)]))
    assert injector._row_count(table) == 17

    tasks[1].delete_files = set()
    assert injector._row_count(table) == 20


def test_a_rate_below_one_row_still_corrupts_one_row_as_in_memory(env):
    source = _source(env)
    _, old = ChaosInjector(env, InjectionConfig(rate=0.001, seed=5)).inject(
        "silver", "facts", read_with_duckdb(source))
    _drop_shadow(env)
    new = ChaosInjector(env, InjectionConfig(rate=0.001, seed=5)).inject_table("silver", "facts")
    assert len({c.row_index for c in new.corruptions}) == 1
    assert _manifest_rows(new) == _manifest_rows(old)


def test_the_shadow_tables_dq_status_is_cleared_as_append_data_does(env):
    from brightsmith.infra.governance_stamp import _is_dq_key

    _source(env)
    shadow = get_or_create_table(env, "shadow_silver", "facts", SCHEMA)
    with shadow.transaction() as tx:
        tx.set_properties({"brightsmith.dq.status": "PASS"})
    shadow.refresh()
    assert any(_is_dq_key(k) for k in shadow.properties)

    ChaosInjector(env, InjectionConfig(rate=0.1, seed=1)).inject_table("silver", "facts")
    shadow.refresh()
    assert not any(_is_dq_key(k) for k in shadow.properties)


def test_an_explicit_batch_size_of_zero_is_refused(env):
    _source(env)
    with pytest.raises(ValueError, match="batch_rows must be at least 1"):
        ChaosInjector(env).inject_table("silver", "facts", batch_rows=0)


def test_a_failure_mid_write_leaves_no_shadow_rows(env, monkeypatch):
    _source(env)
    import brightsmith.infra.iceberg_setup as iceberg_setup
    real_to_arrow = iceberg_setup.records_to_arrow
    calls = {"n": 0}

    def fail_on_third(table, records, strict=True):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("disk full")
        return real_to_arrow(table, records, strict=strict)

    monkeypatch.setattr(iceberg_setup, "records_to_arrow", fail_on_third)
    with pytest.raises(RuntimeError, match="disk full"):
        # write_rows=20: the first two batches are appended before the third fails.
        ChaosInjector(env, InjectionConfig(rate=0.1, seed=1)).inject_table(
            "silver", "facts", batch_rows=10, write_rows=20)

    assert _shadow_rows(env) == []


def test_empty_table_matches_the_in_memory_path(env):
    get_or_create_table(env, "silver", "facts", SCHEMA)
    _, old = ChaosInjector(env, InjectionConfig(seed=1)).inject("silver", "facts", [])
    _drop_shadow(env)

    new = ChaosInjector(env, InjectionConfig(seed=1)).inject_table("silver", "facts")

    assert new.total_rows == old.total_rows == 0
    assert _manifest_rows(new) == _manifest_rows(old) == []
    assert _shadow_rows(env) == []


def test_no_corruptible_columns_is_refused_as_in_memory(env):
    from pyiceberg.types import BinaryType

    get_or_create_table(env, "silver", "blobs", Schema(NestedField(1, "b", BinaryType(), required=False)))
    with pytest.raises(ValueError, match="No corruptible columns"):
        ChaosInjector(env).inject_table("silver", "blobs")


def test_refused_while_another_run_holds_the_slot(env, monkeypatch):
    @__import__("contextlib").contextmanager
    def busy(what):
        raise ShadowRunRefused(f"{what} refused: another shadow run is in progress")
        yield

    monkeypatch.setattr(guard, "shadow_run_slot", busy)
    with pytest.raises(ShadowRunRefused):
        ChaosInjector(env).inject_table("silver", "facts")


def test_refused_by_the_safety_gate(env, monkeypatch):
    from brightsmith.infra.chaos_monkey.safety import SafetyViolation

    monkeypatch.setenv("BRIGHTSMITH_ENV", "prod")
    with pytest.raises(SafetyViolation):
        ChaosInjector(env).inject_table("silver", "facts")


def test_batch_size_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("BRIGHTSMITH_CHAOS_BATCH_ROWS", "250")
    assert injector.default_batch_rows() == 250
    monkeypatch.setenv("BRIGHTSMITH_CHAOS_BATCH_ROWS", "0")
    with pytest.raises(ValueError, match="at least 1"):
        injector.default_batch_rows()
    monkeypatch.setenv("BRIGHTSMITH_CHAOS_BATCH_ROWS", "lots")
    with pytest.raises(ValueError, match="whole number"):
        injector.default_batch_rows()


def test_the_cli_streams_and_never_reads_the_whole_table(env, monkeypatch, tmp_path):
    from brightsmith.infra.chaos_monkey.__main__ import _cmd_inject

    _source(env)
    monkeypatch.setattr(cfg, "WAREHOUSE_PATH", tmp_path / "warehouse", raising=False)
    monkeypatch.setattr(cfg, "CATALOG_PATH", tmp_path / "catalog.db", raising=False)
    import brightsmith.infra.iceberg_setup as iceberg_setup
    with patch.object(iceberg_setup, "read_with_duckdb", side_effect=AssertionError("whole-table read")), \
         patch.object(iceberg_setup, "get_catalog", return_value=env), \
         patch.object(ChaosInjector, "inject", side_effect=AssertionError("in-memory path")):
        _cmd_inject(Namespace(table="silver.facts", rate=0.1, seed=1))

    assert len(_shadow_rows(env)) == FILES * ROWS_PER_FILE


def test_data_files_are_read_one_at_a_time(env, monkeypatch):
    """PyIceberg's batch reader schedules every file at once, so memory grows with the table;
    the injector must hand the reader one file task at a time."""
    from pyiceberg.io.pyarrow import ArrowScan

    _source(env)
    real = ArrowScan.to_record_batches
    task_counts: list[int] = []

    def spy(self, tasks):
        tasks = list(tasks)
        task_counts.append(len(tasks))
        return real(self, tasks)

    monkeypatch.setattr(ArrowScan, "to_record_batches", spy)
    ChaosInjector(env, InjectionConfig(rate=0.1, seed=1)).inject_table("silver", "facts", batch_rows=10)

    assert task_counts == [1] * FILES
