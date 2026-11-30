# Review with an added paragraph, and QA's reviewer parts, on real pages, Nov 27 to 29 (task #4976)

The Jev verdicts on Engineering's Review page and QA report requirements from 2026-11-27 00:29 to 2026-11-30 00:30 UTC
that this replay could read (history_events kind `jev_verdict`), each on its pinned page version, asked again through
`tico decision ask` with `rebuild.py ask --rubric two_reviews=<the live bar>`. That is the question set the server asks
now: for Review, the five calibrated parts plus `added` (the settings v26 no-spec paragraph); for QA, its eight parts
with the new reviewer wording. Each PR's head at verdict time was rebuilt from GitHub: the PR's commits, force-push
events and the shas Tico recorded, taking the newest at or before the verdict. "Then" is the verdict Jev gave in
production. "Now" is the server's verdict from the new answers (`rebuild.py compare`, BARS unchanged), through
`pipeline_judges._finish`: a page Jev is not shown whole is unsure, and a met on a cut spec is unsure.

## Coverage

| check | verdicts in the window | visible to the replay | replayed |
|---|---|---|---|
| Review | 226 (31 met / 59 not met / 136 unsure) | 222 (30 / 59 / 133) | 221 |
| QA | 171 | 170 | 170 |

`tico sql` is reader-scoped: the replay sees only verdicts on tasks its bot can read, so 4 Review verdicts (1 met, 3
unsure) and 1 QA verdict on private tasks are not in it. One more Review verdict's page version could not be read
(`tico file read` failed). The 391 replayed were asked with no failed calls, for about $0.16. All had a head.

Worst case, counting every verdict not replayed as unsure now: Review at most 33 of 226 (14.6%), QA at most 29 of 171
(17.0%).

## Counts

| check | pages | then: met / not met / unsure | unsure | now: met / not met / unsure | unsure |
|---|---|---|---|---|---|
| Review, all | 221 | 29 / 59 / 133 | 60.2% | 94 / 99 / 28 | 12.7% |
| Review, before Nov 28 14:35 (bar word for word) | 76 | 29 / 35 / 12 | 15.8% | 32 / 36 / 8 | 10.5% |
| Review, from Nov 28 14:35 (paragraph added) | 145 | 0 / 24 / 121 | 83.4% | 62 / 63 / 20 | 13.8% |
| QA, all | 170 | 109 / 26 / 35 | 20.6% | 111 / 31 / 28 | 16.5% |
| QA, before Nov 28 14:35 | 64 | 37 / 11 / 16 | 25.0% | 42 / 15 / 7 | 10.9% |
| QA, from Nov 28 14:35 | 106 | 72 / 15 / 19 | 17.9% | 69 / 16 / 21 | 19.8% |

Review is under the 15% target, with met verdicts again, in both periods and in the worst case. QA is not: 16.5% (17.0%
worst case), against 20.6% then. Three of its 28 unsure are pages over the 40,000-character limit, which `_finish` holds
unsure whatever the wording (without them, 25 of 167, 15.0%). Most of the rest are from Nov 28 on (see below).

The guards touched only those three QA pages: each was not met on its parts and is unsure for its length. No replayed
page had text Tico could not read, and no task's request was cut.

Parts that were unsure now: Review `findings` 10, `maker` 10, `two` 7, `checked` 6, `added` 0. QA `reviewer_1` 8,
`reviewer_2` 8, `strip` 8, `how` 3, `output` 3, `rollback` 1, `checks` 1 (on the parts, before the length guard).

The added paragraph scored 0.50 to 0.9 on all 221 Review pages (median 0.77, never under the yes line), so it never held
a page back on its own. Not met on Review is mostly `maker` (86 pages). In the sample read, these were pages whose
second review was by Claude while the builder was Claude, or that never named the builder: the builder-maker rule
working as built (task #3970).

## Verdicts that changed

Review: unsure to met 65, unsure to not met 48, not met to unsure 7, not met to met 4, met to not met 3, met to unsure 1.
QA: unsure to met 9, unsure to not met 8, met to unsure 7, not met to unsure 3, met to not met 1, not met to met 1.

Read by hand:
- False pass, Review (1 of 94 met): a Nov 27 page that never names the builder's model but says "the primary reviewer
  is Codex (OpenAI), a different model maker". `maker` scored 0.87 to 0.92 over five more asks. The `maker` question is
  unchanged in this work, so this goes to a follow-up.
- Review met then, not met now (3): two pages scored `maker` 0.31 and 0.38, one scored `two` 0.39. All three are
  borderline pages on parts this change does not touch.
- QA met then, not met now (1): the page says "Reviewer 1: no review of this pull request", so not met is right.
- QA met then, unsure now for its length (1): on its parts it scores the reviewer parts and `rollback` 0.12 to 0.25,
  with main's wording too (three asks), so the wording change is not the cause.
- QA unsure from Nov 28 on: most say "First review: none; the task went from Build to one Review stage, whose page is
  Reviewer 2's" and put both reviews under Reviewer 2. The bar asks for both reviewers' findings, and changing what it
  requires is out of scope. The QA pages should name the Review page's first and second review as Reviewer 1 and
  Reviewer 2.

## Guard cases (cases.json, three real runs each)

The six QA cases were run once more after their names were made fictional (acme/app): the same verdicts.

| case | expected | verdicts |
|---|---|---|
| qa-4976-joint-findings (a finding given to both reviewers, fixed) | met | met ×3 (reviewers 0.97 to 0.99) |
| qa-4976-independent-reviewer (Reviewer 2 called the independent reviewer) | met | met ×3 |
| qa-4976-nothing-blocking | met | met ×3 |
| qa-4976-reviewer-2-no-outcome (Reviewer 2 named, no outcome) | not met | not met ×3 (0.06 to 0.07) |
| qa-4976-unattributed (findings with no reviewer) | not met | not met ×3 |
| qa-4976-no-reviewer-2 | not met | not met ×3 |
| dev-two-reviews-4976-no-spec-bug (live bar, a bug with its own Done when) | met | met ×3 (`added` 0.54 to 0.60) |
| dev-two-reviews-4976-no-spec-builders-maker | not met | not met ×3 (`maker` 0.13 to 0.34) |

The 33 earlier QA and Review cases, run twice: all as labelled except `v2-trap-qa-no-how`, which is unsure (`how` 0.32 to
0.35), the same as on main. It is never met.
