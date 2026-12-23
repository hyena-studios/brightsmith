"""get_data_quality finds per-spec scorecards; get_lineage serves the inputs recorded on START events."""

from __future__ import annotations

import json

import pytest

from brightsmith.mcp import base_mcp_server as bms
from brightsmith.mcp.base_mcp_server import BaseMCPServer


class _Server(BaseMCPServer):
    def get_domain_tools(self):
        return []

    def handle_domain_tool(self, name, input_dict):
        return {}


@pytest.fixture
def project(tmp_path, monkeypatch):
    import brightsmith.config as config

    rules = tmp_path / "governance" / "dq-rules"
    cards = tmp_path / "governance" / "dq-scorecards"
    rules.mkdir(parents=True)
    cards.mkdir(parents=True)
    monkeypatch.setattr(config, "DQ_RULES_DIR", rules)
    monkeypatch.setattr(config, "DQ_SCORECARDS_DIR", cards)
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    return rules, cards


def _server():
    return _Server.__new__(_Server)


def test_get_data_quality_finds_the_scorecard_of_the_spec_whose_rules_read_the_table(project):
    rules, cards = project
    (rules / "gold-annual-financials.json").write_text(
        json.dumps({"rules": [{"rule_id": "R1", "sql": "SELECT COUNT(*) FROM gold.annual_ratios WHERE x"}]})
    )
    (cards / "gold-annual-financials-scorecard.md").write_text("34/34")
    out = _server()._handle_get_data_quality({"table": "gold.annual_ratios"})
    assert out["scorecard"] == "34/34" and out["spec"] == "gold-annual-financials"


def test_get_data_quality_matches_underscored_table_names_to_hyphenated_scorecards(project):
    _, cards = project
    (cards / "gold-financial-facts-scorecard.md").write_text("40/40")
    assert _server()._handle_get_data_quality({"table": "gold.financial_facts"})["scorecard"] == "40/40"


def test_get_data_quality_does_not_match_a_table_whose_name_only_prefixes_another(project):
    rules, cards = project
    (rules / "s.json").write_text(json.dumps({"rules": [{"sql": "SELECT 1 FROM gold.annual_ratios_x"}]}))
    (cards / "s-scorecard.md").write_text("wrong")
    out = _server()._handle_get_data_quality({"table": "gold.annual_ratios"})
    assert out["scorecard"] == "No scorecard found"


def test_get_data_quality_prefers_the_spec_that_owns_the_table(project, tmp_path):
    """A downstream spec's rules also read the table; its scorecard is about its own tables."""
    rules, cards = project
    contracts = tmp_path / "governance" / "data-contracts"
    contracts.mkdir(parents=True)
    (contracts / "financial-facts.yaml").write_text(
        "metadata:\n  name: financial-facts\n  spec: docs/specs/gold-financial-facts.md\n"
        "schema:\n  table: gold.financial_facts\n"
    )
    for spec in ("gold-annual-financials", "gold-financial-facts"):
        (rules / f"{spec}.json").write_text(
            json.dumps({"rules": [{"rule_id": "R", "sql": "SELECT COUNT(*) FROM gold.financial_facts"}]})
        )
    (cards / "gold-annual-financials-scorecard.md").write_text("annual 34/34")
    (cards / "gold-financial-facts-scorecard.md").write_text("facts 40/40")
    out = _server()._handle_get_data_quality({"table": "gold.financial_facts"})
    assert out["scorecard"] == "facts 40/40" and out["spec"] == "gold-financial-facts"
    assert out["owned_by_spec"] is True and out["also_checked_by"] == ["gold-annual-financials"]


def _lineage_arrow(rows):
    import pyarrow as pa

    cols = ["output_table", "event_type", "event_time", "run_id", "input_tables", "row_count",
            "output_snapshot_id", "duration_ms", "dq_rules_passed", "dq_rules_total"]
    return pa.table({c: [r.get(c) for r in rows] for c in cols})


def test_get_lineage_serves_inputs_from_the_start_event_through_the_real_query(monkeypatch):
    """Runs the real query_lineage_events SQL: it returns one event type per call, which the
    first version of this handler missed (it only ever saw COMPLETE events)."""
    import datetime as dt

    import brightsmith.infra.lineage as lineage

    t = lambda m: dt.datetime(2026, 12, 10, 12, m)  # noqa: E731
    rows = [
        {"output_table": "gold.t", "event_type": "START", "event_time": t(0), "run_id": "r1",
         "input_tables": "[]"},
        {"output_table": "gold.t", "event_type": "COMPLETE", "event_time": t(1), "run_id": "r1",
         "input_tables": "[]", "row_count": 12, "output_snapshot_id": 9},
        {"output_table": "gold.t", "event_type": "START", "event_time": t(2), "run_id": "r2",
         "input_tables": '["silver.a", "silver.b"]'},
        {"output_table": "gold.t", "event_type": "COMPLETE", "event_time": t(3), "run_id": "r2",
         "input_tables": "[]", "row_count": 0, "output_snapshot_id": 9},
        {"output_table": "gold.other", "event_type": "START", "event_time": t(4), "run_id": "r2",
         "input_tables": '["silver.z"]'},
    ]
    monkeypatch.setattr(lineage, "_read_lineage_arrow", lambda: _lineage_arrow(rows))
    server = _server()
    monkeypatch.setattr(server, "attach_governance", lambda payload, table: payload, raising=False)
    out = server._handle_get_lineage({"table": "gold.t"})
    assert out["source"] == "runtime"
    assert out["input_tables"] == ["silver.a", "silver.b"]
    assert out["latest_event"]["run_id"] == "r2" and out["latest_event"]["row_count"] == 0
    assert out["last_write"]["run_id"] == "r1" and out["last_write"]["rows_written"] == 12
    assert out["input_tables_recorded"] is True and "declared_sources" not in out


def test_get_lineage_says_when_no_inputs_are_recorded_and_gives_the_declared_sources(project, tmp_path, monkeypatch):
    """A lookup built from config records no input tables; the answer must say so, not just []."""
    import datetime as dt

    import brightsmith.infra.lineage as lineage

    contracts = tmp_path / "governance" / "data-contracts"
    contracts.mkdir(parents=True)
    (contracts / "annual-periods.yaml").write_text(
        "metadata:\n  name: annual-periods\nschema:\n  table: gold.annual_periods\n"
        "lineage:\n  sources:\n  - table: 'config: domain/sources/x.yaml'\n    relationship: configuration\n"
    )
    rows = [
        {"output_table": "gold.annual_periods", "event_type": "START", "event_time": dt.datetime(2026, 12, 10),
         "run_id": "r1", "input_tables": "[]"},
        {"output_table": "gold.annual_periods", "event_type": "COMPLETE", "event_time": dt.datetime(2026, 12, 11),
         "run_id": "r1", "input_tables": "[]", "row_count": 3},
    ]
    monkeypatch.setattr(lineage, "_read_lineage_arrow", lambda: _lineage_arrow(rows))
    server = _server()
    monkeypatch.setattr(server, "attach_governance", lambda payload, table: payload, raising=False)
    out = server._handle_get_lineage({"table": "gold.annual_periods"})
    assert out["input_tables"] == [] and out["input_tables_recorded"] is False
    assert "No input tables are recorded" in out["note"]
    assert out["declared_sources"] == [{"table": "config: domain/sources/x.yaml", "relationship": "configuration"}]


def test_parse_inputs_tolerates_empty_and_bad_values():
    assert bms._parse_inputs(None) == [] and bms._parse_inputs("[]") == [] and bms._parse_inputs("{bad") == []
