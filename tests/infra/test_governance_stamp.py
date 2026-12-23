"""Governance facts from data contracts and DQ runs, stamped onto Iceberg tables.

Spec: docs/specs/governance-stamped-tables.md. Synthetic fixtures only.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import yaml
from pyiceberg.schema import Schema
from pyiceberg.types import IntegerType, NestedField, StringType

import brightsmith.config as cfg
from brightsmith.infra import governance_stamp as gs
from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table
from brightsmith.infra.promote import promote

SCHEMA = Schema(
    NestedField(1, "record_id", StringType(), required=True),
    NestedField(2, "email", StringType(), required=False),
    NestedField(3, "revenue", IntegerType(), required=False),
)

COLUMNS = [
    {"name": "record_id", "type": "string"},
    {"name": "email", "type": "string", "description": "Contact address.", "is_pii": True,
     "pii_rationale": "identifies a person"},
    {"name": "revenue", "type": "int", "description": "Revenue.", "business_term_id": "BT-7", "is_cde": True,
     "cde_rationale": "reported"},
]


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "PROJECT_ROOT", tmp_path)
    (tmp_path / "governance" / "data-contracts").mkdir(parents=True)
    catalog = get_catalog(tmp_path / "warehouse", tmp_path / "catalog.db")
    table = get_or_create_table(catalog, "gold", "accounts", SCHEMA)
    return tmp_path, catalog, table


def _contract(root, columns=COLUMNS, table="gold.accounts", owner="team-a", version="1.2.0", name="accounts"):
    contract = {"metadata": {"name": name, "version": version, "owner": owner},
                "schema": {"table": table, "columns": columns}}
    (root / "governance" / "data-contracts" / f"{name}.yaml").write_text(yaml.safe_dump(contract))


def _props(table):
    table.refresh()
    return {k: v for k, v in table.properties.items() if k.startswith(gs.PREFIX)}


def _row(i):
    return {"record_id": f"r{i}", "email": f"p{i}@example.test", "revenue": i}


# --- what is stamped -------------------------------------------------------


def test_contract_facts_are_stamped_one_key_each(project):
    root, _, table = project
    _contract(root)
    gs.stamp_contract(table)
    assert _props(table) == {
        "brightsmith.owner": "team-a",
        "brightsmith.contract": "accounts",
        "brightsmith.contract.version": "1.2.0",
        "brightsmith.column.email.pii": "true",
        "brightsmith.column.revenue.cde": "true",
        "brightsmith.column.revenue.term": "BT-7",
    }


def test_only_true_flags_are_written_and_rationales_are_not(project):
    root, _, table = project
    _contract(root, [{"name": "email", "is_pii": False, "is_cde": False, "pii_rationale": "no"}])
    gs.stamp_contract(table)
    props = _props(table)
    assert not any(k.startswith("brightsmith.column.") for k in props)
    assert not any("rationale" in v or "rationale" in k for k, v in props.items())


def test_contract_column_missing_from_the_table_is_skipped(project):
    root, _, table = project
    _contract(root, [{"name": "ghost", "is_pii": True}, {"name": "email", "is_pii": True}])
    gs.stamp_contract(table)
    props = _props(table)
    assert "brightsmith.column.email.pii" in props
    assert not any("ghost" in k for k in props)


# --- keeping the copy honest -----------------------------------------------


def test_removed_flag_and_term_disappear_on_the_next_stamp(project):
    root, _, table = project
    _contract(root)
    gs.stamp_contract(table)
    _contract(root, [{"name": "email"}, {"name": "revenue", "description": "Revenue."}], version="1.3.0")
    gs.stamp_contract(table)
    props = _props(table)
    assert props["brightsmith.contract.version"] == "1.3.0"
    assert not any(k.startswith("brightsmith.column.") for k in props)


def test_deleted_contract_removes_every_contract_key(project):
    root, _, table = project
    _contract(root)
    gs.stamp_contract(table)
    (root / "governance" / "data-contracts" / "accounts.yaml").unlink()
    gs.stamp_contract(table)
    assert _props(table) == {}


def test_properties_outside_the_prefix_are_untouched(project):
    root, _, table = project
    with table.transaction() as tx:
        tx.set_properties({"comment": "mine", "owner.team": "kept"})
    _contract(root)
    gs.stamp_contract(table)
    (root / "governance" / "data-contracts" / "accounts.yaml").unlink()
    gs.stamp_contract(table)
    table.refresh()
    assert table.properties["comment"] == "mine" and table.properties["owner.team"] == "kept"


def test_a_contract_for_another_namespace_is_not_this_tables(project):
    """Contract files are named by table only: silver.accounts' contract must
    not stamp gold.accounts."""
    root, _, table = project
    _contract(root, table="silver.accounts")
    gs.stamp_contract(table)
    assert _props(table) == {}


def test_identical_stamp_commits_nothing(project):
    root, _, table = project
    _contract(root)
    gs.stamp_contract(table)
    table.refresh()
    before = table.metadata_location
    assert gs.stamp_contract(table) == ([], [])
    table.refresh()
    assert table.metadata_location == before


def test_unreadable_contract_fails_loudly(project):
    root, _, table = project
    (root / "governance" / "data-contracts" / "accounts.yaml").write_text("metadata: [unclosed")
    with pytest.raises(yaml.YAMLError):
        gs.stamp_contract(table)


# --- promote ---------------------------------------------------------------


def test_promote_stamps_the_contract(project):
    root, _, table = project
    _contract(root)
    promote(table, [_row(1)])
    assert _props(table)["brightsmith.column.email.pii"] == "true"


def test_column_doc_carries_the_flag_suffix(project):
    root, _, table = project
    _contract(root)
    promote(table, [_row(1)])
    table.refresh()
    docs = {f.name: f.doc for f in table.schema().fields}
    assert docs["email"] == "Contact address. [PII]"
    assert docs["revenue"] == "Revenue. [CDE] [term: BT-7]"


def test_rerunning_promote_makes_no_commit_at_all(project):
    root, _, table = project
    _contract(root)
    promote(table, [_row(1)])
    table.refresh()
    before = table.metadata_location
    assert promote(table, [_row(1)])["promoted"] == 0
    table.refresh()
    assert table.metadata_location == before


def test_stamp_is_in_the_table_metadata_itself(project):
    """A reader with only the metadata file, no catalog and no governance
    files, sees the stamp."""
    from pyiceberg.table import StaticTable

    root, _, table = project
    _contract(root)
    promote(table, [_row(1)])
    table.refresh()
    cold = StaticTable.from_metadata(table.metadata_location)
    assert cold.properties["brightsmith.column.revenue.cde"] == "true"
    assert cold.properties["brightsmith.contract.version"] == "1.2.0"


# --- DQ status -------------------------------------------------------------


@pytest.fixture
def dq_env(project):
    root, catalog, table = project
    append_data(table, [_row(1), _row(2)])
    rules_dir = root / "dq-rules"
    rules_dir.mkdir()
    rules = [
        {"rule_id": "ACC-1", "priority": "P0", "status": "approved", "category": "Completeness",
         "description": "has rows", "sql": "SELECT COUNT(*) FROM gold.accounts", "threshold": "result > 0"},
        {"rule_id": "ACC-2", "priority": "P1", "status": "approved", "category": "Validity",
         "description": "few rows", "sql": "SELECT COUNT(*) FROM gold.accounts", "threshold": "result < 100"},
    ]
    (rules_dir / "accounts.json").write_text(json.dumps({"spec": "accounts", "tables": ["gold.accounts"],
                                                         "rules": rules}))
    return {"root": root, "catalog": catalog, "table": table, "rules_dir": rules_dir}


def _run_dq(env, **kwargs):
    from brightsmith.infra.dq_runner import run_rules

    with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", env["rules_dir"]):
        return run_rules(spec="accounts", catalog=env["catalog"], **kwargs)


def _set_threshold(env, rule_id, threshold):
    path = env["rules_dir"] / "accounts.json"
    data = json.loads(path.read_text())
    for rule in data["rules"]:
        if rule["rule_id"] == rule_id:
            rule["threshold"] = threshold
    path.write_text(json.dumps(data))


def test_real_dq_run_stamps_status_on_the_table_it_read(dq_env):
    result = _run_dq(dq_env)
    props = _props(dq_env["table"])
    assert result["stamped"] == ["gold.accounts"]
    assert props["brightsmith.dq.status"] == "passed"
    assert props["brightsmith.dq.rules_total"] == "2" and props["brightsmith.dq.rules_passed"] == "2"
    assert props["brightsmith.dq.p0_passed"] == "true"
    assert props["brightsmith.dq.run_id"] == result["run_id"]
    assert props["brightsmith.dq.snapshot_id"] == str(dq_env["table"].current_snapshot().snapshot_id)


def test_failing_rule_stamps_failed(dq_env):
    _set_threshold(dq_env, "ACC-1", "result > 1000")
    _run_dq(dq_env)
    props = _props(dq_env["table"])
    assert props["brightsmith.dq.status"] == "failed"
    assert props["brightsmith.dq.p0_passed"] == "false"


def test_new_data_clears_the_dq_status(dq_env):
    _run_dq(dq_env)
    root, table = dq_env["root"], dq_env["table"]
    _contract(root)
    promote(table, [_row(9)])
    props = _props(table)
    assert not any(k.startswith(gs.DQ_PREFIX) for k in props)
    assert props["brightsmith.contract"] == "accounts"  # the contract stamp stays


def test_append_data_clears_the_dq_status(dq_env):
    _run_dq(dq_env)
    append_data(dq_env["table"], [_row(8)])
    assert not any(k.startswith(gs.DQ_PREFIX) for k in _props(dq_env["table"]))


def test_promote_of_unchanged_data_keeps_the_dq_status(dq_env):
    """No new rows: the data the run checked is still the data in the table."""
    root, table = dq_env["root"], dq_env["table"]
    _contract(root)
    promote(table, [_row(1), _row(2)], on_conflict="skip")
    _run_dq(dq_env)
    promote(table, [_row(1), _row(2)], on_conflict="skip")
    assert _props(table)["brightsmith.dq.status"] == "passed"


def test_dq_status_is_not_stamped_on_a_table_that_changed_mid_run(dq_env):
    table = dq_env["table"]
    checked = table.current_snapshot().snapshot_id
    append_data(table, [_row(5)])
    assert gs.stamp_dq(table, {"brightsmith.dq.status": "passed"}, checked) is False
    assert "brightsmith.dq.status" not in _props(table)


def test_shadow_run_stamps_nothing(dq_env):
    shadow = get_or_create_table(dq_env["catalog"], "shadow_gold", "accounts", SCHEMA)
    append_data(shadow, [_row(1)])
    result = _run_dq(dq_env, shadow=True)
    assert "stamped" not in result
    assert not any(k.startswith(gs.DQ_PREFIX) for k in _props(dq_env["table"]))
    assert not any(k.startswith(gs.DQ_PREFIX) for k in _props(shadow))


def test_sync_command_stamps_every_contracted_table(project, monkeypatch):
    root, catalog, table = project
    monkeypatch.setattr(cfg, "WAREHOUSE_PATH", root / "warehouse", raising=False)
    monkeypatch.setattr(cfg, "CATALOG_PATH", root / "catalog.db", raising=False)
    _contract(root)
    results = gs.sync_all()
    assert "gold.accounts" in results
    assert _props(table)["brightsmith.owner"] == "team-a"


# --- query_sql comments ------------------------------------------------------


def test_query_sql_comments_carry_the_flags(tmp_path):
    from brightsmith.mcp.sql_tool import load_descriptions

    ext = [{"vendor_name": "brightsmith",
            "data": json.dumps({"business_term_id": "BT-7", "is_cde": True, "is_pii": True})}]
    model = {"semantic_model": {"datasets": [{
        "name": "accounts", "source": "p.gold.accounts",
        "fields": [{"name": "revenue", "description": "Revenue.", "custom_extensions": ext},
                   {"name": "plain", "description": "No flags."},
                   {"name": "bare", "custom_extensions": ext}],
    }]}}
    path = tmp_path / "osi.yaml"
    path.write_text(yaml.safe_dump(model))
    columns = load_descriptions(path)["gold.accounts"].columns
    assert columns["revenue"] == "Revenue. [CDE] [PII] [term: BT-7]"
    assert columns["plain"] == "No flags."
    assert columns["bare"] == "[CDE] [PII] [term: BT-7]"


def test_query_sql_refuses_an_unreadable_extension(tmp_path):
    from brightsmith.mcp.sql_tool import SQLToolError, load_descriptions

    model = {"semantic_model": {"datasets": [{
        "name": "accounts", "source": "p.gold.accounts",
        "fields": [{"name": "revenue", "custom_extensions": [{"vendor_name": "brightsmith", "data": "{oops"}]}],
    }]}}
    path = tmp_path / "osi.yaml"
    path.write_text(yaml.safe_dump(model))
    with pytest.raises(SQLToolError, match="unreadable brightsmith extension"):
        load_descriptions(path)


def test_flags_flow_from_contract_through_the_osi_export_to_query_sql(tmp_path):
    from brightsmith.infra.osi import _dataset_from_contract
    from brightsmith.mcp.sql_tool import load_descriptions

    contract = {"metadata": {"name": "accounts", "version": "1.2.0"},
                "schema": {"table": "gold.accounts", "columns": COLUMNS}}
    model = {"semantic_model": {"datasets": [_dataset_from_contract(contract, {})]}}
    path = tmp_path / "osi.yaml"
    path.write_text(yaml.safe_dump(model))
    columns = load_descriptions(path)["gold.accounts"].columns
    assert columns["email"] == "Contact address. [PII]"
    assert columns["revenue"] == "Revenue. [CDE] [term: BT-7]"
    assert "record_id" not in columns


# --- review 1 ----------------------------------------------------------------


def test_promote_through_an_out_of_date_table_object(project):
    """Review 1, finding 1: another writer removed a key since this copy was
    loaded. PyIceberg raised KeyError before stamp_contract refreshed."""
    root, catalog, table = project
    _contract(root)
    promote(table, [_row(0)])  # docs and stamp current, so nothing else refreshes the stale copy
    stale = catalog.load_table("gold.accounts")
    _contract(root, [{"name": "email", "description": "Contact address. [PII]"}, *COLUMNS[2:]])
    gs.stamp_contract(catalog.load_table("gold.accounts"))  # removes column.email.pii
    assert promote(stale, [_row(1)])["promoted"] == 1
    assert "brightsmith.column.email.pii" not in _props(stale)


def test_dq_stamp_is_refused_if_the_table_moves_before_it_commits(dq_env, monkeypatch):
    """Review 1, finding 2: a write between stamp_dq's check and its commit."""
    table = dq_env["table"]
    checked = table.current_snapshot().snapshot_id
    real_changes = gs._changes

    def racing_changes(current, wanted, in_scope):
        append_data(dq_env["catalog"].load_table("gold.accounts"), [_row(7)])
        return real_changes(current, wanted, in_scope)

    monkeypatch.setattr(gs, "_changes", racing_changes)
    assert gs.stamp_dq(table, {"brightsmith.dq.status": "passed"}, checked) is False
    monkeypatch.setattr(gs, "_changes", real_changes)
    assert "brightsmith.dq.status" not in _props(table)


