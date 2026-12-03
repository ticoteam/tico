# Review maker compared in code, Nov 27 to 29 (task #5996)

The Review check's `maker` part is now decided in code (`backend/review_makers.py`, used by `pipeline_judges._finish`)
whenever the page names one maker for the builder and one for the second review. When the page names no builder model, no
second-review model, more than one maker for either, or a second review at a commit other than the head, the model's
`maker` answer is held at 0.5. That is under the 0.6 yes line, so a person decides. The questions Jev is asked do not
change.

## Method

The replay is the #4990 window and pinned pages (`review-maker-2026-11-30.md`): 218 Review verdicts from 2026-11-27 00:29
to 2026-11-30 00:30 UTC. Each was asked at #4990's QA head (236b332) with the live Review bar and the no-spec paragraph.
The same stored answers were scored again at this head by `rebuild.py compare` (the server's `_finish`), so no new model
call was made and the only difference is the code. The 15 Review guard cases were asked again through
`tico decision ask` three times each at this head, for $0.015 in total.

## Coverage

| what the page names | pages | met at this head |
|---|---|---|
| one builder maker and a different second-review maker | 110 | 95 |
| the same maker for both | 13 | 0 |
| no builder or second-review model by name | 88 | 0 |
| more than one maker for the second review | 7 | 0 |
| a second review at another commit | 0 | 0 |

Every met page in the window is one the code reads as a named pair from different makers.

## Counts

| | met | not met | unsure |
|---|---|---|---|
| #4990 QA head (model decides maker) | 91 | 109 | 18 |
| this head (code decides maker) | 95 | 104 | 19 |

19 verdicts move:

- **10 become met.** Each page names Claude Opus 5.5 as the builder and an OpenAI model (GPT-6 Luna, GPT-6.2 Sol or
  GPT-6.2 Astra) as the independent second review at the head. All 10 were read by hand, and none is a false pass for maker. 6 were
  not met and 4 unsure only because the model scored maker low.
- **6 become unsure, a person decides.** 4 pages name two makers for the second review, for example "Second opinion:
  Claude Opus 5.5" and then "Independent reviewer: GPT-6 Luna", or "Independent review: Claude Opus 5.5" after an
  earlier different-maker review. 2 pages name the second review in words this reader does not take as the second
  review: "the check-model child used GPT-6 Luna" and "the recorded model was GPT-6.2 Sol, in a separate run".
- **1 becomes not met.** Its builder (in the head co-author trailer) and its second opinion (in a heading) are both
  Claude Opus 5.5, beside an OpenAI primary review. This is the shape of the #4990 trailer-and-heading guard.

False passes for maker in the window are 0 at both heads (#4990 removed the 9 the base set had). Human referrals
(unsure) go from 18 to 19: 6 added for conflicting or unread wording, and 5 removed where a named pair now decides.

## Guard cases

Each guard was asked three times through the server path with the real decision model at this head.

| case | expected | code reads | verdicts | the model's maker score |
|---|---|---|---|---|
| trailer and heading both Claude Opus 5.5, OpenAI primary (#4990) | not met | same | not met ×3 | 0.38 to 0.52 |
| builder and second review by one maker (two cases) | not met | same | not met ×6 | 0.02 |
| OpenAI primary and second, Anthropic builder, Anthropic supplement | met | different | met ×3 | up to 0.91 |
| named builder and second review, different makers | met | different | met ×3 | 0.98 |
| notes only, and the no-spec bug (two met cases) | met | different | met ×6 | 0.12 to 0.41 |
| no builder named (three cases) | not met | missing | not met ×9 | 0.03 to 0.05 |
| family or tool only (three cases) | not met | missing | not met ×9 | (names part) |
| unplaced blocker, silent findings | not met | different | not met ×6 | (findings part) |

The two met cases in the last-but-two group scored maker 0.12 to 0.41 from the model, which is not met on the model alone.
The code passes them, as their labels say.

Seven older Review guards named made-up models ("Builder-Model-5, Builder Labs"). A maker Tico does not know can no
longer pass, so their model names were changed to real ones with the same maker relationships. Each trap is unchanged:
the two builders-maker cases still have a builder and second review from one maker (OpenAI).

## Not checked

- Linked execution evidence. Tico keeps no record that ties a review's model, or a fallback model, to a role and a
  commit, so the page's words are the only evidence. Where that evidence is missing or conflicting, the part cannot pass.
- The 7 verdicts in the window this bot cannot read, and the 1 page version that could not be read (as in #4990).
- Verdicts already stored. They keep their result until task #5994 adds the check's rules to a verdict's key.
  `pipeline_judges.CODE_RULES` names this rule (`review_makers.RULE`) for that key.
