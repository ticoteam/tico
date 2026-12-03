# Review asks for both model names, and the second review's maker against the builder's, Nov 27 to 29 (task #4990)

This replay uses the same window and method as `review-qa-added-paragraph-2026-11-30.md` (#4976). It takes the Jev
verdicts on Engineering's Review page requirement from 2026-11-27 00:29 to 2026-11-30 00:30 UTC (`history_events` kind
`jev_verdict`) and asks each one again on its pinned page version with `rebuild.py ask --rubric two_reviews=<the live
bar>`. The live bar is the calibrated Review rubric plus the settings v26 no-spec paragraph. Each verdict's head is the
PR's newest `pull_request` Actions run at or before the verdict. Every question set is scored by the server path
(`rebuild.py compare`, `pipeline_judges._finish`). There are three question sets:

- **Base:** #4976's questions.
- **First head:** the PR's first head. The maker question asks for the builder's model and the second review's model by
  name, and maker is yes only at 0.6.
- **This head:** after Review 1. A new `names` part asks for both models by model name, and a family alone (Claude,
  GPT, Codex), a maker or a tool does not count. Maker stays as at the first head.

## Coverage

| | Review verdicts |
|---|---|
| in the window | 226 |
| visible to this replay's bot (`tico sql` is reader-scoped) | 219 (30 met / 58 not met / 131 unsure) |
| replayed | 218 (one page version could not be read) |

#4976's replay saw 222 of these 226 because its bot could read more tasks. Every replayed verdict had a head and an
answer, with no failed calls. A full pass at this head cost about $0.09.

## Counts

| question set | met | not met | unsure | unsure % |
|---|---|---|---|---|
| Jev then | 29 | 58 | 131 | 60% |
| base (#4976) | 96 | 100 | 22 | 10.1% |
| first head, maker yes line 0.5 | 95 | 104 | 19 | 8.7% |
| first head, maker yes line 0.6 | 90 | 104 | 24 | 11.0% |
| this head (names part added) | 87 | 108 | 23 | 10.6% |

## False passes for maker

The base set passed **9** pages whose maker part is false. #4976 found 1 by reading a sample. That page is a tenth:
its maker part scored 0.9 on the base set, but in this run it failed on another part. All 9 are not met at both heads,
and each fails on maker:

- 6 never name the builder's model. They say a reviewer is "a different model maker" from another reviewer, or they
  give models only for reviews. The page #4976 found scores maker 0.04 to 0.21 now.
- 2 name the builder only by its maker, or name a builder from the same maker as the second review.
- 1 gives the builder only as Claude Code and has a Claude second review.

## Family and tool names (Review 1)

The first head still passed 3 pages that name a model only by its family: a builder given as "Claude", or a second review
given as "Codex" or "OpenAI Codex". Their makers differ, but no particular model is named. At this head, all 3 are not
met on the `names` part (0.14 to 0.22). A fourth page of the same kind, unsure at the first head, is now not met (0.09).

Before the split, the family and tool definition was tried inside the maker question. Those pages still scored up to 0.71
there, because maker compares makers and a family has one. Asked as a separate question, they score 0.04 to 0.33 and
pages that name both models score 0.43 and up.

Going from the first head to this head, met moves to not met only for those 3 pages. The other moves are noise on other
parts (`two`, `checked`, `findings`) that comes with asking again.

## Second review against the builder, not against the first review

An Agent Ops replay of a Finance Review page found the base wording comparing the two reviewers' makers. Two OpenAI
reviews of an Anthropic build scored 0.04. A Claude second review of a Claude build, beside an OpenAI primary, scored
0.84 to 0.96. The maker question at both heads compares only the second review with the builder. The guards below cover
these cases:

- an OpenAI primary and second review of an Anthropic build, with an Anthropic supplementary check, is met;
- a second review by the builder's maker is not met;
- an unnamed builder is not met.

## Audit of what passes

At this head, all 87 met pages were read for the builder's and the second review's lines. Each names both models by
model name (Claude Opus 5.5, GPT-6 Luna, GPT-6.2 Sol, GPT-6.1 Terra, GPT-6 Codex), and the second review's maker differs
from the builder's. No page is a false pass for names or maker. Some pages list more than two reviews: one by the
builder's maker "that does not count", or a first review by the builder's maker. On those, the second review the page
gives as independent is by another maker.

Maker is yes only at 0.6. Real same-maker pages scored up to 0.55, and good pages that name both models scored 0.51 and
up, so 0.6 trades about 5 good pages to unsure, where a person sees them, for never passing a same-maker page.

## Guard cases

These are synthetic pages with real model names in `cases.json`. Each was asked three times through the server path.
"Base" is #4976's code.

| case | expected | base | first head | this head |
|---|---|---|---|---|
| maker claimed between reviewers, no builder model | not met | met, unsure, met | not met ×3 | not met ×3 |
| models given only for reviews | not met | met twice in three | not met ×3 | not met ×3 |
| second review by the builder's maker, first by another | not met | met once in three | unsure, not met, unsure | not met ×3 |
| second review named only by family ("OpenAI GPT") | not met | | met ×3 | not met ×3 |
| second review named only by tool ("Codex CLI") | not met | | met ×3 | not met ×3 |
| builder named only by family ("Claude") | not met | | met ×3 | not met ×3 |
| named builder and second review, different makers | met | met | met ×3 | met ×3 |
| OpenAI primary and second, Anthropic builder, Anthropic supplement | met | | met ×3 | met ×3 |

The seven earlier Review cases came back as labelled, three times each, at this head.

## Not checked

- The 7 Review verdicts in the window this bot cannot read, and the 1 page version that could not be read.
- The Agent Ops trace and its Finance page itself: neither task is readable by this bot. Its cases are rebuilt as guards
  from the description.
- The QA requirement's own reviewer wording: this change touches only the Review check.
- Verdicts already stored: a page version judged before this change keeps its verdict (`page_verdicts` keys on the
  rubric text, not on the server's questions). This is unchanged from #4976 and earlier judge changes.
- The small decision model is noisy near a part's line. Each guard was asked three times, not more.
