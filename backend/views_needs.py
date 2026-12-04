# pyright: strict
"""Needs you and the bots a person works with: recent bots (`recent_bots`), the items of a person's Needs you list
(`needs_items`, `request_items`) with their briefs, lines, keys, marks, pages, stages and per-bot summary
(`needs_summary`), and an item's age in days.

Split out of views.py, which re-exports every name here, so `views.needs_items` and `from .views import ...` callers are
unchanged. This module imports nothing from views at load, so views can import it; it reaches views' names (its own
moved ones too) through `_V()` when it runs, typed as the views module itself, so a test that patches
`views._needs_items` patches every caller.
"""

import hashlib
import json
from datetime import datetime
from typing import Any, cast

from . import task_privacy as privacy
from .store import H, Problem

# What views re-exports: the private ones too, which views itself and its callers use.
__all__ = [
    "_clip",
    "recent_bots",
    "_readable_task_ids",
    "BRIEF_FIELDS",
    "_briefs",
    "_hide_help_links",
    "needs_items",
    "_needs_items",
    "GROUPED_KINDS",
    "group_tasks",
    "needs_waits",
    "REQUEST_KINDS",
    "request_items",
    "TASKLESS_KINDS",
    "goal_items",
    "tico_items",
    "notice_items",
    "needs_wake",
    "needs_taskless_still",
    "NOTICE_TASKS",
    "_step_reads",
    "_settles_asks",
    "_waits_on",
    "_taskless_mark",
    "_asked_page",
    "needs_lines",
    "needs_shown",
    "needs_still_shown",
    "needs_requests_still",
    "_rows_of",
    "needs_key",
    "needs_marks",
    "NEEDS_IDS_MAX",
    "NEEDS_PAGE",
    "NEEDS_PAGE_MAX",
    "needs_cursor",
    "needs_page",
    "needs_still_readable",
    "needs_bots",
    "NEEDS_STAGE_KINDS",
    "needs_stage",
    "needs_stages",
    "needs_kinds",
    "flow_count",
    "needs_actor",
    "NEEDS_SUMMARY_ITEMS",
    "NEEDS_SUMMARY_BOTS",
    "needs_summary",
    "age_days",
]


def _V():  # typed by inference as the views module itself, so moved code is checked against it
    from . import views

    return views


def _clip(text: Any, n: Any = 280) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def recent_bots(c: Any, auth: Any, who: Any, since: Any, limit: Any, needs: Any) -> list[dict[str, Any]]:
    """The bots `who` exchanged messages or tasks with since `since`, most recent first."""
    V = _V()
    seen: dict[str, Any]
    me, seen = who.actor, {}
    access = auth.bot_accesses(c, who)

    def touch(slug: Any, ts: Any) -> None:
        if slug and access.get(slug, auth.FULL)["see"] and ts and ts > seen.get(slug, ""):
            seen[slug] = ts

    # Discovery window: one readable_messages prime (not message_readable per row), then task_sql for tasks.
    recent_msgs = [
        dict(r)
        for r in c.execute(
            "SELECT id, sender_id, recipient_id, created_at FROM messages WHERE created_at>=? AND "
            "((sender_id=? AND recipient_id LIKE 'bot:%') OR (recipient_id=? AND sender_id LIKE 'bot:%'))",
            (since, me, me),
        )
    ]
    for row in privacy.readable_messages(c, privacy.actor(who), recent_msgs):  # pyright: ignore[reportUnknownMemberType] - untyped privacy.readable_messages, privacy.actor
        touch(H.actor_id(row["recipient_id"] if row["sender_id"] == me else row["sender_id"]), row["created_at"])  # pyright: ignore[reportUnknownMemberType] - untyped H.actor_id
    visible = auth.task_sql(c, who)
    for row in c.execute(
        "SELECT id, owner_id, requester_id, updated_at FROM tasks WHERE updated_at>=? AND "
        f"((requester_id=? AND owner_id LIKE 'bot:%') OR (owner_id=? AND requester_id LIKE 'bot:%')) AND ({visible})",
        (since, me, me),
    ):
        touch(H.actor_id(row["owner_id"] if row["requester_id"] == me else row["requester_id"]), row["updated_at"])  # pyright: ignore[reportUnknownMemberType] - untyped H.actor_id
    waiting: dict[str, list[str]] = {}
    for item in needs:
        actor = V.needs_actor(item, me)
        if H.is_bot(actor):  # pyright: ignore[reportUnknownMemberType] - untyped H.is_bot
            waiting.setdefault(H.actor_id(actor), []).append(item.get("line") or "")  # pyright: ignore[reportUnknownMemberType] - untyped H.actor_id
    out: list[dict[str, Any]] = []
    recent = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    status_inputs = cast(
        "dict[str, dict[str, Any]]",
        privacy.status_inputs(c, [slug for slug, _ in recent if access.get(slug, auth.FULL)["read"]]),  # pyright: ignore[reportUnknownMemberType] - untyped privacy.status_inputs
    )
    for slug, last in recent:
        bot: dict[str, Any] = H.bot(c, slug) or {}
        # The bot's status is its activity: a person who may only write to it hears what it said
        # to them, not what it is doing.
        status = cast(
            "dict[str, Any]",
            (privacy.status(c, who, H.status(c, slug), **status_inputs[slug]) or {})  # pyright: ignore[reportUnknownMemberType] - untyped privacy.status, H.status
            if access.get(slug, auth.FULL)["read"]
            else {},
        )
        actor = H.bot_actor(slug)  # pyright: ignore[reportUnknownMemberType] - untyped H.bot_actor
        # Newest readable line each way. Lazy, not a fixed window: deleted or unreadable newest rows must not
        # hide an older readable one, and the first row is readable almost always.
        mine = next(
            (
                m
                for m in c.execute(
                    "SELECT * FROM messages WHERE sender_id=? AND recipient_id=? ORDER BY created_at DESC", (me, actor)
                )
                if privacy.message_readable(c, privacy.actor(who), m)  # pyright: ignore[reportUnknownMemberType] - untyped privacy.message_readable, privacy.actor
            ),
            None,
        )
        theirs = next(
            (
                m
                for m in c.execute(
                    "SELECT * FROM messages WHERE sender_id=? AND recipient_id=? AND deleted_at IS NULL "
                    "ORDER BY created_at DESC",
                    (actor, me),
                )
                if privacy.message_readable(c, privacy.actor(who), m)  # pyright: ignore[reportUnknownMemberType] - untyped privacy.message_readable, privacy.actor
            ),
            None,
        )

        conversation = next(
            (
                m["conversation_id"]
                for m in sorted(filter(None, (mine, theirs)), key=lambda m: m["created_at"], reverse=True)
                if m["conversation_id"]
            ),
            None,
        )
        tasks = c.execute(
            "SELECT id, title, status, owner_id, updated_at FROM tasks WHERE status='open' "
            "AND ((owner_id=? AND requester_id=?) OR (owner_id=? AND requester_id=?)) "
            "ORDER BY updated_at DESC LIMIT 5",
            (actor, me, me, actor),
        ).fetchall()
        current = H.task(c, status["task_id"]) if status.get("task_id") else None
        out.append(
            {
                "bot": slug,
                "name": bot.get("display_name") or bot.get("slug") or slug,
                "last_interaction": last,
                "status": {
                    "state": status.get("state") or bot.get("state"),
                    "focus": status.get("focus") or "",
                    "changed_at": status.get("changed_at"),
                    "working_on": cast("dict[str, Any]", current or {}).get("title"),
                    "last_turn_at": status.get("last_turn_at"),
                },
                "conversation_id": conversation,
                "you_said": {"text": V._clip(mine["body"]), "at": mine["created_at"]} if mine else None,  # pyright: ignore[reportPrivateUsage] - views' own _clip, read through V so a patch of views reaches it
                "it_said": {"text": V._clip(theirs["body"]), "at": theirs["created_at"]} if theirs else None,  # pyright: ignore[reportPrivateUsage] - views' own _clip, read through V so a patch of views reaches it
                "open_tasks": [
                    {
                        "id": t["id"],
                        "title": t["title"],
                        "status": t["status"],
                        "owner_id": t["owner_id"],
                        "updated_at": t["updated_at"],
                    }
                    for t in tasks
                ],
                "needs_you": waiting.get(slug, []),
            }
        )
    return out


