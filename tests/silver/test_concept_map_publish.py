"""The concept map is published to the warehouse as silver.concept_map."""

from __future__ import annotations

import json

import duckdb
import pytest

from brightsmith.infra.iceberg_setup import get_catalog
from brightsmith.silver.concept_normalization.normalize import ConceptNormalizer
from brightsmith.silver.concept_normalization.publish import TABLE_DOC, publish_concept_map


def _write_map(folder, name, exact=None, prefix=None, pattern=None, heuristic=None, terms=None):
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps({
        "mapping_metadata": {"name": name},
        "business_terms": terms if terms is not None else {
            "BT-038": {"name": "revenue", "display_name": "Revenue"},
            "BT-040": {"name": "cost_of_revenue", "display_name": "Cost of Revenue"},
        },
        "exact_mappings": exact or {},
        "prefix_rules": prefix or [],
        "pattern_rules": pattern or [],
        "heuristic_categories": heuristic or {},
    }))


@pytest.fixture
def catalog(tmp_path):
    return get_catalog(tmp_path / "warehouse", tmp_path / "catalog.db")


def test_publishes_every_rule_with_term_names(tmp_path, catalog):
    maps = tmp_path / "maps"
    _write_map(
        maps, "xbrl",
        exact={"us-gaap:Revenues": ["BT-038", "income_statement", "revenue"],
               "us-gaap:CostOfRevenue": ["BT-040", "income_statement", "cost_of_revenue"]},
        prefix=[{"prefix": "us-gaap:Revenue", "business_term_id": "BT-038",
                 "financial_statement": "income_statement", "category": "revenue"}],
        heuristic={"Liabilit": {"financial_statement": "balance_sheet", "category": "liabilities"}},
    )

    table = publish_concept_map(ConceptNormalizer(maps), catalog)

    rows = table.scan().to_arrow().to_pylist()
    assert len(rows) == 4
    assert [r["tier"] for r in rows] == sorted(r["tier"] for r in rows)
    revenue = next(r for r in rows if r["rule"] == "us-gaap:Revenues")
    assert revenue == {
        "match_method": "exact_match", "tier": 1, "confidence": 1.0, "rule": "us-gaap:Revenues",
        "business_term_id": "BT-038", "business_term": "revenue", "business_term_display": "Revenue",
        "financial_statement": "income_statement", "category": "revenue", "source_mapping": "xbrl",
    }
    heuristic = next(r for r in rows if r["match_method"] == "heuristic")
    assert heuristic["business_term_id"] is None and heuristic["category"] == "liabilities"


def test_every_column_and_the_table_are_documented(tmp_path, catalog):
    maps = tmp_path / "maps"
    _write_map(maps, "xbrl", exact={"us-gaap:Revenues": ["BT-038", "income_statement", "revenue"]})

    table = publish_concept_map(ConceptNormalizer(maps), catalog)

    assert all(f.doc for f in table.schema().fields)
    assert table.properties["comment"] == TABLE_DOC


def test_agents_can_ask_what_maps_to_a_term(tmp_path, catalog):
    maps = tmp_path / "maps"
    _write_map(maps, "xbrl", exact={
        "us-gaap:Revenues": ["BT-038", "income_statement", "revenue"],
        "us-gaap:SalesRevenueNet": ["BT-038", "income_statement", "revenue"],
        "us-gaap:CostOfRevenue": ["BT-040", "income_statement", "cost_of_revenue"],
    })
    table = publish_concept_map(ConceptNormalizer(maps), catalog)

    concept_map = table.scan().to_arrow()  # noqa: F841  (queried by name below)
    with duckdb.connect() as con:
        rules = con.sql("SELECT rule FROM concept_map WHERE business_term = 'revenue' ORDER BY rule").fetchall()

    assert [r[0] for r in rules] == ["us-gaap:Revenues", "us-gaap:SalesRevenueNet"]


def test_republish_replaces_the_map(tmp_path, catalog):
    maps = tmp_path / "maps"
    _write_map(maps, "xbrl", exact={
        "us-gaap:Revenues": ["BT-038", "income_statement", "revenue"],
        "us-gaap:CostOfRevenue": ["BT-040", "income_statement", "cost_of_revenue"],
    })
    publish_concept_map(ConceptNormalizer(maps), catalog)
    _write_map(maps, "xbrl", exact={"us-gaap:Revenues": ["BT-038", "income_statement", "revenue"]})

    table = publish_concept_map(ConceptNormalizer(maps), catalog)

    assert table.scan().to_arrow().num_rows == 1


def test_a_concept_in_two_files_publishes_the_mapping_classify_uses(tmp_path, catalog):
    maps = tmp_path / "maps"
    _write_map(maps, "a", exact={"X": ["BT-038", "income_statement", "revenue"]})
    _write_map(maps, "b", exact={"X": ["BT-040", "income_statement", "cost_of_revenue"]})
    normalizer = ConceptNormalizer(maps)

    rows = [r for r in normalizer.mapping_rows() if r["rule"] == "X"]

    assert len(rows) == 1
    assert rows[0]["business_term_id"] == normalizer.classify("X").business_term_id == "BT-040"


def test_discovery_mode_refuses_to_publish_an_empty_map(catalog):
    with pytest.raises(ValueError, match="nothing to publish"):
        publish_concept_map(ConceptNormalizer(None), catalog)


def test_a_hand_built_concept_map_is_not_overwritten(tmp_path, catalog):
    from pyiceberg.schema import Schema
    from pyiceberg.types import NestedField, StringType

    from brightsmith.infra.iceberg_setup import get_or_create_table

    get_or_create_table(catalog, "silver", "concept_map",
                        Schema(NestedField(1, "raw_code", StringType(), required=False)))
    maps = tmp_path / "maps"
    _write_map(maps, "xbrl", exact={"us-gaap:Revenues": ["BT-038", "income_statement", "revenue"]})

    with pytest.raises(ValueError, match="built by hand"):
        publish_concept_map(ConceptNormalizer(maps), catalog)
