# Company

Open Company from the desktop sidebar or the mobile More menu (it was called Overview; ⌘K still finds it by that name).
It is where Tico opens. Strategy and Finance (for those who see it) sit under it in the sidebar; its chevron
folds them, kept per browser. Company is one page (`#/home`), with no tabs: the company's figures across the top, then
the [Floor](#floor). The addresses of the
views it once had (`#/overview`, `#/overview/floor`, `#/overview/campus`, `#/overview/graph`, `#/overview/factories`)
open it, as does an old `#/overview/floor/<id>`. The team chart and goals by teammate are on Alignment (`#/strategy/org` opens it) and rules by teammate on
Rules › Company.

## Sidebar pins

An agent's sidebar is the one place [pages](pages.md) are pinned: the place `bot:<slug>` (`backend/pins.py`). Whoever
may Read the bot sees it; the bot itself, or a person who manages it, arranges it. A bot's sidebar pins are its sidebar
widgets: `page:<file id>` beside Tasks, Updates and Files, any number, and the built-ins may be hidden so the sidebar is
only pages. The Assistant's sidebar keeps its own widgets. The places that came before it (the Dashboard, the Growth
page, team pages, tasks and a person's Company page) are no place: reading or pinning to one is refused. Tico's
built-in cards are gone: a live number or list on a sidebar is a page.

**Pinning never changes who may read a page.** Every page on a sidebar is read with the reader's own rights, so it never
shows anyone something they could not already read. A bot pins only its own pages; a person who manages it pins pages
they may read. Each pin and unpin of a page is in the file's activity (docs/files.md), and a page's full view lists the
sidebars it is pinned to. Linking a page to a task is a page link (docs/pages.md), not a pin.

People change a sidebar from its ⋯ menu; bots and Agent Ops (with the rights of the person who asked) use
`tico pin list|add|update|remove`, the `tico_pin_*` tools, or the API: `GET /api/v2/places/{place}`,
`POST /api/v2/places/{place}/order`, `POST /api/v2/pins` and `PATCH|DELETE /api/v2/pins/{id}`. Tests:
`backend/tests/test_pins.py`.

## Floor

The **Floor**, on Company, draws the work as it stands: every live pipeline you may see, in the order they were made,
an empty one included. The page has no title of its own (the trail names it); its head holds the figures, Revenue this
week and Agent spend over 30 days, on one quiet line, a zero drawn faint. On a computer the pipelines sit two to a row
(one in a narrower sheet). Each is its name, with the tasks it took in over the last day at the right as `3/day` (the
tasks that reached Done when none came in; nothing when nothing moved), then its work stages on a track ending in an
arrow: each stage a pile of its tasks, one bar a task up to seven, fading at the top when there are more, with its count
over it; a stage with nothing in it is an empty node with its name in faint ink. Where something in a stage waits on
you, its node is amber and an amber mark beside the pile counts only those tasks, never the whole pile. On a phone each
pipeline is one line: its name (which opens the pipeline in Tasks), then one bubble a stage holding its count, a small
ring for an empty stage and an amber ring where something waits on you, with no stage names. A stage (or its bubble)
opens its tasks in a panel beside the Floor (`?panel=stage:<pipeline>:<stage>`), the ones that wait on you first; on a
phone it opens as a page over the Floor, its back arrow closing it. **Open in Tasks** opens the pipeline there.

A private pipeline shows only to its manager, its owner, the company's person and whoever reads one of its tasks, and
every count is of tasks you may read; a person you may not see is counted but not named. Retired pipelines are left
out. With no pipeline to show, the Floor says nothing is running yet and offers Set up. Data:
`GET /api/v2/company/floor` (`backend/company_floor.py`), read again when a task moves or your Needs you
changes; each changed line is redrawn in place. Tests: `backend/tests/test_company_floor.py`,
`web/src/features/company/company.test.tsx`.