def _readable_task_ids(c: Any, visible: Any, ids: Any) -> set[str]:
    """Task ids among `ids` that pass `visible` (`auth.task_sql`), in one IN-chunked pass.

    Needs you used to call `auth.task` once per card (and again for merged / approval / stale
    ids); the SQL predicate is the same rule lists elsewhere use.
    """
    out: set[str] = set()
    wanted = [tid for tid in dict.fromkeys(ids) if tid]
    for part in H.chunks(wanted):
        marks = ",".join("?" * len(part))
        out.update(r[0] for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) AND ({visible})", part))
    return out


BRIEF_FIELDS = (
    "id",
    "number",
    "title",
    "status",
    "version",
    "pipeline_id",
    "stage_id",
    "owner_id",
    "assignee_id",
    "requester_id",
    "due_at",
    "turn",
    "late",
    "snoozed",
    "pushed_past",
)


def _briefs(c: Any, auth: Any, who: Any, ids: Any, visible: Any, viewer: Any) -> dict[str | None, dict[str, Any]]:
    """The brief task (docs/dev/pipelines-v3-cutover.md, "The task as JSON") of each id, read together, its turn as
    `viewer` sees it (task_reads.brief), with each task's Directory link (`entity_id`): needs_items takes out, for
    each caller, the Help links that caller may not see (_hide_help_links)."""
    V = _V()
    from . import task_reads

    if not ids:
        return {}
    rows = H.tasks(c, ids=sorted(ids), limit=None, order="finished", visible=visible)
    task_reads.brief(c, rows, visible, viewer)  # pyright: ignore[reportUnknownMemberType] - untyped task_reads.brief
    briefs: dict[str | None, dict[str, Any]] = {row["id"]: {k: row.get(k) for k in V.BRIEF_FIELDS} for row in rows}
    for row in rows:
        if row.get("routine"):
            briefs[row["id"]]["routine"] = True
        if row.get("entity_id"):
            briefs[row["id"]]["entity_id"] = row["entity_id"]
    return briefs


def _hide_help_links(c: Any, auth: Any, who: Any, items: Any):
    """`items` without the Directory link of each Help task whose record `who` may not see now. Read for each caller,
    never kept in a shared build: a record's sources and readers move no part of the share's change mark."""
    from . import task_reads

    linked: dict[str, Any] = {
        task["id"]: task["entity_id"] for item in items if (task := item.get("task")) and task.get("entity_id")
    }
    hidden = cast("set[str]", task_reads.hidden_help_links(c, auth, who, linked))  # pyright: ignore[reportUnknownMemberType] - untyped task_reads.hidden_help_links
    for item in items:
        if (task := item.get("task")) and task.get("id") in hidden:
            task.pop("entity_id", None)
    return items


