---
description: Run the Bronze zone pipeline — extract raw data from source. Use when ready to ingest data from a domain source.
argument-hint: "<spec-name>"
allowed-tools: Read, Write, Edit, Bash, Glob, Grep, Agent
---

Run the Bronze zone (data ingestion) for spec "$ARGUMENTS".

This is the "mining" step — extracting raw ore from the source.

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
2. Verify the spec targets the Bronze zone
3. Initialize pipeline gate: `python3 -m brightsmith.infra.pipeline_gate init "$ARGUMENTS" --zone bronze`
4. Execute the Bronze zone pipeline from CLAUDE.md:

   For each agent step:
   a. Gate check: `python3 -m brightsmith.infra.pipeline_gate check "$ARGUMENTS" <step-name>`
   b. Dispatch: `Agent(description: "<task>", subagent_type: "bs:<agent-name>", prompt: "<full context>")`, except at `primary-agent`, which you do yourself
   c. Register: `python3 -m brightsmith.infra.pipeline_gate complete "$ARGUMENTS" <step-name> --output <path>`

   Pipeline order:
   - `bs:governance-reviewer` (pre) → **@primary-agent (you, not dispatched)** → `bs:data-analyst` (EDA) → `bs:domain-context` → `bs:dq-rule-writer` → `bs:dq-engineer` → `bs:chaos-monkey` → `bs:lineage-tracker` → `bs:cde-tagger` → `bs:doc-generator` → `bs:governance-reviewer` (post) → `bs:staff-engineer`

   Conditionally skippable (with justification via pipeline gate skip):
   - `bs:entity-resolver`, `bs:pii-scanner`, `bs:temporal-modeler`, `bs:adversarial-auditor`

5. Report final status: `python3 -m brightsmith.infra.pipeline_gate validate "$ARGUMENTS"`

## 🎉 Zone Celebration (after pipeline validates)

After the pipeline gate validates successfully, gather real stats and print a celebration summary. Use Bash/Glob/Grep to count actual artifacts, then output this to the user:

```
⛏️🔥 BRONZE ZONE FORGED — "$ARGUMENTS" ⛏️🔥

Congratulations! You've mined raw ore from the source and forged it into bronze.

📊 Tables: [count bronze.* tables in Iceberg catalog]
📏 Rows: [total row count across bronze tables]
🔍 DQ Rules: [count rules in governance/dq-rules/ for this spec] across [count unique dimensions] dimensions
🛡️ Chaos Monkey: [X] hardening cycles survived
📖 Domain Context: governance/domain-context.md
🧬 Lineage Events: [count in governance/lineage/]
🏷️ CDE Flags: [count columns with is_cde=true across governance/data-contracts/]

📋 Artifacts Created:
  • Spec: docs/specs/$ARGUMENTS.md
  • EDA Report: governance/eda/[filename]
  • Domain Context: governance/domain-context.md
  • DQ Rules: governance/dq-rules/[filename]
  • DQ Scorecard: governance/dq-scorecards/[filename]
  • Chaos Manifest: governance/chaos-manifests/[filename]
  • Lineage: governance/lineage/[filename]
  • Data Dictionary: governance/data-dictionary.json
  • Pipeline Checklist: governance/audit-trail/$ARGUMENTS-pipeline-checklist.md
  • Staff Engineer Review: governance/reviews/[filename]

🔜 Next: Run /bs:smelt to refine this raw ore into clean silver.
   First, @principal-data-architect will review the zone architecture.
```

Replace bracketed values with real counts from the filesystem. If a count is zero or a file doesn't exist, omit that line rather than showing zeros. Make the links clickable file paths.
