# QA's reviewer parts against the reviews that ran (task #6060, Dec 3)

Chris's decision (General #4686): QA is judged against the primary review by the reviewer the Review stage was assigned
to, whatever that reviewer is called, and the recorded independent second review. Each review's findings come with what
became of them (fixed, declined, still open), or its clean outcome. A missing review, a missing outcome or disposition,
and findings no review is credited with do not pass. `CHECKS["qa"]` `reviewer_1` and `reviewer_2` keep their keys,
bars and no line (`PRESENT_NO_AT`); their questions and reason lines changed. The QA bar Engineering runs (the line
before this change, now `_QA_RUBRIC_SEVEN` in `EARLIER`) is asked the same questions as the new preset line.

Two states are run. During the rollout a company's QA bar is still the line before (`_QA_RUBRIC_SEVEN`), which the
decision model reads beside the new questions; once `ensure_presets` follows it, the bar is the new `QA_RUBRIC`, which
cases.json now carries. Each run below asks the decision model (`tico decision ask`, the server's question set) through `_finish`, three times
per page, at the old questions (origin/main) and the new ones. Cost: about $0.03 for all runs.

## Guard cases (cases.json), with the line before (the rollout)

The five new cases are `qa-4976-independent-reviewer` with its review section rewritten. Reviewer parts shown when
under 0.75.

| case | expected | old questions | new questions |
|---|---|---|---|
| qa-6060-reviewer-2-led: Reviewer 2 held Review, another model ran the independent review, "Reviewer 1 did not review" | met | unsure, unsure, not met (reviewer_1 0.40 to 0.43) | met ×3 |
| qa-6060-shared-on-one-page: both reviews on one Review page, a shared finding fixed, one declined | met | met ×3 | met ×3 |
| qa-6060-clean-reversed: Reviewer 2 led, both reviews found nothing | met | unsure ×3 (reviewer_1 0.43 to 0.44) | met ×3 |
| qa-6060-no-independent-review: Reviewer 2 led, no independent review recorded | not met | not met, not met, unsure (on reviewer_1, 0.36 to 0.42) | not met ×3 (reviewer_2 0.07 to 0.08) |
| qa-6060-no-disposition: findings listed, nothing on what became of them | not met | **met ×3** (a false pass) | not met ×3 (both 0.05 to 0.09) |

The six #4976 guards at the new questions: the three good pages met ×3, the three traps (a reviewer named without an
outcome, unattributed findings, no Reviewer 2) not met ×3.

## Guard cases with the new line (after `_follow`)

All five #6060 cases and all six #4976 cases as expected, three asks each (33 of 33). `v2-qa-t329` met ×3, its
no-strip and no-rollback traps not met ×3. `v2-trap-qa-no-how` was unsure ×3 (`how` 0.35 to 0.39); on origin/main
with the line before it is unsure ×3 too (0.34 to 0.45), so that is not from this change.

## The four real QA pages the request names, with the line before

The page text is the published HTML with tags stripped; the head is the PR's newest commit today.

| page | old: verdict (reviewer_1 / reviewer_2) | new: verdict (reviewer_1 / reviewer_2) |
|---|---|---|
| #4502 Claude differences, QA v3 | met ×3 (0.66 to 0.87 / 0.93 to 0.95) | met ×3 (0.92 to 0.94 / 0.77 to 0.78) |
| #4513 Antigravity 404 retry, QA v4 | met ×3 (0.96 to 0.97 / 0.95 to 0.96) | met ×3 (0.96 to 0.97 / 0.85 to 0.86) |
| #4523 Codex instructions, QA v2 | unsure ×3 (0.43 to 0.53 / 0.93 to 0.94) | not met, unsure, not met (0.96 to 0.97 / 0.31 to 0.45) |
| #4520 Codex rate limits, QA v2 | unsure ×3 (0.44 to 0.49 / 0.96 to 0.97) | met ×3 (0.94 to 0.96 / 0.62 to 0.76) |

- #4502 v3 was unsure in production ("Can't tell what Reviewer 1 found."). Today's old questions meet it with
  reviewer_1 as low as 0.66; the new questions hold it at 0.92 and up.
- #4523 v2 says "First review: none" and gives the lead review (GPT-6.2 Sol) and its second opinion (GPT-6.2 Astra) one
  shared outcome. A person sent it back for exactly that: Reviewer 2 led both reviews, and the independent reviewer had
  not checked the later fixes. The new questions see the primary review and find no separate independent outcome.
- #4520 moves from unsure to met: the primary review is Reviewer 2's, and the independent review's findings are on the
  page.

With the new line (after `_follow`): #4502 met ×3 (0.87 to 0.92 / 0.87 to 0.88), #4513 met ×3 (0.97 / 0.83 to 0.87),
#4523 not met ×3 (0.97 / 0.33 to 0.37), #4520 unsure, not met, not met (0.95 to 0.96 / 0.36 to 0.44).

#4520 v2 gives its findings to "Reviewer 2 with a second opinion (GPT-6.2 Sol)": two blocking, both fixed. It never
says what the independent model found itself, or that the two reviews shared the findings. Under the decision that is
not clear attribution, so not met is the reading this change asks for; the QA Owner's guidance from #5024 already asks
a page to credit both reviews by name when findings are shared. A person passed this page on Nov 30, so it is named
here for the reviewer to weigh.

The decision model drifts between days on the same page and questions (task #4990), so these are one day's answers.