def needs_items(
    c: Any, auth: Any, who: Any, task_view: Any = None, count_only: Any = False, snoozed: Any = "hide"
) -> list[dict[str, Any]]:
    """Needs you, one list for a person (docs/dev/pipelines-v3-cutover.md, "Needs you"), oldest first:
    `waiting_on.needs(person)` (every OK and question asked of them, a private task they must let someone see, every
    Paused cause they can fix; never a task that only is theirs) and a bot's ❓ for them. An @ alone is not here: it is
    in Threads' Needs attention (C28). Only what the person may read is listed. Each item has `kind` (task, ask, paused,
    question: a bot's ❓), `id`, `line`, `since` and the brief `task`; an ask also has the fields of its requirement in `to_leave` (`ask`). `count_only` leaves out the brief
    task and the ask's fields: a count needs neither. `task_view` is the callers' and not read here. An ask the person
    snoozed for themselves (backend/ask_snoozes.py) is out until its time; `snoozed` "only" lists just those, each with
    its `snoozed_until`.

    One build serves every caller at the same change (backend/needs_share.py): opening the app asks for it from up to
    eight requests at once. A shared build is the whole list, which a `count_only` caller counts as it counts its own.
    The requests (access, key, key_drop: `request_items`) are read for each caller and never shared: who may settle
    them follows the credential administrators in the server's settings and the tools' and keys' rows, none of which
    moves the share's change mark, so a kept list would list a request its reader just lost. So is each Help task's
    Directory link (_hide_help_links).

    So are the rows without a task (TASKLESS_KINDS), each only the caller's own to act on: a goal's decision filed for
    them (`goal`, goal_items), which stands in place of the ask on its Strategy Owner task, so one decision is listed
    once; a Confirm card of theirs still in its day (`tico_ok`, tico_items), unless it only settles asks they have here
    already; and a bot of theirs held by its own spending limit (`notice`, notice_items). A person snoozes the requests,
    goal decisions and cards for themselves as they do an ask (backend/ask_snoozes.py, TASKLESS). Every row says whether
    the caller may snooze it (`snoozable`).

    Last, one row per task (`group_tasks`): every ask, ❓ and task wait on one task this caller may read, in this list
    (active, or snoozed with `snoozed` "only"), is one row with each wait in `children`. Counts, marks and pages count
    rows, so a task is one row however many waits it has."""
    V = _V()
    from . import ask_snoozes, needs_cache, needs_share, waiting_on

    if not H.is_human(who.actor):
        return []
    items = needs_share.items(
        c,
        needs_cache.viewer(who),
        snoozed,
        lambda: V._needs_items(c, auth, who, False, snoozed),  # pyright: ignore[reportPrivateUsage] - views' own _needs_items, read through V so a patch of views reaches it
        alone=lambda: V._needs_items(c, auth, who, count_only, snoozed),  # pyright: ignore[reportPrivateUsage] - views' own _needs_items, read through V so a patch of views reaches it
        wakes=lambda: ask_snoozes.next_end(c, who),
    )
    items = V._hide_help_links(c, auth, who, items)  # pyright: ignore[reportPrivateUsage] - views' own _hide_help_links, read through V so a patch of views reaches it
    me = str(who.actor)
    snoozes = waiting_on.ask_snoozes(c, me)
    goals = V.goal_items(c, auth, who, count_only)
    # Only the ❓ each decision was filed with: another ask or a later question on its task stays.
    filed = {str(g["goal"]["mark_id"]) for g in goals if g["goal"].get("mark_id")}
    items = [it for it in items if not (it["kind"] == "question" and str(it.get("mark_id")) in filed)]
    # The asks listed: a card that only settles asks waiting on them is not listed beside them (_settles_asks).
    asked = {(str(it["task_id"]), str(it["requirement_id"])) for it in items if it["kind"] == "ask"}
    cards = V.tico_items(c, who)
    read = V._step_reads(c, auth, who, cards) if any(card["tico_ok"].get("asks") for card in cards) else None  # pyright: ignore[reportPrivateUsage] - views' own _step_reads, read through V so a patch of views reaches it
    cards = [card for card in cards if not V._settles_asks(c, auth, who, card, asked, read)]  # pyright: ignore[reportPrivateUsage] - views' own _settles_asks, read through V so a patch of views reaches it
    taskless: list[dict[str, Any]] = []
    for it in V.request_items(c, auth, who) + goals + cards + V.notice_items(c, auth, who):
        until = ask_snoozes.held(snoozes, me, it) if it["kind"] in ask_snoozes.TASKLESS else None
        if (snoozed == "hide" and until) or (snoozed == "only" and not until):
            continue
        taskless.append({**it, "snoozed_until": until} if until else it)
    may = ask_snoozes.may_snooze(who)
    # Sorted again with the rows without a task in: the same order as one sort over the whole list (a stable sort).
    # Copies: a shared build's rows are other callers' too (needs_share).
    out = [
        {**it, "snoozable": may and it["kind"] in ask_snoozes.SNOOZABLE}
        for it in sorted(items + taskless, key=V.needs_key)
    ]
    if getattr(who, "direct_human", False) and out:
        from . import visibility

        seen_tids: list[str] = []
        for it in out:
            if it.get("task_id"):
                seen_tids.append(str(it["task_id"]))
            raw_tids = it.get("task_ids")
            if isinstance(raw_tids, (list, tuple)):
                for t_id in raw_tids:
                    seen_tids.append(str(t_id))
        chain_entries = []
        for tid in dict.fromkeys(seen_tids):
            trow = H.task_untagged(c, tid)
            if trow and visibility.task_chain_only(c, auth, who, trow):
                chain_entries.append(("task:" + tid, trow.get("owner_id") or trow.get("requester_id")))
        if chain_entries:
            visibility.record_chain_reads(
                getattr(auth, "store", None), c, visibility.viewer_for(c, auth, who), chain_entries
            )
    return V.group_tasks(out)


# The waits on one task listed as one row (`group_tasks`): an ask, a ❓ and a task the person must let someone see. A
# row without a task, a goal's decision (its own row in place of its Strategy Owner task's ask) and a Paused cause
# (many tasks) never are.
GROUPED_KINDS = ("ask", "question", "task")


