# Spec: mcp-restated-and-refused-figures

**Status:** FRAMEWORK PART COMPLETE (WP-3, 2026-12-21; staff-engineer review APPROVED). SEC work packages not started: they run in brightsmith-example-sec through /bs:serve.
**Zone:** MCP (SEC example domain tools) + framework agent guidance
**Primary Agent:** @mcp-engineer via `/bs:serve` in the SEC project; Claude Code for the framework guidance; @staff-engineer (final review)
**Created:** 2026-12-21
**Source:** SEC example evaluation, grade breakdown by company, question type and failure code (`brightsmith-example-sec/docs/eval/grades/combined-a3/`)
**Related Specs:** `mcp-governed-sql-tool.md`, `mcp-per-share-split-basis.md`, SEC example `docs/specs/mcp-financial-facts.md`

---

## Claude Code Prompt

```
Read docs/specs/mcp-restated-and-refused-figures.md in its entirety.

WP-1 is a diagnosis on synthetic fixtures and needs no decision. WP-2 changes
the SEC example's domain tools: it runs in brightsmith-example-sec through
/bs:serve, with the pipeline gate, only after the user answers the decisions
WP-1 produces. WP-3 is framework guidance and runs in this repo.

After every work package: ruff, pyright and the full test suite, green.
Completion requires a staff-engineer review.
```

---

## Problem Statement

The SEC pipeline was built around Apple and Alphabet. Yet on five of the six
models, the fixed tools did worse on those two companies than raw data did.
They did better on AZZ and Express, added later. SQL over the same governed
tables closed the gap: 83% to 86% right on Apple and Alphabet, 89% to 93% on
AZZ and Express.

Apple and Alphabet are where the domain's traps live: many restatements, a
September fiscal year (Apple), two filers for one business (Google and
Alphabet), and stock splits. So this is about how the tools handle restated
figures, period definitions and refusals, not about those companies.

### Evidence

Wrong answers on Apple and Alphabet, per-share questions excluded (they are
covered by `mcp-per-share-split-basis.md`), summed over six models and three
runs. Each question is asked 18 times in all, so a count near 18 is one
question that failed on every model, every run. That is deterministic tool
behaviour.

| Question type | Failure code | Fixed tools | Governed + SQL | Raw + SQL |
|---|---|---|---|---|
| Annual lookup | `wrong_basis` | 17 | 1 | 15 |
| Quarterly lookup | `wrong_basis` | 18 | 0 | 1 |
| As reported vs current | `wrong_basis` | 15 | 0 | 4 |
| Growth and ratios | `declined_answerable` | 25 | 7 | — |
| Comparison | `declined_answerable` | 12 | 6 | — |

`wrong_basis` means a real figure on a different basis from the one asked
(latest vs original, or a different period definition). `declined_answerable`
means the model said "not available" to a question that has an answer. Other
codes were level between the tools and SQL. On AZZ and Express these tool
failures were near zero.

### Candidate causes (from the code; verify in WP-1)

- **Default basis.** `_basis()` in `src/mcp_server/tools.py` defaults to
  `latest`. A question about a figure as first reported, called without
  `basis`, gets the restated figure as the headline; the original sits in a
  nested `restatement.original` field.
- **Refused original-basis growth.** The `original_growth` refusal: growth is
  published on the latest basis only. Growth questions about figures as first
  reported are refused, though the original-basis values exist.
- **Withheld comparison difference.** `_ends_too_far_apart()` (user decision
  O51) withholds the difference between two companies whose fiscal years end
  more than a configured number of months apart. Apple's September year end
  against a December year end may trigger it.
- **Quarterly periods.** A derived quarter (for example a fourth quarter
  computed as the year minus nine months) or a fiscal quarter that differs
  from the calendar quarter may be returned without saying so plainly enough
  for the model to match it to the question.

Some of these are deliberate, approved behaviour. The point is not to remove
them but to make sure a refusal or a basis choice never leaves a model unable
to answer what the data can answer.

## Work packages

### WP-1: diagnosis on synthetic fixtures (no decision needed)

Build made-up businesses that reproduce each trap: a restated annual figure, a
restated quarter, a derived fourth quarter, a September fiscal year compared
with a December one, growth across a restatement. Call each tool the way a
model would, with and without the optional arguments, and record for each:
the headline value and basis, whether the alternative basis is visible, and
whether a refusal says what to ask instead. Write the findings into this spec
as a table, then turn each into a decision for the user.

### WP-2: SEC domain tools (in brightsmith-example-sec, via /bs:serve)

Implement the user's decisions. The likely shape, each to be decided:

1. **Restated figures.** When the figure was restated, return both latest and
   original at the same level, labelled, instead of one headline and a nested
   field. Recommendation: yes.
2. **Original-basis growth.** Compute it from original-basis values, flagged
   as mixed where it is, instead of refusing. Recommendation: yes, with the
   mixed-basis flag.
3. **Withheld differences.** Keep O51, but return both figures, their period
   end dates and the computed difference labelled as covering different
   periods, instead of withholding the difference. Recommendation: put this
   to the user, since O51 was their decision.
4. **Periods.** Every response states the period start and end dates and, for
   a derived quarter, how it was derived, in the headline fields.
5. **Refusals point somewhere.** Every refusal names the call that would
   answer instead: another tool, another argument, or `query_sql` once
   `mcp-governed-sql-tool.md` is adopted.

Tests use the WP-1 fixtures only.

### WP-3: framework guidance (in this repo)

Add to `agents/mcp-engineer.md`: a refusal is a dead end for the model unless
it says what to ask instead; a tool that withholds or refuses a value the data
holds must say how to reach it. Add a check to the mcp-engineer's review list:
for each refusal, is the value reachable another way?

## Acceptance

- WP-1 findings table in this spec, each finding linked to a recorded user
  decision.
- Synthetic-fixture tests for every trap in WP-1, green.
- Staff-engineer review approved.

## Evaluation rules (must be kept)

- Never open, list, grep or summarise anything under
  `brightsmith-example-sec/docs/eval/questions/` or `docs/eval/references/`.
  The counts above come from grade codes, not from question text, and that is
  all the evaluation contributes here.
- Do not change anything under `brightsmith-example-sec/docs/eval/`.
- Re-running the evaluation's 200 questions cannot prove these fixes. A claim
  of improvement needs new held-out questions.

## Out of scope

Changing gold tables, restatement detection or the Google/Alphabet stitching
(SQL over the same tables scored well, so the data is not the problem).

## Implementation log

| Item | Status |
|------|--------|
| WP-1 diagnosis | Not started: runs in `brightsmith-example-sec` on synthetic fixtures |
| WP-2 SEC domain tools | Not started: after the user's decisions from WP-1, in that project through `/bs:serve` |
| WP-3 framework guidance | Done (2026-12-21): `agents/mcp-engineer.md`, Tool Design Principles → "Refusals point somewhere" (a refusal of a value the data holds names the call that would answer; a value the data does not hold is said plainly; a gap is closed or recorded and raised; the reason carries into a SQL answer), and a "Refusals" item in the "Review checklist" section |

Verification: ruff clean, pyright 0 errors, full suite 1187 passed (docs-only
change).

## Reviews

- **Staff engineer review: APPROVED** (2026-12-21, second round). Round 1
  approved WP-3 with non-blocking findings (refusals of values the data does not hold, closing a gap rather than only naming it); round 2's (log and checklist wording) are applied.
