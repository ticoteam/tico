# Token efficiency

Why Tico's bots once spent subscription limits much faster than a person using Claude Code or Codex directly, what was
changed, how to measure it, and what is still open. The Performance Owner keeps this page current and runs the weekly
review below.

## Measuring

**Unit:** input-equivalent tokens, weighted the way Anthropic prices them:

- fresh input ×1
- cache read ×0.1
- 1-hour cache write ×2
- output ×5

The headline number is **input-equivalent tokens per merged PR** (PRs a Tico bot authored, not a person's own
PRs: count with `gh search prs --owner ticoteam --merged-at FROM..TO --json author` and keep authors ending
`[bot]`) from the engineering bots: Builder, Builder 2,
Reviewer 1, Reviewer 2, Engineering Manager, QA Owner and Release Owner. Per-run numbers alone mislead, because fewer,
larger runs are the point. Product owners now build their own features, so read **all-bot tokens per merged PR**
beside it: the engineering-bot ratio alone falls when work moves to owners.

**Track alongside it:**

- **Plan drain:** share of the plan's weekly limit used per merged PR. This is what people feel.
- **Context:** median and p90 prompt size per model call (`prompt_tokens`), for all bots and for Builders.
- **Runs:**
  - input-equivalent tokens per run;
  - calls per run;
  - share of runs that start a new session (`session_kind`);
  - share of runs that did nothing (`did_nothing`).
- **Cache:** cache-write share of the total; cold resumes, meaning a resume more than an hour after the last turn.
- **Model mix:** share of input-equivalent tokens by model and by run purpose (`purpose`: work a task, PR checks,
  comments).
- **Guards that must not get worse:** review rounds per PR, QA bounces, and time from Build to merge.

**Data:** `GET /api/v2/bots/{bot}/turns?since=` returns each run's tokens:

- token counts: `input_tokens`, `cached_tokens`, `cache_write_tokens`, `output_tokens`, `prompt_tokens`;
- `model`, `billing`, `est_cost_usd`;
- `session_kind`, `session_why`, `did_nothing`, `purpose`, `trigger_kind`, `task_id`.

It returns only each bot's newest 200 rows after `since` (there is no `until` or `before`), so it cannot be paged
back by `since`. Busy bots fill 200 rows in about 18 hours, so the Performance Owner collects turns three times a day
and the weekly review reads that store. A bot sees about half the turns that the baseline below counts, so post-change
reads are compared with a same-source baseline, not with that table. Count merged PRs with
`gh search prs --repo <repo> --merged-at <from>..<to>` or the search API. Compare the same hours of the day across
days, since night load is much lighter, and use at least three days for per-PR numbers. Codex runs report no
`prompt_tokens`.

## Baseline: Nov 12–13, 2026, before the changes

24 hours on Tico Team (Opus for almost everything):

| | |
|---|---|
| Runs | 1,537 |
| Input-equivalent tokens per hour | 22.2M |
| Estimated cost (Gateway prices) | about $50 per hour |
| Engineering-bot tokens per merged PR (114 merged) | 3.1M |
| Cost split | cache reads 58%, cache writes 25%, output 13%, fresh input 4% |
| Context per call | median 100k for all bots; Builders median 244k, p90 406k, max 584k |
| Model calls per run | median 12.8, p90 34 |
| New sessions | 59% of runs (670 none saved, 232 fallback side runs) |
| Resumes over an hour idle | 160 runs, 8% of spend in cache writes |
| Did nothing | 13% of runs, about 4% of spend |
| Costliest 10% of tasks | 45% of spend (median 2 runs per task, p90 11) |

## What was wrong

No single cause; about a dozen small ones:

1. **Context never compacted on Claude.** Tico's compaction setting reached Codex but not Claude Code, so sessions grew
   to 400–580k tokens and every call re-read all of it. Context × calls per run is most of the bill.
