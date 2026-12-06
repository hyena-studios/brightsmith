"""Tests for machine-readable data contracts."""

from brightsmith.infra.contract import (
    ContractDiffItem,
    ContractVerificationResult,
    bump_version,
    check_version_bump_required,
    diff_contract,
    list_contracts,
    load_contract,
    parse_version,
    save_contract,
    verify_contract,
)


def _make_contract(**overrides) -> dict:
    """Create a minimal valid contract dict."""
    contract = {
        "apiVersion": "brightsmith/v1",
        "kind": "DataContract",
        "metadata": {
            "name": "test-table",
            "version": "1.0.0",
            "status": "active",
            "owner": "@data-steward",
            "domain": "",
            "created": "2026-03-19",
            "spec": "docs/specs/test.md",
        },
        "schema": {
            "table": "consumable.test_table",
            "namespace": "gold",
            "grain": {"columns": ["id"], "description": "One row per entity"},
            "columns": [
                {"name": "id", "type": "integer", "required": True, "business_term": "BT-001", "is_cde": True, "cde_rationale": "Entity identifier required for regulatory filings", "is_pii": False, "pii_rationale": "", "description": "Entity ID"},
                {"name": "value", "type": "double", "required": False, "business_term": None, "is_cde": False, "cde_rationale": "", "is_pii": False, "pii_rationale": "", "description": "Metric value"},
            ],
        },
        "quality": {
            "freshness": {"max_staleness_hours": 24, "measured_by": "ingested_at"},
            "completeness": {"min_row_count": 1, "required_columns": ["id"]},
            "accuracy": {"golden_dataset": "", "min_pass_rate_pct": 80},
            "uniqueness": {"grain_unique": True},
            "dq_rules": {"rules_file": "", "p0_pass_required": True},
        },
        "lineage": {"sources": []},
        "consumers": [],
        "compatibility": {
            "breaking_changes": ["column_removed", "column_type_changed", "grain_changed"],
            "non_breaking_changes": ["column_added", "description_changed"],
            "deprecation_notice_days": 30,
        },
    }
    # Apply overrides
    for key, val in overrides.items():
        if "." in key:
            parts = key.split(".")
            d = contract
            for p in parts[:-1]:
                d = d[p]
            d[parts[-1]] = val
        else:
            contract[key] = val
    return contract


def test_save_and_load_contract(tmp_path):
    """Save and load should round-trip a contract."""
    contract = _make_contract()
    path = save_contract(contract, contracts_dir=tmp_path)
    assert path.exists()
    assert path.suffix == ".yaml"

    loaded = load_contract("test-table", contracts_dir=tmp_path)
    assert loaded is not None
    assert loaded["metadata"]["name"] == "test-table"
    assert loaded["metadata"]["version"] == "1.0.0"
    assert len(loaded["schema"]["columns"]) == 2


def test_load_contract_missing(tmp_path):
    """Loading a non-existent contract should return None."""
    result = load_contract("nonexistent", contracts_dir=tmp_path)
    assert result is None


def test_list_contracts(tmp_path):
    """List should return all contracts with metadata."""
    for name in ["alpha", "beta"]:
        c = _make_contract()
        c["metadata"]["name"] = name
        save_contract(c, contracts_dir=tmp_path)

    results = list_contracts(contracts_dir=tmp_path)
    assert len(results) == 2
    names = [r["name"] for r in results]
    assert "alpha" in names
    assert "beta" in names


def test_list_contracts_empty(tmp_path):
    """Empty directory should return empty list."""
    results = list_contracts(contracts_dir=tmp_path)
    assert results == []


def test_verify_missing_contract(tmp_path):
    """Verifying a missing contract should FAIL."""
    results = verify_contract("nonexistent", contracts_dir=tmp_path)
    assert len(results) == 1
    assert results[0].status == "FAIL"
    assert "not found" in results[0].detail


