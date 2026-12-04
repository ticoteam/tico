# Company

Open Company from the desktop sidebar or the mobile More menu (it was called Overview; ⌘K still finds it by that name).
It is where Tico opens. Strategy, Finance (for those who see it) and Growth sit under it in the sidebar; its chevron
folds them, kept per browser. Company is one page (`#/home`), with no tabs: the company's figures across the top, then
the [Floor](#floor). The addresses of the
views it once had (`#/overview`, `#/overview/floor`, `#/overview/campus`, `#/overview/graph`, `#/overview/factories`)
open it. The team chart is on Strategy › Org (`#/strategy/org`), goals by teammate on Strategy › Goals and rules by
teammate on Rules › Company.

## Sidebar cards and pins

An agent's sidebar is the one place pages and cards are pinned: the place `bot:<slug>` (`backend/cards.py`). Whoever may
Read the bot sees it; the bot itself, or a person who manages it, arranges it. A bot's sidebar pins are its sidebar
widgets: `page:<file id>` and `card:<id>` beside Tasks, Updates and Files, any number, and the built-ins may be hidden
so the sidebar is only pages. The Assistant's sidebar keeps its own widgets. The places that came before it (the
Dashboard, the Growth page, team pages, tasks and a person's Company page) are no place: reading or pinning to one is
refused.

**Pinning never changes who may read a page.** Every card and page on a sidebar is read with the reader's own rights,
so it never shows anyone something they could not already read. A bot pins only its own pages and cards; a person who
manages it pins pages and cards they may read. Each pin and unpin of a page is in the file's activity (docs/files.md),
and a page's full view lists the sidebars it is pinned to. Linking a page to a task is a page link (docs/pages.md),
not a pin.

**Cards** are Tico's own templates with settings Tico checks; none runs a query:

| Card | Shows | Settings |
|---|---|---|
| Tasks by status | Open, and done this week | team |
| Tasks by stage | A pipeline's open tasks by stage: each stage's count and first titles, the stage list's order | pipeline, agent (only its tasks; empty for everyone's), count (titles per stage, 1 to 10, 3 by default) |
| Done per week | Tasks done each week | team, weeks (4 to 26, 8 by default) |
| Needs you | The reader's own count and top three; with a team, the items its bots are behind | team |
| Spend | This month's spend against the monthly budget | team |
| KPI | One KPI's latest value and trend | kpi |
| Automation runs | Runs in the last 24 hours, failures first | team |
| Latest pages | The newest current [pages](pages.md): not archived or replaced | team, count (1 to 10) |
| Needs attention | The reader's own Needs you: count and top five | none |
| Unread threads | Threads with something new for the reader: unread (a human message or one addressed to them) first, then bot activity | count (1 to 10) |
| My tasks | Open tasks the reader owns, the soonest due first | count (1 to 10) |
| Updates | The newest updates the reader may read, and how many are unread | count (1 to 10) |

Every card is drawn for whoever reads it, from what they may already see: tasks they may read, their own Needs you, KPIs
whose owner they may read, automations they may see. Spend shows to the owner and admins, and to a lead for a group they
lead. A card that shows the reader nothing is hidden for them.

People change a sidebar from its ⋯ menu; bots and Agent Ops (with the rights of the person who asked) use `tico card
list|add|update|remove` and `tico pin add|update|remove`, the `tico_card_*` and `tico_pin_*` tools, or the API:
`GET /api/v2/places/{place}`, `POST /api/v2/places/{place}/order`, `POST /api/v2/pins`,
`PATCH|DELETE /api/v2/pins/{id}`, `GET|POST /api/v2/cards`, `PATCH|DELETE /api/v2/cards/{id}` and
`GET /api/v2/cards/choices`. Tests: `backend/tests/test_cards.py`, `backend/tests/test_my_dashboard.py`.

## Floor

The **Floor**, on Company, draws the work as it stands. Each factory you can see is a hall, with its name set large and faint and a dim
org chart: its manager (the factory's own, else the one most of its pipelines have) over its reports on the
org chart and the teammates holding its work. Each live pipeline is a line, and each work stage a small stack of boxes standing on it, as tall as the stage is
full: relative, not one box a task, and never taller than eight (1, 3, 10 and 50 tasks stand at 1, 3, 6 and 8 boxes).
A stage with nothing in it keeps its spot as an outline. Nothing is written on the floor but each line's two rates: tasks
in at its start and tasks that reached Done at its end, as `3/day`; either flips every rate between a day and a week,
and the browser keeps the choice. Flow's mark stands over a stack that holds something waiting on you, and opens Flow on
that stage.

Point at a stack for its card: who holds the work, the stage and how many are in it, how many wait on you, and its
oldest tasks with how long each has been there (a row opens the task). A click or Enter pins the card and Escape closes
it; on a phone a tap opens it as a sheet. Pointing at a teammate in a hall's org chart lights their stacks. A hall's
name opens that factory on its own page (`#/overview/floor/<factory id>`, **Company ›** leads back): each stage there
shows one deck per teammate holding tasks in
it, their face on top, the twelve most loaded and then one deck for the rest; the stage's name is under the line with
one Flow mark beside it, and the manager and teammates are listed by name.

A factory or pipeline you may not see is not drawn: a private pipeline shows only to its manager, its owner, the
company's person and whoever reads one of its tasks, and every count is of tasks you may read; a person you may not
see is counted but not named. Pipelines in no factory are drawn last in a hall named Other, once one of them holds an
open task you may read; it has no page and no org chart. Retired pipelines are left out. Data: `GET /api/v2/company/floor` (`backend/company_floor.py`), read again when a task moves or your Needs you
changes; each changed line is redrawn in place. Tests: `backend/tests/test_company_floor.py`,
`web/src/features/company/company.test.tsx`.
