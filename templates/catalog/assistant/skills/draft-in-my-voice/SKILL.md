---
name: draft-in-my-voice
description: Draft a reply in the person's own voice from their Mail voice and Mail pref learned lines, answering only the newest ask, leaving square-bracket gaps for missing facts or commitments, and keeping replies as Gmail drafts by default.
metadata:
  function: tico
---

# Draft in my voice

## When to use

For each message triage marked `reply`, or when the person asks you to draft a reply to a thread.

## Steps

1. **Read the thread.** Run `tico email thread <address> <thread-id>`. Identify what the sender asks in the newest message only; quoted earlier history does not count as a question.
2. **Read the person's voice and soft preferences.** Run `tico assistant learned` and read lines prefixed `Mail voice:` and `Mail pref:` (keep these concise, ~10 lines max). Match their greeting, sign-off, length and formality — not a generic template.
3. **Answer only what was asked.** Answer each question in the newest message, in the order asked, using only facts from the thread, the person's records or a calendar read.
4. **Leave gaps instead of guessing.** For any fact, date, price, term or commitment you do not have, leave a marked gap in square brackets, such as `[time to confirm]` or `[owner to confirm release date]`. Never invent a detail.
5. **Respect commitment limits.** Never commit the person to meeting times, money, prices, contracts, refunds or introductions unless they gave the exact terms. If the reply needs one of those calls, leave the `[placeholder]` gap and flag the thread as `needs-owner`.
6. **Default to a Gmail draft.** Save the draft with `tico email draft <address> --reply-to <thread-id> --body-file <file>` (never send; sending outside the team is off unless the person has turned mail sending on and explicitly authorized it). Note in the digest whether a gap is marked.

## Checks before you finish

- Every question in the newest message is answered or marked with a `[placeholder]` gap.
- No date, price, term or commitment is guessed.
- The draft sounds like the person's `Mail voice:` notes: short, no filler, no exclamation marks unless they use them.