def group_tasks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`items` (in needs_key order, already only what the caller may read) with every wait on one task as one row, at
    its first wait's place: that wait's fields, and `children`, every wait on the task in order, each without the task
    (the row's `task` is theirs). A task with one wait is that wait's row as it was."""
    V = _V()
    waits: dict[str, list[dict[str, Any]]] = {}
    places: list[str | dict[str, Any]] = []
    for it in items:
        tid = it.get("task_id") if it.get("kind") in V.GROUPED_KINDS else None
        if not tid:
            places.append(it)
            continue
        if str(tid) not in waits:
            waits[str(tid)] = []
            places.append(str(tid))
        waits[str(tid)].append(it)
    out: list[dict[str, Any]] = []
    for place in places:
        if not isinstance(place, str):
            out.append(place)
            continue
        group = waits[place]
        if len(group) == 1:
            out.append(group[0])
            continue
        out.append({**group[0], "children": [{k: v for k, v in w.items() if k != "task"} for w in group]})
    return out


def needs_waits(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Each wait a Needs-you row stands for (`group_tasks`): its `children`, each with the row's task, or the row."""
    children = cast("list[dict[str, Any]] | None", item.get("children"))
    if not children:
        return [item]
    return [{**w, "task": item.get("task")} if "task" in item else w for w in children]


def _needs_items(c: Any, auth: Any, who: Any, count_only: Any, snoozed: Any) -> list[dict[str, Any]]:
    """needs_items, built (no sharing), without the requests (`request_items`), which needs_items reads per caller."""
    V = _V()
    from . import question_marks, waiting_on

    visible = auth.task_sql(c, who)
    raw = list(waiting_on.needs(c, who.actor, snoozed, shots=True))  # with paid shots to reconcile: shown only
    wanted = {i["task_id"] for i in raw if i.get("task_id")} | {t for i in raw for t in i.get("tasks") or ()}
    readable = V._readable_task_ids(c, visible, wanted)  # pyright: ignore[reportPrivateUsage] - views' own _readable_task_ids, read through V so a patch of views reaches it
    briefs: dict[str | None, dict[str, Any]] = (
        {} if count_only else V._briefs(c, auth, who, readable, visible, waiting_on.turn_viewer(who))  # pyright: ignore[reportPrivateUsage] - views' own _briefs, read through V so a patch of views reaches it
    )
    items: list[dict[str, Any]] = []
    questions = [it for it in raw if it["kind"] == "question"]
    raw = [it for it in raw if it["kind"] != "question"]
    for it in raw:
        if it["kind"] == "paused":
            tasks = [t for t in it["tasks"] if t in readable]
            if not tasks:
                continue
            items.append(
                {
                    "kind": "paused",
                    "id": "paused:" + hashlib.sha1(it["line"].encode()).hexdigest()[:12],
                    "line": it["line"],
                    "since": it["since"],
                    "bots": it["bots"],
                    "task_ids": tasks,
                    "task": briefs.get(tasks[0]),
                    **({"href": it["href"]} if it.get("href") else {}),
                }
            )
            continue
        if it["task_id"] not in readable:
            continue
        items.append(
            {
                "kind": it["kind"],
                "id": waiting_on.ask_id(it) if it["kind"] == "ask" else it["task_id"],
                "task_id": it["task_id"],
                "requirement_id": it["requirement_id"],
                "line": it["line"],
                "missing": it["missing"],
                "since": it["since"],
                "task": briefs.get(it["task_id"]),
                **({"snoozed_until": it["snoozed_until"]} if it.get("snoozed_until") else {}),
            }
        )
    # A bot's ❓ for the reader (backend/question_marks.py): its bot and its line, on a task's chat or in a direct chat.
    # Their messages and chats in one read each, not one per ❓.
    stored = H.prime_messages(c, {it["message_id"] for it in questions})
    chats = question_marks.chat_rows(c, {m["conversation_id"] for m in stored.values()})
    from . import threads

    reader = threads.actor_viewer(c, who.actor) if questions else None
    # The ❓'s words beyond its line (its answers, its other lines) only for the request's own viewer (its Auth, an
    # Assistant run's scope and all: question_marks.offered_to), never one rebuilt from the actor id; none for a count.
    own = threads.viewer(auth, who) if questions and not count_only else None
    for it in questions:
        if it.get("task_id") and it["task_id"] not in readable:
            continue
        found = stored.get(it["message_id"]) if stored else None
        message = H.message_view(c, found) if found else H.message(c, it["message_id"])
        if not message or message.get("deleted_at") or reader is None:
            continue
        if not question_marks.readable(c, who.actor, message, chats.get(str(message["conversation_id"])), reader):
            continue
        refs: object = H._json(message.get("refs"), {}) or {}  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType] - hubdb's _json, as views.py read it
        shows = (
            [
                str(r)
                for r in cast("list[Any]", cast("dict[str, Any]", refs).get("shows") or [])
                if str(r).startswith("browser:")
            ]
            if isinstance(refs, dict)
            else []
        )
        words: bool = own is not None and threads.message_readable(c, own, message)  # pyright: ignore[reportUnknownVariableType] - untyped threads.message_readable
        detail = question_marks.detail_of(message) if words else ""
        items.append(
            {
                "kind": "question",
                "id": it["id"],
                "mark_id": it["mark_id"],
                "message_id": it["message_id"],
                "conversation_id": it["conversation_id"],
                "root_id": it["room_id"],
                "task_id": it.get("task_id"),
                "from_id": it["bot_id"],
                "line": it["line"],
                "choices": (it.get("choices") or []) if words else [],
                **({"detail": detail} if detail else {}),
                "since": it["since"],
                "task": briefs.get(it.get("task_id")),
                **({"shows": shows} if shows else {}),
                **({"snoozed_until": it["snoozed_until"]} if it.get("snoozed_until") else {}),
            }
        )
    if not count_only:
        # An ask carries its requirement as the task's own read gives it (`to_leave`), with what this person may do:
        # that entry alone (task_calls.ask_entry), not the whole view of its task.
        from . import task_asks, task_calls
        from .files import readable_earlier  # pyright: ignore[reportUnknownVariableType] - files is partly untyped: readable_earlier

        # Every ask's task read together: the list costs what one task's view does.
        task_calls.prime_views(c, {item["task_id"] for item in items if item["kind"] == "ask"}, who.actor)
        for item in items:
            if item["kind"] != "ask":
                continue
            item["ask"] = task_calls.ask_entry(c, item["task_id"], item["requirement_id"], who.actor)
            # The page an OK shows from an earlier stage, only to a reader who may open it through the file's own read
            # check (the task's read takes it out the same way); without it the OK shows the task's text.
            readable_earlier(c, auth, who, item["ask"])
            # What the task waits on says only "a person's OK" for a bound OK (waiting_on); its own line is this
            # person's to read when they are one of its parties, as their read of the task gives it.
            if item["ask"] and item["ask"]["kind"] in ("ok", "page"):
                # An approval's row is the document's name (or the OK's line): which version, who wrote it and what
                # changed is its version line, and the task's title is beside it already.
                item["line"] = item["ask"]["line"]
                if item["ask"]["kind"] == "ok":
                    item["missing"] = [item["ask"]["line"]]
                    # A task filed for the OK is titled by its kind, alone or with its matter (task_asks.kind_titled);
                    # the row says what this one is about, to its party, beside that title (task #389). A Finance OK
                    # says so on any task: its bound grant's kind decides (task_asks.ALWAYS_ABOUT).
                    title = str(cast("dict[str, Any]", item.get("task") or {}).get("title") or "")
                    # Only to a party of the OK: one handed the ask reads its line as PRIVATE_LINE, and no more here.
                    if item["line"] != task_asks.PRIVATE_LINE:
                        said = task_asks.about(
                            c, item["requirement_id"], item["line"], titled=task_asks.kind_titled(title)
                        )
                        if said:
                            item["about"] = said
    return sorted(items, key=V.needs_key)


REQUEST_KINDS = ("access", "key", "key_drop")
# Every row read for each caller and never shared (needs_items): the requests, a goal's decision, a Confirm card, a notice.
TASKLESS_KINDS = (*REQUEST_KINDS, "goal", "tico_ok", "notice")


def goal_items(c: Any, auth: Any, who: Any, count_only: Any) -> list[dict[str, Any]]:
    """The decisions the Goals page filed for the caller that still wait on them (goal_asks.asked_of: a proposal to
    decide), as Needs-you rows (`kind` goal), each on the Strategy Owner task
    that asks it, which it stands in place of: one decision, one row. Only a task the caller reads; `since` is when it
    was filed, which a snooze holds it at."""
    V = _V()
    from . import goal_asks, waiting_on

    asked = cast(
        "list[dict[str, Any]]",
        goal_asks.asked_of(c, who.actor, auth.owner_id(c), goal_asks.readers(c, auth)),  # pyright: ignore[reportUnknownMemberType] - untyped goal_asks.asked_of, readers
    )
    if not asked:
        return []
    visible = auth.task_sql(c, who)
    readable = V._readable_task_ids(c, visible, [a["task_id"] for a in asked])  # pyright: ignore[reportPrivateUsage] - views' own _readable_task_ids, read through V so a patch of views reaches it
    briefs: dict[str | None, dict[str, Any]] = (
        {} if count_only else V._briefs(c, auth, who, readable, visible, waiting_on.turn_viewer(who))  # pyright: ignore[reportPrivateUsage] - views' own _briefs, read through V so a patch of views reaches it
    )
    return [
        {
            "kind": "goal",
            "id": f"goal:{a['kind']}:{a['ref']}",
            "task_id": a["task_id"],
            "line": a["title"],
            "since": a["created_at"],
            "task": briefs.get(a["task_id"]),
            "goal": {"kind": a["kind"], "ref": a["ref"], "mark_id": a["mark_id"]},
        }
        for a in asked
        if a["task_id"] in readable
    ]


def tico_items(c: Any, who: Any) -> list[dict[str, Any]]:
    """The caller's own Confirm cards that may still run (assistant.needs_cards: proposed within CONFIRM_TTL_H), as
    Needs-you rows (`kind` tico_ok): confirmed in its chat (`conversation_id`) by the person's own click."""
    V = _V()
    from . import assistant

    return [
        {
            "kind": "tico_ok",
            "id": "tico_ok:" + card["id"],
            "line": V._clip(card["summary"], 200),  # pyright: ignore[reportPrivateUsage] - views' own _clip, read through V so a patch of views reaches it
            "since": card["created_at"],
            "expires_at": card["expires_at"],
            **({"conversation_id": card["conversation_id"]} if card["conversation_id"] else {}),
            **({"message_id": card["message_id"]} if card.get("message_id") else {}),
            "tico_ok": card,
        }
        for card in cast("list[dict[str, Any]]", assistant.needs_cards(c, who.actor))  # pyright: ignore[reportUnknownMemberType] - untyped assistant.needs_cards
    ]


