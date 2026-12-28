"""A person's fresh chat with a bot, and the reads an outside assistant makes for a person on the go (Live through Grok
Bot): the brief and the tool-call stats.

    POST /api/v2/chat/{bot}/new   archive the person's own chat with the bot and start a fresh one
    GET  /api/v2/live/brief       what is broken, who is waiting on them and what bots said, in one read
    GET  /api/v2/live/stats       how an outside assistant's tool calls perform, per tool
"""

import json

from fastapi import Request

from . import api_routing, models as M, outcome_stats, read_cache, rooms, task_asks, views
from . import task_privacy as privacy
from .api_contract import api_v2
from .deps import Injected
from .store import H, Problem

ORDER = {"ok": 0, "task": 1}  # an OK first, then a task filed for them
BAD_STATES = ("crashed", "quarantined", "limited")
REQUIREMENT_SQL = "SELECT * FROM requirements WHERE id=?"  # word for word task_requirements.get's, so `_prime` seeds it


def _clip(text, n):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _prime(c, entries):
    """Read together what `_row` reads of each entry: its task, and an ask's requirement and grant."""
    H.prime_tasks(c, [entry.get("task_id") for entry in entries], with_tags=False)
    asks = sorted({entry["requirement_id"] for entry in entries if entry["kind"] == "ask"})
    if not asks or read_cache.cache(c) is None:
        return
    for sql, key in ((REQUIREMENT_SQL, "id"), (task_asks.GRANT_SQL, "requirement_id")):
        many = sql.replace("=?", " IN (SELECT value FROM json_each(?))")
        found = {row[key]: row for row in c.execute(many, (json.dumps(asks),))}
        read_cache.prime(c, sql, {(rid,): found.get(rid) for rid in asks})


def _row(c, entry, task=None):
    """One Needs-you entry as a front end presents it: the whole ask, never a clipped title. None for what no bot is
    waiting on (a person's own to-do, a bot that cannot run)."""
    from . import task_requirements as R
    from . import waiting_on

    if task is None and entry.get("task_id"):
        task = H.task_untagged(c, entry["task_id"])
    if not task:
        return None
    if entry["kind"] == "ask":
        requirement = R.get(c, entry["requirement_id"])
        if not requirement:
            return None
        frm = requirement.get("added_by_id") if requirement.get("visit_id") else task.get("owner_id")
        kind = requirement["kind"]
        grant = task_asks.grant(c, entry["requirement_id"]) if kind == "ok" else None
        if frm == H.TICO_ACTOR and grant:
            # An OK the Assistant asked is filed as Tico's (task_asks.ask_ok): it is from its asker.
            frm = grant.get("asked_by_id") or frm
        row = {
            "key": "ask:" + waiting_on.ask_id(entry),
            "kind": kind,
            "title": _clip(entry.get("line") or requirement.get("line"), 160),
            "task": entry["task_id"],
            "task_title": _clip(task.get("title"), 160),
        }
        if requirement.get("shows"):
            row["shows"] = requirement["shows"]
            row["source"] = requirement["shows"]  # its words come from those pages (files.readable_page_refs)
        if grant:
            # Bound to what it lets go: OK'd only from its preview in Tico, never on a walk.
            row["preview_only"] = True
    elif entry["kind"] == "task":
        frm = task.get("requester_id")
        row = {"key": "task:" + entry["task_id"], "kind": "task", "title": _clip(task.get("title"), 160)}
        if asked := H.task_request_text(c, task["id"]):  # what it asks: its first message
            row["body"] = _clip(asked, 800)
        if entry.get("missing"):
            row["missing"] = entry["missing"]
    else:
        return None
    if not H.is_bot(frm):
        return None
    row["from"] = frm
    if entry.get("since"):
        row["created_at"] = entry["since"]
    if task.get("due_at"):
        row["due_at"] = task["due_at"]
    return row


def alerts(snapshot):
    """Bots that cannot do their work, said once at the top of the brief."""
    out = []
    for b in snapshot.get("bots") or []:
        name, queued = b.get("name") or b.get("slug"), b.get("queued") or 0
        tail = f" with {queued} task{'s' if queued != 1 else ''} queued" if queued else ""
        if b.get("state") in ("crashed", "quarantined"):
            out.append(f"{name} is {b['state']}{tail}")
        elif b.get("state") == "limited":
            out.append(f"{name} is rate limited{tail}")
        elif b.get("online") is False and queued:
            out.append(f"{name} is offline{tail}")
    return out


