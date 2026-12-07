# Navigation

The current paths in Tico. Settings is under your email and opens on General; each tab has its own address,
shown in the address bar while the tab is open (`/settings/people`, `/settings/providers`), to bookmark or share, and a tab you can't see opens General with **That page is for admins**.
Tools is in the sidebar.
Controls appear when your rights allow the action. A card you can read but cannot change names who can.
For example, Repositories says **Ask Ana Rivera to connect GitHub** when Ana owns the team.

| To | Open |
|---|---|
| Give work or review a result | Tasks → + (New task), You, a pipeline (columns or list), or its Done column at the far right |
| Talk to a bot about one task | Bot's Home → tap the task's row ([Sessions](sessions.md)) |
| See or link a task's sessions | Task → Sessions +; ⋯ → Copy session ID |
| Add or edit a Routine | Automations → New automation ([Routines](routines.md)) |
| See what Tico runs on its own | Automations → System jobs ([System routines](system-routines.md)) |
| Receive a webhook, or send events out | Automations → Incoming webhooks, or Tools → Add tool → Outgoing webhook ([Webhooks](webhooks.md)) |
| Keep webhooks while the server is off | Settings → Providers → Tico Gateway → Webhooks |
| Stop a hosted server when idle | Settings → Computers → Sleep when idle ([Account](account.md#sleep-when-idle)) |
| See or change what wakes a bot | Automations → What wakes bots, or What wakes <bot> |
| Add, assign or set up a bot | Team → + → New agent; then the bot's page |
| Change Instructions | Bot → More → Instructions → Edit Instructions → Ask Agent Ops to change |
| Change model, effort, owners or status | Settings → Bots |
| Register or remove a Computer | Settings → Computers → Add computer; open a computer → Revoke computer |
| Add a subscription (Connect or paste) and choose it for an agent | Settings → Providers → Add, then **Paid by** on the agent or `tico subscription set` ([Subscriptions](computers.md#subscriptions)) |
| Sign a computer in to an AI tool | Agent → Computer → This computer’s sign-in ([Computers](computers.md)) |
| Change company turn limits | Usage → Limits |
| Check problems and recovery | Settings → General → Health → Details (`#/settings/health`) |
| Store a Credential and grant it | Tools → Add → Key; then open it under the Keys filter → Access → Grant access |
| Connect or review a Tool | Tools; Slack channels are under Tools → Slack channels |
| Add or manage people and member rules | Settings → People |
| Connect your Google account, or the whole Workspace (admins) | Library → Tools → Email (`/library/tools?tool=mailbox`): **Connect Google** on Your account, or **Connect Workspace** for the whole Workspace; ⋯ > Google OAuth app sets the company's own sign-in app |
| See and manage every mailbox, Tico address, number and mailing address | Tools |
| Add plans and API keys | Settings → Providers |
| Choose the default model | Settings → Agents → Defaults |
| Connect the Tico AI Gateway | Settings → Providers → Tico Gateway → Change ([Tico AI Gateway](ai-gateway.md)) |
| Connect your External agent | Connect an external agent beside your email |
| Review message work | Message bots → mailbox or channel |
| Read or write team knowledge | Docs → Internal docs; outside sources are Linked docs |
| Find a bot, human or page | ⌘K, or Search in the sidebar: its icon at the end of the **Tico Assistant** row, or its own row on the Assistant page, during setup and where no person has loaded (phone: in More) |
| Find a file or page any bot made | Library → Files (`#/library/files`); search finds text inside ([Files](files.md#library--files)) |
| See every tool and connection, who uses it and its status | Tools (`#/tools`) ([Connect tools](connect-tools.md#tools-list)) |
| Pin a page or card to a bot's sidebar | The bot's sidebar ⋯, or `tico pin add bot:<slug>` ([Company](overview.md#sidebar-cards-and-pins)) |
| See how full each stage is and who holds it | Company's Floor: every live pipeline, a stage opens its tasks ([Company](overview.md#floor)) |
| See the team chart | Alignment (`/alignment`; `#/strategy/org` and `/company/strategy/org` open it) |
| Open a page full size | Tap its card, or `#/page/<id>` ([Pages](pages.md)) |
| Read or write the team's strategy | Company → Strategy (`#/strategy`); the owner writes it, each save live, the Strategy Owner proposes ([Strategy](strategy.md)) |
| See the market, its watches, or ask the Librarian about it | Company → Market (`/company/market`; `#/market`, `#/strategy/market` and `/company/listening` redirect there) |
| See growth numbers, or marketing tasks | Company → Strategy, under the strategy (`/company/strategy`; `#/growth` and `/company/growth` open it) ([Growth](growth.md)). Marketing tasks are on the Tasks page, type Marketing |
| Review goals and KPIs | Goals; a goal's **Bet** picker links it to a strategy bet |
| Message Tico support | **?** beside Search (phone: More drawer, beside Search), or any `#/support` link |

All four system bots appear as **Built-in** in Settings > Bots. Neither Assistant nor Agent Ops has a rail entry: **Tico Assistant**
(the sidebar's bottom row, ⌘J; **Assistant**, the phone's middle tab) opens your Assistant over any page except the Assistant page and setup, even while the signed-out banner shows, `#/assistant`
opens it full page, and the Assistant hands Agent Ops what needs Agent Ops;
the Strategy Owner is on Goals and proposes Strategy, and Ask the Librarian is on Docs and on Strategy's Market tab. The Strategy Owner is at the top of the team chart; the other three stay out of it.
Repeating message work appears under **Message bots**.
An older app may show Instructions under the bot's Docs tab; the action is still **Edit Instructions**.
Removing a Computer revokes its registration and leaves its local files and bots in place.
See [Using Tico](using-tico.md), [Credentials](credential-vault.md) and [Updates](updates.md).

![General selected in Settings, with Team, Tico company, Assistant and Privacy cards](images/settings-stage1/settings-general.png)

*Synthetic Acme example. Settings opens on General.*

## The menu's Team list

The menu's **Team** list keeps each face in its colour. A thin ring that breathes marks a teammate working now. In
**Org**, faint guides show who reports to whom; a row with reports has a chevron at its right that closes them, and a
closed row shows how many it holds. The list fades out above **Help**. On a phone the menu sheet shows the Inbox count
in the same amber pill, and the **Team** row shows the faces of those working now (four at most) until it is opened.
The phone's bottom bar shows Tico's mark with no count.

## Tags

**Settings > Tasks** (under **Task tags**) lists templates and task tags and creates new ones. Task chips show the
label and metadata; open a chip in task details to see its checklist and related tasks. A
**Tag** filter narrows a pipeline's tasks by key. Templates have **Make a tag** to create a separate
checklist with its own metadata. Tag owners and task movers can tick and edit its notes.
