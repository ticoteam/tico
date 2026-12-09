"""Connections: every way the outside world reaches this company, gathered for Tools (backend/api_tools.py
`GET /api/v2/tool-index`, which replaced Library › Connections and its `/api/v2/connections`).

The sources gather rows from where each connection already lives: the Slack app, the GitHub App, the
mailboxes the server reads, Tico addresses and numbers, the meeting importers, incoming webhooks (triggers), outgoing
webhooks, the physical-mail intake and Listening. A row says what it is, whether it works, whose it is, who reads what
it brings in, the bots on it and where to change it:

    {id, kind, name, detail, status, scope, readers, bots: [{slug, name}], more_bots, configure, can_configure}

`scope` is `company`, `team` or `person`; `readers` is who reads what comes in, in words. `status` is `on`, `off`,
`waiting`, `error` or `paused`. `configure` is the app address of the existing card that changes it. A Tico address
or number's row also says its `channel` (`email` or `sms`): both open the same page under Tools.

Who sees which rows: the owner and admins see every row; anyone else sees their own (their mailbox, the webhooks they
made) and the company's rows they may read: Slack and GitHub once connected, a Tico address or number in their audience
(backend/inbound.py), meeting importers for whoever reads meetings, incoming webhooks except Finance's, the
physical-mail intake, and Listening when they receive or read a destination. Bots listed are only ones the reader may
see. The list is paged (`limit`, `cursor`) and byte-capped like every list. Each source reads its rows in a stable
order with the reader's visibility already applied, from where the cursor left off (`<source>` or `<source>:<key>`), so
no row is lost past a page and no page is empty while more follow.
"""

from .store import H, Problem, encode

LIMIT_MAX = 100
BYTES_MAX = 256 * 1024
BOTS_MAX = 20  # bots named on one row; `more_bots` counts the rest
SCAN_MAX = 500  # bots read for one row (GitHub repository access)
KINDS = ("slack", "github", "mailbox", "inbox", "meetings", "trigger", "webhook", "postal", "listening", "slack_link")


def table(c, name):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def columns(c, name):
    return {r[1] for r in c.execute(f"PRAGMA table_info({name})")}


class View:
    """One reader: who they are and what they may see, worked out once."""

    def __init__(self, c, auth, who, settings):
        self.c, self.auth, self.who, self.settings = c, auth, who, settings
        self.person = who.role in ("owner", "human")
        self.admin = who.role == "owner" or (who.role == "human" and bool(auth.bot_admin(who)))
        self._seen = None
        self._names = {}
        self._hidden = None

    @property
    def hidden(self):
        """The Tico addresses and numbers narrowed to a group the reader is not in (backend/inbound.py)."""
        if self._hidden is None:
            from . import inbound

            self._hidden = (
                inbound.hidden_inboxes(self.c, self.who, self.auth) if table(self.c, "inbound_inboxes") else set()
            )
        return self._hidden

    def bots(self, slugs):
        """The bots among `slugs` the reader may see, named, at most BOTS_MAX; and how many more there are."""
        slugs = [s for s in dict.fromkeys(slugs) if s]
        if not slugs:
            return [], 0
        seen = self.auth.bot_accesses(self.c, self.who, slugs)
        shown = [s for s in slugs if (seen.get(s) or {}).get("see")]
        names = self.names("bot:" + s for s in shown[:BOTS_MAX])
        return [{"slug": s, "name": names.get("bot:" + s) or s} for s in shown[:BOTS_MAX]], max(
            0, len(shown) - BOTS_MAX
        )

    def names(self, actors):
        from . import names

        wanted = {a for a in actors if a and a not in self._names}
        if wanted:
            self._names.update(names.lookup(self.c, wanted))
        return self._names

    def name(self, actor):
        return self.names([actor]).get(actor) or H.actor_id(actor)


def row(kind, ident, name, status, scope, readers, configure, *, detail="", bots=(), more=0, can=False):
    return {
        "id": kind + ":" + ident if ident else kind,
        "kind": kind,
        "name": name,
        "detail": detail,
        "status": status,
        "scope": scope,
        "readers": readers,
        "bots": list(bots),
        "more_bots": more,
        "configure": configure,
        "can_configure": bool(can),
    }


def keyed(rows, after, n):
    """At most `n` of a small source's rows past `after`, as (key, row) by key: its key is the row id's ident."""
    pairs = sorted((r["id"].partition(":")[2], r) for r in rows)
    return [(k, r) for k, r in pairs if after is None or k > after][:n]


# ---- each source: (v, after, n) -> up to n (key, row) pairs past `after`, by key, only rows the reader may see