NOTICE_TASKS = 20  # the open tasks of a held bot read for work that waits on it


def _step_reads(c: Any, auth: Any, who: Any, cards: Any) -> tuple[dict[str, str], dict[str, Any], set[str]]:
    """What _settles_asks reads of every step of these Confirm cards, read together: ({step's task ref: its canonical
    id}, {canonical id: the task as task_engine.task gives it, or None}, the ids among them the caller reads). A task
    named by its number is read by it in one statement, every task in one prime (waiting_on.prime), which the waits of
    each step then read from, and the caller's task rules are applied once."""
    from . import task_engine, waiting_on

    refs = {
        str(task_ref)
        for card in cards
        for task_ref, _requirement in cast("list[list[str]]", card["tico_ok"].get("asks") or [])
    }
    numbers = sorted({int(ref.lstrip("#")) for ref in refs if ref.lstrip("#").isdigit()})
    by_number: dict[int, str] = {}
    for part in H.chunks(numbers):
        for found in c.execute(f"SELECT number, id FROM tasks WHERE number IN ({','.join('?' * len(part))})", part):
            by_number.setdefault(int(found[0]), str(found[1]))
    named = {ref: by_number.get(int(ref.lstrip("#")), ref) if ref.lstrip("#").isdigit() else ref for ref in refs}
    primed = waiting_on.prime(c, set(named.values()))
    rows: dict[str, Any] = {}
    for ref, tid in named.items():
        row = primed[tid] if tid in primed else task_engine.task(c, tid)
        named[ref] = str(row["id"]) if row is not None else tid
        rows[named[ref]] = row
    visible = auth.task_sql(c, who)
    readable = _V()._readable_task_ids(c, visible, [tid for tid, row in rows.items() if row is not None])  # pyright: ignore[reportPrivateUsage] - views' own _readable_task_ids
    return named, rows, readable


def _settles_asks(
    c: Any,
    auth: Any,
    who: Any,
    card: dict[str, Any],
    asked: set[tuple[str, str]],
    read: tuple[dict[str, str], dict[str, Any], set[str]] | None = None,
) -> bool:
    """Whether a Confirm card only settles asks that wait on the caller now, listed or snoozed (their list in
    snoozed="keep"): each step's task, by its canonical id, read by the caller, with an ask of that requirement waiting
    on them as their Needs you lists it (waiting_on.listed). Such a card is those asks, listed once. `read` is
    _step_reads of the cards a list weighs together; without it, this card's own."""
    from . import waiting_on

    V = _V()
    steps = cast("list[list[str]] | None", card["tico_ok"].get("asks"))
    if not steps:
        return False
    me = str(who.actor)
    named, rows, readable = (
        read if read is not None else V._step_reads(c, auth, who, [card])  # pyright: ignore[reportPrivateUsage] - views' own _step_reads
    )
    for task_ref, requirement_id in steps:
        tid = named.get(str(task_ref), str(task_ref))
        row = rows.get(tid)
        if row is None:
            return False
        if (tid, str(requirement_id)) in asked:
            continue
        if tid not in readable or row["status"] != "open":
            return False
        waits = waiting_on.listed(waiting_on.of(c, row), row)
        if not any(
            w.state == waiting_on.PERSON and w.ask and w.who == me and str(w.requirement_id) == str(requirement_id)
            for w in waits
        ):
            return False
    return True


def _waits_on(c: Any, task_id: str, actor: str) -> bool:
    """Whether the open task's work waits on this bot now: its turn, or held because the bot cannot run."""
    from . import task_engine, waiting_on

    row = task_engine.task(c, task_id)
    if not row or row["status"] != "open":
        return False
    return any(w.state in (waiting_on.BOT, waiting_on.PAUSED) and w.who == actor for w in waiting_on.of(c, row))


def notice_items(c: Any, auth: Any, who: Any) -> list[dict[str, Any]]:
    """The caller's bots held from new work by a spending limit set on the bot itself, while it holds
    (usage_limits.held_by_own, over()'s answer read at one moment, so it clears by itself when the period turns over or
    the limit is raised), as Needs-you rows (`kind` notice): the person is the bot's operator (usage_limits.recipients),
    who raises the limit, and a task the caller reads has work waiting on the bot now. Read for each operated bot with
    a cap of its own, whether or not a notice was sent (a cap lowered below what is spent holds at once). A cap the bot
    inherits from the company default, a pool's and a budget's are the company's, not one person's: not here. Only
    the held bots' tasks are read, all of them in one prime."""
    from . import usage_limits, waiting_on

    me = H.actor_id(who.actor)  # pyright: ignore[reportUnknownMemberType] - untyped H.actor_id
    bots = [str(r[0]) for r in c.execute("SELECT bot FROM bot_config WHERE owner_id=?", (me,)).fetchall()]
    if not bots:
        return []
    own = cast("dict[str, dict[str, Any]]", usage_limits.own_many(c, bots))  # pyright: ignore[reportUnknownMemberType] - untyped usage_limits.own_many
    if not any(any(caps.values()) for caps in own.values()):
        return []
    default = usage_limits.company(c)  # pyright: ignore[reportUnknownMemberType] - untyped usage_limits.company
    held = cast("dict[str, dict[str, Any]]", usage_limits.held_by_own(c, own, default))  # pyright: ignore[reportUnknownMemberType] - untyped usage_limits.held_by_own
    if not held:
        return []
    # The moment held_by_own read every bot at.
    at = cast("datetime", usage_limits.moment(None, default))  # pyright: ignore[reportUnknownMemberType] - untyped usage_limits.moment
    visible = auth.task_sql(c, who)
    V = _V()
    work: list[tuple[str, str, dict[str, Any], list[str]]] = []
    for bot in bots:
        if bot not in held:
            continue
        actor = H.bot_actor(bot)  # pyright: ignore[reportUnknownMemberType] - untyped H.bot_actor
        found: dict[str, Any] = H.bot(c, bot) or {}
        if found.get("state") == "archived":
            continue
        tasks = [
            str(r[0])
            for r in c.execute(
                f"SELECT id FROM tasks WHERE status='open' AND (owner_id=? OR assignee_id=?) AND ({visible}) "
                "ORDER BY updated_at DESC LIMIT ?",
                (actor, actor, V.NOTICE_TASKS),
            ).fetchall()
        ]
        if tasks:
            work.append((bot, actor, found, tasks))
    if not work:
        return []
    waiting_on.prime(c, {tid for *_, tasks in work for tid in tasks})
    out: list[dict[str, Any]] = []
    for bot, actor, found, tasks in work:
        met = held[bot]
        if not any(V._waits_on(c, tid, actor) for tid in tasks):  # pyright: ignore[reportPrivateUsage] - views' own _waits_on, read through V so a patch of views reaches it
            continue
        name = found.get("display_name") or found.get("slug") or bot
        periods = cast("dict[str, tuple[str, str, str]]", usage_limits.bounds(at))  # pyright: ignore[reportUnknownMemberType] - untyped usage_limits.bounds
        began = periods[met["period"]][1] + "Z"
        out.append(
            {
                "kind": "notice",
                "id": f"notice:usage_limit:{bot}",
                "from_id": actor,
                "line": f"{name}: {usage_limits.why(met)}",  # pyright: ignore[reportUnknownMemberType] - untyped usage_limits.why
                "since": began,
                "until": met["until"],
                "notice": {
                    "cause": "usage_limit",
                    "bot": bot,
                    "period": met["period"],
                    "spent": met["spent"],
                    "limit": met["limit"],
                    "until": met["until"],
                },
            }
        )
    return out


