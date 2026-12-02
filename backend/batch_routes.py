"""Batch routes: new chat, the batch review flow, live brief and stats."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from . import (
    api_routing,
    batch,
    models as M,
    outcome_stats,
    rooms,
    task_privacy as privacy,
    task_rule_gate,
    task_text_keys,
    views,
)
from .store import H, Problem
from .api_contract import api_v2
from .deps import Injected


@dataclass(frozen=True)
class Services:
    send: Callable[..., Any]
    task_view: Callable[..., Any]


def wire(app: Any, *, send: Callable[..., Any], task_view: Callable[..., Any]) -> None:
    """The message sender and task reader the batch routes use, kept on the app where the old register call stood."""
    app.state.batch_routes_services = Services(send=send, task_view=task_view)


def _services(request: Request) -> Services:
    return request.app.state.batch_routes_services


# A batch: what bots need from the person, frozen, walked one item at a time; responses are
# collected and applied together on commit (backend/batch.py). Any front end runs it.
def _batch_sender(send):
    def batch_send(c, who, text, refs, to):
        # Each bot hears about its own items in the person's chat with it.
        return send(c, who, M.MessageCreate(to=to, text=text, refs=refs))

    return batch_send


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


@router.post("/api/v2/batch")
def batch_start(request: Request, body: M.BatchStart, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    task_view = _services(request).task_view
    who = request.state.identity
    reader = privacy.actor(who)
    views.human_only(who)
    # Everything a new batch reads, in one read snapshot before the write lock: the fleet's alerts (a read of every
    # open task) and the candidates held writers 30-38 s when read inside it (TIDY, Dec 1).
    # A retry of a start already answered (its Idempotency-Key saved) is replayed by `mutate` without running `work`:
    # it reads neither.
    with deps.store.read_transaction() as c:
        replay = deps.store.saved(c, who, request.url.path, request.headers.get("idempotency-key"))
        resuming = replay or batch.current(c, who.actor) is not None
        seen = None if resuming else views.fleet_snapshot(c, auth, who, task_view)
        found = None if replay else batch.prepare(c, who.actor, reader)
        scope = body.bot if body.bot == batch.NEXT else (H.resolve_bot(c, body.bot) or {}).get("id", body.bot)

    def work(c):
        # Under the lock: the batch open now (a start that raced this one is resumed, never doubled) and what the
        # person may read now.
        open_ = batch.current(c, who.actor)
        privacy.require_batch(c, who, open_)
        # A saved answer seen in the read and gone by now (it expired): read here, as before the read snapshot.
        items = found if found is not None else batch.prepare(c, who.actor, reader)
        if open_ is None:  # the items as a new batch keeps them, each still readable by the person
            privacy.require_payload(
                c, who, [{k: v for k, v in r.items() if k != "_report"} for r in items[0] + items[1]]
            )
        # The open batch seen in the read ended since: the alerts are read here, as they always were.
        snapshot = seen if seen is not None or open_ else views.fleet_snapshot(c, auth, who, task_view)
        return batch.start(c, who.actor, snapshot, scope=scope, reader=reader, found=items)

    return mutate(request, body, work)


@router.get("/api/v2/live/brief")
def live_brief(request: Request, deps: Injected, since: str = ""):
    """One fast read for a person talking on the go (Live through Grok Bot).
    What is broken, who is waiting on them and how much, and what bots said to them since
    `since` (default: the last 12 hours). Reads only; consumes nothing."""
    store = deps.store
    auth = deps.auth
    task_view = _services(request).task_view
    who = request.state.identity
    views.human_only(who)
    if since and (not H.parse_ts(since) or H.parse_ts(since).tzinfo is None):
        raise Problem("date", "since must be an ISO-8601 date/time with a timezone", 422)
    start = views.since_time(since) or H.shift(H.now(), hours=-12)
    with store.read() as c:
        snapshot = views.fleet_snapshot(c, auth, who, task_view)
        rows, notes, reports = batch.candidates(c, who.actor, privacy.actor(who))
        said = []
        for m in c.execute(
            "SELECT * FROM messages WHERE recipient_id=? AND "
            "sender_id LIKE 'bot:%' AND kind='say' AND created_at>? "
            "AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 6",
            (who.actor, start),
        ).fetchall():
            if not privacy.message_readable(c, privacy.actor(who), m):
                continue
            said.append(
                {
                    "from": batch._name(c, m["sender_id"]),
                    "kind": m["kind"],
                    "when": m["created_at"],
                    "text": batch._clip(m["body"] or "", 240),
                }
            )
        # A bot that cannot run, which this person can fix (waiting_on: a Paused cause).
        from . import waiting_on

        stuck = [n for n in waiting_on.needs(c, who.actor) if n["kind"] == "paused"]
        open_ = batch.current(c, who.actor)
        return {
            "now": H.now(),
            "since": start,
            "alerts": batch.alerts(snapshot),
            "lineup": batch.lineup(c, who.actor, notes + rows),
            "replies_waiting": len(reports),
            "said": said,
            "stuck": len(stuck),
            "open_batch": bool(open_),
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
            t = tools.setdefault(name, {"ms": [], "bytes": [], "errors": 0})
            t["ms"].append(int(d.get("ms") or 0))
            t["bytes"].append(int(d.get("bytes") or 0))
            t["errors"] += bool(d.get("error"))

    def pct(values, p):
        values = sorted(values)
        return values[min(len(values) - 1, int(len(values) * p))] if values else 0

    rows = [
        {
            "tool": name,
            "calls": len(t["ms"]),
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


@router.get("/api/v2/batch")
def batch_current(request: Request, deps: Injected):
    store = deps.store
    who = request.state.identity
    views.human_only(who)
    with store.read() as c:
        row = batch.current(c, who.actor)
        privacy.require_batch(c, who, row)
        return {"batch": batch.view(c, row, resumed=True) if row else None}


@router.post("/api/v2/batch/{bid}/next")
def batch_next(request: Request, bid: str, body: M.Empty, deps: Injected):
    mutate = deps.mutate
    who = request.state.identity
    views.human_only(who)
    return mutate(request, body, lambda c: batch.next_item(c, who.actor, bid, reader=privacy.actor(who)))


@router.post("/api/v2/batch/{bid}/respond")
def batch_respond(request: Request, bid: str, body: M.BatchRespond, deps: Injected):
    store = deps.store
    mutate = deps.mutate
    who = request.state.identity
    views.human_only(who)
    if body.until and (not H.parse_ts(body.until) or H.parse_ts(body.until).tzinfo is None):
        raise Problem("date", "until must be an ISO-8601 date/time with a timezone", 422)
    # Words on an item that is a task (an answer, a done or close note, an instruction recorded on a private task)
    # are task text: a key in them is refused before the batch keeps them (backend/task_text_keys.py).
    if task_text_keys.found(body.text) or task_text_keys.found(body.heard):
        with store.read() as c:
            on = batch.item_task(c, who.actor, bid, body.item)
        if on:
            task_text_keys.refuse_text(store, str(who.actor), on, {"text": body.text, "heard": body.heard})
    return mutate(
        request,
        body,
        lambda c: batch.respond(
            c,
            who.actor,
            bid,
            body.kind,
            body.text,
            n=body.item,
            decision=body.decision,
            heard=body.heard,
            until=body.until,
        ),
    )


@router.post("/api/v2/batch/{bid}/commit")
def batch_commit(request: Request, bid: str, body: M.Empty, deps: Injected):
    store = deps.store
    mutate = deps.mutate
    batch_send = _batch_sender(_services(request).send)
    who = request.state.identity
    views.human_only(who)

    # The person's words in the batch (a note, an answer, an instruction, a rule) are checked like the same words
    # on the task or in a message (backend/task_rule_gate.py): outside the write, applied inside it. A held one is
    # not applied; the commit's errors name it.
    rules = request.app.state.task_rules
    with store.read() as c:
        said = batch.said(c, who, bid)
    checks = {}
    for at, task_id, to, operation, text in said:
        words = [("Said", text)]

        def reach(c, to=to):
            return [to] if to else []

        verdict = (
            rules.check(who, task_id, operation, words, also=reach)
            if task_id
            else rules.check_words(who, operation, words, reach)
        )
        checks[at] = (task_id, operation, words, reach, verdict)

    def gate(c, key, i, r):
        if (key, i) not in checks:
            return r, None
        task_id, operation, words, reach, verdict = checks[(key, i)]
        if task_id:
            found = rules.apply(c, who, task_id, verdict, words, None, also=reach)
        else:
            found = rules.apply_words(c, who, verdict, words, reach)
        if task_rule_gate.held(found):
            return r, found["held"]["text"]
        if found and found.get("warn"):
            r = {**r, "text": task_rule_gate.warn_on(found, r["text"])}
        return r, None

    def work(c):
        # A bound OK is never given here (batch._apply_decide refuses it): each is the person's own click on its
        # own preview, so nothing a commit applies has a step to run after it.
        return batch.commit(c, who, bid, batch_send, rules=gate)

    out = mutate(request, body, work, durable=True)
    # The next line-up is a read of all of Needs you: read after the commit, never under its write lock, and read
    # afresh on a retry too (a receipt saved with an older line-up is answered with the current one).
    with store.read() as c:
        rows, notes, _ = batch.candidates(c, who.actor, privacy.actor(who))
        line = batch.lineup(c, who.actor, notes + rows)
        shown = {"lineup": line, "up_next": batch.up_next(line, out.get("scope"))}
        privacy.require_payload(c, who, shown)
    return {**out, **shown}


@router.post("/api/v2/batch/{bid}/abandon")
def batch_abandon(request: Request, bid: str, body: M.Empty, deps: Injected):
    mutate = deps.mutate
    who = request.state.identity
    views.human_only(who)
    return mutate(request, body, lambda c: batch.abandon(c, who.actor, bid))
