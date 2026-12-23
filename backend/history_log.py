"""Settings > Status > History: what every teammate did, asked and was stopped from doing, newest first
(`GET /api/v2/history`), and the same list as CSV for the owner and the Admins (`GET /api/v2/history.csv`).

Nothing new is recorded. Each kind is read from where Tico already keeps it: runs from `attempts`, task status changes
(the engine's moves) from `history_events`, sends the send switch kept as drafts
(`automation.send_off`), credential reveals and permission changes from `events`, and people's answers to bots'
questions (decisions) from `messages`.

Every read goes through the reader's own guarded SQL connection (backend/sql.py): each table there is the caller's
visibility-scoped view, so the list never holds a row its reader is not permitted to see. A filter
only narrows it: by teammate or team (`bot=`, `person=` or `team=`; a team includes the groups
nested under it), matching who acted or whom the row is about, and by `kind=`. A credential event on a key of a tool
the reader may not see (backend/api_tools.py `visible`) is not in it at all, though the reader made it.
"""

import csv
import io
import json
import sqlite3
import time
from datetime import timezone

from fastapi import Request
from fastapi.responses import Response

from . import api_routing
from . import sql
from . import sources
from . import views
from .deps import Injected
from .store import H, P, Problem

LIMIT = 100
CSV_MAX = 5000
LIST_BYTES = 262_144  # as the audit trail's pages
TEXT_MAX = 160
KINDS = {
    "run": "Run",
    "task": "Task",
    "outbound.blocked": "Outbound blocked",
    "credential.revealed": "Credential revealed",
    "permission.changed": "Permission change",
    "decision": "Decision",
    "change": "Change",
}
# Company & content changes logged in `events` (docs, pages, rules, automations, goals, tools, settings, social).
CHANGES = {
    "docs.created": ("Doc", "created", "#/docs"),
    "docs.updated": ("Doc", "updated", "#/docs"),
    "docs.restored": ("Doc", "restored", "#/docs"),
    "docs.linked": ("Linked doc", "linked", "#/docs"),
    "page.edit": ("Page", "updated", "#/page/"),
    "page.converted": ("Page", "converted", "#/page/"),
    "org_rule.added": ("Rule", "added", "#/company/rules"),
    "org_rule.edited": ("Rule", "edited", "#/company/rules"),
    "org_rule.accepted": ("Rule", "accepted", "#/company/rules"),
    "org_rule.skipped": ("Rule", "skipped", "#/company/rules"),
    "org_rule.retired": ("Rule", "retired", "#/company/rules"),
    "org_rule.replaced": ("Rule", "replaced", "#/company/rules"),
    "routine.updated": ("Automation", "updated", "#/automations/"),
    "goal.create": ("Goal", "created", "#/goals/"),
    "goal.update": ("Goal", "updated", "#/goals/"),
    "goal.status": ("Goal", "status changed", "#/goals/"),
    "tool.created": ("Tool", "added", "#/tools"),
    "tool.updated": ("Tool", "updated", "#/tools"),
    "settings.undo": ("Settings", "undone", "#/settings"),
    "social.connect": ("Social", "sign-in started", "#/settings/social"),
    "social.disconnect": ("Social", "disconnected", "#/settings/social"),
    "social.post_update": ("Social post", "updated", "#/settings/social"),
    "social.post_delete": ("Social post", "deleted", "#/settings/social"),
    "social.queue_slots": ("Social", "schedule updated", "#/settings/social"),
}
# What one of the engine's moves (history_events kind "move", data.move) did, in words.
MOVES = {
    "new": "created",
    "forward": "moved on",
    "done": "done",
    "pushed_past": "pushed past",
    "back": "moved back",
    "closed": "closed",
    "reopen": "reopened",
    "restored": "restored",
    "moved": "moved to another pipeline",
}
REVEALS = {"credential.revealed": "revealed", "credential.sent_to_computer": "sent to its computer"}
# What each permission event changed, in words.
PERMISSIONS = {
    "person.access_edited": "access",
    "bot.access_changed": "who sees its work",
    "bot.owners_changed": "owners",
    "person.access_changed": "who sees them",
    "group.access_changed": "who sees the group",
    "bot.co_owners_changed": "co-owners",
    "access.limits_updated": "bot limit per member",
    "access.allow_updated": "who may sign in",
    "access.rules_updated": "team rules",
    "credential.granted": "granted",
    "credential.revoked": "revoked",
}
SEND_OFF = "automation.send_off"