def needs_wake(snooze_end: Any, items: Any) -> str | None:
    """The next moment the caller's list changes by the clock alone, or None: a snooze of theirs ends (`snooze_end`,
    ask_snoozes.next_end read before the list was, so a snooze that ends while it is built still wakes the page), a
    Confirm card of theirs expires, or a notice's limit resets. The page reads the list again then (`snoozed_until`)."""
    from . import ask_snoozes

    ends = [snooze_end]
    ends += [it.get("expires_at") for it in items if it.get("kind") == "tico_ok"]
    ends += [it.get("until") for it in items if it.get("kind") == "notice"]
    return ask_snoozes.earliest(ends)


def request_items(c: Any, auth: Any, who: Any) -> list[dict[str, Any]]:
    """The person's open access requests, key cards and key-drop proposals as Needs-you items (`kind` access, key,
    key_drop), each read through its own list and authority check, which its action checks again: an item the person
    may not settle is never listed. The card as each kind draws it rides along under its kind."""
    from types import SimpleNamespace

    from . import access_requests, credential_cards, key_grants

    vault = SimpleNamespace(admins=auth.settings.credential_admins, auth=auth)
    items: list[dict[str, Any]] = []
    for r in access_requests.open_for(c, who, vault, auth):
        level = access_requests.LEVELS[r["level"]]
        line = f"{r['subject_name']} asks for {r['resource_name']} · {level}"
        items.append(
            {
                "kind": "access",
                "id": "access:" + r["id"],
                "from_id": r["subject"],
                "line": line,
                "since": r["created_at"],
                "access": r,
            }
        )
    for r in cast("list[dict[str, Any]]", credential_cards.pending_for(c, vault, who)):  # pyright: ignore[reportUnknownMemberType] - untyped credential_cards.pending_for
        line = r["title"]
        items.append(
            {
                "kind": "key",
                "id": "key:" + r["id"],
                "from_id": "bot:" + r["bot"],
                "line": line,
                "since": r["created_at"],
                "key": r,
            }
        )
    for r in key_grants.proposed_for(c, vault, who):
        line = "Grant " + "; ".join(f"{row['key']} to {row['tool_name']}" for row in r["rows"])
        items.append(
            {
                "kind": "key_drop",
                "id": "key_drop:" + r["message_id"],
                "from_id": r["by"],
                "line": line,
                "since": r["created_at"],
                "key_drop": r,
            }
        )
    return items


def _asked_page(item: Any) -> dict[str, Any] | None:
    """The page a page ask of a Needs-you item submits ({file_id, version, ref}), or None."""
    ask: dict[str, Any] = (item.get("ask") or {}) if item.get("kind") == "ask" else {}
    return ask.get("page") if ask.get("kind") == "page" else None


def needs_lines(c: Any, auth: Any, who: Any, items: Any) -> list[dict[str, Any]]:
    """Needs-you items as a reader is served them: a page ask's row is the submitted page's title (`about` and `line`)
    instead of its document's name ("Release report"), for a reader who may read that version (files.readable_titles,
    every page together). Read with every list, so its marks and version move with the reader's access; a changed item
    is a copy."""
    V = _V()
    from .files import readable_titles  # pyright: ignore[reportUnknownVariableType] - files is partly untyped: readable_titles

    flat = [w for item in items for w in cast("list[dict[str, Any]]", item.get("children") or [item])]
    pages = [V._asked_page(item) for item in flat]  # pyright: ignore[reportPrivateUsage] - views' own _asked_page, read through V so a patch of views reaches it
    titles = cast(
        "dict[tuple[str, int], str]",
        readable_titles(c, auth, who, [(p["file_id"], p["version"]) for p in pages if p]),
    )

    def lined(item: dict[str, Any]) -> dict[str, Any]:
        page = V._asked_page(item)  # pyright: ignore[reportPrivateUsage] - views' own _asked_page
        title = V._clip(titles.get((page["file_id"], int(page["version"])), ""), 120) if page else ""  # pyright: ignore[reportPrivateUsage] - views' own _clip, read through V so a patch of views reaches it
        return {**item, "about": title, "line": title} if title else item

    out: list[dict[str, Any]] = []
    for item in items:
        children = cast("list[dict[str, Any]] | None", item.get("children"))
        if not children:
            out.append(lined(item))
            continue
        shown = [lined(w) for w in children]
        # the row is its first wait: its line and about as that wait is served
        out.append({**lined(item), "children": shown})
    return out


def needs_shown(c: Any, auth: Any, who: Any, task_view: Any = None, order: Any = ..., **how: Any):
    """needs_items as the reader is served them (needs_lines), in Tico's saved order for them (backend/needs_order.py,
    `order` its saved row when the caller read it already): what every route and stream of Needs you gives."""
    V = _V()
    from . import needs_order

    items = V.needs_lines(c, auth, who, V.needs_items(c, auth, who, task_view, **how))
    return needs_order.arrange(c, auth, who, items, order)


