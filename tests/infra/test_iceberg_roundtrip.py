"""End-to-end Iceberg roundtrip tests: create → write → snapshot → query → time travel.

Validates that PyIceberg can write Iceberg tables and DuckDB can read them
on local file storage with zero external infrastructure.
"""

from __future__ import annotations

import datetime

import pytest
from pyiceberg.schema import Schema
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

    def test_limit_reads_only_needed_data_files_on_multifile_table(self, tmp_path, monkeypatch):
        """On a multi-file Iceberg table, limit=N must stop after reading only
        as many data files as needed to satisfy N rows, without reading the
        remaining files."""
        catalog = get_catalog(tmp_path / "warehouse", tmp_path / "catalog.db")
        table = get_or_create_table(catalog, "test_db", "multifile_limit", TEST_SCHEMA)

        # Write 5 separate data files of 4 rows each (20 rows total).
        for batch_idx in range(5):
            batch = [
                {
                    "company_id": f"COMP_{batch_idx}_{row_idx}",
                    "metric_name": "revenue",
                    "value": float(batch_idx * 10 + row_idx),
                    "reporting_period": "Q1-2025",
                    "filed_date": datetime.date(2025, 1, 1),
                }
                for row_idx in range(4)
            ]
            append_data(table, batch)

        planned_files = list(table.scan().plan_files())
        assert len(planned_files) == 5

        parquet_reads: list[str] = []
        orig_new_input = table.io.new_input

        def spy_new_input(location: str):
            if str(location).endswith(".parquet"):
                parquet_reads.append(str(location))
            return orig_new_input(location)

        monkeypatch.setattr(table.io, "new_input", spy_new_input)

        # 5 rows spans 2 files (4 rows from file 1 + 1 row from file 2) — never all 5.
        rows = read_with_duckdb(table, limit=5)
        assert len(rows) == 5
        assert len(parquet_reads) == 2

        # limit=0 must return [] and read 0 data files.
        parquet_reads.clear()
        assert read_with_duckdb(table, limit=0) == []
        assert len(parquet_reads) == 0