def test_governance_tables_are_never_stamped(project):
    """Review 1, finding 3: a contract whose file name matches a governance table."""
    root, catalog, _ = project
    gov = get_or_create_table(catalog, "governance_product", "agent_findings", SCHEMA)
    contract = {"metadata": {"name": "agent-findings", "owner": "x"},
                "schema": {"columns": [{"name": "email", "is_pii": True}]}}
    (root / "governance" / "data-contracts" / "agent-findings.yaml").write_text(yaml.safe_dump(contract))
    promote(gov, [_row(1)])
    assert _props(gov) == {}


def test_sync_skips_a_contracted_table_that_is_not_built(project, monkeypatch, caplog):
    """Review 1, finding 4: one missing table stopped every table after it."""
    root, _, table = project
    monkeypatch.setattr(cfg, "WAREHOUSE_PATH", root / "warehouse", raising=False)
    monkeypatch.setattr(cfg, "CATALOG_PATH", root / "catalog.db", raising=False)
    _contract(root, table="gold.aaa_planned", name="aaa-planned")
    _contract(root)
    results = gs.sync_all()
    assert "gold.accounts" in results and "gold.aaa_planned" not in results
    assert "gold.aaa_planned is not in the catalog" in caplog.text


def test_sync_check_reports_drift_without_changing_anything(project, monkeypatch):
    root, _, table = project
    monkeypatch.setattr(cfg, "WAREHOUSE_PATH", root / "warehouse", raising=False)
    monkeypatch.setattr(cfg, "CATALOG_PATH", root / "catalog.db", raising=False)
    _contract(root)
    table.refresh()
    before = table.metadata_location
    to_set, removed = gs.sync_all(check=True)["gold.accounts"]
    assert "brightsmith.column.email.pii" in to_set and removed == []
    table.refresh()
    assert table.metadata_location == before
    gs.sync_all()
    assert gs.sync_all(check=True)["gold.accounts"] == ([], [])


