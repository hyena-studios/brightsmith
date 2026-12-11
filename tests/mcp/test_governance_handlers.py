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


def test_get_lineage_serves_inputs_from_the_start_event_of_the_latest_run(monkeypatch):
    events = [  # newest first, as query_lineage_events returns them
        {"run_id": "r2", "event_type": "COMPLETE", "input_tables": "[]", "row_count": 0, "output_snapshot_id": 9},
        {"run_id": "r2", "event_type": "START", "input_tables": '["silver.a", "silver.b"]', "row_count": None},
        {"run_id": "r1", "event_type": "COMPLETE", "input_tables": "[]", "row_count": 12, "output_snapshot_id": 9},
        {"run_id": "r1", "event_type": "START", "input_tables": "[]", "row_count": None},
    ]
    import brightsmith.infra.lineage as lineage

    monkeypatch.setattr(lineage, "query_lineage_events", lambda table, limit=20: events)
    server = _server()
    monkeypatch.setattr(server, "attach_governance", lambda payload, table: payload, raising=False)
    out = server._handle_get_lineage({"table": "gold.t"})
    assert out["input_tables"] == ["silver.a", "silver.b"]
    assert out["latest_event"]["row_count"] == 0
    assert out["last_write"]["run_id"] == "r1" and out["last_write"]["row_count"] == 12


def test_parse_inputs_tolerates_empty_and_bad_values():
    assert bms._parse_inputs(None) == [] and bms._parse_inputs("[]") == [] and bms._parse_inputs("{bad") == []