def needs_still_shown(c: Any, auth: Any, who: Any, items: Any) -> bool:
    """Whether items cut from a held build (backend/needs_cache.py) still show only what the caller may read: each
    page ask's title, an OK's details, and each Help task's Directory link."""
    V = _V()
    from . import task_asks, task_reads
    from .files import readable_titles  # pyright: ignore[reportUnknownVariableType] - files is partly untyped: readable_titles

    items = [w for item in items for w in V.needs_waits(item)]
    linked: dict[str, Any] = {
        task["id"]: task["entity_id"] for item in items if (task := item.get("task")) and task.get("entity_id")
    }
    if task_reads.hidden_help_links(c, auth, who, linked):  # pyright: ignore[reportUnknownMemberType] - untyped task_reads.hidden_help_links
        return False
    told = [item for item in items if item.get("about")]
    pages = [(p["file_id"], int(p["version"])) for item in told if (p := V._asked_page(item))]  # pyright: ignore[reportPrivateUsage] - views' own _asked_page, read through V so a patch of views reaches it
    if pages and len(cast("dict[tuple[str, int], str]", readable_titles(c, auth, who, pages))) < len(set(pages)):
        return False
    oks = [
        str(item["requirement_id"])
        for item in told
        if cast("dict[str, Any]", item.get("ask") or {}).get("kind") == "ok"
    ]
    from . import question_marks, task_privacy, threads

    questions = [item for item in items if item.get("kind") == "question" and item.get("message_id")]
    if questions:
        mark_ids = [str(q["mark_id"]) for q in questions if q.get("mark_id")]
        live_marks: dict[str, tuple[str, str]] = {}
        if mark_ids:
            marks_sql = ",".join("?" * len(mark_ids))
            for r in c.execute(
                f"SELECT id, message_id, person_id FROM question_marks WHERE id IN ({marks_sql}) AND cleared_at IS NULL",
                mark_ids,
            ):
                live_marks[str(r[0])] = (str(r[1]), str(r[2]))
        q_reader = threads.actor_viewer(c, who.actor)
        q_own = threads.viewer(auth, who)
        stored = H.prime_messages(c, {str(q["message_id"]) for q in questions})
        chats = question_marks.chat_rows(c, {m["conversation_id"] for m in stored.values()})
        for q in questions:
            if q.get("mark_id"):
                live = live_marks.get(str(q["mark_id"]))
                if live is None or live != (str(q["message_id"]), who.actor):
                    return False
            found = stored.get(str(q["message_id"])) if stored else None
            msg = H.message_view(c, found) if found else H.message(c, str(q["message_id"]), include_deleted=True)
            if not msg or msg.get("deleted_at") or msg.get("deleted") or q_reader is None:
                return False
            if not question_marks.readable(c, who.actor, msg, chats.get(str(msg["conversation_id"])), q_reader):
                return False
            if (q.get("detail") or q.get("choices")) and not threads.message_readable(c, q_own, msg):
                return False

    # as the run reads (hubdb.read_as)
    principals = cast("tuple[str, str] | str", task_privacy.actor(who))  # pyright: ignore[reportUnknownMemberType] - untyped task_privacy.actor
    return not oks or task_asks.parties_to_all(c, principals[0] if isinstance(principals, tuple) else principals, oks)


def needs_requests_still(c: Any, auth: Any, who: Any, items: Any) -> bool:
    """Whether every access request, key card and key proposal in a held build (all of it: they are few, and its counts
    name them too) is still one the caller may settle, by each kind's own checks (request_items)."""
    V = _V()
    held: dict[str, list[Any]] = {
        str(item["id"]): V._rows_of(item)  # pyright: ignore[reportPrivateUsage] - views' own _rows_of, read through V so a patch of views reaches it
        for item in items
        if item.get("kind") in V.REQUEST_KINDS
    }
    if not held:
        return True
    now: dict[str, list[Any]] = {str(item["id"]): V._rows_of(item) for item in V.request_items(c, auth, who)}  # pyright: ignore[reportPrivateUsage] - views' own _rows_of, read through V so a patch of views reaches it
    return all(key in now and now[key] == rows for key, rows in held.items())


def _taskless_mark(item: Any) -> tuple[str, str, str]:
    """What a goal decision, Confirm card or notice is as listed: its id, since, and its version or end."""
    goal = cast("dict[str, Any]", item.get("goal") or {})
    end = item.get("expires_at") or item.get("until") or ",".join(goal.get("proposals") or ())
    return (str(item["id"]), str(item.get("since") or ""), str(end or ""))


def needs_taskless_still(c: Any, auth: Any, who: Any, items: Any) -> bool:
    """Whether every goal decision, Confirm card and notice in a held build (all of it, the rows its counts name
    beyond the page too) still waits on the caller as it was listed (`_taskless_mark`: a decision still theirs and
    pending, a card still pending, a notice still holding) and its deadline has not come. Else the build is dropped
    and the list starts again from the top."""
    V = _V()
    held = [item for item in items if item.get("kind") in ("goal", "tico_ok", "notice")]
    if not held:
        return True
    now = H.parse_ts(H.now())  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts
    for item in held:
        end = H.parse_ts(item.get("expires_at") or item.get("until"))  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts
        if end and now and end <= now:
            return False
    kinds = {item["kind"] for item in held}
    current: list[dict[str, Any]] = []
    if "goal" in kinds:
        current += V.goal_items(c, auth, who, True)
    if "tico_ok" in kinds:
        current += V.tico_items(c, who)
    if "notice" in kinds:
        current += V.notice_items(c, auth, who)
    now_marks = {V._taskless_mark(item) for item in current}  # pyright: ignore[reportPrivateUsage] - views' own _taskless_mark, read through V so a patch of views reaches it
    return all(V._taskless_mark(item) in now_marks for item in held)  # pyright: ignore[reportPrivateUsage] - views' own _taskless_mark, read through V so a patch of views reaches it


def _rows_of(item: Any) -> list[Any]:
    """A key proposal's rows by their places on the card (`at`): a deleted tool's row leaves, and a held page with the
    old rows is built again. Other requests have none."""
    return [row.get("at") for row in cast("dict[str, Any]", item.get("key_drop") or {}).get("rows") or ()]


def needs_key(x: Any) -> tuple[str, str]:
    """An item's place in the list: oldest first."""
    return (str(x.get("since") or ""), str(x["id"]))


def needs_marks(items: Any) -> tuple[dict[str, str], str]:
    """({id: fingerprint}, version) of a Needs-you list as needs_items orders it. A fingerprint covers the item and its
    place in the order, so an item whose mark is unchanged kept its content and its order against the others: a page
    that holds the list mends it from the changed ids alone (the live `needs` event, `GET /api/v2/needs-you?ids=`)."""
    V = _V()
    marks: dict[str, str] = {}
    for x in items:
        marks[str(x["id"])] = hashlib.sha1(
            (json.dumps(x, sort_keys=True, default=str) + repr(V.needs_key(x))).encode()
        ).hexdigest()[:12]
    version = hashlib.sha1("|".join(f"{k}:{v}" for k, v in marks.items()).encode()).hexdigest()[:16]
    return marks, version


NEEDS_IDS_MAX = 100  # the most a live `needs` event names; more changed than that reads the list whole
NEEDS_PAGE = 50  # a page of Needs you when `cursor` comes without `limit`
NEEDS_PAGE_MAX = 200


def needs_cursor(version: Any, offset: Any) -> str:
    """The `next` of a Needs-you page: where the next page starts in the list at `version`. The app's hub-v2.ts
    needsCursor writes the same, to page on from a held list it mended."""
    return f"{version}.{offset}"


def needs_page(items: Any, version: Any, limit: Any, cursor: Any):
    """(page, next cursor, restarted) of a Needs-you list. A cursor names the version it was read from: once the list
    moved, its offset points nowhere, so the page starts from the top again (`restarted`)."""
    V = _V()
    offset, restarted = 0, False
    if cursor:
        held, _, at = cursor.partition(".")
        if not at.isdigit():
            raise Problem("validation", "Unknown cursor", 422)
        offset, restarted = (int(at), False) if held == version else (0, True)
    limit = max(1, min(int(limit or V.NEEDS_PAGE), V.NEEDS_PAGE_MAX))
    end = offset + limit
    return items[offset:end], (V.needs_cursor(version, end) if end < len(items) else None), restarted