def clip(value, n=TEXT_MAX):
    value = " ".join(str(value or "").split())
    return value if len(value) <= n else value[: n - 1].rstrip() + "…"


def kinds_of(value):
    """The kinds a `kind=` asks for (comma-separated), every kind when empty."""
    wanted = [k.strip() for k in str(value or "").split(",") if k.strip()]
    unknown = [k for k in wanted if k not in KINDS]
    if unknown:
        raise Problem("kind", "kind is one or more of " + ", ".join(KINDS), 422)
    return wanted or list(KINDS)


def cursor_of(before):
    at, _, rid = str(before or "").partition("|")
    if before and not rid:
        raise Problem("before", "before is the `next` of an earlier page", 422)
    return at, rid


def stamp(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def scope_of(bot=None, person=None, team=None):
    """One (kind, id) from the query's bot=, person= or team=; ("", "") is everyone."""
    given = [(k, v) for k, v in (("bot", bot), ("person", person), ("team", team)) if v]
    if len(given) > 1:
        raise Problem("scope", "Pass one of bot, person or team", 422)
    return given[0] if given else ("", "")


def members(c, auth, who, kind, ident):
    """The actors a scope covers, or None for everyone: a team is everyone in it and in the groups nested under it.
    A bot scope needs Read on the bot, as its pages do."""
    if not kind:
        return None
    if kind == "bot":
        auth.require_read(c, who, ident)
        return {"bot:" + ident}
    if kind == "person":
        if not H.human(c, ident):
            raise Problem("not_found", "Person not found", 404)
        return {"human:" + ident}
    roster = views.roster(c)
    groups = P.group_and_below(ident, roster)
    if not groups:
        raise Problem("not_found", "Team not found", 404)
    entries = views.entries(c)
    return {"human:" + p["id"] for p in roster.get("people") or [] if p.get("team") in groups} | {
        "bot:" + slug for slug in entries if P.team_of(slug, entries, roster) in groups
    }


def moment(value):
    """A `from` or `to` as a stored timestamp; "" when not given."""
    if not value:
        return ""
    at = H.parse_ts(value)
    if not at or at.tzinfo is None:
        raise Problem("range", "from and to are ISO-8601 times with a zone", 422)
    try:
        return stamp(at)
    except OverflowError:
        raise Problem("range", "from and to are out of range", 422) from None


def _sources(kinds, *, skip_change_actions=frozenset()):
    """(kind, SELECT, its time column, its actor and its about expressions) for each kind asked for. Each SELECT names
    `rid` (unique across kinds, the cursor's tie-break), `at`, `actor` and `about`; `read` adds the window, the cursor
    and the scope over its own columns."""
    out = []

    def add(kind, select, at, actor, about):
        out.append((kind, select, at, actor, about))

    if "run" in kinds:
        add(
            "run",
            "SELECT 'run:'||t.id AS rid, t.created_at AS at, 'bot:'||t.bot_id AS actor, NULL AS about, t.id AS ref, "
            "substr(t.exit,1,:text_n) AS exit, t.task_id AS task_id, substr(k.title,1,:text_n) AS title FROM attempts t "
            "LEFT JOIN tasks k ON k.id=t.task_id WHERE (t.job_id IS NULL OR t.trigger IS NOT NULL)",
            "t.created_at",
            "'bot:'||t.bot_id",
            None,
        )
    if "task" in kinds:
        # LEFT JOIN + k.id IS NOT NULL keeps history_events as the outer loop so SQLite streams
        # history_events_kind_created_id in order instead of driving from tasks and temp-sorting all moves.
        add(
            "task",
            "SELECT 'task:'||e.id AS rid, e.created_at AS at, e.actor_id AS actor, k.owner_id AS about, k.id AS task_id, "
            "substr(k.title,1,:text_n) AS title, json_extract(e.data,'$.move') AS move "
            "FROM history_events e LEFT JOIN tasks k ON k.id=e.subject_id "
            "WHERE e.subject_type='task' AND e.kind='move' AND e.created_at IS NOT NULL AND k.id IS NOT NULL",
            "e.created_at",
            "e.actor_id",
            "k.owner_id",
        )
    # A key of a tool the reader may not see (backend/api_tools.py `visible`) has no rows here at all: `:hidden`.
    unseen = "coalesce(e.target,'') NOT IN (SELECT value FROM json_each(:hidden))"
    events = {
        "outbound.blocked": [(SEND_OFF, False)],
        "credential.revealed": [(action, True) for action in REVEALS],
        "permission.changed": [
            (action, action in ("credential.granted", "credential.revoked")) for action in PERMISSIONS
        ],
    }
    for kind, actions in events.items():
        if kind in kinds:
            about = (
                "CASE WHEN e.action IN ('credential.granted','credential.revoked') "
                "THEN json_extract(e.detail,'$.subject') "
                "WHEN e.action LIKE 'bot.%' THEN 'bot:'||e.target "
                "WHEN e.action IN ('person.access_edited','person.access_changed') THEN 'human:'||e.target "
                "WHEN e.action='group.access_changed' THEN 'group:'||e.target "
                "WHEN json_extract(e.detail,'$.bot') IS NOT NULL THEN 'bot:'||json_extract(e.detail,'$.bot') END"
            )
            # One branch per action (UNION ALL in _query when >1) so SQLite streams events_action_created_id in
            # (created_at DESC, id DESC) order with LIMIT :n instead of scanning and sorting all matching events.
            branches = [
                (
                    f"SELECT '{kind}:'||e.id AS rid, e.created_at AS at, e.actor AS actor, {about} AS about, "
                    "e.action AS action, e.target AS target, substr(json_extract(e.detail,'$.subject'),1,:text_n) AS subject_actor, "
                    "CASE WHEN e.action='person.access_edited' THEN (SELECT substr(group_concat(key, ', '),1,:text_n) "
                    "FROM json_each(e.detail) WHERE key NOT IN ('via','delegation')) END AS changed FROM events e "
                    f"WHERE e.action='{action}'" + (f" AND {unseen}" if check_hidden else "")
                )
                for action, check_hidden in actions
            ]
            add(kind, branches if len(branches) > 1 else branches[0], "e.created_at", "e.actor", about)
    if "change" in kinds:
        change_branches = [
            (
                "SELECT 'change:'||e.id AS rid, e.created_at AS at, e.actor AS actor, NULL AS about, "
                "e.action AS action, e.target AS target, "
                "substr(coalesce("
                "json_extract(e.detail,'$.title'),"
                "json_extract(e.detail,'$.path'),"
                "json_extract(e.detail,'$.name'),"
                "json_extract(e.detail,'$.platform'),"
                "json_extract(e.detail,'$.url'),"
                "''"
                "),1,:text_n) AS label, "
                "substr(coalesce("
                "CASE WHEN json_type(e.detail,'$.fields')='array' "
                "THEN (SELECT group_concat(value, ', ') FROM json_each(e.detail,'$.fields')) END,"
                "json_extract(e.detail,'$.status'),"
                "''"
                "),1,:text_n) AS detail_text "
                f"FROM events e WHERE e.action='{action}'"
            )
            for action in CHANGES
            if action not in skip_change_actions
        ]
        add("change", change_branches, "e.created_at", "e.actor", None)
    if "decision" in kinds:
        # A person's answer to a question: the answers of people only, never a bot's reply to a person's ask.
        add(
            "decision",
            "SELECT 'decision:'||m.id AS rid, m.created_at AS at, m.sender_id AS actor, m.recipient_id AS about, "
            "substr(m.body,1,:text_n) AS answer, substr(q.body,1,:text_n) AS asked, k.id AS task_id, "
            "substr(k.title,1,:text_n) AS title FROM messages m "
            "LEFT JOIN messages q ON q.id=m.in_reply_to "
            "LEFT JOIN tasks k ON k.id=coalesce(json_extract(m.refs,'$.task'),json_extract(q.refs,'$.task')) "
            "WHERE m.kind='answer' AND m.created_at IS NOT NULL "
            "AND m.sender_id IN (SELECT value FROM json_each(:people))",
            "m.created_at",
            "m.sender_id",
            "m.recipient_id",
        )
    return out


def _query(source, actors, first, last, before, limit, people, hidden=(), *, ident_col=None):
    """Order a source by its indexed time and id; the prefixed id only breaks ties across sources. `hidden` is the keys
    whose credential events the reader never gets."""
    kind, select, column, actor, about = source
    at, rid = cursor_of(before)
    ident = ident_col or (column.rsplit(".", 1)[0] + ".id")
    where = []
    if first:
        where.append(f"{column}>=:first")
    if last:
        where.append(f"{column}<:last")
    if at:
        # The separate upper bound gives SQLite a range seek even across kinds with different id prefixes.
        where.append(f"{column}<=:at AND ({column}<:at OR rid<:rid)")
    if actors is not None:
        match = f"{actor} IN (SELECT value FROM json_each(:actors))"
        if kind == "task":
            # Their tasks as one list, not each move's task joined first: the scope is then two columns of the index
            # that orders the moves, so only their moves are checked for who may read them.
            match += (
                " OR e.subject_id IN (SELECT id FROM tasks WHERE owner_id IN (SELECT value FROM json_each(:actors)))"
            )
            match = f"({match})"
        elif about:
            match = f"({match} OR {about} IN (SELECT value FROM json_each(:actors)))"
        elif len(actors) == 1:
            # One actor by equality, through an index that starts with it: nobody else's rows are read and checked for
            # who may see them. `+` leaves the tie-break to a sort, as no such index on events ends with the id.
            match = "t.bot_id=:bot" if kind == "run" else f"{actor}=:actor"
            ident = ident if kind == "run" else "+" + ident
        where.append(match)
    tail = "".join(" AND " + w for w in where) + f" ORDER BY {column} DESC, {ident} DESC LIMIT :n"
    one = next(iter(actors or ()), "")
    if isinstance(select, list):
        statement = (
            " UNION ALL ".join(f"SELECT * FROM ({branch}{tail})" for branch in select)
            + " ORDER BY at DESC, rid DESC LIMIT :n"
        )
    else:
        statement = select + tail
    return statement, {
        "first": first,
        "last": last,
        "at": at,
        "rid": rid,
        "n": limit + 1,
        "text_n": TEXT_MAX + 1,
        "actors": json.dumps(sorted(actors or ())),
        "actor": one,
        "bot": one.removeprefix("bot:"),
        "people": json.dumps(people),
        "hidden": json.dumps(sorted(hidden)),
    }


def _readable_credentials(app, auth, c, who, ids, acted=frozenset()):
    """The names of the credentials among `ids` this reader's Credentials list shows them (backend/credentials.py).
    A key deleted since keeps the last name its `credential.deleted` event holds, for a reader who could see it: the
    owner, a credential administrator, or whoever acted on it in these rows (`acted`); never a key of a tool they may
    not see now, nor of an Only listed tool deleted since (that one the owner alone)."""
    from . import credentials as V

    vault = getattr(app.state, "vault", None)
    if not ids or vault is None or who.role not in ("human", "owner"):
        return {}
    from .api_tools import hidden_keys, visible

    own = V.owned(c, who) - hidden_keys(c, who, vault.admins)  # never a key of a tool they may not see
    marks = ",".join("?" * len(ids))
    rows = c.execute(
        f"SELECT id,substr(name,1,{TEXT_MAX + 1}) AS name FROM credentials WHERE id IN ({marks})", list(ids)
    ).fetchall()
    out = {row["id"]: row["name"] for row in rows if row["id"] in own or V.permitted(c, who, row["id"], vault.admins)}
    gone = set(ids) - {row["id"] for row in rows}
    owner = who.role == "owner" and not getattr(who, "support", None)
    admin = owner or V.administrator(c, who, vault.admins)
    gone = {cid for cid in gone if admin or cid in acted}
    if not gone:
        return out
    for row in c.execute(
        f"SELECT target,detail FROM events WHERE action='credential.deleted' AND target IN ({','.join('?' * len(gone))}) "
        "ORDER BY created_at,id",
        list(gone),
    ):
        detail = json.loads(row["detail"] or "{}")
        tid = detail.get("tool")
        tool = c.execute("SELECT * FROM tools WHERE id=?", (tid,)).fetchone() if tid else None
        hidden = bool(detail.get("private")) if tool is None else not visible(c, who, tool, vault.admins, auth)
        if detail.get("name") and (owner or not hidden):
            out[row["target"]] = str(detail["name"])[: TEXT_MAX + 1]
    return out


def _shared_change_sources():
    """Shared team change views (`doc_versions`) pulled when a non-owner explicitly
    requests `kind=change` (bots and regular members only see their own rows in `events`)."""
    return [
        (
            (
                "change",
                "SELECT 'change:docv:'||d.doc_id||':'||d.version AS rid, d.created_at AS at, d.actor AS actor, "
                "NULL AS about, CASE WHEN d.version=1 THEN 'docs.created' ELSE 'docs.updated' END AS action, "
                "d.doc_id AS target, substr(coalesce(d.title, d.path, ''),1,:text_n) AS label, "
                "substr(coalesce(d.note, ''),1,:text_n) AS detail_text "
                "FROM doc_versions d WHERE d.created_at IS NOT NULL",
                "d.created_at",
                "d.actor",
                None,
            ),
            "d.doc_id",
        ),
    ]


def _read(app, store, auth, c, who, kinds, actors, first, last, before, limit, *, explicit_change=False):
    """Up to `limit` rows newest first, and whether more were left (each source reads `limit + 1`)."""
    cursor_of(before)
    _, seconds = sql.LIMITS[who.role if who.role in sql.LIMITS else "human"]
    deadline = time.monotonic() + seconds
    people = ["human:" + row["id"] for row in c.execute("SELECT id FROM humans")]
    from .api_tools import hidden_keys

    vault = getattr(app.state, "vault", None)
    hidden = hidden_keys(c, who, vault.admins if vault is not None else (), auth)
    shared_changes = _shared_change_sources() if (explicit_change and "change" in kinds and who.role != "owner") else []
    sources_list = _sources(
        kinds,
        skip_change_actions=frozenset(("docs.created", "docs.updated", "docs.restored"))
        if shared_changes
        else frozenset(),
    )
    needed = ";\n".join(
        [branch for _, select, _, _, _ in sources_list for branch in (select if isinstance(select, list) else [select])]
        + [src[1] for src, _ in shared_changes]
    )
    conn = sql.connect(
        store.settings.db_path,
        c,
        auth,
        who,
        seconds=seconds,
        statement=needed,
        pool=getattr(app.state, "sql_pool", None),
        pool_age=store.pool_age,
        assistant_bot=store.settings.assistant_bot,
    )
    # Each action's branch is read on its own, so a full page (below) bounds every one still to read.
    steps = [
        ((kind, branch, *columns), None)
        for kind, select, *columns in sources_list
        for branch in (select if isinstance(select, list) else [select])
        # Every run is a bot's: a scope with no bot in it has none.
        if kind != "run" or actors is None or any(H.is_bot(actor) for actor in actors)
    ] + shared_changes
    rows = []
    try:
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        for source, ident_col in steps:
            statement, args = _query(source, actors, first, last, before, limit, people, hidden, ident_col=ident_col)
            rows += [{**dict(row), "kind": source[0]} for row in conn.execute(statement, args)]
            if len(rows) > limit:
                # The page is full already: a row older than its oldest is not on it, so the sources still to read stop
                # there instead of checking who may read each older row they hold.
                first = max(first, sorted((row["at"] for row in rows), reverse=True)[limit - 1])
    except sqlite3.Error as exc:
        conn._tainted = True
        if time.monotonic() > deadline or "interrupted" in str(exc):
            raise Problem(
                "timeout", f"History stopped after {seconds:g} s; filter it or page with before", 422
            ) from exc
        raise
    finally:
        conn.close()
    rows.sort(key=lambda r: (r["at"], r["rid"]), reverse=True)
    return rows[:limit], len(rows) > limit


def _view(app, auth, c, who, rows):
    """Each source row in the Log's one shape, and the names of everyone in them."""
    from . import automations

    about_keys = [
        r
        for r in rows
        if r["kind"] in ("credential.revealed",) or r.get("action") in ("credential.granted", "credential.revoked")
    ]
    creds = _readable_credentials(
        app,
        auth,
        c,
        who,
        {r["target"] for r in about_keys},
        frozenset(r["target"] for r in about_keys if r["actor"] == who.actor),
    )
    autos = {r["target"] for r in rows if r["kind"] == "outbound.blocked"}
    autos = (
        {
            row["id"]: row["name"]
            for row in c.execute(
                f"SELECT id,substr(name,1,{TEXT_MAX + 1}) AS name,owner_id,group_id FROM automations "
                "WHERE deleted_at IS NULL AND id IN (%s)" % ",".join("?" * len(autos)),
                list(autos),
            )
            if automations.may_see(c, who, {"owner": row["owner_id"], "group": row["group_id"]})
        }
        if autos
        else {}
    )
    bots = {
        row["id"]: row["display_name"] or row["slug"]
        for row in c.execute(f"SELECT id,slug,substr(display_name,1,{TEXT_MAX + 1}) AS display_name FROM bots")
    }
    people = {
        row["id"]: row["name"] or row["id"]
        for row in c.execute(f"SELECT id,substr(name,1,{TEXT_MAX + 1}) AS name FROM humans")
    }

    def name(actor):
        ident = H.actor_id(actor)
        if str(actor).startswith("bot:"):
            return bots.get(ident) or ident
        if str(actor).startswith("human:"):
            return people.get(ident) or ident
        return "Tico" if actor in (H.TICO_ACTOR, "system") else str(actor or "")

    out = []
    for r in rows:
        kind, task = (
            r["kind"],
            ({"id": r["task_id"], "title": r["title"]} if r.get("task_id") and r.get("title") else None),
        )
        item = {"id": r["rid"], "at": r["at"], "kind": kind, "actor": r["actor"], "about": r["about"] or None}
        link = "#/task/" + task["id"] if task else ""
        if kind == "run":
            subject = task["title"] if task else "No task"
            # attempts.exit is the outcome's word ("completed", "interrupted", …); older rows hold a process code.
            done = r["exit"] in ("completed", "0", 0)
            result = "running" if r["exit"] is None else "done" if done else str(r["exit"])
            link = "/api/runs/" + r["ref"] + "/log"
        elif kind == "task":
            subject = task["title"] if task else ""
            result = MOVES.get(r["move"], "moved")
        elif kind == "outbound.blocked":
            subject = autos.get(r["target"]) or "An automation"
            result = "kept as a draft"
            link = "#/automations/" + r["target"]
        elif kind == "credential.revealed":
            subject = creds.get(r["target"]) or "A credential"
            result = REVEALS.get(r["action"], r["action"])
            link = "#/tools/keys?show=credentials"
        elif kind == "permission.changed":
            action, target = r["action"], r["target"] or ""
            if action in ("credential.granted", "credential.revoked"):
                subject = creds.get(target) or "A credential"
                result = (
                    PERMISSIONS[action]
                    + (" to " if action == "credential.granted" else " from ")
                    + name(r["subject_actor"])
                )
                link = "#/tools/keys?show=credentials"
            elif action.startswith("bot."):
                subject, result, link = name("bot:" + target), PERMISSIONS[action], "#/bot/" + target
            elif action == "person.access_edited":
                changed = r["changed"]
                subject, result, link = (
                    name("human:" + target),
                    PERMISSIONS[action] + (f": {changed}" if changed else ""),
                    "#/person/" + target,
                )
            elif action == "person.access_changed":
                subject, result, link = name("human:" + target), PERMISSIONS[action], "#/person/" + target
            elif action == "group.access_changed":
                subject, result, link = target, PERMISSIONS[action], "#/team/" + target
            else:
                subject, result, link = "Org", PERMISSIONS.get(action, action), "#/settings/people"
        elif kind == "change":
            action, target = r.get("action") or "", r.get("target") or ""
            base_subject, verb, base_link = CHANGES.get(action, ("Change", action or "updated", ""))
            label, detail_text = (r.get("label") or "").strip(), (r.get("detail_text") or "").strip()
            subject = f"{base_subject}: {label}" if label else base_subject
            result = f"{verb} ({detail_text})" if detail_text else verb
            if base_link == "#/docs" and target and action != "docs.linked":
                link = f"#/docs/{target}"
            elif base_link.endswith("/") and target:
                link = base_link + target
            else:
                link = base_link
        else:  # decision
            subject, result = clip(r["asked"]) or "A question", clip(r["answer"])
            if not task and str(r["about"] or "").startswith("bot:"):
                link = "#/bot/" + H.actor_id(r["about"])
        item.update(subject=clip(subject), result=clip(result), link=link)
        if task:
            item["task"] = task
        out.append(item)
    names = {a: name(a) for item in out for a in (item["actor"], item["about"]) if a}
    lines = sources.lookup(c, sources.actors_of(out))
    for item in out:
        item["source"] = sources.source_of(lines, item)
    return out, names


def _params(request):
    q = request.query_params
    kinds = kinds_of(q.get("kind"))
    kind, ident = scope_of(q.get("bot"), q.get("person"), q.get("team"))
    return kinds, kind, ident, moment(q.get("from")), moment(q.get("to"))


def _actors_for(auth, c, who, kind, ident):
    if kind == "bot":
        ident = (H.resolve_bot(c, ident) or {}).get("id", ident)
    return members(c, auth, who, kind, ident)


router = api_routing.router()


@router.get("/api/v2/history")
def history(request: Request, deps: Injected, before: str | None = None, limit: int = LIMIT):
    """The Log, newest first: `limit` rows (at most 200) and `next`, the `before` that continues it, under 256 KB a
    page. Filters: `kind` (comma-separated), one of `bot`, `person` or `team`, and `from`/`to`."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    kinds, kind, ident, first, last = _params(request)
    explicit_change = bool(request.query_params.get("kind")) and "change" in kinds
    limit = max(1, min(int(limit or LIMIT), 200))
    with store.read() as c:
        actors = _actors_for(auth, c, who, kind, ident)
        rows, more = _read(
            request.app, store, auth, c, who, kinds, actors, first, last, before, limit, explicit_change=explicit_change
        )
        items, names = _view(request.app, auth, c, who, rows)
    shown, used = [], 256
    for item in items:
        size = len(json.dumps(item, default=str).encode()) + 1
        if shown and used + size > LIST_BYTES:
            more = True
            break
        used += size
        shown.append(item)
    last_row = shown[-1] if more and shown else None
    named = {a for item in shown for a in (item["actor"], item["about"]) if a}
    return {
        "items": shown,
        "names": {a: n for a, n in names.items() if a in named},
        "next": last_row and last_row["at"] + "|" + last_row["id"],
        "kinds": KINDS,
    }


@router.get("/api/v2/history.csv")
def history_csv(request: Request, deps: Injected, before: str | None = None):
    """The same rows as CSV, up to CSV_MAX; `X-Next` is the `before` that continues it. The owner and the Admins."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    if who.role not in ("owner", "human") or not auth.bot_admin(who):
        raise Problem("forbidden", "The owner and the Admins export History", 403)
    kinds, kind, ident, first, last = _params(request)
    with store.read() as c:
        actors = _actors_for(auth, c, who, kind, ident)
        rows, more = _read(request.app, store, auth, c, who, kinds, actors, first, last, before, CSV_MAX)
        items, names = _view(request.app, auth, c, who, rows)
    base = store.settings.public_url.rstrip("/")
    buffer = io.StringIO()
    out = csv.writer(buffer)
    # A cell a spreadsheet would run as a formula starts with a quote mark instead.
    safe = lambda v: "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
    out.writerow(["time", "actor", "kind", "subject", "result", "link"])
    for item in items:
        link = item["link"] and (base + ("/" if item["link"].startswith("#") else "") + item["link"])
        out.writerow(
            [
                item["at"],
                safe(names.get(item["actor"], item["actor"] or "")),
                KINDS[item["kind"]],
                safe(item["subject"]),
                safe(item["result"]),
                link,
            ]
        )
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": 'attachment; filename="tico-history.csv"',
    }
    if more and items:
        headers["X-Next"] = items[-1]["at"] + "|" + items[-1]["id"]
    return Response(buffer.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)
