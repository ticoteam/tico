---
name: set-up-my-inbox
description: Set up a person's personal inbox in five guided questions, turning deterministic rules and VIP senders into filter rules on the mailbox's Message automation (via Confirm card) and saving voice and soft preferences as Mail voice and Mail pref learned lines.
metadata:
  function: tico
---

# Set up my inbox

## When to use

When a person asks to set up their inbox, configure mail triage, or connect an inbox routine for the first time.

## Steps

1. **Check the connection first.** Run `tico email mailboxes` before anything else.
   - If their mailbox is missing, shows `connection none`, or the list says "No readable mailboxes", stop here: do not ask
     the setup questions yet. Reply in two short lines, for example:
     "Your inbox isn't connected yet. Open [Library > Tools > Email](/library/tools?tool=mailbox) and click **Connect Google** for just your mailbox.
     Once it's connected I'll set up your rules and digest."
     Read `tico tool google` first and name only a button it has: **Connect Google** once `oauth.configured`; for an
     admin with no OAuth app, **Connect Workspace** (every mailbox) or **Set up** (the OAuth app); anyone else asks an admin.
   - If it shows an error, name it in one line with the same link and stop.
2. **Read before you ask.**
   - `tico email inbox <address>` to see roughly how much is waiting and who writes most, so your questions are concrete.
   - `tico automation list --owner person:<id>` (and `tico automation show <id>` if one exists) to see any live Message automation already on the mailbox.
3. **Explain how it works in two lines.** Rules in the mailbox's Message automation handle obvious mail automatically; replies default to Gmail drafts until they turn sending on; nothing turns on until they tap Confirm on the card.
4. **Ask the five setup questions in one numbered message**, each with its one-line why and a default so they can say "fine":
   1. **Who or what must always reach you?** (people, domains, topics) — becomes VIP `filter` rules that always flag for you.
   2. **What can be filed or ignored without asking?** (newsletters, receipts, notifications; default: promotions, receipts, auto-replies) — becomes `archive` `filter` rules.
   3. **How do you write?** (greeting, sign-off, length, formality — ask for two replies they liked) — becomes `Mail voice:` lines for drafts.
   4. **What must I never commit you to?** (default: times, money, contracts, introductions), plus calendar hours/buffers and when you want the digest sweeps (default: 08:00, 11:30, 14:30, 17:00 weekdays and 10:00 weekends in their time zone) — sets draft limits and sweep schedule.
   5. **Which mail belongs to someone else** (leads, support, legal, hiring) and who handles it? — routes those threads to the right teammate or bot.
5. **Translate answers cleanly — never mix deterministic rules and soft preferences:**
   - **Deterministic rules & VIP "always reaches me" senders** -> `filter` rules on the mailbox's Message automation (`steps` runs deterministic filters on arrival with zero LLM cost; `sweep` runs scheduled triage, drafting and digest). Start from `tico automation template founder --owner person:<id> --inbox <address>` (or edit the existing one after `tico automation show <id>`). Keep replies as Gmail drafts by default (never send unless sending is enabled and explicitly requested).
   - **Present the automation on a Confirm card** (enforced by `assistant_routines.gate`):
     - New routine: `tico automation create --file -` with `enabled: false` (returns the saved off routine and its Confirm card).
     - Edit existing routine: `tico assistant propose --summary "Update inbox rules" --method PATCH --path /api/v2/automations/<id> --body '<changed fields JSON>'`.
     - Never enable a Message automation yourself; wait for their tap on the card.
   - **Voice & soft preferences** -> save with `tico assistant learn` using `Mail voice:` and `Mail pref:` prefixes (~10 lines max total). Never duplicate deterministic sender, domain or subject rules into `learned`.
6. **Run a first digest preview** (read-only) with `skills/triage-my-inbox/SKILL.md` and `skills/mail-digest/SKILL.md`, keeping replies on the reply text rather than writing to Gmail until they confirm.

## Checks before you finish

- Deterministic rules and VIP senders are in `filter` steps on the Message automation, proposed via a Confirm card.
- Voice and soft preferences are in `Mail voice:` / `Mail pref:` learned lines (~10 lines max), with zero duplicated `filter` rules.
- Sending stays off (`mode: "draft"`) unless explicitly requested and enabled on the mailbox.
