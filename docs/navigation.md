# Navigation

Where things are in the Tico web app and the desktop app. Every page has its own address (`/tasks`,
`/settings/people`) to bookmark or share. A link from the previous app (`/#/task/12`, from old mail, pushes or
bookmarks) opens the page that holds its content now. Controls appear when your rights allow the action; a card you can
read but cannot change names who can, and a page only owners and admins may open says **Owners and admins only.**

## On a computer

- **Title bar**: the Tico logo, which opens **Home**, your company (its gear opens **Settings**), Back and Forward, **Search** in the middle, where you are
  (the trail, with your recent views) and your face, which opens your menu (you, Sign out).
- **Rail**, on the left: **Home** (`/fleet`), the **Inbox** with what waits on you, the **Assistant** with your threads under it (+ starts
  one, Archived brings one back), **Tasks**, then the sections **Alignment**, **Automations**, **Calendar**,
  **Library** and **Company**, then **Team** (the org chart, or Recent first; its header has Message and Call), and
  **Help** at the foot.
- **Stage**: the page the rail picked. The Assistant is at `/`, where the app opens. A section's pages sit under a strip
  of tabs; the ones that do not fit are under More at its end.

## On a phone

The app opens on **Tasks**. The bar at the bottom holds Tico's mark (it brings the Assistant up with your threads), the
message box, and **≡**, which opens the menu: Search, Home, the Inbox, Tasks, the sections and their pages, Team,
Help, and the company and you (Settings is there).

## Shortcuts

| Keys | Does |
|---|---|
| ⌘K (Ctrl K) | Search: find a page, a teammate, a task or a doc |
| ⌘J (Ctrl J) | Go to the Assistant and type in its box |
| ⌘[ and ⌘] (Alt+← and Alt+→) | Back and Forward inside the app |
| g then r | Recent views |
| [ | Fold or unfold the rail |
| ] | Fold or unfold the widgets, or a call's side |
| ⌘⇧S | Archive the open Assistant thread |
| Esc | Close the open chat, panel or teammate window |

## Where things are