2. **Ritual reads every run.** Instructions said to read company.md, learnings, standards, patterns and the playbook on
   every run, and to write decisions and patterns at the end of every run. On a resumed session each read re-paid the
   whole context.
3. **Every task started a cold session**, and pipeline turns never forked or reused a warm one.
4. **Cold resumes after reviews.** A review that took over an hour left the Builder's cache expired.
5. **Several bots each loaded the same PR**: the Builder, both Reviewers and the Engineering Manager.
6. **Opus for everything**, including routing, comments and PR-check triage.
7. **Wakes with nothing to do:**
   - every passed check woke the owner;
   - a 120-second "stopped early" re-wake fired after every run.
8. **Fallback side sessions were thrown away**, so each fallback turn started cold.
9. **A new skills folder every turn** (`--add-dir …/skill-sessions/<attempt>`).
10. **The full Tico tool list** (455 tools, about 95k tokens) went to every turn.
    - Claude Code on a subscription and Codex load tools on demand.
    - Gateway (pi) turns appear to send them all.

## What changed

Shipped in v0.6.0-rc.38 (Nov 14, 2026). The rules for every change: settings drive behaviour and no number is
hard-coded; delete our own machinery before adding more; when unsure, run the model.

| # | Change | Where |
|---|---|---|
| 1 | **Claude compacts at Tico's limit:** `compact_at` is passed as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`. Defaults: Opus and Sonnet 300k, Haiku 150k, set per model in Settings. Claude Code's own "auto" (about 967K on 1M models) is deliberately not used. | #3732, #3730 |
| 2 | **Read once per session:** standard files are read when a session starts or after a compaction. Decisions and patterns are written once per task when it leaves the bot's stage. "Read each before you act" was removed from wakes. | #3731 |
| 3 | **Cache breakers:** one skills folder per bot and skill set; task-model fallback sessions are saved and resumed. On Claude Code 2.1.325 a resumed session reuses its first system prompt, so git status, date and added folders do not break the cache. | #3732 |
| 4 | **Skip runs that need no model:** the 120 s re-wake is deleted (the first look comes after 15 min, and cut-off runs still retry after 2 min); a passed check the bot already saw on an unchanged PR head is a note, not a run. Failures, comments, people and stage moves always run. | #3736 |
| 5 | **Developer tool list:** code bots saw 35 Tico tools (about 11.6k tokens), not 456. Replaced: agents Tico runs are now listed no tools and use the `tico` CLI. | #3730 |
| 6 | **Haiku subagents line** in code bots' AGENTS.md: Haiku 5.5 extra-high for simple work, Opus for complex or UI work. | #3731 |
| 7 | **Bot model and task model:** heavy roles run their own turns on Haiku 5.5 xhigh and their tasks on Opus 5.5 medium (with ChatGPT only: terra medium and sol high). The Assistant stays on Opus, because Haiku halves its eval score. Hand-set bots keep their settings. | #3730 |
| 8 | **Reviews start from the diff**, the spec and failing checks. Both reviews still run at the same effort as before. | #3731 |

**Considered and not done:**

- **Routing new tasks into warm sessions or forks:** a fork carries the parent's whole context into every later call
  and pays only under about 60k.
- **Bigger tasks by policy:** they grow context, which is the main cost.
- **Run the second review only on risky paths, and lower effort:** rejected by Chris.
- **Pinging idle task sessions to hold their cache:** shipped in rc.38 as item 9 and removed. Over three days on one
  company, about 2.5% of 1,579 pings were followed by real work within the hour, and each ping's reply showed in the
  task's chat.

## Open follow-ups

Tracked as Tico tasks:

- **Keep warm was removed** (ticoteam/tico #3811, merged Nov 16 15:50Z): its visible "ok" replies buried real
  questions, and about 2.5% of 1,579 pings were followed by real work within the hour. Before that, **b62349cb**
  (Tasks Product Owner) asked to skip stages whose turn is a person's; the Owner answered no on Nov 16 (task
  a7881084). With keep warm gone, the 1–8 h resume cache write is the number to watch (weekly review, step 3).
