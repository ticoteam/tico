---
name: write-review-report
description: Write a visual, interactive, scannable review or QA report as a single Tico HTML page using build-the-page. Leads with a compact status bar, four verdict tiles, Problem & Solution, a clickable change map synced to real diff/code peeks, visual-first proof, up to three skeptical "questions to try to break this", and a collapsed audit trail with 100% coverage by lens (explicit Uncategorized = 0). Reads optional .tico/review.md guidance from the repository root first. Use when presenting a PR, QA round, migration, design change, or campaign for human review or OK.
metadata:
  function: engineering
  roles: [feature-owner, builder, qa-owner]
  actions: [read, draft]
  review: none
---
# Write a review report

The reader should understand the change, trust the proof, and spot the riskiest caveat in **30 seconds**, without
opening the app or reading the whole diff. Built on `build-the-page` (`templates/qa.html` or `templates/review.html`)
using pure HTML + CSS (zero scripts) and Tico's theme tokens.

## Step 0: Check `.tico/review.md`

If the repository has `.tico/review.md`, read it first. It overrides the default template with plain Markdown:
- Who the reviewer is (and what domain terms to keep or skip).
- Mandatory visuals for specific paths (for example: migrations show before/after rows; billing paths show a flow).
- Noise or generated file globs to fold into one `Generated` lens.
- Always-check risks (permissions, deploy/rollback order, public APIs, stored data).

Keep `.tico/review.md` short and separate from `AGENTS.md`.

## Choose a mode

- **Quick** (small change: under ~100 lines or 1–2 checks): single vertical page, omit the interactive change map if a
  single 3-box diagram or 1 screenshot says everything.
- **Walkthrough** (larger or multi-file change): use the clickable 3–4 step **Change map** (`<input type="radio" class="ui-tab">`
  outside any `<form>`) where each box opens a real **code peek** (≤15 lines from the diff, 1 caption, 1 pinned line)
  and links to the proof rows that test it.

## Above the fold (open)

1. **Status pill bar:** verdict, PR/task ref, 7-char SHA, round number, and delta since the previous round
   (`Δ vs R1: what changed, same/new head`). No multi-bullet lead box.
2. **Title + one-sentence summary (`<p class="desc">`):** ≤40 words, starting `This is ...`. State the result, counts,
   and whether a person has any check to run.
3. **Verdict (4 tiles):** checks passed (count stand-ins apart), CI/checks at head, **diff coverage**
   (`N / N files · 0 uncategorized`), and risk/caveats.
4. **Problem & Solution:** two compact side-by-side cards, 1–2 plain lines each, with inline source chips
   (`[spec v2]`, `[run]`, `[PR #n]`).
5. **Change map & code peek** (Walkthrough mode): 1 visual, 3–4 clickable steps synced to real diff lines and pinned
   callouts. Every changed node must link to real code or an artifact.
6. **Proof (show, don't tell):**
   - UI changes: before/after screenshots with red numbered arrows (390 px and 1280 px), plus inline video via
     `<tico-files task="<id>" kind="video"></tico-files>` when recorded.
   - Non-UI changes: crisp Before vs. After comparison table (including a control row on the old build when possible),
     plus ≤10 lines of real output on the face (longer logs folded in `<details>`).
   - "Looks good" is never proof. A claim with no proof is `not checked` (with the reason).
7. **3 questions to try to break this:** surface the 1–3 spookiest edge cases, stand-ins, spec-vs-work drift notes, or
   deploy/rollback caveats (pulling in any `Check before merging` notes from the code review so the reviewer never has
   to open two pages). Each card has a status pill (`Open`, `Answered`, or `Not checked`), the question, and a 1-line
   cited answer.
8. **For you** (only when a person has a real action): one compact card with `Do this`, `Right looks like`, and
   `Bug if skipped`. Never ask a person to test what a bot could run.

## Below the fold (collapsed `<details class="fold">`)

Keep 100% of the audit trail here:
- **Checks and results:** one row per acceptance criterion plus added checks, each with exact status (`pass`,
  `pass (stand-in)`, `fail`, or `not checked`) and a proof link.
- **Coverage by lens:** group every changed file by behavior (plus `Tests` and `Generated`), link each lens to its
  proof rows, and include an explicit **`Uncategorized`** row. Aim for `0 uncategorized`; if non-zero, explain why.
- **Risk & rollback:** separate `<h3>Risk</h3>` and `<h3>Rollback</h3>`, explicitly stating `Stored data:`.
- **Findings, Where it ran & Reviews, Not checked, Evidence manifest, Context & Rounds.**

## Non-negotiable invariants

- Every map node links to underlying code or a real artifact.
- Every claim about a requirement, decision, or drift links to its source (spec, prompt, PR comment, or run ID).
- Never blend mocked/stubbed passes into real passes; label them `pass (stand-in)`.
- Run `page.py build` and `page.py check --kind qa` (or `review`) before publishing, then `page.py render` and inspect.
