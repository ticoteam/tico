# Team chart: humans, groups, and the bots they use

The team is everyone: humans and bots. A **group** is a sub-team, and groups can hold groups. A group holds teammates, human or
bot. This page is who is in which group, which bots each group holds, and who each bot is mainly for.

The chart in the app is the **Team** sidebar: each group is a section that opens and closes (its arrow), holding its humans
and bots, with the groups inside it below them. A human or bot with no group sits at the top. The top of the chart is not drawn as
one more level: the owner, when nobody is above them and they are in no group (else the only human nobody is above), is a
row of its own, and the groups, then the humans and bots, that report to them sit beside it rather than under it. Any other
human nobody is above follows as an ordinary row with their reports under them. With no such top person it nests as before. The built-in bots (Agent Ops, the
Librarian and the others) are the General Manager's team: the General group comes last on the chart, folded until someone opens it, with the General Manager as its first row and its reports under it. The Assistant reports to its person and sits beside the top person's other reports. The built-ins stay out of the Goals tree. **Tico Assistant** opens the Assistant from any page except its own and setup, even while the signed-out banner shows, and the Assistant hands Agent Ops what needs it;
the Librarian is reached from Docs. Settings > Agents lists them all.

Your unread messages in a one-to-one DM with a teammate show as a count on that teammate's row, for people as well as bots.

