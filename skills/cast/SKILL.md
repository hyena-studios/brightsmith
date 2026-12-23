---
description: Run the Gold zone pipeline — shape data into business-ready products. Use when Silver zone is complete and ready to produce gold data.
argument-hint: "<spec-name>"
allowed-tools: Read, Write, Edit, Bash, Glob, Grep, Agent
---

Run the Gold zone (data product creation) for spec "$ARGUMENTS".

This is the "casting" step — pouring refined metal into a useful mold.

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
  description: "EDA for $ARGUMENTS",
  subagent_type: "bs:data-analyst",
  prompt: "..."
)
```

WRONG (agent not found — missing bs: prefix):
```
Agent(
  description: "EDA for $ARGUMENTS",
  subagent_type: "data-analyst",
  prompt: "..."
)
```

ALSO WRONG (no subagent_type at all — blocked by hook):
```
Agent(
  description: "data-analyst EDA for $ARGUMENTS",
  prompt: "..."
)
```

## Pipeline Steps

1. Read the spec at `docs/specs/$ARGUMENTS.md`
2. Verify the spec targets the Gold zone
3. Check zone transition readiness: `python3 -m brightsmith.infra.pipeline_gate check-transition silver gold`
4. Initialize pipeline gate: `python3 -m brightsmith.infra.pipeline_gate init "$ARGUMENTS" --zone gold`
5. Detect greenfield vs backfill mode

6. Execute the Gold zone pipeline from CLAUDE.md (same agent structure as Silver zone):

   For each agent step:
   a. Gate check: `python3 -m brightsmith.infra.pipeline_gate check "$ARGUMENTS" <step-name>`
   b. Dispatch: `Agent(description: "<task>", subagent_type: "bs:<agent-name>", prompt: "<full context>")`, except at `primary-agent`, which you do yourself
   c. Register: `python3 -m brightsmith.infra.pipeline_gate complete "$ARGUMENTS" <step-name> --output <path>`

   **Greenfield** pipeline order:
   - `bs:governance-reviewer` (pre) → `bs:data-steward` → `bs:semantic-modeler` (conceptual) → `bs:semantic-modeler` (logical) → `bs:semantic-modeler` (physical) → `bs:data-analyst` (EDA) → `bs:dq-rule-writer` → **@primary-agent (you, not dispatched)** → `bs:dq-engineer` → `bs:chaos-monkey` → `bs:lineage-tracker` → `bs:cde-tagger` → `bs:doc-generator` → `bs:governance-reviewer` (post) → `bs:staff-engineer`

   **Backfill** pipeline order:
   - `bs:semantic-modeler` (physical → logical) → `bs:data-analyst` (EDA) → `bs:dq-rule-writer` → `bs:dq-engineer` → `bs:chaos-monkey` → `bs:semantic-modeler` (conceptual) → `bs:data-steward` → `bs:governance-reviewer` (post) → `bs:staff-engineer`

   Conditionally skippable (with justification via pipeline gate skip):
   - `bs:entity-resolver`, `bs:pii-scanner`, `bs:temporal-modeler`, `bs:adversarial-auditor`

7. Generate data contract: `python3 -m brightsmith.infra.contract generate --table {table} --spec {spec}`
8. Verify golden dataset: `python3 -m brightsmith.infra.golden_dataset verify --spec "$ARGUMENTS"`
9. Report final status: `python3 -m brightsmith.infra.pipeline_gate validate "$ARGUMENTS"`

## 🏆 Zone Celebration (after pipeline validates)

After the pipeline gate validates successfully, gather real stats and print a celebration summary:

```
🥇🔥 GOLD ZONE CAST — "$ARGUMENTS" 🥇🔥

Silver has been cast into business-ready gold. Your data products are verified,
contracted, and ready for consumption.

📊 Tables: [count gold.* tables in Iceberg catalog]
📏 Rows: [total row count across gold tables]
📚 Business Terms: [total count in governance/business-glossary.json]
🔍 DQ Rules: [total count across ALL specs] across [unique dimensions] dimensions
🛡️ Chaos Monkey: [X] hardening cycles survived
📜 Data Contracts: [count ACTIVE contracts in governance/data-contracts/]
✅ Golden Dataset: [count verified values in governance/golden-datasets/$ARGUMENTS-golden.json]
🏗️ Data Models: [count total model files across all specs]
🧬 Lineage Events: [total count in governance/lineage/]

📋 Artifacts Created:
  • Spec: docs/specs/$ARGUMENTS.md
  • Data Models: governance/models/$ARGUMENTS-*.md
  • DQ Rules: governance/dq-rules/[filename]
  • DQ Scorecard: governance/dq-scorecards/[filename]
  • Golden Dataset: governance/golden-datasets/$ARGUMENTS-golden.json
  • Data Contract: governance/data-contracts/[filename]
  • Lineage: governance/lineage/[filename]
  • Staff Engineer Review: governance/reviews/[filename]

🏭 Full Pipeline Summary:
  • Bronze → [N] bronze tables from [source]
  • Silver → [N] base tables, [N] business terms, [N] data models
  • Gold → [N] gold tables, [N] data contracts, [N] golden dataset values

🔜 Next: Run /bs:serve to fire up the MCP server and make this data AI-ready.
   First, @principal-data-architect reviews the zone, then @insight-manager
   designs the MCP server's tools and grounding context.
```

Replace bracketed values with real counts. The "Full Pipeline Summary" should aggregate across ALL zones. Omit lines where count is zero.