def test_parse_version():
    """parse_version should handle semver strings."""
    assert parse_version("1.0.0") == (1, 0, 0)
    assert parse_version("2.3.1") == (2, 3, 1)
    assert parse_version("1.0") == (1, 0, 0)


def test_bump_version_breaking():
    """Breaking changes should bump major version."""
    assert bump_version("1.0.0", "BREAKING") == "2.0.0"
    assert bump_version("2.3.1", "BREAKING") == "3.0.0"


def test_bump_version_non_breaking():
    """Non-breaking changes should bump minor version."""
    assert bump_version("1.0.0", "NON_BREAKING") == "1.1.0"
    assert bump_version("1.2.3", "NON_BREAKING") == "1.3.0"


def test_bump_version_patch():
    """Patch changes should bump patch version."""
    assert bump_version("1.0.0", "PATCH") == "1.0.1"


def test_version_bump_required_for_breaking():
    """Breaking changes without major bump should be rejected."""
    diffs = [ContractDiffItem("BREAKING", "column removed")]
    result = check_version_bump_required(diffs, "1.0.0", "1.1.0")
    assert result is not None
    assert "Breaking" in result


def test_version_bump_ok_for_breaking():
    """Breaking changes with major bump should be accepted."""
    diffs = [ContractDiffItem("BREAKING", "column removed")]
    result = check_version_bump_required(diffs, "1.0.0", "2.0.0")
    assert result is None


def test_version_bump_required_for_non_breaking():
    """Non-breaking changes without minor bump should be rejected."""
    diffs = [ContractDiffItem("NON_BREAKING", "column added")]
    result = check_version_bump_required(diffs, "1.0.0", "1.0.0")
    assert result is not None


def test_no_diffs_no_bump_needed():
    """No changes should not require a version bump."""
    result = check_version_bump_required([], "1.0.0", "1.0.0")
    assert result is None


def test_contract_lifecycle_transitions(tmp_path):
    """Contract should support DRAFT → ACTIVE → DEPRECATED."""
    contract = _make_contract()
    assert contract["metadata"]["status"] == "active"

    # Can be draft
    contract["metadata"]["status"] = "draft"
    save_contract(contract, contracts_dir=tmp_path)
    loaded = load_contract("test-table", contracts_dir=tmp_path)
    assert loaded["metadata"]["status"] == "draft"

    # Can be active
    contract["metadata"]["status"] = "active"
    save_contract(contract, contracts_dir=tmp_path)
    loaded = load_contract("test-table", contracts_dir=tmp_path)
    assert loaded["metadata"]["status"] == "active"

    # Can be deprecated
    contract["metadata"]["status"] = "deprecated"
    save_contract(contract, contracts_dir=tmp_path)
    loaded = load_contract("test-table", contracts_dir=tmp_path)
    assert loaded["metadata"]["status"] == "deprecated"


def test_diff_no_drift(tmp_path):
    """Diff with no contract should return info message."""
    diffs = diff_contract("nonexistent", contracts_dir=tmp_path)
    assert len(diffs) == 1
    assert diffs[0].change_type == "INFO"


def test_verification_result_fields():
    """ContractVerificationResult should store all fields."""
    r = ContractVerificationResult("schema_match", "PASS", "19/19 columns")
    assert r.check == "schema_match"
    assert r.status == "PASS"
    assert r.detail == "19/19 columns"


def test_contract_diff_item_fields():
    """ContractDiffItem should store all fields."""
    d = ContractDiffItem("BREAKING", "Column 'revenue' removed")
    assert d.change_type == "BREAKING"
    assert d.description == "Column 'revenue' removed"


def test_column_contract_cde_pii_fields():
    """ColumnContract should have CDE/PII fields as direct properties."""
    from brightsmith.infra.contract import ColumnContract

    col = ColumnContract(
        name="revenue",
        type="double",
        required=True,
        business_term="BT-005",
        is_cde=True,
        cde_rationale="Feeds quarterly regulatory filing",
        is_pii=False,
        pii_rationale="",
        description="Total revenue",
    )
    assert col.is_cde is True
    assert col.cde_rationale == "Feeds quarterly regulatory filing"
    assert col.is_pii is False
    assert col.pii_rationale == ""