def fleet_alerts(c, auth, identity):
    """`alerts` of the fleet snapshot (views.fleet_snapshot) the person would read now, read without it: only each
    bot's name, state, queue and whether it is online, never the tasks, runs or Needs you it also builds. A bot the
    person may only send requests to shows its stored state alone, as there; the rest show their status's state
    (task_privacy.status never changes it), and the queue and machine are read only for a bot that can alert."""
    from . import views
    from .privacy_index import ReadIndex

    privacy.snapshot(c)
    principal = auth.tico_principal(c, identity)
    access = auth.bot_accesses(c, principal)
    states = {row["bot"]: row["state"] for row in c.execute("SELECT bot,state FROM bot_status")}
    shown = []  # (row, readable, state) of every bot the snapshot lists, in its order
    for row in H.bots(c):
        grant = access.get(row["id"], auth.FULL)
        if grant["write"]:
            readable = bool(grant["read"])
            shown.append((row, readable, (states.get(row["id"]) if readable else None) or row["state"]))
    # A readable bot in a good state alerts only when it is offline with work queued: its machine is read first.
    calm = [row["id"] for row, readable, state in shown if readable and state not in BAD_STATES]
    views.prime_machines(c, calm)
    online = {slug: views.machine(c, slug)["online"] for slug in calm}
    counted = [
        row["id"] for row, readable, state in shown if readable and (state in BAD_STATES or online[row["id"]] is False)
    ]
    queued = dict.fromkeys(counted, 0)
    if counted:
        index = None
        # The fleet snapshot's own check of each queued message and its run, for these bots alone.
        for m in c.execute(
            "SELECT m.id,m.conversation_id,m.refs,m.in_reply_to,j.bot_id,j.attempt_id FROM jobs j "
            "JOIN messages m ON m.id=j.message_id WHERE j.state='queued' AND IFNULL(m.deleted_at,'')='' "
            "AND j.bot_id IN (SELECT value FROM json_each(?))",
            (json.dumps(counted),),
        ):
            index = index or ReadIndex(c, principal)
            if index.message(m["id"], m["conversation_id"], m["refs"], m["in_reply_to"]) and (
                not m["attempt_id"] or index.attempt(m["attempt_id"])
            ):
                queued[m["bot_id"]] += 1
    return alerts(
        {
            "bots": [
                {
                    "name": row["display_name"],
                    "slug": row["slug"],
                    "state": state,
                    "queued": queued.get(row["id"]),
                    "online": online.get(row["id"]),
                }
                for row, _readable, state in shown
            ]
        }
    )


def relevant(c, actor, reader=None, *, entries=None):
    """What bots are waiting on the person for, from Needs you (`entries`, when the caller has read it): each task the
    reader may read once, an OK above a task, oldest first, only a bot's."""
    from . import waiting_on

    if entries is None:
        entries = waiting_on.needs(c, actor)
    _prime(c, entries)
    out, seen = [], set()
    for entry in entries:
        task = H.task_untagged(c, entry["task_id"]) if entry.get("task_id") else None
        if not task or not H.task_private_readable(c, reader or actor, task):
            continue
        row = _row(c, entry, task)
        if not row or row["key"] in seen:
            continue
        seen.add(row["key"])
        out.append(row)
    out.sort(key=_rank)
    return out


def _rank(row):
    """An OK first, then a task filed for the person; a due date sooner, then the oldest."""
    return (ORDER.get(row["kind"], 3), row.get("due_at") or "~", row.get("created_at") or "")


def lineup(rows):
    """Who needs the person, most important first: each bot ranked by its most pressing item (`_rank`), more items
    breaking a tie."""
    groups = {}
    for row in rows:
        g = groups.setdefault(row["from"], {"who": row["from"], "items": 0, "best": None, "top": ""})
        g["items"] += 1
        rank = _rank(row)
        if g["best"] is None or rank < g["best"]:
            g["best"], g["top"] = rank, row["title"]
    ordered = sorted(groups.values(), key=lambda g: (g["best"], -g["items"]))
    return [{"who": g["who"], "name": H.actor_id(g["who"]), "items": g["items"], "top": g["top"]} for g in ordered]


router = api_routing.router()


