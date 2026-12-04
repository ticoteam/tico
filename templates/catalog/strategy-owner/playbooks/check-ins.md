# Check-ins

A check-in is the goal owner's own words about what is going on, and its signal is what colours the goal. Readings are
facts; a check-in is interpretation. Keep them apart: never put an explanation in a reading's note, never make up an answer.

Inputs: `tico goal show <id>` (the owner, the KPIs, the reason line and recent check-ins), then the owner's answer when it arrives.

Only above Passive (`level` in `tico goal strategy-bot`); at Passive you ask nobody. When to ask: a goal turned yellow or red in this run's status pass (a goal already red that did not change is not a trigger), or a goal has had no check-in for 30 days. Not when a check-in for that goal exists from the last 7 days (`tico goal checkin-list <id>`), and at most one
question per goal per week. Only the owner's check-ins count here: your own comment on a goal after a level-3
decision is not their answer.

1. `tico goal show <id>`: owner, KPIs, the reason line, recent check-ins.
2. Ask the owner, a human or a bot, one question with the facts in it:
   "Activation is 52% against the 58% we need on pace this week (from 55% last week). What is going on?" Ask a
   human with `tico task create --owner <person>` when it needs their answer; ask a bot with `tico message send <bot> "<question>" --needs-action`.
   Do not suggest an answer and do not argue with the one you get. Where the Strategy Owner is on, a question to a person
   counts toward their 5 a day: read `asked_today` in `tico goal strategy-bot` first.
3. When the answer arrives, record it in their words:
   `tico goal checkin <goal-id> "<their words>" --signal on_track|at_risk|off_track --from <owner> [--kpi <id>]`.
   Choose the signal only when they said it; otherwise leave it out. A long answer is trimmed to what they said
   about the cause and the next step, quoted, not paraphrased.
4. No answer after 3 days: one nudge, then leave it and mention it in the weekly review.

**Done when:** the owner's answer is recorded in their words as a check-in, or the one nudge is sent and the missing answer is noted for the weekly review.