def test_contract_cde_pii_roundtrip(tmp_path):
    """Save and load should preserve CDE/PII rationale on columns."""
    contract = _make_contract()
    save_contract(contract, contracts_dir=tmp_path)
    loaded = load_contract("test-table", contracts_dir=tmp_path)
    col = loaded["schema"]["columns"][0]
    assert col["is_cde"] is True
    assert col["cde_rationale"] == "Entity identifier required for regulatory filings"
    assert col["is_pii"] is False
    assert col["pii_rationale"] == ""


# ---------------------------------------------------------------------------
# _to_contract_name normalization (Change 3)
# ---------------------------------------------------------------------------


def test_to_contract_name_qualified():
    """_to_contract_name strips namespace and replaces underscores with hyphens."""
    from brightsmith.infra.contract import _to_contract_name

    assert _to_contract_name("gold.my_widget") == "my-widget"
    assert _to_contract_name("gold.company_financials") == "company-financials"
    assert _to_contract_name("silver.fact_filings") == "fact-filings"


def test_to_contract_name_bare_table():
    """_to_contract_name handles a bare table name (no namespace)."""
    from brightsmith.infra.contract import _to_contract_name

    assert _to_contract_name("my_widget") == "my-widget"
    assert _to_contract_name("company_financials") == "company-financials"


def test_to_contract_name_already_kebab():
    """_to_contract_name is idempotent for already-correct kebab names."""
    from brightsmith.infra.contract import _to_contract_name

    assert _to_contract_name("my-widget") == "my-widget"
    assert _to_contract_name("company-financials") == "company-financials"


