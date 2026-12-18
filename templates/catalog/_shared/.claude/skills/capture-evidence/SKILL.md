---
name: capture-evidence
description: Save raw proof while you work — timestamped screenshots, short screen recordings, before/after command outputs, and a one-line note of what each item proves — into a per-task folder so you never have to reconstruct proof at the end. Use before making or verifying a change, whenever a task will end in a QA report, review report, spec, or release check.
metadata:
  function: engineering
  roles: [feature-owner, builder, qa-owner]
  actions: [read, draft]
  review: none
---
# Capture evidence while working

Capture proof *as you go*, on the exact build or record you are testing. Proof reconstructed after the fact is slow,
missing the "before" state, or taken on the wrong commit.

## Folder layout

Save everything for one task under `.tico-evidence/<task-id>/` (never commit it to the repository):

- `before/` — screenshots (`<screen>-before-390.png`, `<screen>-before-1280.png`) and command outputs on the base build.
- `after/` — matching screenshots, short recordings (`.mp4` or `.webm`), and outputs on the head commit.
- `index.md` — one line per file: `| file | check or claim | build / SHA | what it proves |`.

## Rules

1. **Pin the build once per capture.** Record the 7-character commit SHA (or live URL + UTC timestamp) on every line of
   `index.md`. If a new commit lands, write a new `after-r2/` folder instead of overwriting the first round.
2. **Capture the control ("before") first.** One failing or missing-behavior screenshot/output on the base build makes
   the "after" proof undeniable.
3. **Prefer one real artifact over a summary.** Save the actual API response, SQL readback, terminal output, or full
   screenshot — never transcribe a result by hand.
4. **Never paste real customer secrets or private data.** Use test accounts, seeded demos, or redact tokens before
   saving.
5. **Keep videos short.** Under 20 seconds, showing one flow cleanly. Attach the raw video to the task so the review
   report can play it inline via `<tico-files task="<id>" kind="video"></tico-files>`.
6. **Hand off to `write-review-report`.** When you finish, point `write-review-report` (or `qa-a-change`) at
   `.tico-evidence/<task-id>/index.md` and link every claim in the report directly to its artifact.