| To | Open |
|---|---|
| Give work or review a result | **Tasks** → **+** (New task); a pipeline's ⋯ → **Archived** holds its Snoozed, Done and Closed tasks |
| See what waits on you | **Inbox** (`/inbox`): tasks, threads and mail in one feed; `?section=snoozed` opens Snoozed |
| See who reports to whom and how goals are going | **Home** (`/fleet`): the first row of the rail, or the Tico logo; on a phone, **≡** → **Home** ([Home](org-chart.md#home)) |
| Ask for anything | The **Assistant** (`/`, ⌘J); it hands Agent Ops, the Librarian and the other built-ins what needs them ([The Assistant](assistant.md)) |
| Talk to a bot or a person | **Team** → their row: their chat beside their page (`/team/<who>`) |
| Talk to a bot about one task | The task's own thread: open the task from the bot's page ([Sessions](sessions.md)) |
| Add a teammate | **Team** → a team's ⋯ → **Add teammate**: New agent, Invite a person, or Cloud agents |
| Read or change the vision, goals and plans | **Alignment** → **Goals & Plans** (`/alignment`; `/company/strategy`, `/company/growth` and old Updates links open it) |
| Read or change the company's rules | **Alignment** → **Rules** (`/rules`) |
| Set who sees what, budgets and caps | **Alignment** → **Access & Budgets** (`/permissions`; `?tab=caps` is Budgets, and `/limits` opens it) |
| See or undo applied changes | **Alignment** → **Changes** (`/improve`) |
| Add or edit a routine | **Automations** → **Routines** → **Add routine** (`/company/routines`, [Routines](routines.md)) |
| See every routine run | **Automations** → **Routines** → **Runs** |
| See what Tico runs on its own | **Automations** → **Routines** → **System jobs** ([System routines](system-routines.md)) |
| Receive a webhook | **Automations** → **Routines** → **Webhooks** → **Add webhook**; outgoing webhooks are in **Library** → **Apps** ([Webhooks](webhooks.md)) |
| See what Listening heard, or its watches | **Automations** → **Listening** (`/company/listening`; `/company/market` opens it) ([Listening](listening.md)) |
| See meetings and the calendar | **Calendar** (`/calendar`) ([Meetings](meetings.md)) |
| Connect or review a tool, key or connection | **Library** → **Apps** (`/library/tools`) ([Connect tools](connect-tools.md#tools-list)) |
| Connect your Google account, or the whole Workspace (admins) | **Library** → **Apps** → **Email** (`/library/tools?tool=mailbox`): **Connect Google**, or **Connect Workspace** |
| Find a file or page any bot made | **Library** → **Files** (`/library/files`); search finds text inside ([Files](files.md#library--files)) |
| Open a page full size | Tap its card; `/library/pages?file=<id>` ([Pages](pages.md)) |
| See the team's skills | **Library** → **Skills** (`/library/skills`) |
| See the company's figures and how full each stage is | **Company** → **Overview** (`/company`): the figures, then the [Floor](overview.md#floor) |
| Finance, products, risk, contacts, usage | **Company** → **Finance**, **Products**, **Risk**, **Contacts** or **Usage** |
| Read a mailbox a bot works | **Mail** (`/threads/mail`) |
| See every tag | `/tags` |
| Pin a page to a bot's sidebar | The bot's sidebar ⋯, or `tico pin add bot:<slug>` ([Company](overview.md#sidebar-pins)) |
| Change a bot's model, effort, owners or status | **Settings** → **Agents** (built-ins are marked **Built-in**) |
| Choose the default model | **Settings** → **Agents** → **Defaults** |
| Register or remove a computer | **Settings** → **Computers** → **Add computer**; open a computer to remove it |
| Stop a hosted server when idle | **Settings** → **Computers** → **Sleep when idle** ([Account](account.md#sleep-when-idle)) |
| Add plans and API keys, and choose one for an agent | **Settings** → **Providers**, then **Paid by** on the agent or `tico subscription set` ([Subscriptions](computers.md#subscriptions)) |
| Connect the Tico AI Gateway | **Settings** → **Providers** → **Tico Gateway** ([Tico AI Gateway](ai-gateway.md)) |
| Sign a computer in to an AI tool | The agent's **Computer** tab, or **Settings** → **Computers** → the computer → **Sign in** ([Computers](computers.md)) |
| Add or manage people | **Settings** → **People** |
| Make a token for an external agent | **Settings** → **Account** → **API tokens** ([Connect an external agent](connect-an-agent.md)) |
| Check problems and recovery | **Settings** → **Status** → **Health** (`/settings/status`; `?view=monitor` and `?view=history` are Monitor and History) |
| Message Tico support | **Help** at the foot of the rail (phone: Help in the ≡ menu) |

![General selected in Settings, with Team, Tico company, Assistant and Privacy cards](images/settings-stage1/settings-general.png)

*Synthetic Acme example. Settings opens on General.*

## Settings

Settings opens on **General** (on a phone, on the list of sections). Its sections, in order: General, People,
Agents, Computers, Providers, Issue sync, Modules, Social, then Account, Security, Billing, then Status (Health, Monitor
and History) and Changelog (`web/src/features/settings/sections.ts`). Each is at `/settings/<section>`, such as
`/settings/issue-sync`.

## The menu's Team list

The rail's **Team** list keeps each face in its colour. A thin ring that breathes marks a teammate working now. In
**Org**, faint guides show who reports to whom; a row with reports has a chevron at its right that closes them, and a
closed row shows how many it holds. The list fades out above **Help**. On a phone the menu sheet shows the Inbox count
in the same amber pill, and the **Team** row shows the faces of those working now (four at most) until it is opened.
The phone's bottom bar shows Tico's mark with no count.

## Tags

`/tags` lists every tag and when it was last used. Task chips show the label and metadata; open a chip in task details
to see its checklist and related tasks. A **Tag** filter narrows a pipeline's tasks by key. Tag owners and task movers
can tick and edit its notes.

See [Using Tico](using-tico.md), [Credentials](credential-vault.md) and [Updates](updates.md).