def needs_still_readable(c: Any, auth: Any, who: Any, task_ids: Any) -> bool:
    """Whether the caller still reads every one of these tasks (`auth.task_sql`, as needs_items read them): one
    statement for up to 500, before a page is cut from a held build (backend/needs_cache.py)."""
    V = _V()
    return not task_ids or V._readable_task_ids(c, auth.task_sql(c, who), task_ids) == task_ids  # pyright: ignore[reportPrivateUsage] - views' own _readable_task_ids, read through V so a patch of views reaches it


def needs_bots(items: Any, me: Any) -> dict[str | None, int]:
    """How many Needs-you items each bot is behind ({"bot:slug": n}, needs_actor). A page carries this for the whole
    list, so the sidebar's numbers do not wait for every page."""
    V = _V()
    counts: dict[str | None, int] = {}
    for it in items:
        actor = V.needs_actor(it, me)
        if H.is_bot(actor):  # pyright: ignore[reportUnknownMemberType] - untyped H.is_bot
            counts[actor] = counts.get(actor, 0) + 1
    return counts


# The items a stage's review walks (the ▶ on a stage): asks, tasks and ❓s on a task in that stage. A Paused cause is the
# person's to fix in settings, whatever stage its first task is in.
NEEDS_STAGE_KINDS = ("ask", "task", "question")


def needs_stage(it: Any) -> str | None:
    """The stage one Needs-you item is in, for a stage's review: its task's stage, or None."""
    V = _V()
    if it.get("kind") not in V.NEEDS_STAGE_KINDS:
        return None
    return cast("dict[str, Any]", it.get("task") or {}).get("stage_id") or None


def needs_stages(items: Any) -> dict[str, int]:
    """How many Needs-you items wait in each stage ({"<stage id>": n}, needs_stage) over the whole list, so a stage's ▶
    shows its count before every page is read."""
    V = _V()
    counts: dict[str, int] = {}
    for it in items:
        stage = V.needs_stage(it)
        if stage:
            counts[stage] = counts.get(stage, 0) + 1
    return counts


def needs_kinds(items: Any) -> dict[str, int]:
    """Whole-list counts by kind."""
    counts: dict[str, int] = {}
    for it in items:
        counts[it["kind"]] = counts.get(it["kind"], 0) + 1
    return counts


def flow_count(items: Any) -> int:
    """Flow shows one row per task and one per request. A paused group shows as its first task."""
    V = _V()
    tasks, requests = cast("set[str]", set()), 0
    for item in items:
        if item["kind"] in V.REQUEST_KINDS:
            requests += 1
        elif tids := item.get("task_ids"):
            tasks.add(tids[0])
        elif tid := item.get("task_id"):
            tasks.add(tid)
    return len(tasks) + requests


def needs_actor(it: Any, me: Any) -> str | None:
    """The bot one Needs-you item goes with, or None: the bot that asked, for an ask; the bot that asked for the task,
    for a task; the first bot that cannot run, for a Paused cause."""
    V = _V()
    options: list[Any]
    task: dict[str, Any] = it.get("task") or {}
    if it.get("kind") == "paused":
        return next(iter(it.get("bots") or ()), None)
    # a ❓'s bot; the agent a request is for; the bot a notice is about
    if it.get("kind") in ("question", "notice") or it.get("kind") in V.REQUEST_KINDS:
        return it.get("from_id") if H.is_bot(it.get("from_id")) else None  # pyright: ignore[reportUnknownMemberType] - untyped H.is_bot
    if it.get("kind") == "ask":
        asked = cast("dict[str, Any]", it.get("ask") or {}).get("asked_by")
        options = [asked, task.get("owner_id"), task.get("requester_id")]
    elif it.get("kind") == "task":
        options = [task.get("requester_id")]
    else:
        return None
    return next((a for a in options if H.is_bot(a) and a != me), None)  # pyright: ignore[reportUnknownMemberType] - untyped H.is_bot


NEEDS_SUMMARY_ITEMS = 10  # the newest items listed under each bot (at most)
NEEDS_SUMMARY_BOTS = 25  # the bots listed, most waiting first; the rest are counted in `bots_left`


def needs_summary(c: Any, auth: Any, who: Any, task_view: Any, limit: Any) -> dict[str, Any]:
    """What the caller's Needs you holds: the total, the number per kind, and per bot (`by_bot`, needs_actor): its
    count, the ones made this week and the ones older than three days, and its newest `limit` items. Items no bot put
    there are grouped under `other`. Ages are days from each item's `since`."""
    V = _V()
    items = V.needs_shown(c, auth, who, task_view)
    now = H.now()
    week, older = H.shift(now, days=-7), H.shift(now, days=-3)  # pyright: ignore[reportUnknownMemberType] - untyped H.shift
    groups: dict[str, dict[str, Any]]
    kinds: dict[str, int]
    groups, kinds, this_week = {}, {}, 0
    for it in items:
        key = V.needs_actor(it, who.actor) or "other"
        created = it.get("since") or now
        kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
        this_week += created >= week
        group = groups.setdefault(key, {"count": 0, "this_week": 0, "older_than_3_days": 0, "items": []})
        group["count"] += 1
        group["this_week"] += created >= week
        group["older_than_3_days"] += created < older
        group["items"].append(
            {
                "id": str(it["id"]),
                "kind": it["kind"],
                "task_id": it.get("task_id"),
                # `about` is bounded where it is made
                "line": it.get("about") or V._clip(it.get("line"), 80),  # pyright: ignore[reportPrivateUsage] - views' own _clip, read through V so a patch of views reaches it
                "since": created,
                "age_days": round(V.age_days(created, now), 1),
            }
        )
    ordered = sorted(groups.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    by_bot: list[dict[str, Any]] = []
    for key, group in ordered[: V.NEEDS_SUMMARY_BOTS]:
        cast("list[dict[str, Any]]", group["items"]).sort(key=lambda x: x["since"], reverse=True)
        by_bot.append(
            {
                "bot": key,
                "name": H.actor_name(c, key) if key != "other" else "Other",
                **{k: v for k, v in group.items() if k != "items"},
                "items": group["items"][:limit],
            }
        )
    return {
        "actor": who.actor,
        "total": len(items),
        "this_week": this_week,
        "by_kind": kinds,
        "by_bot": by_bot,
        "bots_left": max(0, len(ordered) - len(by_bot)),
    }


def age_days(created: Any, now: Any) -> float:
    """Whole-day age in days (fractions kept) from an ISO time to `now`; 0 when it does not parse."""
    start, end = H.parse_ts(created), H.parse_ts(now)  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts
    return max(0.0, (end - start).total_seconds() / 86400) if start and end else 0.0
