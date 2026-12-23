"""Column descriptions from data contracts and the glossary land in the Iceberg schema."""

from __future__ import annotations

import json

import pytest
import yaml
from pyiceberg.schema import Schema
from pyiceberg.types import IntegerType, NestedField, StringType

import brightsmith.config as cfg
from brightsmith.infra.iceberg_setup import get_catalog, get_or_create_table
from brightsmith.infra.promote import promote
from brightsmith.infra.schema_docs import apply_column_docs, describe_column, sync_all

SCHEMA = Schema(
    NestedField(1, "record_id", StringType(), required=True),
    NestedField(2, "entity", StringType(), required=True),
    NestedField(3, "revenue", IntegerType(), required=False),
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "PROJECT_ROOT", tmp_path)
    (tmp_path / "governance" / "data-contracts").mkdir(parents=True)
    return tmp_path


def _table(root, name="widget_summary"):
    catalog = get_catalog(root / "warehouse", root / "catalog.db")
    return catalog, get_or_create_table(catalog, "gold", name, SCHEMA)


def _contract(root, table, columns):
    contract = {"metadata": {"name": table.split(".")[1].replace("_", "-"), "version": "1.0.0"},
                "schema": {"table": table, "columns": columns}}
    path = root / "governance" / "data-contracts" / f"{contract['metadata']['name']}.yaml"
    path.write_text(yaml.safe_dump(contract))


def _glossary(root, terms):
    (root / "governance" / "business-glossary.json").write_text(json.dumps({"terms": terms}))


def _docs(table):
    table.refresh()
    return {f.name: f.doc for f in table.schema().fields}


def test_describe_column_prefers_contract_then_term_id_then_name():
    glossary = {"BT-1": {"definition": "by id"}, "revenue": {"definition": "by name"}}
    assert describe_column({"name": "revenue", "description": "own"}, glossary) == "own"
    assert describe_column({"name": "revenue", "business_term_id": "BT-1"}, glossary) == "by id"
    assert describe_column({"name": "revenue"}, glossary) == "by name"
    assert describe_column({"name": "other"}, glossary) == ""


def test_promote_writes_contract_and_glossary_descriptions_into_schema(project):
    _, table = _table(project)
    _glossary(project, [{"term_id": "BT-038", "name": "revenue", "definition": "Total revenue recognised."}])
    _contract(project, "gold.widget_summary", [
        {"name": "record_id", "type": "string"},
        {"name": "entity", "type": "string", "description": "Company ticker."},
        {"name": "revenue", "type": "int", "business_term_id": "BT-038"},
    ])

    promote(table, [{"record_id": "a", "entity": "X", "revenue": 1}])

    docs = _docs(table)
    assert docs["entity"] == "Company ticker."
    # The glossary's definition, then the column's governance flags (spec
    # governance-stamped-tables, decision 4).
    assert docs["revenue"] == "Total revenue recognised. [term: BT-038]"
    assert docs["record_id"] is None  # no description anywhere: left alone


def test_unchanged_docs_commit_no_new_schema(project):
    _, table = _table(project)
    _contract(project, "gold.widget_summary", [{"name": "entity", "description": "Company ticker."}])
    promote(table, [{"record_id": "a", "entity": "X", "revenue": 1}])
    schema_id = table.schema().schema_id

    promote(table, [{"record_id": "b", "entity": "Y", "revenue": 2}])

    table.refresh()
    assert table.schema().schema_id == schema_id


def test_changed_contract_description_updates_the_doc(project):
    _, table = _table(project)
    _contract(project, "gold.widget_summary", [{"name": "entity", "description": "old"}])
    promote(table, [{"record_id": "a", "entity": "X", "revenue": 1}])
    _contract(project, "gold.widget_summary", [{"name": "entity", "description": "new"}])

    promote(table, [{"record_id": "b", "entity": "Y", "revenue": 2}])

    assert _docs(table)["entity"] == "new"


def test_no_contract_leaves_schema_untouched(project):
    _, table = _table(project)
    schema_id = table.schema().schema_id
    promote(table, [{"record_id": "a", "entity": "X", "revenue": 1}])
    table.refresh()
    assert table.schema().schema_id == schema_id


def test_unparseable_contract_fails_the_promote(project):
    _, table = _table(project)
    path = project / "governance" / "data-contracts" / "widget-summary.yaml"
    path.write_text("schema: {table: gold.widget_summary, columns: [ {unclosed\n")
    with pytest.raises(yaml.YAMLError):
        promote(table, [{"record_id": "a", "entity": "X", "revenue": 1}])


def test_descriptions_for_missing_columns_are_ignored(project):
    _, table = _table(project)
    assert apply_column_docs(table, {"not_a_column": "x", "entity": "Ticker."}) == ["entity"]


def test_sync_all_covers_every_contract(project, monkeypatch):
    monkeypatch.setattr(cfg, "WAREHOUSE_PATH", project / "warehouse")
    monkeypatch.setattr(cfg, "CATALOG_PATH", project / "catalog.db")
    _, table = _table(project)
    _contract(project, "gold.widget_summary", [{"name": "entity", "description": "Company ticker."}])

    assert sync_all() == {"gold.widget_summary": ["entity"]}
    assert _docs(table)["entity"] == "Company ticker."