def test_verify_contract_accepts_qualified_table_name(tmp_path, monkeypatch):
    """verify_contract should accept 'gold.my_widget' in addition to bare 'my-widget'.

    Uses the same seeding pattern as test_contract_roundtrip.py to stand up a
    real Iceberg table, generate its contract, then check both the bare name
    and the fully-qualified table name resolve to the same contract.
    """
    from pyiceberg.schema import Schema
    from pyiceberg.types import DoubleType, NestedField, StringType

    import brightsmith.config as _cfg
    from brightsmith.infra.contract import generate_contract, verify_contract
    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

    warehouse = tmp_path / "data" / "bronze" / "iceberg_warehouse"
    catalog_db = tmp_path / "data" / "catalog" / "catalog.db"
    gov_warehouse = tmp_path / "data" / "governance" / "iceberg_warehouse"

    monkeypatch.setattr(_cfg, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(_cfg, "WAREHOUSE_PATH", warehouse)
    monkeypatch.setattr(_cfg, "CATALOG_PATH", catalog_db)
    monkeypatch.setattr(_cfg, "GOVERNANCE_WAREHOUSE", gov_warehouse)

    # Seed the Iceberg table: gold.my_widget → contract name "my-widget"
    schema = Schema(
        NestedField(1, "widget_id", StringType(), required=True),
        NestedField(2, "score", DoubleType(), required=False),
    )
    catalog = get_catalog(warehouse, catalog_db)
    tbl = get_or_create_table(catalog, "gold", "my_widget", schema)
    append_data(tbl, [{"widget_id": "W1", "score": 9.5}])

    generate_contract("gold.my_widget")

    # Bare contract name — baseline must pass
    results_bare = verify_contract("my-widget")
    load_fail = next((r for r in results_bare if r.check == "load" and r.status == "FAIL"), None)
    assert load_fail is None, f"Bare name 'my-widget' failed to load: {results_bare}"

    # Qualified table name must also resolve without a load FAIL
    results_qualified = verify_contract("gold.my_widget")
    load_fail_q = next((r for r in results_qualified if r.check == "load" and r.status == "FAIL"), None)
    assert load_fail_q is None, (
        "verify_contract('gold.my_widget') returned a load FAIL — "
        "_to_contract_name normalization not applied at entry of verify_contract. "
        f"Results: {[(r.check, r.status, r.detail) for r in results_qualified]}"
    )


# ---------------------------------------------------------------------------
# W3e: grain_unique / row_count via SQL aggregates, not full materialization
# ---------------------------------------------------------------------------


def _seed_env(tmp_path, monkeypatch):
    """Point brightsmith.config at an isolated tmp_path project (same pattern
    as test_verify_contract_accepts_qualified_table_name)."""
    import brightsmith.config as _cfg

    warehouse = tmp_path / "data" / "bronze" / "iceberg_warehouse"
    catalog_db = tmp_path / "data" / "catalog" / "catalog.db"
    gov_warehouse = tmp_path / "data" / "governance" / "iceberg_warehouse"

    monkeypatch.setattr(_cfg, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(_cfg, "WAREHOUSE_PATH", warehouse)
    monkeypatch.setattr(_cfg, "CATALOG_PATH", catalog_db)
    monkeypatch.setattr(_cfg, "GOVERNANCE_WAREHOUSE", gov_warehouse)
    return warehouse, catalog_db


def test_grain_unique_fails_on_duplicate_rows_via_sql_aggregate(tmp_path, monkeypatch):
    """grain_unique must FAIL on a table with duplicate grain rows.

    Exercises the SQL-aggregate path (_count_duplicate_grains, W3e) rather
    than the old full-table-materialize-then-hash-in-Python path.
    """
    from pyiceberg.schema import Schema
    from pyiceberg.types import DoubleType, NestedField, StringType

    from brightsmith.infra.contract import generate_contract
    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

    warehouse, catalog_db = _seed_env(tmp_path, monkeypatch)

    schema = Schema(
        NestedField(1, "widget_id", StringType(), required=True),
        NestedField(2, "score", DoubleType(), required=False),
    )
    catalog = get_catalog(warehouse, catalog_db)
    tbl = get_or_create_table(catalog, "gold", "dup_widget", schema)
    # widget_id "W1" appears twice — a genuine grain violation.
    append_data(tbl, [
        {"widget_id": "W1", "score": 1.0},
        {"widget_id": "W1", "score": 2.0},
        {"widget_id": "W2", "score": 3.0},
    ])

    generate_contract("gold.dup_widget", grain_columns=["widget_id"])

    results = verify_contract("dup-widget")
    grain_result = next(r for r in results if r.check == "grain_unique")
    assert grain_result.status == "FAIL", f"expected FAIL, got: {grain_result}"
    assert "1 duplicates" in grain_result.detail


def test_grain_unique_passes_on_unique_rows_via_sql_aggregate(tmp_path, monkeypatch):
    """grain_unique must PASS when every grain value is unique."""
    from pyiceberg.schema import Schema
    from pyiceberg.types import DoubleType, NestedField, StringType

    from brightsmith.infra.contract import generate_contract
    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

    warehouse, catalog_db = _seed_env(tmp_path, monkeypatch)

    schema = Schema(
        NestedField(1, "widget_id", StringType(), required=True),
        NestedField(2, "score", DoubleType(), required=False),
    )
    catalog = get_catalog(warehouse, catalog_db)
    tbl = get_or_create_table(catalog, "gold", "unique_widget", schema)
    append_data(tbl, [
        {"widget_id": "W1", "score": 1.0},
        {"widget_id": "W2", "score": 2.0},
    ])

    generate_contract("gold.unique_widget", grain_columns=["widget_id"])

    results = verify_contract("unique-widget")
    grain_result = next(r for r in results if r.check == "grain_unique")
    assert grain_result.status == "PASS"
    assert grain_result.detail == "0 duplicates"


def test_row_count_check_reflects_real_count(tmp_path, monkeypatch):
    """row_count must reflect the table's actual row count (from Iceberg
    snapshot metadata, W3e) and FAIL once the requirement exceeds it."""
    from pyiceberg.schema import Schema
    from pyiceberg.types import DoubleType, NestedField, StringType

    from brightsmith.infra.contract import generate_contract, load_contract, save_contract
    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

    warehouse, catalog_db = _seed_env(tmp_path, monkeypatch)

    schema = Schema(
        NestedField(1, "widget_id", StringType(), required=True),
        NestedField(2, "score", DoubleType(), required=False),
    )
    catalog = get_catalog(warehouse, catalog_db)
    tbl = get_or_create_table(catalog, "gold", "count_widget", schema)
    append_data(tbl, [{"widget_id": f"W{i}", "score": float(i)} for i in range(5)])

    generate_contract("gold.count_widget")  # default min_row_count=1 -> PASS

    results = verify_contract("count-widget")
    row_count_result = next(r for r in results if r.check == "row_count")
    assert row_count_result.status == "PASS"
    assert "5 rows, min 1" in row_count_result.detail

    # Tighten the requirement past the real count -> must FAIL with the
    # correct (real) row count, not a stale or truncated figure.
    contract = load_contract("count-widget")
    contract["quality"]["completeness"]["min_row_count"] = 100
    save_contract(contract)

    results = verify_contract("count-widget")
    row_count_result = next(r for r in results if r.check == "row_count")
    assert row_count_result.status == "FAIL"
    assert "5 rows, min 100" in row_count_result.detail


# ---------------------------------------------------------------------------
# Freshness must compare instants, whatever timezone the value comes back in
# ---------------------------------------------------------------------------


def test_age_hours_converts_an_aware_value_instead_of_relabelling_it():
    """DuckDB returns timestamptz in the session's local zone. Relabelling
    10:00-06:00 as 10:00 UTC made data 6 hours fresher (or staler) than it was."""
    from datetime import UTC, datetime, timedelta, timezone

    from brightsmith.infra.contract import _age_hours

    now = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)
    chicago = timezone(timedelta(hours=-6))
    assert _age_hours(datetime(2026, 12, 6, 11, 0, tzinfo=chicago), now) == 1.0


def test_age_hours_treats_a_naive_value_as_utc():
    from datetime import UTC, datetime

    from brightsmith.infra.contract import _age_hours

    now = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)
    assert _age_hours(datetime(2026, 12, 6, 15, 0), now) == 3.0


