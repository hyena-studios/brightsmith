"""Every agent a plugin skill dispatches must exist.

The zone skills told the orchestrator to dispatch `bs:primary-agent`, which
had no agent file, so every zone stopped at its implementation step. A skill
may only name `bs:<agent>` for an agent defined in `agents/`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENTS = {p.stem for p in (ROOT / "agents").glob("*.md")}
SKILLS = sorted((ROOT / "skills").glob("*/SKILL.md"))
_DISPATCH = re.compile(r"\bbs:([a-z][a-z0-9-]*)\b")


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.parent.name)
def test_every_dispatched_agent_has_a_definition(skill):
    named = set(_DISPATCH.findall(skill.read_text())) - {"agent-name"}
    skill_names = {p.parent.name for p in SKILLS}
    missing = sorted(named - AGENTS - skill_names)
    assert not missing, f"{skill.parent.name} names agents with no agents/*.md: {missing}"


@pytest.mark.parametrize("zone_skill", ["mine", "smelt", "cast", "run"])
def test_primary_agent_is_the_session_and_can_write(zone_skill):
    text = (ROOT / "skills" / zone_skill / "SKILL.md").read_text()
    tools = re.search(r"^allowed-tools: (.*)$", text, re.M).group(1)
    assert {"Write", "Edit"} <= {t.strip() for t in tools.split(",")}
    assert "@primary-agent is you, this session" in text
    assert "primary-agent" not in AGENTS
