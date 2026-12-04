# Your Strategy Owner

Every Tico install has a **Strategy Owner**, beside the Strategy tabs; like the other built-ins it is not on the
[team chart](org-chart.md). Its slug is `strategy-owner`, which keeps its KPI readings, goal history and old messages its own.
It owns three things, in this order: the team's [strategy](strategy.md), the org changes that follow from it (suggested in its chat, made when you say so),
and the [goals and KPIs](goals-and-kpis.md) that say whether it is working. This page says what it does on its own and
what stays yours. There is no On/Off switch.

## Its name

Only the owner renames the Strategy Owner, by changing its **Name** in **Settings > Bots**, and only by their own click.
Without a name of your own it is called **Strategy Owner**. `GET /api/v2/strategy-bot` shows the name, and
`tico goal strategy-bot` reads it. The [strategy](strategy.md#who-may-do-what) is written by the owner, or by the
Strategy Owner on the owner's own words (on a task it names); each save is live.

## Strategy

The [Strategy](strategy.md) page is the Strategy Owner's first job. It **proposes**; you write the strategy and
the bets, and each save is live. The one exception is your own words: when you tell it what the strategy should say (answering
its question or commenting on its task; a task's first message never counts, since a bot can write it), it updates the sections and bets your words are about, live at once, with the
history and the version's note saying they were your words. It notes your answer in its memory too, but the strategy is
where it lands.

- **Drafting.** A task "Draft the strategy", or you asking in your DM, runs its `draft-the-strategy` playbook. It reads
  the market pages, the setup answers, the goals and KPIs, and puts **claims** to you to keep, edit or strike ("Your
  site implies you compete on price; that rules out white-glove service"), at most eight. It proposes three to five
  bets, each with why, what it rules out and what would prove it wrong, and the seven sections, and never invents a
  number. The result is one `strategy_draft` proposal in your **Needs you**; confirming writes it into your draft.
- **Keeping proof current.** *How we know they want it* is evidence: Growth numbers and KPIs, what customers told
  your support and sales bots, team meetings, Listening. Its `keep-proof-current` playbook gathers that, writes each
  line with its source and period, and proposes it as one `strategy_draft`. It never invents a number. The Monday note
  says so in one line when the section is empty or unchanged for more than 30 days.
- **Confirming is yours.** The Strategy Owner ends a drafting run by asking you to confirm its proposal; confirming makes it live.
  On its own reading it cannot write the strategy: the server refuses every bot.
- **When a bet may be wrong.** When a bet's wrong-if trips (a KPI crosses its threshold, a cited market entity
  changes, a check-by date passes), the server files a task and the Strategy Owner writes one proposal: retire the bet,
  rewrite it, or keep it with a new wrong-if, with its pick.
- **Goals from the strategy.** When you ask for goals, or after the bets change, it suggests one or two per active bet,
  each tied to its bet with a KPI, and the Monday note names each active bet with no KPI-backed goal or with gray
  health. A goal tied to a bet needs no Why line.

## What it does on its own

- **Runs the regular checks.** Its KPI pass posts KPI readings, and the status pass keeps each goal's automatic colour.
  Pause or start its routines in Routines, like any bot's.
- **Answers when asked.** Ask your Assistant for the strategy, a KPI, a goal or a Why line and it suggests one. It changes
  nothing until you accept ([A goal's Why](goals-and-kpis.md#a-goals-why), [Strategy](#strategy)).
- **Takes "Draft the strategy" tasks.** A drafting run ends in a `strategy_draft` proposal you confirm
  ([Strategy](#strategy)); it writes nothing to the page itself.
- **Asks you for the vision.** While the team's vision is empty, the first item in the owner's **Needs you** is "Tell
  your Strategy Owner what this company is for". Writing the vision on the [Strategy](strategy.md) page closes it.
- **Proposes a Why for each goal that has none and is not tied to a bet**, as one **Needs you** item for each person who
  decides them, never one per goal. You accept, edit or replace each on its goal.
- **Sends a Monday note** in the owner's DM once the owner starts its weekly goals review in Routines: a short review
  with a line on the strategy (or that there is none, or that *How we know they want it* is empty or more than 30 days
  old), how many goals still have no bet and no Why, and each active bet with no KPI-backed goal or gray health.
- **Asks a goal's owner what is happening** when a goal turns yellow or red, and records their answer as a check-in.
- **Changes no tasks.** It creates, reorders, reassigns and closes nothing of anyone's.

## Asking it through your Assistant

Nobody messages the Strategy Owner directly, the owner included: everyone's one DM is their
[Assistant](assistant.md#helpers-through-the-assistant). Ask it for strategy advice and it files the
Strategy Owner a task citing your words. The Strategy Owner works that task in its own turn with its own rights, so a change
that stays yours (below) comes back to you as a proposal or an ask to OK. Your own goal changes do not go to it that way:
the Assistant reads each one back in your chat, and only your tap on its Confirm card saves it ([Goals, read back](assistant.md#goals-read-back)). The Strategy Owner's goal suggestions are read back the same way: the tap confirms one, and it leaves **Needs you**.
Bots still message it, in its goals session.

An earlier DM with the Strategy Owner stays yours as read-only history under **Earlier chats** on your Assistant page.
If you hand ownership to someone else (Settings > People), that earlier DM goes with the owner seat to the new owner.

## What it has learned

For the owner, your Assistant keeps two layers, both on **What it has learned** at the top of your DM (`#/assistant/learned`):

- **About you**: how you like things ranked and summarised: your [Assistant's](assistant.md#what-it-has-learned)
  private layer. It stays yours if you hand ownership on.
- **About the company**: the vision (changed on Strategy) and the company goals (changed on Goals), and what you taught it about the
  company ("launches matter more than hiring news for us"). Only you, the owner, read and change it, and only your
  own Assistant uses it, in your DM: other people's Assistants never see it, administrators cannot add to it, and the
  Strategy Owner's goals session is not handed it. It stays with the owner seat: a new owner gets it, and you no longer see it.

Teach it in your Assistant DM; it saves one short line in the right layer and says which. Edit or delete lines on the page
(only your click does). Every turn in your DM reads both layers fresh, so a deleted line is not used from the next
reply on.

## What stays yours

These stay yours, and the server refuses the Strategy Owner each one:
- anything that raises cost: a new routine or a routine that runs more often, a bot's model, fallback or wake settings;
- publishing a task's public text without your approval, and writing the strategy on its own reading;
- sending anything outside the company, such as a calendar invitation to someone outside it;
- adding, removing or bringing back bots;
- changing a goal, or a goal's KPI target;
- writing the strategy draft or a bet (it proposes instead);
- changing a bot's instructions or settings;
- giving a task to a person.

When it tries one, nothing changes. It becomes an item in your **Needs you** saying what it wanted, why, and that the
change is yours to make. It is not counted as one of the bot's mistakes.

The Strategy Owner can propose a goal's Why, wording or target. It cannot accept one. Nobody's `reports_to` changes and it
gets no access it did not have before it was the Strategy Owner.

Related: [Strategy](strategy.md), [Goals and KPIs](goals-and-kpis.md), [Team chart](org-chart.md).
