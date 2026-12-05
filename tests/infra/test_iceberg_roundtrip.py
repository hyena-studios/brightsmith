"""End-to-end Iceberg roundtrip tests: create → write → snapshot → query → time travel.

Validates that PyIceberg can write Iceberg tables and DuckDB can read them
on local file storage with zero external infrastructure.
"""

from __future__ import annotations

import datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fsspec.implementations.local import LocalFileSystem
from pyarrow.fs import FSSpecHandler, PyFileSystem
from pyiceberg.io import pyarrow as iceberg_arrow
from pyiceberg.manifest import DataFile, DataFileContent, FileFormat
from pyiceberg.schema import Schema
from pyiceberg.table import DataScan
from pyiceberg.types import DateType, DoubleType, NestedField, StringType

from brightsmith.infra.iceberg_setup import (
    append_data,
    get_catalog,
    get_or_create_table,
    get_snapshots,
    read_with_duckdb,
)

TEST_SCHEMA = Schema(
    NestedField(1, "company_id", StringType(), required=False),
    NestedField(2, "metric_name", StringType(), required=False),
    NestedField(3, "value", DoubleType(), required=False),
    NestedField(4, "reporting_period", StringType(), required=False),
    NestedField(5, "filed_date", DateType(), required=False),
)

BATCH_1 = [
    {"company_id": "COMP_A", "metric_name": "revenue", "value": 1_000_000.0, "reporting_period": "Q3-2024", "filed_date": datetime.date(2024, 11, 1)},
    {"company_id": "COMP_B", "metric_name": "total_assets", "value": 5_000_000.0, "reporting_period": "Q3-2024", "filed_date": datetime.date(2024, 11, 1)},
    {"company_id": "COMP_C", "metric_name": "net_income", "value": 250_000.0, "reporting_period": "Q3-2024", "filed_date": datetime.date(2024, 11, 1)},
]

BATCH_2 = [
    {"company_id": "COMP_A", "metric_name": "revenue", "value": 1_100_000.0, "reporting_period": "Q3-2024", "filed_date": datetime.date(2024, 12, 15)},
    {"company_id": "COMP_B", "metric_name": "total_assets", "value": 5_200_000.0, "reporting_period": "Q3-2024", "filed_date": datetime.date(2024, 12, 15)},
]

BATCH_3 = [
    {"company_id": "COMP_D", "metric_name": "revenue", "value": 750_000.0, "reporting_period": "Q3-2024", "filed_date": datetime.date(2025, 1, 10)},
]


@pytest.fixture
def iceberg_env(tmp_path):
    """Set up a temporary Iceberg environment with 3 snapshots of test data."""
    warehouse = tmp_path / "warehouse"
    catalog_db = tmp_path / "catalog.db"

    catalog = get_catalog(warehouse, catalog_db)
    table = get_or_create_table(catalog, "test_db", "financial_facts_test", TEST_SCHEMA)

    snap1 = append_data(table, BATCH_1)
    snap2 = append_data(table, BATCH_2)
    snap3 = append_data(table, BATCH_3)

    return {
        "table": table,
        "catalog": catalog,
        "warehouse": warehouse,
        "catalog_db": catalog_db,
        "snap1": snap1,
        "snap2": snap2,
        "snap3": snap3,
    }


# --- Roundtrip integrity ---


