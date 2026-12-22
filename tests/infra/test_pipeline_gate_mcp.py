"""MCP zone validation: an MCP spec serves gold and ships an eval set; it writes no mcp namespace."""

from __future__ import annotations

import json

from brightsmith.infra.pipeline_gate import MCP_ZONE_STEPS, PipelineGate
from tests.infra.test_pipeline_gate_validation import (  # noqa: F401  (fixture re-export)
    _seed_warehouse,
    _write_dq_rules,
    restore_config,
)


def _mcp_gate(tmp_path, spec="m1") -> PipelineGate:
    gate = PipelineGate(spec, state_dir=tmp_path)
    steps = {
        step.name: {"status": "COMPLETED", "agent": step.agent, "requires": list(step.requires),
                    "blocking": step.blocking, "skippable": step.skippable}
        for step in MCP_ZONE_STEPS
    }
    gate._state = {"spec": spec, "zone": "mcp", "mode": "greenfield", "started": "2026-01-01T00:00:00+00:00",
                   "steps": steps, "skipped_steps": {}, "approvals": {}}
    return gate


def _write_eval(tmp_path, spec, cases):
    d = tmp_path / "data" / "ai_ready" / "eval"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{spec}-eval.json").write_text(json.dumps({"cases": cases}))


def test_mcp_spec_passes_on_populated_gold_and_an_eval_set_without_an_mcp_namespace(tmp_path, restore_config):  # noqa: F811
    restore_config.configure(project_root=tmp_path)
    _seed_warehouse(tmp_path, zone="gold")
    gate = _mcp_gate(tmp_path)
    _write_dq_rules(tmp_path, gate.spec)
    _write_eval(tmp_path, gate.spec, [{"id": "P01"}])

    valid, issues = gate.validate()
    assert valid, issues


def test_mcp_spec_without_an_eval_set_fails(tmp_path, restore_config):  # noqa: F811
    restore_config.configure(project_root=tmp_path)
    _seed_warehouse(tmp_path, zone="gold")
    gate = _mcp_gate(tmp_path)
    _write_dq_rules(tmp_path, gate.spec)

    valid, issues = gate.validate()
    assert any("Eval set missing" in i for i in issues)


def test_mcp_spec_with_an_empty_eval_set_fails(tmp_path, restore_config):  # noqa: F811
    restore_config.configure(project_root=tmp_path)
    _seed_warehouse(tmp_path, zone="gold")
    gate = _mcp_gate(tmp_path)
    _write_dq_rules(tmp_path, gate.spec)
    _write_eval(tmp_path, gate.spec, [])

    valid, issues = gate.validate()
    assert any("no cases" in i for i in issues)


def test_mcp_spec_fails_when_gold_is_not_populated(tmp_path, restore_config):  # noqa: F811
    restore_config.configure(project_root=tmp_path)
    _seed_warehouse(tmp_path, zone="silver")
    gate = _mcp_gate(tmp_path)
    _write_dq_rules(tmp_path, gate.spec)
    _write_eval(tmp_path, gate.spec, [{"id": "P01"}])

    valid, issues = gate.validate()
    assert any("'gold'" in i for i in issues)