def slack(v, after, n):
    return keyed(slack_rows(v), after, n)


def slack_rows(v):
    from . import channel_hooks

    slack = channel_hooks.slack()
    state = slack.status(v.c)
    if not state["configured"] and not v.admin:
        return []
    readers = []
    if table(v.c, "slack_channels"):
        readers = [bot for entry in slack.listing(v.c) for bot in entry["readers"]]
    bots, more = v.bots(readers)
    status = {"off": "off", "waiting": "waiting", "connected": "on"}.get(state["state"], "error")
    return [
        row(
            "slack",
            "",
            "Slack",
            status,
            "company",
            "Everyone",
            "#/tools/slack",
            detail=state["message"] if status == "error" else "",
            bots=bots,
            more=more,
            can=v.who.role == "owner",
        )
    ]


def github(v, after, n):
    return keyed(github_rows(v), after, n)


def github_rows(v):
    app_row = (
        v.c.execute("SELECT org, installation_id FROM github_app WHERE id='app'").fetchone()
        if table(v.c, "github_app")
        else None
    )
    if not app_row and not v.admin:
        return []
    slugs = (
        [r[0] for r in v.c.execute("SELECT DISTINCT bot FROM bot_repo_access ORDER BY bot LIMIT ?", (SCAN_MAX,))]
        if app_row and table(v.c, "bot_repo_access")
        else []
    )
    bots, more = v.bots(slugs)
    status = "off" if not app_row else "on" if app_row["installation_id"] else "waiting"
    return [
        row(
            "github",
            "",
            "GitHub",
            status,
            "company",
            "Bots with repository access",
            "#/tools/github",
            detail=app_row["org"] if app_row else "",
            bots=bots,
            more=more,
            can=v.who.role == "owner",
        )
    ]


def mailboxes(v, after, n):
    return keyed(mailbox_rows(v), after, n)


def mailbox_rows(v):
    """The mailboxes the server reads: each person's (their message bot's, else their own connected one) and each
    shared inbox, with the bots that hold a grant on it. A person's row shows with no message bot."""
    from . import channel_hooks

    mail = channel_hooks.mail()
    boxes = [dict(box) for box in mail.person_mailboxes(v.c)]
    listed = {box["address"] for box in boxes}
    shared = [
        {"address": r["address"], "person_id": None, "bot": ""}
        for r in v.c.execute("SELECT address FROM mailboxes WHERE kind='shared' AND status='active' ORDER BY address")
        if r["address"] not in listed
    ]
    boxes += shared
    if not boxes:
        return []
    granted = {}
    for bot, addresses in mail.bot_mailboxes(v.c).items():
        for address in addresses:
            granted.setdefault(address, []).append(bot)
    mine = set() if v.admin else set(mail.visible_addresses(v.c, v.who)) if v.person else set()
    synced = {
        r["address"]: {"synced_at": r["checked_at"], "error": r["check_error"]}
        for r in v.c.execute("SELECT address, checked_at, check_error FROM mailboxes")
    }
    out = []
    for box in boxes:
        address = box["address"]
        slugs = [s for s in dict.fromkeys([box["bot"], *sorted(granted.get(address) or [])]) if s]
        if not (v.admin or address in mine or v.who.actor in {"bot:" + s for s in slugs}):
            continue
        state = synced.get(address)
        status = "error" if state and state["error"] else "on" if state and state["synced_at"] else "waiting"
        bots, more = v.bots(slugs)
        person = box["person_id"]
        out.append(
            row(
                "mailbox",
                address,
                address,
                status,
                "person" if person else "company",
                v.name("human:" + person) if person else "Shared inbox",
                "#/tools/mailbox/" + address,
                detail=state["error"] or "" if state else "",
                bots=bots,
                more=more,
                can=v.admin or bool(person) and v.who.actor == "human:" + person,
            )
        )
    return out


def inboxes(v, after, n):
    """Tico addresses and numbers the reader is in the audience of; each links to its page under Tools (one page for
    both, #/tools/number/<id>)."""
    from . import groups as G
    from . import inbound

    if not table(v.c, "inbound_inboxes"):
        return []
    clause, values = inbound.without("inbox_id", v.hidden)
    groups = G._roster(v.c).get("org_groups") or {}
    out = []
    for r in v.c.execute(
        "SELECT * FROM inbound_inboxes WHERE state<>'released' AND inbox_id>? AND "
        + clause
        + " ORDER BY inbox_id LIMIT ?",
        (after or "", *values, n),
    ):
        team = r["audience"] == "team" and r["group_id"]
        readers = (groups.get(team) or {}).get("name") or team if team else "Everyone"
        status = (
            "on" if r["state"] == "active" else r["state"] if r["state"] in ("off", "error", "paused") else "waiting"
        )
        page = "#/tools/number/" + r["inbox_id"]
        out.append(
            (
                r["inbox_id"],
                row(
                    "inbox",
                    r["inbox_id"],
                    r["name"],
                    status,
                    "team" if team else "company",
                    readers,
                    page,
                    detail=r["address"],
                    can=v.admin,
                )
                | {"channel": r["kind"]},
            )
        )
    return out