class TestRoundtripIntegrity:
    """Data written via PyIceberg matches data read via DuckDB."""

    def test_current_state_has_all_rows(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"])
        assert len(rows) == 6

    def test_current_state_values_match(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"])
        company_ids = sorted(r["company_id"] for r in rows)
        assert company_ids == ["COMP_A", "COMP_A", "COMP_B", "COMP_B", "COMP_C", "COMP_D"]

    def test_field_types_preserved(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"])
        row = next(r for r in rows if r["company_id"] == "COMP_A" and r["value"] == 1_000_000.0)
        assert isinstance(row["company_id"], str)
        assert isinstance(row["value"], float)
        assert isinstance(row["reporting_period"], str)
        assert isinstance(row["filed_date"], datetime.date)


# --- Snapshot isolation ---


class TestSnapshotIsolation:
    """Querying snapshot N returns exactly the rows from snapshots 1..N."""

    def test_snapshot_1_has_3_rows(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"], snapshot_id=iceberg_env["snap1"])
        assert len(rows) == 3

    def test_snapshot_1_contains_only_original_companies(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"], snapshot_id=iceberg_env["snap1"])
        companies = sorted(r["company_id"] for r in rows)
        assert companies == ["COMP_A", "COMP_B", "COMP_C"]

    def test_snapshot_1_has_original_values_not_amendments(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"], snapshot_id=iceberg_env["snap1"])
        comp_a = next(r for r in rows if r["company_id"] == "COMP_A")
        assert comp_a["value"] == 1_000_000.0  # original, not the 1.1M amendment from snap2
        comp_b = next(r for r in rows if r["company_id"] == "COMP_B")
        assert comp_b["value"] == 5_000_000.0  # original, not the 5.2M amendment from snap2

    def test_snapshot_2_has_5_rows(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"], snapshot_id=iceberg_env["snap2"])
        assert len(rows) == 5

    def test_snapshot_2_contains_amendments(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"], snapshot_id=iceberg_env["snap2"])
        comp_a_values = sorted(r["value"] for r in rows if r["company_id"] == "COMP_A")
        assert comp_a_values == [1_000_000.0, 1_100_000.0]

    def test_snapshot_3_equals_current(self, iceberg_env):
        snap3_rows = read_with_duckdb(iceberg_env["table"], snapshot_id=iceberg_env["snap3"])
        current_rows = read_with_duckdb(iceberg_env["table"])
        assert len(snap3_rows) == len(current_rows) == 6


# --- Snapshot metadata ---


class TestSnapshotMetadata:
    """All snapshots have IDs, timestamps, and correct parent references."""

    def test_three_snapshots_exist(self, iceberg_env):
        snaps = get_snapshots(iceberg_env["table"])
        assert len(snaps) == 3

    def test_all_snapshots_have_ids_and_timestamps(self, iceberg_env):
        for snap in get_snapshots(iceberg_env["table"]):
            assert snap["snapshot_id"] is not None
            assert snap["timestamp_ms"] is not None
            assert snap["timestamp_ms"] > 0

    def test_parent_chain_is_correct(self, iceberg_env):
        snaps = get_snapshots(iceberg_env["table"])
        assert snaps[0]["parent_snapshot_id"] is None  # first snapshot has no parent
        assert snaps[1]["parent_snapshot_id"] == snaps[0]["snapshot_id"]
        assert snaps[2]["parent_snapshot_id"] == snaps[1]["snapshot_id"]

    def test_all_operations_are_append(self, iceberg_env):
        for snap in get_snapshots(iceberg_env["table"]):
            assert snap["operation"] == "append"


# --- Schema consistency ---


class TestSchemaConsistency:
    """Iceberg schema matches expected field names and types."""

    def test_field_names(self, iceberg_env):
        fields = [f.name for f in iceberg_env["table"].schema().fields]
        assert fields == ["company_id", "metric_name", "value", "reporting_period", "filed_date"]

    def test_field_count(self, iceberg_env):
        assert len(iceberg_env["table"].schema().fields) == 5


# --- Edge cases ---


class TestEdgeCases:
    """Edge cases: empty table, idempotency, non-existent snapshot."""

    def test_empty_table_query(self, tmp_path):
        catalog = get_catalog(tmp_path / "wh", tmp_path / "cat.db")
        table = get_or_create_table(catalog, "test_db", "empty_table", TEST_SCHEMA)
        rows = read_with_duckdb(table)
        assert rows == []

    def test_table_already_exists_returns_existing(self, iceberg_env):
        table2 = get_or_create_table(
            iceberg_env["catalog"], "test_db", "financial_facts_test", TEST_SCHEMA
        )
        rows = read_with_duckdb(table2)
        assert len(rows) == 6  # same data, not a new empty table

    def test_idempotent_setup(self, iceberg_env):
        """Running setup twice doesn't corrupt data."""
        snap_count_before = len(get_snapshots(iceberg_env["table"]))
        # Re-get catalog and table
        catalog2 = get_catalog(iceberg_env["warehouse"], iceberg_env["catalog_db"])
        table2 = get_or_create_table(catalog2, "test_db", "financial_facts_test", TEST_SCHEMA)
        snap_count_after = len(get_snapshots(table2))
        assert snap_count_after == snap_count_before

    def test_nonexistent_snapshot_raises_error(self, iceberg_env):
        with pytest.raises(ValueError, match="Snapshot not found"):
            read_with_duckdb(iceberg_env["table"], snapshot_id=9999999999)


# ---------------------------------------------------------------------------
# W3a — read_with_duckdb(columns=, limit=) (the 2026-07-02 technical review
# M1: full-table materialization was the default read pattern everywhere).
# ---------------------------------------------------------------------------


class TestColumnAndLimitPushdown:
    """columns=/limit= push projection and row-capping into the PyIceberg
    scan itself, rather than reading everything and slicing in Python."""

    def test_columns_none_is_identical_to_no_args(self, iceberg_env):
        """The no-arg / columns=None behavior must be byte-for-byte unchanged."""
        assert read_with_duckdb(iceberg_env["table"]) == read_with_duckdb(
            iceberg_env["table"], columns=None,
        )

    def test_columns_projects_only_requested_fields(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"], columns=["company_id", "value"])
        assert rows
        assert all(set(r.keys()) == {"company_id", "value"} for r in rows)

    def test_columns_out_of_schema_order_still_maps_values_correctly(self, iceberg_env):
        """PyIceberg's selected_fields does NOT preserve the caller's column
        order (returns schema order) — the dict keys must still line up with
        the right values regardless of the order requested."""
        # Schema order is company_id, metric_name, value, ...; request reversed.
        rows = read_with_duckdb(iceberg_env["table"], columns=["value", "company_id"])
        full_rows = read_with_duckdb(iceberg_env["table"])
        # company_id repeats across batches with different values, so compare
        # as a multiset of (company_id, value) pairs rather than a dict (which
        # would silently collapse duplicate keys and hide a mis-zip).
        expected_pairs = sorted((r["company_id"], r["value"]) for r in full_rows)
        actual_pairs = sorted((r["company_id"], r["value"]) for r in rows)
        assert actual_pairs == expected_pairs

    def test_limit_caps_row_count(self, iceberg_env):
        rows = read_with_duckdb(iceberg_env["table"], limit=2)
        assert len(rows) == 2

    @pytest.mark.parametrize(
        ("limit", "snapshot", "expected_rows", "expected_files"),
        [(0, None, 0, 0), (1, None, 1, 1), (4, "snap2", 4, 2), (10, "snap2", 5, 2)],
    )
    def test_limit_stops_opening_parquet_files(
        self, iceberg_env, monkeypatch, limit, snapshot, expected_rows, expected_files,
    ):
        table = iceberg_env["table"]
        opened = set()

        class TrackingFileSystem(LocalFileSystem):
            def open(self, path, mode="rb", **kwargs):
                if path.endswith(".parquet"):
                    opened.add(path)
                return super().open(path, mode, **kwargs)

        filesystem = PyFileSystem(FSSpecHandler(TrackingFileSystem()))
        monkeypatch.setattr(table.io, "fs_by_scheme", lambda *_: filesystem)
        rows = read_with_duckdb(
            table,
            snapshot_id=iceberg_env[snapshot] if snapshot else None,
            columns=["filed_date", "company_id"],
            limit=limit,
        )

        assert len(rows) == expected_rows
        assert len(opened) == expected_files
        assert all(list(row) == ["company_id", "filed_date"] for row in rows)
        assert all(isinstance(row["filed_date"], datetime.date) for row in rows)
        if snapshot:
            assert all(row["company_id"] != "COMP_D" for row in rows)

    @pytest.mark.parametrize("limit", [1, None])
    def test_read_preserves_duckdb_date_outside_python_range(self, iceberg_env, limit):
        table = get_or_create_table(
            iceberg_env["catalog"], "test_db", "dates",
            Schema(NestedField(1, "filed_date", DateType(), required=False)),
        )
        with table.transaction() as transaction:
            transaction.set_properties({"write.metadata.metrics.default": "counts"})
        table.append(pa.table({"filed_date": pa.array([2932897], type=pa.date32())}))

        assert read_with_duckdb(table, limit=limit) == [{"filed_date": "10000-01-01"}]

    def test_zero_limit_still_plans_snapshot_metadata(self, iceberg_env):
        table = iceberg_env["table"]
        manifest_list = table.current_snapshot().manifest_list
        Path(manifest_list.removeprefix("file://")).unlink()

        with pytest.raises(FileNotFoundError):
            read_with_duckdb(table, limit=0)

    @pytest.mark.parametrize(
        ("limit", "expected", "expected_files", "scope"),
        [
            (0, [], 0, "missing"),
            (0, [], 0, "shared"),
            (1, ["COMP_B"], 1, "first"),
            (1, ["COMP_B"], 1, "shared"),
            (1, ["COMP_B"], 2, "empty-first"),
            (4, ["COMP_B", "COMP_B", "COMP_C"], 3, "shared"),
        ],
    )
    def test_limit_reads_shared_position_delete_once(
        self, iceberg_env, tmp_path, monkeypatch, limit, expected, expected_files, scope,
    ):
        table = iceberg_env["table"]
        tasks = list(table.scan().plan_files())
        assert len(tasks) == 3
        tasks.sort(key=lambda task: task.file.record_count, reverse=scope != "empty-first")
        delete_path = tmp_path / "position-deletes.parquet"
        pq.write_table(
            pa.table({"file_path": [task.file.file_path for task in tasks], "pos": [0, 0, 0]}),
            delete_path,
        )
        delete_args = {
            "content": DataFileContent.POSITION_DELETES,
            "file_path": str(delete_path),
            "file_format": FileFormat.PARQUET,
            "partition": tasks[0].file.partition,
            "record_count": 3,
            "file_size_in_bytes": delete_path.stat().st_size,
        }
        # PyIceberg 0.7 binds the fields in the constructor.
        delete_file = DataFile.from_args(**delete_args) if hasattr(DataFile, "from_args") else DataFile(**delete_args)
        for task in tasks[:1] if scope == "first" else tasks:
            task.delete_files.add(delete_file)
        monkeypatch.setattr(DataScan, "plan_files", lambda scan: iter(tasks))

        opened = set()

        class TrackingFileSystem(LocalFileSystem):
            def open(self, path, mode="rb", **kwargs):
                if path.endswith(".parquet") and path != str(delete_path):
                    opened.add(path)
                return super().open(path, mode, **kwargs)

        filesystem = PyFileSystem(FSSpecHandler(TrackingFileSystem()))
        monkeypatch.setattr(table.io, "fs_by_scheme", lambda *_: filesystem)

        delete_reads = []
        original_read_deletes = iceberg_arrow._read_deletes

        def track_delete(io, data_file):
            delete_reads.append(data_file.file_path)
            return original_read_deletes(io, data_file)

        monkeypatch.setattr(iceberg_arrow, "_read_deletes", track_delete)
        if scope == "missing":
            delete_path.unlink()
            with pytest.raises(FileNotFoundError):
                read_with_duckdb(table, limit=limit)
            assert not opened
            return

        rows = read_with_duckdb(table, columns=["company_id"], limit=limit)

        assert sorted(row["company_id"] for row in rows) == expected
        assert len(opened) == expected_files
        assert delete_reads == [str(delete_path)]

    @pytest.mark.parametrize("limit", [2**63 - 1, 2**63])
    def test_large_limit_matches_native_scan(self, iceberg_env, limit):
        table = iceberg_env["table"]
        try:
            expected = table.scan(limit=limit).to_arrow().to_pylist()
        except OverflowError:
            # PyIceberg 0.7 passes the limit to Arrow even when all rows fit.
            with pytest.raises(OverflowError):
                read_with_duckdb(table, limit=limit)
        else:
            assert len(expected) == 6
            assert read_with_duckdb(table, limit=limit) == expected

    def test_limit_none_returns_all_rows(self, iceberg_env):
        assert len(read_with_duckdb(iceberg_env["table"], limit=None)) == 6

    def test_columns_and_limit_scan_receives_both_kwargs(self, iceberg_env, monkeypatch):
        """Behavioral spy: scan() must actually be called with selected_fields
        and limit — not emulated by reading everything and slicing in Python."""
        from brightsmith.infra import iceberg_setup

        table = iceberg_env["table"]
        original_scan = type(table).scan
        calls = []

        def spy_scan(self, *args, **kwargs):
            calls.append(kwargs)
            return original_scan(self, *args, **kwargs)

        monkeypatch.setattr(type(table), "scan", spy_scan)
        iceberg_setup.read_with_duckdb(table, columns=["company_id"], limit=1)

        assert len(calls) == 1
        assert calls[0].get("selected_fields") == ("company_id",)
        assert calls[0].get("limit") == 1

    def test_no_args_scan_receives_no_selected_fields_or_limit_kwargs(self, iceberg_env, monkeypatch):
        """The unchanged no-arg path must not pass selected_fields/limit at
        all (proves the default behavior is truly untouched, not just
        equivalent-by-coincidence)."""
        from brightsmith.infra import iceberg_setup

        table = iceberg_env["table"]
        original_scan = type(table).scan
        calls = []

        def spy_scan(self, *args, **kwargs):
            calls.append(kwargs)
            return original_scan(self, *args, **kwargs)

        monkeypatch.setattr(type(table), "scan", spy_scan)
        iceberg_setup.read_with_duckdb(table)

        assert len(calls) == 1
        assert "selected_fields" not in calls[0]
        assert "limit" not in calls[0]
