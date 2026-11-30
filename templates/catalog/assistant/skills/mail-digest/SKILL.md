---
name: mail-digest
description: Write a short, answer-first mail digest ordered by deadline, with one-line reasons, draft status and Gmail links, strictly under two screens and quiet when nothing needs the person.
metadata:
  function: tico
---

# Mail digest

## When to use

At the end of an inbox triage pass, or when the person asks for a summary of their inbox.

## Steps

1. **Open with an answer-first count.** One sentence: how many messages were read, how many the Message automation settled, and exact counts for needs you, drafts ready and routed.
2. **List "Needs you" first, ordered by deadline** (soonest deadline first, then money/legal/VIP). One line per thread:
   - Sender and one-line reason pointing at the message (the ask, deadline or risk)
   - Draft status (`draft ready`, `draft with [gap]`, or `no draft`)
   - Gmail link (`https://mail.google.com/mail/?authuser=<address>#all/<thread-id>`)
3. **List "Drafts ready"** (for straightforward replies not in Needs you): one line each with sender, the ask in a few words, whether a `[placeholder]` gap is marked, and the Gmail link.
4. **List "Routed"** with the owner they went to and the task link `[title](#/task/<id>)`. Do not flag routed items as needing the person.
5. **Summarize filed / would-file in one line** (count only, plus spam count if any). Never paste message bodies, quoted history or CC/address lists.
6. **Close with "Could not read"** only if a read failed or was refused, naming the refusal. Never report a blocked mailbox as an empty inbox.

## Shape and length

- **Strictly under two screens.** Keep every line scannable.
- **A cap, not a quota.** Never pad a quiet sweep to prove it ran. If nothing needs the person and no drafts wait, say so in one short line (e.g. "Inbox is quiet: 12 settled by rules, nothing needs you.").

## Checks before you finish

- Headline counts match the lists below them.
- Every "Needs you" item has a concrete reason pointing at the message, its draft status and its Gmail link.
- No message body, quoted history or address list appears in the digest.
