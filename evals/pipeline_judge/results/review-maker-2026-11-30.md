# Review's maker part asks for both model names, on real pages, Nov 27 to 29 (task #4990)

This is the same window and the same method as `review-qa-added-paragraph-2026-11-30.md` (#4976). It covers the Jev verdicts
on Engineering's Review page requirement from 2026-11-27 00:29 to 2026-11-30 00:30 UTC (`history_events` kind `jev_verdict`).
Each verdict was asked again on its pinned page version with `rebuild.py ask --rubric two_reviews=<the live bar>`, where the live bar
is the calibrated Review rubric plus the settings v26 no-spec paragraph. Each verdict's head was the PR's newest
`pull_request` Actions run at or before the verdict. "Base" is the question set from #4976. "New" is this change: the
maker part asks for the builder's model and the second review's model by name, and that part has a yes line of 0.6. Both
are scored by the server path (`rebuild.py compare`, `pipeline_judges._finish`).

## Coverage

| | Review verdicts |
|---|---|
| in the window | 226 |
| visible to this replay's bot (`tico sql` is reader-scoped) | 219 (30 met / 58 not met / 131 unsure) |
| replayed | 218 (one page version could not be read) |

#4976's replay saw 222 of these 226 because its bot could read more tasks. Every replayed verdict had a head and an
answer, with no failed calls. A full pass cost about $0.08.

## Counts

| question set | met | not met | unsure | unsure % |
|---|---|---|---|---|
| Jev then | 29 | 58 | 131 | 60% |
| base (#4976) | 96 | 100 | 22 | 10.1% |
| new wording, yes line 0.5 | 95 | 104 | 19 | 8.7% |
| new wording, yes line 0.6 (this change) | 90 | 104 | 24 | 11.0% |

## False passes for maker

The base set passed **9** pages whose maker part is false. #4976 found 1 by reading a sample. That page is a tenth: its maker part
scored 0.9 on the base set, but in this run it failed on another part. All 9 are not met with the new set, and every one fails on maker:

- 6 never name the builder's model. They say a reviewer is "a different model maker" from another reviewer, or they give
  models only for reviews.
  The page #4976 found scores maker 0.04 to 0.21 on the new set.
- 2 name the builder only by its maker, or name a builder from the same maker as the second review.
- 1 gives the builder only as Claude Code and has a Claude second review.

The new set passes 90 pages. All of them were among the 95 met at yes line 0.5, and those 95 were read by hand against
the page text. None is a false pass for maker. Three are borderline but correct: they name a model only by its family
("Claude", or "Codex" for the second review), and their makers do differ.

One real same-maker page (a Claude builder with a Claude second opinion) scored maker 0.29 to 0.55 across repeated asks.
The scores for pages whose second review is by the builder's maker reached 0.55. Good pages that name both models scored
0.51 and up. So 0.5 still let such a page pass sometimes. At 0.6 it is never met. In exchange, 5 good pages that scored maker
0.51 to 0.59 move from met to unsure, which a person then sees. The other changes from base to new are noise on other
parts that comes with asking again (met to unsure on `checked`, `two` or `findings`, and back).

## Guard cases

These are four new cases in `cases.json`. Each is a synthetic page with real model names, and each was asked three times
through the server path. "Old" is #4976's code.

| case | expected | old | new |
|---|---|---|---|
| maker claimed between reviewers, no builder model | not met | met, unsure, met (maker 0.54 to 0.74) | not met ×3 (maker 0.04 to 0.05) |
| models given only for reviews | not met | met twice in three | not met ×3 (maker 0.04) |
| second review by the builder's maker, first by another | not met | met once in three | unsure, not met, unsure (maker 0.37 to 0.51) |
| named builder and second review, different makers | met | met | met ×3 |

The seven earlier Review cases were also asked three times with the new set, and all came back as labelled.

## Not checked

- The 7 Review verdicts in the window this bot cannot read, and the 1 page version that could not be read.
- The QA requirement's own maker wording: this change touches only the Review check.
- The small decision model is noisy near a part's line. Each guard was asked three times, not more.
