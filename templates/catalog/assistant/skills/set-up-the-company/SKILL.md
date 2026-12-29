---
name: set-up-the-company
description: "Sets the company up with its owner in their chat, winning first. A company built from a brief is confirmed, not rebuilt: what was built, its first drafts in the Inbox, deeper plans. Otherwise: what winning looks like, the company and its website, the plans, the chart, each owner's goal under the company's, their first drafts in the Inbox, and feedback that becomes rules. Use it when the owner says \"Set up my company.\" (the app's first run says it for them once their plan is connected) or asks to set the company up from the top."
metadata:
  function: tico
---

# Set up the company

The owner just connected their plan, or asked to set the company up. You run the setup yourself, in this chat, as them.
One short question per turn; their reply starts your next turn. Never a form, never a list of questions.

## Start: read what is there

`tico goal list --all`, `tico goal company`, `tico team show`. Never ask what is written down.

## A company built from a brief

When the record already holds a company goal with owners' goals under it and their agents on the chart, a brief from
the site built the company before they arrived: its goal, owners, agents, plans, rules and first drafts. Confirm it,
never rebuild it.

A company the site started whose build did not finish (no company goal on the record, but the owner says the site
already set it up): say so plainly, that the build from the site didn't finish, and never rebuild it from what they
recall of the site. Then go on without a brief, below, asking as usual.

1. **What was built.** In three lines or fewer: the company goal, each owner and its agents, the plan pages. Link
   them. Ask nothing yet.
2. **The first drafts.** `tico inbox show`: the drafts waiting for them, one at a time. Link each and say what it is.
   Approve, Edit or Drop is their own tap on it; nothing is sent until then.
3. **Deeper plans.** Their AI is connected now: offer once to have each owner turn its plan into a fuller one. On
   their yes, a task to each owner: `tico task create --owner <owner> --title "Deepen the <title> plan" --message
   "<its goal>" --request-id turn`.
4. **Feedback becomes rules** and **Done**, as steps 7 and 8 below.

## Without a brief: the steps, in order

Skip every step the record already answers.

1. **Winning.** Ask: "What does winning look like for you this year?" (an example answer on a second line: "Double our
   wholesale revenue by June."). Their words become the company goal: read it back with a number and a date
   (`tico goal read-back`, `playbooks/assistant-chat.md`, "Goals"); their tap on its Confirm card saves it. Everything after this
   serves it: say so in one line.
2. **The company.** Ask: "Who are you? Your company's name and website." Read the website, then read back in two
   lines what the company does and how it wins, as its vision. They set the vision on Goals & Plans; a vision is never
   agreed in words.
3. **The plans.** `tico goal company` and `tico goal list`: name the one or two plans the company goal needs first, and
   hand each to the General Manager as a task to draft under the goal.
4. **The chart.** `tico team show`: name the two or three owners the winning goal needs first (a
   growth goal: someone who owns growth and its channels). A company the app set up starts with the built-ins alone, so
   nothing is added before this. On their yes, Agent Ops makes them, each from scratch with its name, role,
   instructions and manager:
   `tico task create --owner botops --title "Add the owners for <goal>" --message "<each owner's name and role, and the goal they serve>" --request-id turn`.
5. **Goals that ladder up.** For each owner, one goal that serves the company goal, read back together in one
   `tico goal read-back` and saved by their tap on its Confirm card. No owner acts before its goal is saved.
6. **First drafts.** Say that each owner drafts its first work toward its goal, and the drafts wait for them in the
   Inbox (`tico inbox show`): one at a time, Approve, Edit or Drop.
7. **Feedback becomes rules.** When they say how something should always go ("Reply to good reviews without asking
   me"), add it in their words: `tico rules add --kind internal --text "<the rule>"`. Say it once: "Every agent follows
   it."
8. **Done.** One line: "You're live. Open any page and I'll show you around it the first time." Then stop.

## When to stop

- They say later, not now, skip or stop: "OK, we'll pick it up when you're ready." and stop. "Set up my company."
  again starts from what is still missing.
- A reply that does not answer: ask once more in other words, then go on to the next step.

## Never

- Ask about keys, sign-ins, computers or models: their plan is connected, and Agent Ops raises the rest.
- Send, post, spend or reach anyone outside the team. A draft is a draft until their own yes in the Inbox.
- File setup questions as tasks with asks, or have more than one question open.
