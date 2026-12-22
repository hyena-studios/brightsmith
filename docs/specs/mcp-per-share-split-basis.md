# Spec: mcp-per-share-split-basis

**Status:** FRAMEWORK PART COMPLETE (WP-2, 2026-12-21; staff-engineer review APPROVED). SEC work packages not started: they run in brightsmith-example-sec through /bs:serve.
**Zone:** MCP (SEC example domain tools) + framework agent guidance
**Primary Agent:** @mcp-engineer via `/bs:serve` in the SEC project; Claude Code for the framework guidance; @staff-engineer (final review)
**Created:** 2026-12-21
**Source:** SEC example evaluation, grade breakdown by question type and failure code (`brightsmith-example-sec/docs/eval/analysis/results-a3.json`, grades in `docs/eval/grades/combined-a3/`)
**Related Specs:** `mcp-governed-sql-tool.md`, SEC example `docs/specs/mcp-financial-facts.md`

---

## Claude Code Prompt

```
Read docs/specs/mcp-per-share-split-basis.md in its entirety.

WP-1 changes the SEC example's domain tools. It runs in brightsmith-example-sec
through /bs:serve, one spec at a time, with the pipeline gate:
  uv run python -m brightsmith.infra.pipeline_gate check <spec> <step>
and only after the user answers the decisions below. WP-2 is framework
guidance and runs in this repo.

After every work package: ruff, pyright and the full test suite, green.
Completion requires a staff-engineer review.
```

---

## Problem Statement

Per-share questions across stock splits were the fixed tools' worst category.
On every model, the fixed tools got 16.7% to 20% of them right. SQL over the
same governed tables got 33% to 60% on five of six models, and raw data with
SQL beat the tools on four of six.

| Model | Raw + SQL | Fixed tools | Governed + SQL |
|---|---|---|---|
| Haiku | 20.0 | 16.7 | 33.3 |
| Sonnet | 53.3 | 20.0 | 46.7 |
| Opus | 63.3 | 20.0 | 53.3 |
| GPT-6 Luna | 10.0 | 20.0 | 16.7 |
| GPT-6.2 Sol | 53.3 | 20.0 | 56.7 |
| GPT-6.2 Astra | 50.0 | 20.0 | 60.0 |

The failure is not missing data: the same tables answered well through SQL.
The grade codes show what went wrong. On Apple and Alphabet (the two companies
that split their stock), the fixed tools' per-share wrong answers were mostly
`wrong_basis`: 92, against 43 with SQL over the same tables and 40 on raw
data. `wrong_basis` means the answer gave a real figure, but on a different
basis from the one asked for. The tools' scores are flat at 20% on five
models: that is the behaviour of the tool, not of the model.

### Likely cause (verify before changing anything)

In `src/mcp_server/tools.py`, `_headline()` always returns the split-adjusted
value as the headline for a per-share unit whenever a split factor applies. It
does this for both bases: an "original" (as first reported) per-share figure
is also headlined split-adjusted, with the as-filed value only as a side
field. `domain/mcp/answering.yaml` repeats the rule ("Per-share figures are
split-adjusted ... with the as-filed figure and the split factor beside
them"). A question about the figure as the company reported it at the time
gets a figure adjusted for later splits as the headline, and models report
the headline. Series and growth tools also use split-adjusted values only.

Confirm or reject this with synthetic fixtures (a made-up business with a
made-up split) before designing the fix. Do not use the evaluation's
questions.

## Decisions for the user (REQUIRE_HUMAN_APPROVAL)

Record each answer in the SEC project's `governance/audit-trail/`.

1. **Per-share basis argument.** Add an explicit `per_share_basis` argument
   (`split_adjusted` | `as_filed`) to the tools that return per-share values,
   and headline the one requested? Recommendation: yes.
2. **Default.** When the caller does not say: split-adjusted for comparisons
   across years and series, as filed for a single original-basis figure?
   Or one default everywhere? Recommendation: the first, and always say which
   one in the response.
3. **Both by default for a single figure.** Return both values with equal
   prominence and labels (`split_adjusted`, `as_filed`) rather than one
   headline and a side field? Recommendation: yes for single facts, since the
   cost is small and it removes the guess.

## Work packages

### WP-1: SEC domain tools (in brightsmith-example-sec, via /bs:serve)

- Implement the decisions above in `get_financial_fact`,
  `get_financial_series`, `compare_businesses` and `get_growth` (and any other
  tool that returns a per-share unit).
- Every per-share response names its basis in a field and in the notice text,
  and lists the splits between the period and today (date and factor).
- A series is on one per-share basis throughout; mixing is refused with a
  notice that says which call to make instead.
- Update `domain/mcp/answering.yaml` wording to match, and the server's tests,
  with synthetic fixtures: a split between two years; two splits; an
  original-basis figure filed before a split; a restated per-share figure.

### WP-2: framework guidance (in this repo)

Add to `agents/mcp-engineer.md`, under Tool Design Principles: when a value
has more than one legitimate basis (split-adjusted vs as filed, latest vs
original, fiscal vs calendar), the tool takes the basis as an argument, says
which basis it returned, and never silently picks one as the headline. Add a
check to the mcp-engineer's review list.

## Acceptance

- Synthetic-fixture tests cover every case listed in WP-1.
- For a per-share figure with a split, a caller can get the as-filed value as
  the headline, and every response states its basis.
- Staff-engineer review approved.

## Evaluation rules (must be kept)

- Never open, list, grep or summarise anything under
  `brightsmith-example-sec/docs/eval/questions/` or `docs/eval/references/`.
- Do not change anything under `brightsmith-example-sec/docs/eval/`.
- Re-running the evaluation's 200 questions cannot prove this fix: the fix was
  designed from their results. A claim of improvement needs new held-out
  questions written by someone who has not seen the fix.

## Out of scope

Changing gold tables or split factors (the data was right: SQL over it scored
well); per-share figures for dividends or other per-share concepts not served
today.

## Implementation log

| Item | Status |
|------|--------|
| WP-1 SEC domain tools | Not started: runs in `brightsmith-example-sec` through `/bs:serve`, after the user answers decisions 1-3 there |
| WP-2 framework guidance | Done (2026-12-21): `agents/mcp-engineer.md`, Tool Design Principles → "Values with more than one basis" (basis as an argument, every response names its basis, no basis silently made the headline, a documented default that says how to get the other basis, mixed answers labelled rather than refused), and a "Basis" item in the new "Review checklist" section |

No SEC decisions were taken here: decisions 1-3 are about the SEC tools and
are asked in that project. The guidance deliberately does not say whether a
mixed-basis comparison is refused or answered; it says to label and flag a
mixed answer, and to refuse only when the result would be meaningless. The SEC
calls (this spec's WP-1, and decisions 2 and 3 of
`mcp-restated-and-refused-figures.md` WP-2) stay with the user. Staff-engineer
review 1 (2026-12-21) asked for this change; an earlier draft refused
mixed-basis comparisons outright. Verification: ruff clean, pyright 0 errors, full
suite 1187 passed (docs-only change).

## Reviews

- **Staff engineer review: APPROVED** (2026-12-21, second round). Round 1
  requested one blocking change: an earlier draft refused mixed-basis series and comparisons, which went beyond WP-2 and pre-empted the user's open decisions in `mcp-restated-and-refused-figures.md`; replaced with labelling mixed answers. Its non-blocking findings (default documented in the schema, non-finance examples) and round 2's (checklist and log wording) are applied.