- Done since Nov 14: **37d4ed7b** (Models Owner, Gateway turns load Tico tools on demand), **729e445c** (Performance
  Owner, the usage-limit fallback resumes its side session). Closed: **c99a4b8c** (UI Owner, read-once rule and
  subagents line in custom bots' AGENTS.md).
- The Performance Owner keeps this page; its routine "Weekly token-efficiency review" runs the review below every
  Monday (setup task 28434211 is done).
- **Cache audit:** measure cache writes on back-to-back warm resumes, including an effort change.

## First post-change read: Nov 14 09:30Z to Nov 15 02:13Z

Same hours of day as a same-source baseline, Nov 13 09:30Z to Nov 14 02:13Z (16.7 h each), from the bot turns feed.
**Not a fair whole-team comparison:** Builder and Builder 2 were paused from Nov 14 08:09Z and Nov 14 was a Saturday,
so only 4 PRs merged (91 in the baseline). Tokens per merged PR waits for a full working week. The rows below leave the
two Builders out of both windows.

| | Before (no Builders) | After (no Builders) |
|---|---|---|
| Runs | 510 | 327 |
| Input-equivalent tokens per hour | 6.7M | 2.6M |
| Input-equivalent tokens per run | 219k | 132k |
| Context per call, median / p90 | 76k / 148k | 58k / 172k |
| Cost split: cache reads / writes / output / fresh | 50% / 28% / 13% / 9% | 50% / 38% / 12% / 0% |
| New sessions | 78% of runs | 39% |
| Did nothing | 12.9% of runs | 0.3% |
| Fallback runs (Codex) | 153 | 1 |
| Costliest 10% of tasks, share of spend | 30% | 67% |
| Runs over the compact limit +10% | 15 (all bots, max 554k) | 0 (max 245k) |

- Holding: compaction, skip-no-model runs, warm resumes (median cache write 14.9k vs 18.8k), fallback.
- Cache-write share rose because reads fell faster; writes per run fell about 20% (62k to 50k).
- **Keep warm is over its cap:** 165 pings, 5.6% of spend. 25 of the 28 pinged sessions had no real run within an hour
  of their last ping (97% of ping spend); 46% of ping spend was on tasks at OK release, waiting on a person. Filed as
  b62349cb.
- Too early: tokens per merged PR, the code-bot tool list, reviews from the diff (Reviewer 1 median 552k per run on 8
  runs).

## Week 1 read: Nov 9–16 (Monday 00:00Z to Monday 00:00Z)

The turns feed holds this week only from Nov 12 (the collector started then; the feed returns each bot's newest 200
turns), and nothing for Nov 2–9, so there is **no week-on-week comparison** yet. The whole-week ratio (0.5M tokens
per merged PR, 698 PRs) is not valid: its PRs span seven days, its tokens four. Fair reads use the post-change
window, Nov 14 02:13Z to Nov 16 00:00Z (45.8 h), against the baseline above.

| | Baseline, Nov 13 09:30Z–Nov 14 02:13Z | After, Nov 14 02:13Z–Nov 16 00:00Z |
|---|---|---|
| Engineering-bot tokens per merged PR | 1.52M (91 PRs) | 1.64M (43 PRs), not fair: see below |
| Input-equivalent tokens per hour / per run | 11.5M / 240k | 4.3M / 181k |
| Est. cost per hour | $24 | $9.7 |
| Cost split: cache reads / writes / output / fresh | 55% / 26% / 13% / 7% | 56% / 31% / 13% / 0% |
| Context per call, median / p90 | 89k / 213k | 66k / 183k |
| Builders' context, median / p90 / max | 115k / 299k / 554k | 133k / 231k / 262k |
| New sessions | 68% of runs | 37% |
| Did nothing | 12.0% of runs, 7.1% of spend | 1.0%, 0.8% |
| Fallback runs | 272 | 1 |
| Runs over compact limit +10% | 15 | 0 (max 265k) |
| Keep-warm pings | none | 472, 2.9% of spend |
| Model mix | Opus 82%, Codex and Gateway 18% | Opus 100% |

- **Not fair yet:** Builder and Builder 2 have had no turns since Nov 14 (paused 08:09Z) and it was a weekend.
  Merged PRs per day fell from about 150 (Nov 11–13) to 40 and 14 (Nov 14–15), and 13 on
  Nov 16, which is after this week.
- **Holding:** compaction, skip-no-model runs, fallback (Codex gone), new-session share.
- **Watch:** warm resumes within the hour write a median 20.2k vs 18.8k (n=157); Reviewer runs average 473k
  vs 294k, context median 107k vs 97k, on a weekend's few reviews.
- **Keep warm** stayed under 5% over the window but went to 5.9% in the 24 h to Nov 16 15:00Z, and its 1–8 h resumes
  wrote a median 52k vs 100k before. It was removed in #3811 (merged Nov 16 15:50Z).
- Costliest tasks after the change are long Product tasks run pitch to production in one session; on several, about
  half of the runs were keep-warm pings (for example 33 of 66 runs on one task).
- Guard, open-to-merge time of merged PRs (ticoteam/tico): median 1.3 h, p90 26.7 h this week vs 0.7 h and 11.2 h the
  week before, with Builders paused for the last two days. Review rounds and QA bounces are not in the turns feed.

## Week 2 read: Nov 16–23 (Monday 00:00Z to Monday 00:00Z)

The first full week of turns after the changes. The week before holds turns from Nov 12 only, so its totals are not
compared; the same-source baseline (Nov 13 09:30Z–Nov 14 02:13Z) is.

| | Baseline, Nov 13 09:30Z–Nov 14 02:13Z | Nov 9–16 (turns from Nov 12) | Nov 16–23 |
|---|---|---|---|
| All-bot tokens per bot-merged PR (corrected Nov 30) | 2.55M (75 bot PRs) | not valid | **6.76M** (119 bot PRs) |
| Engineering-bot tokens per bot-merged PR (corrected Nov 30) | 1.85M | not valid | 3.28M (engineering bots 49% of spend, 72% in the baseline) |
| ~~All-bot / engineering-bot tokens per merged PR, all authors~~ | ~~2.10M / 1.52M (91)~~ | | ~~1.01M / 0.49M (793)~~: wrong, 674 of the 793 were Chris's own PRs |
| Input-equivalent tokens per hour / per run | 11.5M / 240k | 4.1M / 246k | 4.8M / 183k |
| Est. cost per hour | $24 | $9.3 | $11.0 |
| Cost split: cache reads / writes / output / fresh | 55% / 26% / 13% / 7% | 55% / 26% / 14% / 5% | 48% / 35% / 14% / 3% |
| Context per call, median / p90 | 89k / 213k | 77k / 179k | 68k / 154k |
| New sessions | 68% of runs | 54% | 48% |
| Did nothing | 12.0% of runs, 7.1% of spend | 5.3%, 3.1% | 6.0%, 7.1% |
| Fallback runs | 272 | 286 | 0 |
| Runs over compact limit +10% | 15 | 33 (all before Nov 14) | 0 (max 266k) |
| Model mix | Opus 82% | Opus 94% | Opus 88%, Gateway and ChatGPT 11%, Haiku 1% |

- **Holding:** compaction, warm resumes within the hour (median write 10.5k vs 18.8k, n=804), fallback, reviews
  from the diff (Reviewer context median 102k, 269k per run vs 97k and 294k).
- **Cache writes rose to 35%** because keep warm stopped on Nov 16 at 12:46Z: 218 resumes after 1–8 h idle wrote a
  median 91k and 163 after more than 8 h wrote 79k. This is the expected cost of removing it; no change proposed.
- **Did nothing is over 5%** of runs and spend. Most of it is runs cut off before acting (computer lost, drain pauses,
  handed back), concentrated on Nov 18, plus reviewer passes that write nothing. Watched next week.
- **Costliest tasks** are Product and Engineering tasks run end to end in one session (12.4M at most, 55 runs); on
  Nov 16 a quarter to a third of their runs were the last keep-warm pings. No task looped on PR checks (6 wakes at
  most) or fallbacks.
- Builders had no turns all week, so Builder context is not read; the Engineering Manager (145M) and the reviewers
  (93M, 78M) were the costliest bots.
- Guard, open-to-merge time of merged PRs (ticoteam/tico): median 0.5 h, p90 5.8 h vs 1.3 h and 26.7 h the week
  before. Review rounds and QA bounces are not in the turns feed. Corrected Nov 30: bot-authored PRs only, median
  9.3 h, p90 46.2 h.

## Week 3 read: Nov 23–30 (Monday 00:00Z to Monday 00:00Z)

**Correction first.** The per-PR rows above counted every merged PR in ticoteam, and most are Chris's own work on
`chris/*` branches (674 of 813 in Nov 16–23, 144 of 349 in Nov 23–30; 16 of 91 in the baseline). Counted on PRs a
Tico bot authored, the week 2 ratio was **not** half the baseline: it was 2.6 times it. The original 3.1M baseline
(114 PRs) has the same flaw. The scripts now count bot-authored PRs only.

| | Baseline, Nov 13 09:30Z–Nov 14 02:13Z | Nov 16–23 | Nov 23–30 |
|---|---|---|---|
| All-bot tokens per bot-merged PR | 2.55M (75) | 6.76M (119) | **6.89M** (186) |
| Engineering-bot tokens per bot-merged PR | 1.85M | 3.28M | 5.59M (engineering bots 81% of spend) |
| Input-equivalent tokens per hour / per run | 11.5M / 240k | 4.8M / 183k | 7.6M / 296k |
| Est. cost per hour | $24 | $11.0 | $19.4 |
| Cost split: cache reads / writes / output / fresh | 55% / 26% / 13% / 7% | 48% / 35% / 14% / 3% | 54% / 28% / 13% / 5% |
| Context per call, median / p90 | 89k / 213k | 68k / 154k | 78k / 203k |
| Builder context, median / p90 / max | 115k / 299k / 554k | no Builder turns | 160k / 237k / 267k |
| New sessions | 68% of runs | 48% | 55% |
| Did nothing | 12.0% of runs, 7.1% of spend | 6.0%, 7.1% | 10.7%, 8.8% |
| Fallback runs | 272 | 0 | 0 |
| Runs over compact limit +10% | 15 | 0 | 0 (max 267k) |
| Model mix | Opus 82% | Opus 88% | Opus 82%, ChatGPT 16%, Haiku 2.5% |

- **Week on week, tokens per bot PR held** (6.76M to 6.89M) while bot PRs rose from 119 to 186: Builders returned on
  Nov 26 (Builder 255M, Builder 2 271M, the two costliest bots) and Engineering builds again from Product tickets.
- **Against the baseline it is 2.7 times higher.** The baseline is 16.7 hours in which bots merged 4.5 PRs an hour;
  this week they merged 1.1 an hour. Work per PR changed too (Product pitch and spec before an Engineering ticket,
  owners' non-PR work), so per-PR is no longer a clean efficiency read against Nov 13. Read it week on week.
- **Holding:** compaction (0 over, max 267k), warm resumes within the hour (median write 6.8k, n=1,562), fallbacks
  (0), reviews from the diff (Reviewer context median 100k, 223k per run).
- **Did nothing 10.7% of runs, 8.8% of spend, over 5%.** Builders 183 runs (median 6 min, so mostly real work that
  wrote nothing, such as waiting on tests), Engineering Manager 107 short check-ins (47 s, 15.9M), Agent Ops 101
  (15 s, 6.3M). Most were on Nov 26, the day Builders returned. Not a model-choice waste; watched.
- **Cold resumes:** Builders resumed 108 times after 1–8 h idle with a median write of 168k (about 3% of spend), the
  accepted price of removing keep warm.
- **Loops:** 118 tasks over 8 runs. The top three (Replacing a cloud computer orphans checkouts, 32 runs; One app open
  builds Needs you 8 times, 30; Asks and done notes miss the 0.2 s target, 27) are Engineering tickets passed between
  the Engineering Manager, two or three Builders and a reviewer, with 10–17 no-write check-ins each. Builder hand-offs
  on the same task cost 3.2M in new-session writes all week: small. PR-check wakes 153, at most 6 on one task. No
  repeated fallbacks.
- Guard, open-to-merge of bot PRs (ticoteam/tico): median 2.0 h, p90 9.0 h vs 9.3 h and 46.2 h the week before.

## Week 4 read: Nov 30–Dec 7 (Monday 00:00Z to Monday 00:00Z)

Same source and scripts as week 3; merged PRs are bot-authored only (158 this week, all ticoteam PRs merged were bot PRs).
The 8-hourly collector ran every slot; stored turns match the `attempts` count per day.

| | Nov 23–30 | Nov 30–Dec 7 |
|---|---|---|
| All-bot tokens per bot-authored merged PR | 6.89M (186 PRs) | **5.37M** (158 PRs), -22% |
| Engineering-bot tokens per bot-authored merged PR | 5.59M | **4.29M**, -23% |
| Input-equivalent tokens per hour / per run | 7.6M / 296k | 5.0M / 306k |
| Est. cost per hour | $19.4 | $11.3 |
| Runs (with usage) | 4,433 (4,329) | 2,798 (2,768) |
| Cost split: cache reads / writes / output / fresh | 54% / 28% / 13% / 5% | 57% / 22% / 13% / 8% |
| Context per call, median / p90 | 78k / 203k | 71k / 197k |
| Builder context median / p90 / max | 160k / 237k / 267k | 157k / 239k / 266k |
| New sessions | 55% of runs | 64% |
| Did nothing | 10.7% of runs, 8.8% of spend | 5.6%, 4.0% |
| Fallback runs | 0 | 0 |
| Runs over compact limit +10% | 0 | 0 |
| Model mix | Opus 82%, ChatGPT 16%, Haiku 2.5% | Opus 66%, ChatGPT 28%, Haiku 5.7% |

- **Per PR is down a fifth** on a quieter week (fewer runs, fewer PRs). Per run is flat; the saving is fewer runs per PR.
- **Model mix moved:** the Engineering Manager, Release Owner and QA Owner run only on ChatGPT since Nov 28. That is why
  the "tool list" check reads bad (smallest new Claude code-bot session p25 76.7k vs 56.3k): the small-context bots left
  the Claude sample. Per bot, Builders and reviewers start where they did (reviewer-1 p25 87k both weeks).
- **Watch:** Release Owner on ChatGPT used 263k per run (342 runs, 90M, 5th costliest bot) vs 175k per ChatGPT run the
  week before; Engineering Manager 227k vs 134k. Cached reads per run nearly doubled. Not filed: no evidence yet that it
  is the same work.
- **Holding:** compaction (max 266k), warm resumes within the hour (median write 4.5k, n=881), reviews from the diff
  (Reviewer context median 99k, 230k per run), no fallbacks, keep warm off (0 pings).
- **Costliest tasks** are all finished Engineering tickets, 7-22 runs each: Q-1 test-mock cleanup 9.6M/22, A-5 Finance
  Off mode 9.4M/7, A-6 Finance turn-off 9.2M/7, B-5 issue sync UI 9.0M/6, FV-8 8.8M/10. 51 tasks ran more than 8 times
  (118 the week before); the top three (Q-1 22 runs with 8 person messages, M-2c execution.py split 20 runs with 8
  reviewer runs, FV-17 18 runs with 4 PR-check wakes) are long refactors with review rounds, not loops. PR-check
  wakes 85 (153), at most 4 on one task.
- Guard, open-to-merge time of bot-authored PRs: median 1.5 h, p90 46.9 h vs 2.0 h and 9.0 h. The p90 widened; review
  rounds and QA bounces are not in the turns feed.

## Week 5 read: Dec 7–14 (Monday 00:00Z to Monday 00:00Z)

Same source and scripts as week 4; merged PRs are bot-authored only (111 of 294 ticoteam PRs merged). The 8-hourly
collector covered the week (1,773 turns); the `attempts` cross-check was not available this week (no read-only
database access), so a few runs may be missing.

| | Nov 30–Dec 7 | Dec 7–14 |
|---|---|---|
| All-bot tokens per bot-authored merged PR | 5.37M (158 PRs) | **5.11M** (111 PRs), -5% |
| Engineering-bot tokens per bot-authored merged PR | 4.29M | **3.99M**, -7% |
| Input-equivalent tokens per hour / per run | 5.0M / 306k | 3.4M / 329k |
| Est. cost per hour | $11.3 | $6.4 |
| Runs (with usage) | 2,798 (2,768) | 1,773 (1,723) |
| Cost split: cache reads / writes / output / fresh | 57% / 22% / 13% / 8% | 59% / 19% / 12% / 10% |
| Context per call, median / p90 | 71k / 197k | 73k / 168k |
| Builder context median / p90 / max | 157k / 239k / 266k | 131k / 233k / 267k |
| New sessions | 64% of runs | 61% |
| Did nothing | 5.6% of runs, 4.0% of spend | 3.5%, 1.5% |
| Fallback runs | 0 | 0 |
| Runs over compact limit +10% | 0 | 0 |
| Model mix | Opus 66%, ChatGPT 28%, Haiku 5.7% | Opus 44%, ChatGPT 46%, Haiku 8.8%, Sonnet 1.8% |

- **Per PR down again**, a smaller step, on another quieter week (fewer runs, fewer PRs).
- **Engineering Manager is now the costliest bot** (150M, 3.1x the week before): 357 runs at 419k each vs 212 at 227k,
  all on ChatGPT, much of it multi-fix "Wave" bundles and long Engineering tickets (Wave 5D holds 15 EM runs; the iPhone
  keyboard-bar ticket 17). Builders ran 197 times (507 the week before). Work moved between bots, so this is a watch,
  not a regression on the same work. Release Owner held at 258k per run.
- **Did nothing is under the 5% line** for the first time since Nov 23.
- **Holding:** compaction (max 267k), warm resumes within the hour (median write 0k, n=557), reviews from the diff
  (Reviewer context median 119k, 240k per run), no fallbacks, keep warm off (0 pings). "Tool list" still reads bad on
  the same sample-mix reason as week 4, and improved (p25 72.3k vs 76.7k).
- **Costliest tasks**, 8-22 runs each: thread cards when a comment can't act 11.5M/20, Wave 5D auto-holds 10.2M/22,
  Wave 4B private-task lockouts 8.6M/13, cloud VM wake loop 7.2M/19, onboarding tools step 6.8M/14. 41 tasks ran more
  than 8 times (51 the week before). The top three are long tickets with review rounds and a person steering; on the
  iPhone keyboard-bar ticket the Engineering Manager's turns often came in threes a few minutes apart, the middle one
  writing nothing (small, under 0.5M each). PR-check wakes 2.3% of spend; no repeated fallbacks.
- Guard, open-to-merge time of bot-authored PRs: median 1.2 h, p90 26.9 h vs 1.5 h and 46.9 h. Better.

## Week 6 read: Dec 14–21 (Monday 00:00Z to Monday 00:00Z)

Same source and scripts. A very quiet week: 17 bot-authored PRs merged (of 132), and the engineering bots ran about 20
times a day from Dec 13 against about 140 before. Week 5 is re-read with the full collector data (112 bot PRs).

| | Dec 7–14 | Dec 14–21 |
|---|---|---|
| All-bot tokens per bot-authored merged PR | 5.06M (112 PRs) | 7.34M (17 PRs), too few PRs to compare |
| Engineering-bot tokens per bot-authored merged PR | 3.96M | 3.51M, too few PRs to compare |
| Input-equivalent tokens per hour / per run | 3.4M / 329k | 0.74M / 217k |
| Est. cost per hour | $6.4 | $1.2 |
| Runs (with usage) | 1,773 (1,723) | 1,241 (576) |
| Cost split: cache reads / writes / output / fresh | 59% / 19% / 12% / 10% | 45% / 31% / 16% / 9% |
| Context per call, median / p90 | 73k / 168k | 64k / 80k |
| Builder context median / p90 / max | 131k / 233k / 267k | 102k / 206k / 249k |
| New sessions | 61% of runs | 85% |
| Did nothing | 3.5% of runs, 1.5% of spend | 1.0%, 0.3% |
| Fallback runs | 0 | 0 |
| Runs over compact limit +10% | 0 | 0 |
| Model mix | Opus 44%, ChatGPT 46%, Haiku 8.8% | Opus 36%, ChatGPT 33%, Haiku 31% |

- **Release Owner has failed every run since Dec 19 17:00Z**: OpenAI refuses its ChatGPT plan as signed out
  ("workspace routing discovery unauthorized (401)"). 1,180 failed runs by Dec 21 15:00Z, about 48 an hour across 11
  release tasks, each ending before a model call, so no tokens are spent, but no release work is done. That is why only
  576 of 1,241 runs have usage. Agent Ops asked the owner to sign the plan back in (task 8020, Dec 19).
- **Mix, not cost:** Haiku is 31% of spend because Bug Triage (Haiku, 168 runs, as many as the week before) became the
  costliest bot while the rest of the team went quiet. New sessions 85% and the low context p90 come from the same mix.
- **Holding:** compaction (max 249k), warm resumes within the hour (median write 0k, n=64), reviews from the diff
  (Reviewer context median 88k, 189k per run), did nothing 1.0%, no fallbacks, keep warm off (0 pings). "Tool list"
  still reads bad on sample mix and improved again (p25 66.6k vs 72.3k).
- **Costliest tasks** are small this week: bot daily updates that never start 4.2M/15 (Engineering Manager and
  Reviewer 1), person-only assistant actions 4.0M/10, tap a picked picture 3.4M/6, dim task windows 3.1M/5. Apart from
  the Release Owner failures, 3 tasks ran more than 8 times (41 the week before); no repeated fallbacks or PR-check wakes.
- Guard, open-to-merge time of bot-authored PRs: median 0.7 h, p90 167 h (17 PRs, too few for the p90 to mean much).

## Weekly review (Performance Owner)

Once a week:

1. Pull seven days of turns for every bot and compute the numbers under "Measuring" (merged PRs: bot-authored only). Compare with the previous week
   and with the baseline above.
2. List the ten costliest tasks and the five costliest bots, and look for loops. A loop is a task with more than 8 runs,
   repeated PR-check wakes, or repeated fallbacks.
3. Check that the changes above still hold:
   - no Claude context above its model's `compact_at` plus about 10%;
   - heavy bots' own turns on their bot model;
   - did-nothing runs under 5%.
   - the median cache write of resumes 1–8 h after the last turn, against the week before.
4. File each clear opportunity as a task with its numbers, and update this page: the baseline table if it moved, what
   changed, and the open follow-ups.