@router.post(
    "/api/v2/chat/{bot}/new",
    **api_v2("Conversations", "startNewChat", "Archive the current personal chat and start fresh"),
)
def new_chat(request: Request, bot: str, body: M.Empty, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        nonlocal bot
        if who.role not in ("owner", "human"):
            raise Problem("identity", "Only a person can start a fresh chat", 403)
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        from .shared_bots import route

        target_bot = H.actor_id(route(c, who.actor, "bot:" + bot))
        if rooms.thread_mode(c, target_bot) != rooms.PERSONAL:
            raise Problem("shared_room", "A shared bot room cannot be reset by one member", 409)
        views.require_chat(c, auth, who, target_bot)
        archived = rooms.archive_personal_room(c, who.actor, target_bot)
        return {"archived": archived["id"] if archived else None}

    return mutate(request, body, work)


@router.get("/api/v2/live/brief")
def live_brief(request: Request, deps: Injected, since: str = ""):
    """One fast read for a person talking on the go (Live through Grok Bot).
    What is broken, who is waiting on them and how much, and what bots said to them since
    `since` (default: the last 12 hours). Reads only; consumes nothing."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    views.human_only(who)
    if since and (not H.parse_ts(since) or H.parse_ts(since).tzinfo is None):
        raise Problem("date", "since must be an ISO-8601 date/time with a timezone", 422)
    start = views.since_time(since) or H.shift(H.now(), hours=-12)
    from . import waiting_on

    reader = privacy.actor(who)
    with store.read_transaction() as c:
        warned = fleet_alerts(c, auth, who)
        needs = waiting_on.needs(c, who.actor)
        rows = relevant(c, who.actor, reader, entries=needs)
        said = []
        recent = c.execute(
            "SELECT id, sender_id, kind, body, created_at FROM messages WHERE recipient_id=? AND "
            "sender_id LIKE 'bot:%' AND kind='say' AND created_at>? "
            "AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 6",
            (who.actor, start),
        ).fetchall()
        for m in privacy.readable_messages(c, reader, recent):
            said.append(
                {
                    "from": H.actor_id(m["sender_id"]),
                    "kind": m["kind"],
                    "when": m["created_at"],
                    "text": _clip(m["body"] or "", 240),
                }
            )
        # A bot that cannot run, which this person can fix (waiting_on: a Paused cause).
        stuck = [n for n in needs if n["kind"] == "paused"]
        return {
            "now": H.now(),
            "since": start,
            "alerts": warned,
            "lineup": lineup(rows),
            "said": said,
            "stuck": len(stuck),
        }


@router.get("/api/v2/live/stats")
def live_stats(request: Request, deps: Injected, days: int = 7, via: str = ""):
    """How an outside assistant's tool calls perform (backend/mcp.py record_call), per tool:
    calls, median and p90 server time, typical answer size, errors. People and Agent Ops read all callers;
    a bot granted outcome stats reads only bot calls. Delegated turns are refused."""
    store = deps.store
    who = request.state.identity
    with store.read() as c:
        granted = outcome_stats.may_read(c, who) and who.role == "bot"
    if (
        who.via
        or who.task_actor
        or (who.role not in ("human", "owner") and who.actor != H.bot_actor(H.FLEET_MAINTAINER) and not granted)
    ):
        raise Problem(
            "forbidden", "Tool-call stats are for people, Agent Ops and a bot the owner granted outcome stats", 403
        )
    if granted and via:
        raise Problem("forbidden", "A bot granted outcome stats reads the totals, not one assistant's calls", 403)
    since = H.shift(H.now(), days=-max(1, min(days, 90)))
    tools = {}
    with store.read() as c:
        for row in c.execute("SELECT actor, detail FROM events WHERE action='mcp.call' AND created_at>?", (since,)):
            if granted and not (row["actor"] or "").startswith("bot:"):
                continue
            d = json.loads(row["detail"] or "{}")
            if via and d.get("via") != via:
                continue
            name = d.get("tool") or "?"
            # Unknown names are caller text; only registered tool names leave the event for a granted bot.
            if granted and name not in outcome_stats.TOOL_NAMES:
                name = "other"
            t = tools.setdefault(name, {"calls": 0, "ms": [], "bytes": [], "errors": 0})
            t["calls"] += 1
            # Local and CLI rows are usage counts without whole-tool timing, bytes or error status.
            if not d.get("door"):
                t["ms"].append(int(d.get("ms") or 0))
                t["bytes"].append(int(d.get("bytes") or 0))
                t["errors"] += bool(d.get("error"))

    def pct(values, p):
        values = sorted(values)
        return values[min(len(values) - 1, int(len(values) * p))] if values else 0

    rows = [
        {
            "tool": name,
            "calls": t["calls"],
            "median_ms": pct(t["ms"], 0.5),
            "p90_ms": pct(t["ms"], 0.9),
            "median_bytes": pct(t["bytes"], 0.5),
            "max_bytes": max(t["bytes"] or [0]),
            "errors": t["errors"],
        }
        for name, t in tools.items()
    ]
    rows.sort(key=lambda r: -r["calls"])
    return {"since": since, "via": via or None, "tools": rows}