def meetings(v, after, n):
    return keyed(meeting_rows(v), after, n)


def meeting_rows(v):
    from .channel_hooks import calls
    from .updates import meeting_reader

    if not (v.admin or meeting_reader(v.who)):
        return []
    saved = {r["source"]: dict(r) for r in v.c.execute("SELECT * FROM meeting_importers")}
    now, out = H.now(), []
    for source, spec in calls().importers().items():
        cfg = saved.get(source)
        if not cfg:
            continue
        health = v.c.execute(
            "SELECT last_succeeded_at,last_error,detail FROM service_health WHERE service=?", ("recording:" + source,)
        ).fetchone()
        state = calls().importer_status(bool(cfg.get("enabled")), health, spec["interval"], now)
        status = {"syncing": "on", "delayed": "error"}.get(state, state)
        out.append(
            row(
                "meetings",
                source,
                spec["name"],
                status,
                "company",
                "Meeting attendees",
                "#/meetings",
                can=v.who.role == "owner",
            )
        )
    return out


def triggers(v, after, n):
    """Incoming webhooks (backend/triggers.py): everyone may read them, Finance's only a finance admin."""
    from . import triggers as T

    if not table(v.c, "triggers") or not (v.person or v.who.role == "bot"):
        return []
    sql = "SELECT * FROM triggers WHERE deleted_at IS NULL AND id>?"
    if "consumer" in columns(v.c, "triggers") and not T._finance_admin(v.c, v.who):
        sql += " AND coalesce(consumer,'')<>'finance'"
    out = []
    for r in v.c.execute(sql + " ORDER BY id LIMIT ?", (after or "", n)):
        out.append(
            (
                r["id"],
                row(
                    "trigger",
                    r["id"],
                    r["name"],
                    "on",
                    "company",
                    "Everyone",
                    "#/automations/webhooks/" + r["id"],
                    detail="Incoming webhook",
                    can=v.person and (v.admin or r["created_by"] == v.who.actor),
                ),
            )
        )
    return out


def webhooks(v, after, n):
    """Outgoing webhooks (backend/webhooks.py): an admin sees every endpoint, anyone else their own."""
    if not table(v.c, "webhooks"):
        return []
    sql, args = "SELECT * FROM webhooks WHERE deleted_at IS NULL AND id>?", [after or ""]
    if not v.admin:
        sql += " AND (created_by=? OR requested_by=?)"
        args += [v.who.actor, v.who.actor]
    out = []
    for r in v.c.execute(sql + " ORDER BY id LIMIT ?", (*args, n)):
        status = "paused" if r["paused_reason"] else "on" if r["enabled"] else "off"
        out.append(
            (
                r["id"],
                row(
                    "webhook",
                    r["id"],
                    r["name"],
                    status,
                    "person",
                    v.name(r["created_by"]),
                    "#/tools/webhooks/" + r["id"],
                    detail=r["host"],
                    can=v.person and (v.admin or r["created_by"] == v.who.actor),
                ),
            )
        )
    return out


def postal(v, after, n):
    return keyed(postal_rows(v), after, n)


def postal_rows(v):
    """Physical mail, when this company takes it: explicit Read grants and each letter's task readers."""
    if not table(v.c, "mail_intake") or not v.person:
        return []
    intake = v.c.execute(
        "SELECT m.inbox_id, i.address FROM mail_intake m LEFT JOIN inbound_inboxes i "
        "ON i.inbox_id=m.inbox_id WHERE m.singleton=1"
    ).fetchone()
    if intake and intake["inbox_id"] in v.hidden:  # its inbox is narrowed to a group the reader is not in
        intake = {"inbox_id": intake["inbox_id"], "address": ""}
    letters = table(v.c, "mail_items") and v.c.execute("SELECT 1 FROM mail_items LIMIT 1").fetchone()
    if not intake and not letters:
        return []
    return [
        row(
            "postal",
            "",
            "Physical mail",
            "on",
            "company",
            "Read grants and each letter's task readers",
            "#/tools/address/intake",
            detail=(intake["address"] or "") if intake else "",
            can=v.admin,
        )
    ]


