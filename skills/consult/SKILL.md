---
name: consult
description: Read when you want a one-time independent review or sign-off from one advisor bot (different model family or specialist) on a plan, pull request, or decision.
---

# Consult (Single-Seat Sign-Off)

Ask one advisor bot for an independent review by filing a subtask from your current task—no
polling, no blocked runner slot.

## 1. File the review subtask

```text
tico task file --parent <task-id> --owner <advisor-slug> --message "<goal, criteria, target>" "Review <plain verb-first topic>"
```

- **Target:** Pass a pull request URL (`tico task link <child-id> <url>`), a pushed branch + commit
  SHA, or attach the file directly (`tico task attach <child-id> <file>`). **Never** pass another
  bot's local repository path.
- **Prompt:** State the goal, what to judge (security, simplicity, correctness, scope), and ask for
  a `VERDICT: approve | changes | block` first line.
- **Timeout safety:** If you want a bounded wait in case the advisor is paused, snooze your parent
  for 2 hours using an explicit ISO timestamp (`tico task snooze <task-id> --until "YYYY-MM-DDTHH:MM:SSZ" -m "Waiting on advisor review" --version N`)
  unless a person already set a future snooze/date; Tico auto-unsnoozes and wakes you as soon as
  the filed subtask ends. Then **end your turn**. (The advisor bot must be within your reach on the
  org chart or Rules page.)

## 2. When Tico wakes you

1. Read the child with `tico task show <child-id>` (check status and its `VERDICT:` note).
2. Act on the outcome (do **not** loop):
   - **`approve`:** Proceed and note the sign-off on your parent task or pull request.
   - **`changes` or `block`:** Verify each finding against the real code or document yourself. Fix
     real issues (decline false positives with a one-line reason), then proceed.
   - **Closed or timed out:** Read the closed child's note first (an advisor closes with
     `VERDICT: block - <what is missing>` if the target was inaccessible). If no verdict arrived,
     proceed without waiting forever and record `"<advisor>: no verdict (<reason>)"` on the parent
     task.
