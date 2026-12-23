---
description: Run the Brightsmith pipeline for a specific spec. Orchestrates the full agent workflow from governance review through staff engineer sign-off. Use when ready to execute a spec.
argument-hint: "<spec-name>"
allowed-tools: Read, Write, Edit, Bash, Glob, Grep, Agent
---

Run the Brightsmith pipeline for spec "$ARGUMENTS".

## YOU ORCHESTRATE, AND YOU ARE @primary-agent

You run pipeline gate commands (Bash) and dispatch agents (Agent tool). Every step is done by a named agent via `subagent_type`, with ONE exception: **@primary-agent is you, this session.** It has no agent file and is never dispatched. At the `primary-agent` step you write the implementation yourself (see "The @primary-agent step" below), because you already hold the spec, the gate state and every upstream artifact it depends on.

Outside that step you NEVER write code, edit files, or produce governance artifacts yourself: EDA, domain context, DQ rules, scorecards, models, lineage, reviews and docs all come from their agents.

## The @primary-agent step

When the gate reaches `primary-agent`:

1. Gate check as usual: `python3 -m brightsmith.infra.pipeline_gate check "$ARGUMENTS" primary-agent`
2. Implement exactly what the spec (and, for silver/gold, the approved physical model) says, nothing more:
   - Bronze: a `BaseIngestor` subclass (`fetch`, `flatten`, `get_schema`) and a `main()` entry point. The framework's `ingest()` does dedup and writes; never override it.
   - Silver/gold: transformers that write through `promote()` (`brightsmith.infra.promote`) with a deterministic `record_id` from `compute_grain_id(row, grain_fields, prefix)` (`brightsmith.infra.grain`). No bare `append_data()`.
   - The namespace is the zone: a bronze step writes `bronze.*`, a gold step `gold.*`.
   - No entity-specific values in code (IDs, names, tickers, fiscal year ends, counts). They come from `domain/sources/*.yaml` and governance artifacts; adding an entity must need only a config change.
3. Register the entry point in `domain/manifest.yaml` under `pipeline:` for the zone, with `target_table` for silver/gold steps.
4. Write tests that exercise real behaviour, at least the zone minimum (bronze 10, silver 15, gold 15, MCP 10). No test theater.
5. Run the tests, then run the zone for real into the project warehouse: `uv run python -m brightsmith.run --zone <zone>`. Downstream agents (@data-analyst, @dq-engineer) read that data; if it did not reach `data/`, it did not happen.
6. Log your reasoning: `python3 -c "from brightsmith.infra.governance_db import log_agent_finding; log_agent_finding(spec_name='$ARGUMENTS', agent_id='@primary-agent', summary='...', detail='...', severity='info', activity_type='finding')"`
7. Register: `python3 -m brightsmith.infra.pipeline_gate complete "$ARGUMENTS" primary-agent --output <main implementation file>`

If a later agent (@staff-engineer, @governance-reviewer, @dq-engineer) sends implementation work back, you do it, in this same way.

## MANDATORY: How to Dispatch Agents

All Brightsmith agents are plugin agents and MUST use the `bs:` namespace prefix. This is non-negotiable.

CORRECT:
```
Agent(
  description: "DQ execution for $ARGUMENTS",
  subagent_type: "bs:dq-engineer",
  prompt: "Execute DQ rules for spec '$ARGUMENTS'..."
)
```

WRONG (agent not found — missing bs: prefix):
```
Agent(
  description: "DQ execution for $ARGUMENTS",
  subagent_type: "dq-engineer",
  prompt: "..."
)
```

ALSO WRONG (no subagent_type at all — blocked by hook):
```
Agent(
  description: "dq-engineer DQ execution for $ARGUMENTS",
  prompt: "..."
)
```

## Pipeline Execution Protocol

### Step 0: Initialize Pipeline Gate

Before any agent runs, initialize the pipeline state:

```bash
python3 -m brightsmith.infra.pipeline_gate init "$ARGUMENTS" --zone <zone> [--mode greenfield|backfill]
```

### Step 1: Read the Spec & Detect Zone

1. Read the spec at `docs/specs/$ARGUMENTS.md`
2. Determine the zone (Bronze, Silver, Gold, MCP) from the spec
3. For Silver/Gold: detect greenfield vs backfill (do target tables exist?)

### Step 2: Execute the Pipeline

Execute the appropriate pipeline from CLAUDE.md:

- **Bronze Zone:** bs:governance-reviewer → @primary-agent (you) → bs:data-analyst → bs:domain-context → bs:dq-rule-writer → bs:dq-engineer → bs:chaos-monkey → [bs:entity-resolver, bs:pii-scanner, bs:temporal-modeler, bs:adversarial-auditor] → bs:lineage-tracker → bs:cde-tagger → bs:doc-generator → bs:governance-reviewer → bs:staff-engineer
- **Silver/Gold Greenfield:** bs:governance-reviewer → bs:data-steward → bs:semantic-modeler (conceptual → logical → physical) → bs:data-analyst → bs:dq-rule-writer → @primary-agent (you) → bs:dq-engineer → bs:chaos-monkey → [bs:entity-resolver, bs:pii-scanner, bs:temporal-modeler, bs:adversarial-auditor] → bs:lineage-tracker → bs:cde-tagger → bs:doc-generator → bs:governance-reviewer → bs:staff-engineer
- **Silver/Gold Backfill:** bs:semantic-modeler (physical → logical) → bs:data-analyst → bs:dq-rule-writer → bs:dq-engineer → bs:chaos-monkey → bs:semantic-modeler (conceptual) → bs:data-steward → bs:governance-reviewer → bs:staff-engineer

For each agent step:
1. Gate check: `python3 -m brightsmith.infra.pipeline_gate check "$ARGUMENTS" <step-name>`
2. Dispatch: `Agent(description: "<task>", subagent_type: "bs:<agent-name>", prompt: "<full context>")`
3. Register: `python3 -m brightsmith.infra.pipeline_gate complete "$ARGUMENTS" <step-name> --output <path>`

If not applicable, skip with justification:
```bash
python3 -m brightsmith.infra.pipeline_gate skip "$ARGUMENTS" <step-name> --reason "..." --evidence <path>
```

### Step 3: Zone Transition (after all specs in a zone complete)

After @staff-engineer signs off on the LAST spec in a zone:

1. **bs:principal-data-architect** — BLOCKING zone transition review
2. **bs:insight-manager** — Strategic analysis (silver->gold and gold->mcp ONLY)

### Step 4: Report Final Status

```bash
python3 -m brightsmith.infra.pipeline_gate validate "$ARGUMENTS"
```

## Agents That Are NEVER Skippable

- bs:governance-reviewer (pre and post)
- bs:staff-engineer (final gate)
- bs:data-analyst (EDA)
- bs:dq-rule-writer
- bs:dq-engineer (execution)
- bs:chaos-monkey (adversarial hardening)
- bs:lineage-tracker
- bs:cde-tagger
- bs:doc-generator

## Agents That Are Conditionally Skippable (with justification)

- bs:entity-resolver — skip only if domain-context.md says entity resolution is trivial
- bs:pii-scanner — skip only if domain-context.md PII section says no PII expected
- bs:temporal-modeler — skip only if no temporal data exists
- bs:adversarial-auditor — skip only if @chaos-monkey found no gaps in 5 cycles

## 🎉 Spec Celebration (after pipeline validates)

After the pipeline gate validates successfully, print the appropriate zone celebration based on which zone this spec belongs to. Use the same celebration format as the zone-specific skills (/bs:mine, /bs:smelt, /bs:cast). Gather real stats from the filesystem — don't guess or use placeholders.