def listening(v, after, n):
    return keyed(listening_rows(v), after, n)


def listening_rows(v):
    """Listening: one row while any listening is on, for admins and the listenings' owners. Its state is the worst
    of their sources': a blocked or failed read shows as an error, one limited or not read lately as waiting."""
    from . import listening as L

    if not (table(v.c, "listening_sources") and table(v.c, "automations")):
        return []
    owners = [
        r["owner_id"]
        for r in v.c.execute(
            "SELECT DISTINCT owner_id FROM automations WHERE deleted_at IS NULL AND enabled=1 "
            "AND trigger_type='listening' ORDER BY owner_id"
        )
    ]
    actors = {"human:" + o[7:] if o.startswith("person:") else o for o in owners}
    if not owners or not (v.admin or v.who.actor in actors):
        return []
    worst = L.worst(v.c)
    status = "error" if worst in ("blocked", "error") else "on" if worst == "ok" else "waiting"
    words = {
        None: "No sources",
        "ok": "",
        "blocked": "A source was blocked",
        "error": "A source failed",
        "rate_limited": "A source was rate limited",
        "overdue": "A source was not read lately",
    }
    bots, more = v.bots(H.actor_id(a) for a in sorted(actors) if a.startswith("bot:"))
    people = [a for a in sorted(actors) if a.startswith("human:")]
    readers = ", ".join(v.name(a) for a in people[:5]) or "Its bots"
    return [
        row(
            "listening",
            "",
            "Listening",
            status,
            "company",
            readers,
            "#/listening",
            detail=words[worst],
            bots=bots,
            more=more,
            can=v.admin,
        )
    ]


def thread_links(v, after, n):
    return keyed(thread_link_rows(v), after, n)


def thread_link_rows(v):
    """Slack channels linked to threads (backend/modules/channels/slack/slack_threads.py): a read-only row for each link whose thread the reader
    can read. Only admins may change a link, so only they get Configure. Nothing here asks Slack."""
    from . import threads as TH

    if not table(v.c, "slack_thread_links"):
        return []
    reader = TH.viewer(v.auth, v.who)
    out = []
    for r in v.c.execute(
        "SELECT * FROM slack_thread_links WHERE state IN ('active','suspended') ORDER BY id LIMIT ?", (SCAN_MAX,)
    ):
        if not TH.readable(v.c, reader, r["thread_id"]):
            continue
        company = r["audience"] == "company"
        out.append(
            row(
                "slack_link",
                r["id"],
                "#" + str(r["channel_name"] or r["channel_ref"]).lstrip("#"),
                "on" if r["state"] == "active" else "paused",
                "company" if company else "team",
                "Everyone" if company else "Thread members",
                f"#/thread/{r['thread_id']}",
                detail="Slack channel",
                can=v.admin,
            )
        )
    return out


SOURCES = (slack, github, mailboxes, inboxes, meetings, triggers, webhooks, postal, listening, thread_links)


def view(c, auth, who, settings):
    if who.support or who.role not in ("owner", "human", "bot"):
        raise Problem("forbidden", "Company members and agents only", 403)
    return View(c, auth, who, settings)


def gather(c, auth, who, settings):
    """Every row the reader may see, in list order (tests and tools; the endpoint pages)."""
    out, cursor = [], ""
    while True:
        got = page(view(c, auth, who, settings), LIMIT_MAX, cursor)
        out += got["connections"]
        if not got["next"]:
            return out
        cursor = got["next"]


def mark(index, key):
    return str(index) if key is None else f"{index}:{key}"


def page(v, limit, cursor):
    """One page from `cursor`: the sources in order, each from where the last page stopped in it, until `limit` rows
    or BYTES_MAX. `next` names the source and the last key shown in it."""
    head, colon, after = str(cursor or "").partition(":")
    try:
        start = int(head or 0)
    except ValueError:
        raise Problem("invalid_request", "cursor is the `next` of the page before", 422) from None
    if not 0 <= start < len(SOURCES):
        raise Problem("invalid_request", "cursor is the `next` of the page before", 422)
    limit = max(1, min(limit, LIMIT_MAX))
    shown, used = [], 0
    for index in range(start, len(SOURCES)):
        last = (after if colon else None) if index == start else None
        for key, item in SOURCES[index](v, last, limit - len(shown) + 1):
            size = len(encode(item).encode())
            if len(shown) == limit or (shown and used + size > BYTES_MAX):
                return {"connections": shown, "next": mark(index, last)}
            shown.append(item)
            used += size
            last = key
    return {"connections": shown, "next": None}