A paused bot shows a pause icon and **Paused** badge in **Settings > Agents** and beside its Team chart node. The whole chart node is dimmed. Click the badge or node to open the bot's page.
When bots' names start with the same words (the "Head of" in **Head of Product** and **Head of Sales**), those words are
muted, and on a narrow sidebar they drop out whole so each row keeps the part that tells it apart. Hover a bot to see its
whole name. A bot still onboarding has a small amber gear beside its name (**Onboarding**).
A **Recruiting** seat, a role with no bot yet ([A bot's stages](onboarding.md#a-bots-stages)), is a row with the role's title
and a **Recruiting** mark where its reporting line puts it: under its bot or human, or under the seat it reports to (a chosen
chart lays out roles under roles, `reports_to: seat:<id>`). Hover it for its job description. Under a bot you may not see
it hangs from the next row up, and it is left out of the recently-opened list.
The sidebar reads seats from `seats` on `GET /api/humans`, the same rows as `seats` on `GET /api/v2/org`.
Explicitly marked helper bots stay apart; the built-in bots are in the General group. Only the chart moves: nobody's `reports_to` and
nobody's access changes, and `tico team show` still gives each bot the `reports_to` it has.
Assigning a mailbox to a bot does not make it a helper: it stays on Team and Goals under its manager, or at the top
when nobody is above it. Its mailboxes and Slack channels are listed under its Team row. Sources whose bot is off the
chart, or not nested in the current view, appear in the separate **Message bots** section. Other bots' Slack channels
are under Slack in Tools on the bot's page.
Synced Grok Bots, Dots and Muse ([External agent sync](external-agent-sync.md)) are ordinary rows, initially under the
human who linked them. Change their manager or group the same way as for other bots (see [Groups](#groups)).
Later syncs preserve that placement. Grok's own sections and pins remain source metadata and do not create nested
groups or control chart ordering. Each row keeps its runtime mark. Your own row shows **Connect** until an external
agent of yours has reached Tico ([Connect an external agent](connect-an-agent.md)).
Bots read the same chart through `tico team show` / the `tico_team_show` MCP tool (`GET /api/v2/org`): the humans, and every bot the caller
may see (see [permissions.md](permissions.md)) with its `reports_to`, its `team` (its group's id), its `department` (its group's name)
and its `template`. `tico team show --team <group>` is that group and the groups in it. `tico human list` is the humans alone.

The chart shows each original bot in its assigned group. Personal branches appear only for their operator and are
labeled **Your branch**, including in the recent-history view and mobile team switcher. Owners and admins use the
bot's branch picker or Settings to inspect other people's branches; permission to manage a branch does not add it
to their own chart. Branches keep their own reporting relationships and work.

## Home

**Home** (`/fleet`) shows who reports to whom and how each teammate's goals are going. On a computer, open it from the
first row of the rail or the Tico logo in the title bar. On a phone, tap **≡**, then **Home**.

This page is not a teammate's Home, which is that person's or bot's public thread ([Threads](threads.md)).

Home shows the people and agents on the chart, without the Assistant and archived agents. Under each manager, people
come first, then agents, each by name.

**Views.** Home opens on **Org** and **Graph**.

- **Org** groups by teammate. **Goals** groups by goal, with each goal's subgoals under it. The company's own goals
  show only in **Goals**.
- **Graph** draws cards. **Table** lists the same teammates or goals as rows that unfold.

**Moving around the graph.** If anyone reports to you, Home starts on your card with your direct reports under it. If
nobody does, it starts at the top of the chart. Select the count on a card, such as **3 reports**, to see that
teammate's reports. The names above the card go back up one manager at a time, and **All people** (**All goals** in
Goals) goes back to the top.

**What a card shows.** The teammate's name, team and live goals (not done or dropped ones). A card with reports also has
their count and one dot for each direct report. A card without reports shows the teammate's latest update, if there is
one. Select a goal to see its status, owner, note and open tasks.

| Goal colour | Means |
|---|---|
| Green | On track |
| Yellow | At risk |
| Red | Off track |
| Gray | No check-in |

A report's dot takes the colour that most needs attention among that report's own goals: red, then yellow, then gray,
then green. An empty dot, only an outline, means the report has no goals. It says nothing about the people under them.

**Finding someone.** **At risk** keeps teammates with a yellow or red goal, or in Goals the yellow and red goals.
**Search** matches names, teams, goals and latest updates. In Graph the matches show side by side. Table keeps the
managers or parent goals above each match.

**What you can do there.**

| To | On a computer | On a phone |
|---|---|---|
| Add an agent | **Add agent** at the top, in Org | The same |
| Add a goal | **Add goal** at the top, in Goals | The same, or the target button under a teammate |
| Open a teammate's plan | The file button on their row in Table | The file button under them, in Graph or Table |
| Message a teammate | Their name or report dot, or the message button in Table | Their name, report dot or message button; the chat opens over Home |
| Assign a task to an agent | **+** on the agent's row in Table | The same |

You can add goals for yourself and anyone below you; the owner can add them for anyone and for the company. The file
button shows only when the teammate has a plan you can open. People have no **+**: it assigns tasks to agents only.

## The order of reports

A manager's reports, humans and bots, are listed in the order someone put them in, the same for everyone who views the
chart. Once someone has ordered a manager's reports, a new report, or one that moves in from another manager, goes
last there, after the ones before it, whatever its name. Under a manager nobody ordered, reports follow the chart's
own order: humans first, then bots (temporary ones last, a bot's `order` lowest first), then by name, accents and
case aside. The Goals tree, a person's page, **Updates** and `tico org order` list reports in the same order. A
manager's reports shown in a group keep that order there.

- **Ask Agent Ops** to order a manager's direct reports. For example, “List the SEO Owner before the Content Owner
  under the Head of Marketing.” Agent Ops uses your permissions to make the change.
- **Who can order reports.** The owner, the manager, anyone above the manager in the reporting line, and the person
  who runs a bot manager can order that manager's direct reports. A bot can order its own reports.
- **In the API and the tools**: `GET /api/v2/org/order/{manager}` lists a manager's direct reports in the chart's order
  (`manager` is a bot's slug or a human's id; put `bot:` or `human:` in front when one could be either);
  `PUT /api/v2/org/order/{manager}` with `{"reports": [...]}` puts them in that order. Reports left out keep their
  places, so naming two swaps those two; a name that is not a direct report is refused. `tico org order <manager>` and
  `tico org order <manager> --set a,b,c` (`tico_org_order`) do the same. Ordering never changes who reports to whom.

Groups and reporting are two things. `reports_to` says who a human or bot works for; a group says who is on which sub-team. Changing
one never changes the other.

Updates follow the chart: the bots lowest on it report first, and each manager, bot or person, writes its update from its
direct reports' ([Updates](using-tico.md#updates)).

## Groups

The **+** beside **Team** opens **Add teammate**: a **New agent** made from scratch (its name, role and computer), **Invite a
person**, or **Cloud agents** ([Adding a bot later](onboarding.md#adding-a-bot-later)). To add someone to a specific group,
choose **Add teammate** from that group's **⋯** menu. The menu also has **Rules** and, for people who manage the group,
**Access**. Open seats (`tico seat create`, or a cloud agent's request) show on the chart under their manager with a
**Recruiting** mark.

A group has no page of its own. When a group shows as a row of its own, its arrow unfolds or folds it. On a computer,
clicking the group's name opens the group's menu; on a phone, tapping the name unfolds or folds the group, and a long
press on it opens the menu. Clicking a teammate's name opens that teammate; when they have reports, the arrow beside it unfolds or
folds them.

A group is an id, a name, an optional parent group, and its teammates. A teammate is in one group at a time: putting a human or bot in a
group takes it out of the one it was in. The `org_groups` section in `registry/people.yaml` seeds the roster.
Use the group tools or API to change groups after setup.

```yaml
org_groups:
  marketing: {name: Marketing}
  seo: {name: SEO, parent: marketing}
people:
  - {id: cara, name: Cara Mendes, team: seo}     # a human's group is `team`
```

A bot's group is `team` in its entry in `registry/employees.yaml`. Use the group tools or API to change it after setup.
A bot with no group of its own is in its manager's group. Giving it an empty `team` takes it out of every group.

Owners and admins can create, rename, nest or delete groups, change their membership, and set or clear a group lead.
A lead can also move teammates within the groups they lead.

- **Ask Tico.** Tell the Assistant or Agent Ops what you want to change in plain words. For example, “Move Cara to SEO,”
  “Make SEO part of Marketing,” or “Make Cara the lead of SEO.” For a reporting line, ask Agent Ops, for example
  “Have the SEO Owner report to the Head of Marketing,” or use `tico org reports-to`. The change uses your permissions.
  An owner or admin can change a person's manager directly or approve a **Confirm** card when an agent requests the
  change.
- **In the API**: `GET /api/v2/groups` lists them with their humans and the bots you may see; `POST /api/v2/groups` adds one
  (`{"name", "parent", "add": {"people": [], "bots": []}}`); `PATCH /api/v2/groups/{id}` renames it, moves it (`"parent": ""` is the top) and
  adds or removes teammates (`"add"`, `"remove"`) and sets or clears its `"lead"`. `DELETE /api/v2/groups/{id}` removes the group.
  Its teammates and child groups move up to its parent, or to the top level if it has no parent. A group cannot go
  under itself or a group inside it, and a built-in bot cannot join one. Tico keeps the General group in place.
  The API returns 422 if you try to rename, move or delete it, or add a bot to it by hand.
- **With the tools**: `tico group list`, `tico group update [<group>] [--name] [--parent] [--lead] [--add-human] [--add-bot] [--remove-human]
  [--remove-bot]` and `tico group delete <group>` (`tico_group_list`, `tico_group_update`, `tico_group_delete`); with no group given, `update`
  creates one from `--name`. Use `--lead person:<id>` or `--lead bot:<slug>` to make a member the group's lead, or `--lead ""` to clear it.
  `tico org reports-to <bot:slug|human:id> <manager>` (`tico_org_reports_to`) changes who a teammate reports to.
- **With your Assistant.** Ask it for an org change; to delete a group, use `tico group delete` yourself or ask Agent Ops.

Naming a group in an access list (`group:legal`, [permissions.md](permissions.md)) or in a human's `primary_for` names everyone in that
group and in the groups nested in it.

**Older rosters.** Before groups there were three overlapping ideas: `teams` (a group with a root bot, everything under it), org groups
(labels on the chart) and a bot's department (its template's group, or its manager's). The first time a team
starts on this version, each becomes a group and each bot becomes a member of the group it had; a human's `team` that named no group
becomes one too. Nobody changes group and `reports_to` is not touched. It runs once and is safe to run again.

## The humans

The example team, Acme, has Ana Rivera at the root. Its groups are, for example, **Marketing**, **Product**, **Engineering**, **Sales** and
**Operations**.

Each human has a manager (`reports_to`), a group (`team`), and optionally a personal message bot. In the web
team chart, messaging icons beside humans open their matching bot's messages. A custom message bot also has its own
Team row, unless explicitly marked as a helper. Shared mailboxes such as `shared@acme.example` can stay on the roster for mail routing with
`hidden: true`, so they do not appear in the tree.

Every Acme address is `<firstname>@acme.example`. A person's own inbox is their Assistant's work, and reading a report's
mail is a grant that report gives (Tools). Each person's inbox has its
own rules in its Message automation. Photos prefer a Google Workspace Directory thumbnail
when domain-wide delegation includes `admin.directory.user.readonly`; otherwise the Slack
profile image stored on the roster.

## Bots in groups

| Group | Bots |
|---|---|
| marketing | The Head of Marketing (`growth-manager`), and under it the six channel Owners of the growth packs (SEO, Content, Email, CRO, Search Ads, Social Ads; docs/dev/pipelines-v3.md "Growth and Success") and the Video Owner, which reports to the built-in Design Owner. |
| product | The Product Manager bot and everything under it. |
| sales | Sales operations and the sales-process bots. |
| engineering | The CTO bot, which monitors CI, deploys, alerts, security and cost. |

A group's lead bot is a member like the others. Bots in no group belong to none; the human they are mainly for is `default_user`.

An operations bot such as a **COO** can span every group. It is in none, because its job is to serve all of them: it reads every bot's runs,
tracks what each is still missing, ages the queue of what needs a human, and publishes a weekly status broken out by group.
Routing a note, and writing the notes when a meeting is handed over, are **functions Tico
performs itself**, in seconds, with no run behind either.

## Who a bot is mainly for

The human to ask when that bot needs a human, and the human its work is for.

1. Every human whose `primary_for` names the bot's **group** (or a group it is nested in) or the bot's own **slug** is a primary
   human for it. More than one human on a bot is fine.
2. If nobody claims it that way, the primary human is `default_user` (the root human).

So in Acme, Ana can be primary for the marketing group, Ben Okafor for the product group, and Ana
for everything outside the groups. Cara Mendes can also claim engineering so she can talk to the
CTO bot. To hand one specific
bot to someone without giving them the whole group, put that bot's slug in their `primary_for`.

## Where notes go

A human's `bot` is where Tico sends a meeting sent with `bot_id: "auto"` (Pending's **Send to** choice, or the API). If they
have no bot, Auto uses the default bot (Assistant when active, otherwise Agent Ops). There is no separate routing model call. Pick a
named bot under the meeting's **Share** menu when the work belongs elsewhere. See [Meetings](meetings.md) for the resulting task and `backend/media.py` for the API.

## Adding a human

Owners and admins can add anyone, including people outside the team's domain. A member with **Can add humans**
([Permissions](permissions.md), on by default) can add a coworker whose email is in the team's domain. Only owners and
admins send invites, and only an owner can make someone an admin.

- **Settings → People → Add person** (owners and admins). Enter their email and, optionally, their name. Where this
  Tico can email invites, the button is **Invite**: it adds the person and emails them an invite. Otherwise it is
  **Add**: it adds them without email, and you tell them to sign in at your Tico's address with that email through your
  sign-in provider.
- **Team → + → Add teammate → Invite a person**, to pick their group and role as well. Enter their email and,
  optionally, their name, then select **Send invite**. It adds the person first, then sends the invite.
- **Ask Agent Ops** to add a coworker, for example “Add dana@acme.example to the team.” This is the way for a member
  with **Can add humans**.

The person stays on the roster when the invite can't go out: a member added them, or this Tico can't email invites.
Adding them again fails because the email is already on the roster. Instead, where this Tico can email invites, an
owner or admin sends the invite with `tico human invite <their email>` (`tico_human_invite`); otherwise they tell the
person to sign in with their email. When an admin picks **Admin** under **Role**, the person is added and invited as a member, and
only the owner can make them an admin. See [People](people.md) for sign-in and directory sync.

### First-boot seed files

`registry/people.yaml` and `registry/hub-access.yaml` seed a new team only. Editing them and redeploying does not add a human
or change sign-in rights on an initialized team. Use Settings or the Humans API for later changes.