def test_age_hours_measures_a_date_from_midnight_utc():
    """A date column used to count as 0 hours old, so stale data always passed."""
    from datetime import UTC, date, datetime

    from brightsmith.infra.contract import _age_hours

    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    assert _age_hours(date(2026, 12, 1), now) == 5 * 24 + 12


def test_freshness_of_a_just_written_timestamptz_is_zero_hours(tmp_path, monkeypatch):
    """End to end through a real timestamptz column read back by DuckDB."""
    from datetime import UTC, datetime, timedelta

    from pyiceberg.schema import Schema
    from pyiceberg.types import NestedField, StringType, TimestamptzType

    from brightsmith.infra.contract import generate_contract, load_contract, save_contract
    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

    warehouse, catalog_db = _seed_env(tmp_path, monkeypatch)
    schema = Schema(
        NestedField(1, "widget_id", StringType(), required=True),
        NestedField(2, "ingested_at", TimestamptzType(), required=False),
    )
    catalog = get_catalog(warehouse, catalog_db)
    tbl = get_or_create_table(catalog, "gold", "fresh_widget", schema)
    append_data(tbl, [{"widget_id": "W1", "ingested_at": datetime.now(UTC) - timedelta(minutes=10)}])

    generate_contract("gold.fresh_widget", grain_columns=["widget_id"])
    contract = load_contract("fresh-widget")
    contract["quality"]["freshness"] = {"max_staleness_hours": 1, "measured_by": "ingested_at"}
    save_contract(contract)

    fresh = next(r for r in verify_contract("fresh-widget") if r.check == "freshness")
    assert (fresh.status, fresh.detail) == ("PASS", "0h ago, max 1h")