def test_contract_for_another_namespace_warns(project, caplog):
    root, _, table = project
    _contract(root, table="silver.accounts")
    gs.stamp_contract(table)
    assert any(r.levelname == "WARNING" and "declares table silver.accounts" in r.getMessage()
               for r in caplog.records)


def test_promote_replace_clears_the_dq_status(dq_env):
    """Review 1, finding 7."""
    _run_dq(dq_env)
    table = dq_env["table"]
    row = {**_row(1), "revenue": 999}
    assert promote(table, [row], on_conflict="replace")["replaced"] == 1
    assert not any(k.startswith(gs.DQ_PREFIX) for k in _props(table))


def test_concept_map_publish_clears_the_dq_status(tmp_path):
    from brightsmith.silver.concept_normalization.normalize import ConceptNormalizer
    from brightsmith.silver.concept_normalization.publish import publish_concept_map

    maps = tmp_path / "maps"
    maps.mkdir()
    mapping = {
        "mapping_metadata": {"name": "m"},
        "business_terms": {"BT-1": {"name": "revenue", "display_name": "Revenue"}},
        "exact_mappings": {"x:Rev": ["BT-1", "income_statement", "revenue"]},
        "prefix_rules": [], "pattern_rules": [], "heuristic_categories": {},
    }
    (maps / "m.json").write_text(json.dumps(mapping))
    catalog = get_catalog(tmp_path / "warehouse", tmp_path / "catalog.db")
    table = publish_concept_map(ConceptNormalizer(maps), catalog)
    snap = table.current_snapshot().snapshot_id
    assert gs.stamp_dq(table, {"brightsmith.dq.status": "passed"}, snap)
    table = publish_concept_map(ConceptNormalizer(maps), catalog)
    assert not any(k.startswith(gs.DQ_PREFIX) for k in _props(table))


def test_sync_cli_fails_on_a_named_table_that_is_not_built(tmp_path):
    """Review 2: `--check --table <missing>` exited 0, which reads as "no drift"."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "BRIGHTSMITH_PROJECT_ROOT": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, "-m", "brightsmith.infra.governance_stamp", "sync", "--check", "--table", "gold.typo"],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 1, result.stderr
    assert "gold.typo: not in the catalog" in result.stderr
