---
name: panel
description: Read when you want independent, blind reviews from multiple advisor bots (different model families) on the same plan, pull request, or decision in parallel.
---

# Panel (Parallel Blind Review)

Fan out the same review snapshot to N advisor bots simultaneously. Pass `--private` on each child
so seats cannot read each other's subtasks (blind review); Tico wakes you **once** when all filed
subtasks from this visit end.

## 1. File one subtask per seat

For each advisor bot in the panel (each advisor must be within your reach on the org chart or Rules
page):
```text
tico task file --parent <task-id> --owner <advisor-slug> --private --message "<identical brief>" "Review <plain topic>"
```

- Use an **identical message** for every seat and **do not name the other seats** (prevents
  anchoring bias).
- Pass the target via pull request link (`tico task link <child-id> <url>`), pushed branch + commit
  SHA, or `tico task attach <child-id> <file>` on **each** child. **Never** pass a local repository
  path.
- Optionally snooze your parent for 2 hours using an explicit ISO timestamp
  (`tico task snooze <task-id> --until "YYYY-MM-DDTHH:MM:SSZ" -m "Waiting on council panel" --version N`)
  as a timeout fallback if an advisor is paused; Tico auto-wakes you as soon as all seats finish.
  Then **end your turn**.

## 2. Synthesize once on wake

1. Inspect every child with `tico task show <child-id>`.
2. If you woke because the snooze expired while a seat is still open, close the unanswered child
   or note it as `no verdict`—do not stall forever.
3. Verify findings against live code or documents yourself, and record one concise verdict summary
   on the parent task:
   - Where seats agree (high-signal fixes or cuts).
   - Where seats diverge (your call, with a one-line reason).
   - Any missing or timed-out seat listed explicitly as `no verdict`.
