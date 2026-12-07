---
name: align
description: Read when you need multiple advisor bots (different model families) to reach sign-off on a high-stakes plan, spec, or architecture over up to 3 bounded rounds.
---

# Align (Bounded Multi-Round Consensus)

Run up to **3 rounds** of blind panels until all gating advisor seats return `VERDICT: approve`.

## Rules

- **Hard cap: 3 rounds max.** Never run a Round 4.
- **Name gating vs. advisory seats up front** (for example, two gating seats must `approve`; an
  adversarial seat provides input for Rounds 1–3 without blocking).
- **Put the round number in every child title** (`Review <topic> round 1`, `Review <topic> round 2`)
  so later rounds are never confused with or refused as duplicates of earlier rounds.
- **Fight scope creep:** Reaching `approve` more often means simplifying or cutting weak parts than
  adding features.

## Loop (Rounds 1–3)

1. **Dispatch Round N** using `skills/panel/SKILL.md`: file one `--parent <task-id> --private`
   subtask per active seat (identical brief, no cross-talk, target via pull request link / pushed
   branch + SHA / attached file; never a local repository path). Optionally set a fresh 2-hour
   snooze with an explicit ISO timestamp (`YYYY-MM-DDTHH:MM:SSZ`) on the parent as a timeout
   fallback, then **end your turn**.
2. **On wake:** Inspect every child filed in Round N (`tico task show <child-id>`).
   - If any seat from Round N is still open and your timeout has not expired, wait unless the
     already-returned verdicts conclusively settle or block the round.
   - Once all seats settle (or the timeout expires), read every verdict. **Close any still-open
     unanswered seat from Round N before filing Round N+1** (`tico task close <child-id> -m "Timed out; moving to next round" --version N`),
     because Tico's single wake waits until every filed child from the visit has ended.
3. **Check exit condition:**
   - **All gating seats `approve`:** Done. Record the final sign-off summary on the parent task and
     proceed.
   - **Any gating seat returned `changes` or `block` (and `N < 3`):** Verify findings against real
     code or documents, revise the target, and file **Round N+1** with the updated target plus a
     short changelog of what changed and which prior findings were adopted or declined.
   - **Still blocked after Round 3, or the same `block` repeats twice:** Stop looping. Ask the
     owner for one concise decision on the parent task (`tico task comment <task-id> "@<owner> ..."`,
     under 120 words, naming the exact disagreement and two options) and end your turn.
