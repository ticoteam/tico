"""The Inbox: everything waiting on a person in one list, read from where it lives each time (nothing of it is stored).

Three lanes:
- Tasks: their Needs you (views.needs_shown: every ask, task to share, Paused cause, request, goal decision,
  Confirm card and notice, each wait its own item) and the writes held for their review (`org_rule_holds`, listed here
  alone). An ask is `ask:<visit>:<requirement>`, a hold `hold:<id>`, any other row its Needs-you id.
- Threads: Catch up's roots, less held writes, and the open @mentions on task threads, a bot's as a person's
  (backend/inbox_threads.py).
- Mail: the unread INBOX threads of their own mailbox, read live as metadata and kept in memory for half an hour
  (channel_hooks.mail().inbox_mail). A Gmail that is not set up, refuses or is down is `mail_status`, never a failure.

Each item gets a section and a score (backend/inbox_rank.py) from the item, the person's mark on it
(backend/inbox_marks.py) and, while they have Inbox Rules, Decide's answers about it against them
(backend/inbox_cache.py): `main`, `hidden` (their rules hid it) or `snoozed`. A read asks about the first
inbox_cache.TOP items of the main list and waits a moment for them (`scoring` while some are still asked; the
person's open Inbox reads again when they land); `ranked_by` says whether the rules were applied: `rules`,
`rules_off` (Decide is off, unavailable or at its cap: nothing hidden) or `default` (no rules, no model asked). While
the rules are applied, a thread or mail about the same matter as a task or thread in the main list is folded under it
into Hidden (backend/inbox_folds.py).

    GET /api/v2/inbox?lane=&section=main|hidden|snoozed&cursor=&refresh=   one page of a section, byte-capped
    GET /api/v2/inbox/count                                                {main, hidden, snoozed, capped}
    GET /api/v2/inbox/rules                                                 their rules alone, and whether they hide now
    PUT /api/v2/inbox/rules {rules}                                         the person's plain-English Inbox Rules

Counts stop at COUNT_SHOWN (`capped`: more than that in the main list, or the threads walk stopped at it: 99+), as
the menu's badge always has; a lane read only in part is `partial_coverage` on the list, never a 99+ on the badge.
Only the person reads their Inbox, or their own Assistant: personal mail's senders and subjects taint an Assistant
turn that reads them, as Mail's routes do.
"""

import base64
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as futures_wait
import dataclasses
import itertools
import json
import logging
import math
import re
import threading
import time
from datetime import datetime, timezone
from email.utils import parseaddr
from typing import Any, cast

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import flight
from . import gateway_connection
from . import gateway_tiers
from . import inbox_marks
from . import inbox_cache
from . import inbox_folds
from . import inbox_rewrite
from . import inbox_tidy
from . import inbox_rank as rank_
from .api_answers import inbox as answers
from .api_contract import api_v2, error
from .deps import Injected
from .models import Contract
from .store import H, Problem, digest

LOG = logging.getLogger("tico.inbox")
PAGE = 30
PAGE_MAX = 50
PAGE_BYTES = 64 * 1024
COUNT_SHOWN = 99  # thread_rail.CATCH_UP_SHOWN: the badge says 99+ past it
HOLDS_SHOWN = 500  # thread_rail.ATTENTION_SCAN: held writes read for one Inbox
RULES_PREF = "inbox.rules"
SOURCES_PREF = "inbox.sources"
SOURCE_MODES = ("all", "mentions", "off")
PIPELINE_DEFAULT_MODE = "mentions"
PIPELINE_SOURCE_MODES = ("mentions", "all", "off")
RULES_MAX = 4000
LINE_MAX = 240
SECTIONS = ("main", "hidden", "snoozed", "passed")
LANE_FILTERS = ("all", "tasks", "threads", "mail")
MAIL_STATUSES = ("ok", "unconfigured", "refused", "unavailable")
# High-confidence Hide auto-clear threshold (stricter than rank_.HIDE_AT = 0.80): reversibly archives Mail in Gmail
# and marks non-mention Threads Done; never auto-closes Tasks or pinned/snoozed items. Tuned on Jev 1.16, Dec 18.
AUTO_CLEAR_AT = 0.90


def _clip(text: object, n: int = LINE_MAX) -> str:
    out = " ".join(str(text or "").split())
    return out if len(out) <= n else out[: n - 1].rstrip() + "…"


def _ref(it: dict[str, Any]) -> str:
    """A Needs-you wait's Inbox ref: an ask under `ask:`, a task to share `task:<id>`, any other its own id."""
    if it["kind"] == "task":
        return "task:" + str(it["task_id"])
    return inbox_marks.ref_of(str(it["id"]))


def _waits(c: Any, auth: Any, who: Any, count_only: bool) -> list[dict[str, Any]]:
    from . import views

    rows = cast(list[dict[str, Any]], views.needs_shown(c, auth, who, count_only=count_only, snoozed="keep"))
    return [w for row in rows for w in views.needs_waits(row)]


def _holds(c: Any, auth: Any, who: Any, *, count_only: bool = False) -> list[dict[str, Any]]:
    """The writes held for the person, each with where it is reviewed (`href`): the thread it would land in when they
    read it, else its task, else the company's rules, where holds are listed. A hold has no thread here, so its author,
    a person or a bot, is named only to someone who may see them (`_hold_author`), or not at all."""
    from . import org_rule_check, teammate_access, threads

    v = threads.viewer(auth, who)
    holds = org_rule_check.held_messages(c, v, HOLDS_SHOWN)
    if not holds:
        return []
    hold_ids = [str(h["id"]) for h in holds]
    meta = {
        str(row["id"]): dict(row)
        for row in c.execute(
            "SELECT h.id, h.task_id, h.operation, "
            # Where each would land: a native post's thread, a chat message's conversation, else the message a
            # native edit changes or a run's reply answers (its conversation).
            "CASE WHEN h.operation IN ('threads','threads_edit') THEN json_extract(h.payload,'$.replay.thread_id') "
            "WHEN h.operation='message' THEN json_extract(h.payload,'$.replay.body.conversation_id') END AS thread_id, "
            "CASE WHEN h.operation IN ('threads','threads_edit') THEN json_extract(h.payload,'$.replay.message_id') "
            "WHEN h.operation='reply' THEN json_extract(h.payload,'$.replay.message') END AS message_id, "
            "t.status AS task_status "
            "FROM org_rule_holds h LEFT JOIN tasks t ON t.id=h.task_id "
            "WHERE h.id IN (SELECT value FROM json_each(?))",
            (json.dumps(hold_ids),),
        )
    }
    msg_ids = [str(row["message_id"]) for row in meta.values() if row.get("message_id") and not row.get("thread_id")]
    stored_msgs = H.prime_messages(c, msg_ids) if msg_ids else {}
    raw_places: dict[str, str] = {}
    for hid, row in meta.items():
        stored = stored_msgs.get(row["message_id"]) if row.get("message_id") else None  # a sqlite3.Row
        place = row.get("thread_id") or (stored["conversation_id"] if stored else None)
        if place:
            raw_places[hid] = str(place)
    distinct_places = sorted(set(raw_places.values()))
    readable_places: set[str] = set()
    place_status: dict[str, str | None] = {}
    if distinct_places:
        from . import task_privacy

        task_privacy.prime_rooms(c, distinct_places)
        threads.prime_members(c, v, distinct_places)
        readable_places = {pid for pid in distinct_places if threads.readable(c, v, pid)}
        if readable_places:
            place_status = {
                str(r["id"]): r["place_status"]
                for r in c.execute(
                    "SELECT cv.id, pt.status AS place_status FROM conversations cv "
                    "LEFT JOIN conversations r ON r.id=cv.root_id "
                    "LEFT JOIN tasks pt ON pt.id=COALESCE(cv.task_id, r.task_id) "
                    "WHERE cv.id IN (SELECT value FROM json_each(?))",
                    (json.dumps(sorted(readable_places)),),
                )
            }
    known = None if count_only else teammate_access.Known(c, who, auth)
    place_titles: dict[str, str] = {}
    task_titles: dict[str, str] = {}
    if not count_only:
        if readable_places:
            from . import thread_rail

            p_rows = [
                threads.thread_row(c, row) for row in thread_rail._rows_by_id(c, sorted(readable_places)).values()
            ]
            place_titles = threads.shown_names(c, v, [r for r in p_rows if r])
        hold_tids = sorted(
            {
                str(row["task_id"])
                for hid, row in meta.items()
                if row.get("task_id") and row["task_status"] != "closed" and raw_places.get(hid) not in readable_places
            }
        )
        if hold_tids:
            visible = auth.task_sql(c, who)
            for part in H.chunks(hold_tids):
                for trow in c.execute(
                    f"SELECT id, title FROM tasks WHERE id IN (SELECT value FROM json_each(?)) AND ({visible})",
                    (json.dumps(part),),
                ):
                    title = str(trow["title"] or "").strip()
                    if title:
                        task_titles[str(trow["id"])] = title
    details = {} if count_only else _hold_details(c, auth, who, holds)
    out = []
    for h in holds:
        hid = str(h["id"])
        row = meta.get(hid)
        place = raw_places.get(hid)
        if place not in readable_places:
            place = None
        if row and (row["task_status"] == "closed" or (place and place_status.get(place) == "closed")):
            continue
        task = row["task_id"] if row else None
        href = f"/threads/{place}" if place else f"/task/{task}" if task else "/rules"
        target = place_titles.get(place, "") if place else (task_titles.get(str(task), "") if task else "")
        out.append(
            {
                **dict(h),
                "operation": (row or {}).get("operation") or h.get("operation") or "",
                "target": target,
                "href": href,
                "author": None if count_only else _hold_author(known, h["author"]),
                **details.get(hid, {}),
            }
        )
    return out


HOLD_DETAILS = 20  # holds read whole for their card's line: the first ones, as the list is oldest first
HOLD_PREVIEW = 160
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _hold_details(c: Any, auth: Any, who: Any, holds: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """What a held write's card says of it, read as opening it reads it (org_rule_check.view_hold: its reader's role,
    page refs they may not read left out, a meeting's hold only to who was in it): a preview of its text and who it was
    for. A hold its reader may not read says so (`preview` None)."""
    from . import org_rule_check

    roles = {str(h["id"]): h.get("role") for h in holds[:HOLD_DETAILS]}
    if not roles:
        return {}
    out: dict[str, dict[str, Any]] = {}
    rows = c.execute(
        "SELECT * FROM org_rule_holds WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(sorted(roles)),)
    ).fetchall()
    for row in rows:
        hid = str(row["id"])
        try:
            view = org_rule_check.view_hold(c, who, dict(row), role=roles[hid], auth=auth)
        except Problem:
            out[hid] = {"preview": None}
            continue
        except (ValueError, TypeError):  # a hold stored unreadably: its card says its role line, the Inbox still reads
            continue
        text = _MD_LINK.sub(r"\1", str(view.get("text") or ""))
        out[hid] = {
            "preview": _clip(text, HOLD_PREVIEW),
            "to": [str(n) for n in (view.get("to") or [])],
        }
    return out


def _actor_names(c: Any, actors: set[str]) -> dict[str, str]:
    """Batch-resolve actor display names as `H.actor_name` formats them, reading humans/bots once per snapshot."""
    if not actors:
        return {}
    out: dict[str, str] = {}
    bots_by_id: dict[str, dict[str, Any]] | None = None
    humans_by_id: dict[str, dict[str, Any]] | None = None
    for actor in actors:
        if actor == H.TICO_ACTOR:
            out[actor] = "Tico"
            continue
        if H.actor_kind(actor) == "integration":
            out[actor] = str(H.actor_name(c, actor))
            continue
        key = H.actor_id(actor)
        if not actor.startswith("human:"):
            if bots_by_id is None:
                bots_by_id = {str(b["id"]): b for b in H.bots(c)}
            row = bots_by_id.get(key)
            if row:
                out[actor] = str(row.get("display_name") or row.get("slug") or key)
                continue
        if humans_by_id is None:
            humans_by_id = {str(h["id"]): h for h in H.humans(c)}
        hrow = humans_by_id.get(key)
        out[actor] = str((hrow or {}).get("name") or key)
    return out


def _hold_author(known: Any, author: Any) -> str | None:
    """A held write's author as its card may name them: nobody for a bot the person may not see (Known.strangers), a
    person they may not see named only as Known.name allows, else the author."""
    if known is None or not author or author in known.strangers:
        return None
    return known.name(author, None) or None


HOLD_LINES = {
    "reviewer": "A write is held for your review",
    "author": "Your write is held for review",
    "represented": "A write by your bot is held for review",
}


HOLD_NOUNS = {"reply": "reply"}  # OPERATIONS says "a reply in a conversation": the card names the conversation


def _hold_title(operation: Any, target: str, role: Any, to: Any = None) -> str:
    """ "Held reply · Launch plan": what was held and where it would land, else who it was for ("Held reply to Dana")."""
    from . import org_rule_check

    operation = str(operation or "")
    raw = HOLD_NOUNS.get(operation) or (
        org_rule_check.written(operation) if operation in org_rule_check.OPERATIONS else ""
    )
    prefix = f"Held {raw}" if raw else HOLD_LINES.get(str(role), "A write is held for review")
    names = [str(n) for n in (to or []) if n]
    if target:
        return _clip(f"{prefix} · {target}", 200)
    if names and raw:
        more = f" +{len(names) - 2}" if len(names) > 2 else ""
        return _clip(f"{prefix} to {', '.join(names[:2])}{more}", 200)
    return _clip(prefix, 200)


def _hold_line(h: dict[str, Any], author_name: str, role_line: str) -> str:
    """A held write's line: its author and what it says (the rule that held it is said on its card). A hold whose text
    its reader may not read says so."""
    if "preview" not in h:  # past HOLD_DETAILS: read when opened
        return role_line
    if h["preview"] is None:
        return "You may not read what it says"
    said = str(h["preview"] or "")
    if not said:
        return role_line
    return _clip(f"{author_name}: {said}" if author_name else said)


CARD_TASK = re.compile(r"/api/v2/tasks/([^/]+)(/.*)?")


def _confirm_cards(c: Any, auth: Any, who: Any, waits: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{Needs-you id: {title, line, sender}} of the Confirm cards (`tico_ok`) among `waits`, as their Inbox cards say
    them, so a card is never a bare "Close": its title is the proposer's summary and what it acts on (a task the person
    may read, by its title; several, by how many), its line why (the `why` its steps carry, or a move's `note`) or else
    the server's own words for what confirming does (the card's description, assistant.describe, which names its
    tasks: never said of a card on a task the person may not read), its sender the agent that put it in their chat (its
    message's)."""
    from . import assistant, route_policy

    cards = {str(it["id"]): cast(dict[str, Any], it.get("tico_ok") or {}) for it in waits if it["kind"] == "tico_ok"}
    if not cards:
        return {}
    by_id = {str(card.get("id") or ""): wid for wid, card in cards.items() if card.get("id")}
    steps: dict[str, list[str]] = {}
    whys: dict[str, str] = {}
    for part in H.chunks(sorted(by_id)):
        for row in c.execute(
            "SELECT id, path, body FROM assistant_actions WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(part),),
        ):
            wid = by_id[str(row["id"])]
            try:
                body = json.loads(row["body"] or "{}")
                acts = [(str(row["path"] or ""), body)]
                if row["path"] == assistant.BATCH_PATH:
                    acts = [(str(s.get("path") or ""), s.get("body")) for s in body.get("actions") or ()]
            except (TypeError, ValueError, AttributeError):
                acts = []
            found = [(m, b) for p, b in acts if (m := CARD_TASK.fullmatch(route_policy.strict_path(p) or ""))]
            steps[wid] = list(dict.fromkeys(m.group(1) for m, _ in found))
            # A move's `note` is its reason; an answer's `note` is the person's own words, never the proposer's why.
            bodies = [(m.group(2), b) for m, b in found if isinstance(b, dict)]
            notes = [b.get("why") or (b.get("note") if route == "/move" else None) for route, b in bodies]
            said = {" ".join(str(n).split()) for n in notes if n}
            if len(said) == 1:
                whys[wid] = said.pop()
    # Each ref as the task it names (an id or a number), whether the person may read it, and its title if so. A ref
    # that names no task (a route under /tasks/ that is no task's) is not one.
    refs = sorted({r for named in steps.values() for r in named})
    tasks: dict[str, tuple[str, str | None]] = {}
    if refs:
        visible = auth.task_sql(c, who)
        numbers = [int(r.lstrip("#")) for r in refs if r.lstrip("#").isdigit()]
        for row in c.execute(
            f"SELECT id, number, title, ({visible}) AS readable FROM tasks "
            "WHERE id IN (SELECT value FROM json_each(?)) OR number IN (SELECT value FROM json_each(?))",
            (json.dumps(refs), json.dumps(numbers)),
        ):
            found_task = (str(row["id"]), str(row["title"] or "") if row["readable"] else None)
            tasks[str(row["id"])] = found_task
            if row["number"] is not None:
                tasks[str(row["number"])] = tasks[f"#{row['number']}"] = found_task
    message_ids = sorted({str(card["message_id"]) for card in cards.values() if card.get("message_id")})
    said_by: dict[str, str] = {}
    for part in H.chunks(message_ids):
        for row in c.execute(
            "SELECT id, sender_id FROM messages WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(part),)
        ):
            said_by[str(row["id"])] = str(row["sender_id"] or "")
    assistant_bot = str(getattr(auth.settings, "assistant_bot", "") or "")
    out: dict[str, dict[str, Any]] = {}
    for wid, card in cards.items():
        summary = _clip(card.get("summary"), 200)
        targets = dict(tasks[r] for r in steps.get(wid) or () if r in tasks)
        hidden = any(found_title is None for found_title in targets.values())
        subject = f"{len(targets)} tasks" if len(targets) > 1 else next(iter(targets.values()), None) or ""
        described = "" if hidden else str(card.get("description") or "")
        if not summary:
            title = _clip(described or subject or "Needs your OK", 200)
        elif subject and subject.casefold() not in summary.casefold():
            title = _clip(f"{summary} · {subject}", 200)
        else:
            title = summary
        line = _clip(whys.get(wid) or described)
        # Its message's sender (assistant.speaker); a card with none is its proposer's, the Assistant's for "assistant".
        proposer = str(card.get("proposer") or "assistant")
        if proposer == "assistant":
            proposer = assistant_bot
        elif proposer.startswith("page:"):
            proposer = ""
        if proposer and not proposer.startswith("bot:"):
            proposer = "bot:" + proposer
        sender = said_by.get(str(card.get("message_id") or "")) or proposer
        out[wid] = {"title": title, "line": "" if line == title else line, "sender": sender or None}
    return out


def _pipeline_mode(pipeline_id: Any, source_modes: dict[str, str]) -> str:
    pid = str(pipeline_id or "").strip()
    if not pid or pid == H.GENERAL_PIPELINE:
        return "all"
    return source_modes.get(f"pipeline:{pid}", PIPELINE_DEFAULT_MODE)


def tasks_lane(
    c: Any,
    auth: Any,
    who: Any,
    count_only: bool = False,
    *,
    source_modes: dict[str, str] | None = None,
    kept_refs: frozenset[str] | set[str] = frozenset(),
) -> list[dict[str, Any]]:
    """The Tasks lane's items, oldest first (each with its Needs-you `snoozed_until` when snoozed). When
    `source_modes` is given, stage waits (`NEEDS_STAGE_KINDS`) belonging to non-General pipelines default to pull-only
    (excluded unless the pipeline's Inbox source mode is `all`, or the item is pinned, passed, or snoozed)."""
    waits = _waits(c, auth, who, count_only)
    if source_modes is not None:
        from . import views_needs

        stage_kinds = views_needs.NEEDS_STAGE_KINDS
        missing_tids = sorted(
            {
                str(it["task_id"])
                for it in waits
                if it.get("kind") in stage_kinds
                and it.get("task") is None
                and it.get("task_id")
                and not it.get("snoozed_until")
                and _ref(it) not in kept_refs
            }
        )
        fallback_pipes: dict[str, Any] = {}
        if missing_tids:
            for part in H.chunks(missing_tids):
                for row in c.execute(
                    "SELECT id, pipeline_id FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
                    (json.dumps(part),),
                ):
                    fallback_pipes[str(row["id"])] = row["pipeline_id"]

        def _wait_pipeline(it: dict[str, Any]) -> Any:
            tb = it.get("task")
            if isinstance(tb, dict):
                return tb.get("pipeline_id")
            return fallback_pipes.get(str(it.get("task_id") or ""))

        waits = [
            it
            for it in waits
            if it.get("kind") not in stage_kinds
            or it.get("snoozed_until")
            or _ref(it) in kept_refs
            or _pipeline_mode(_wait_pipeline(it), source_modes) == "all"
        ]
    holds = _holds(c, auth, who, count_only=count_only)
    oks = {} if count_only else _confirm_cards(c, auth, who, waits)
    resolved_names: dict[str, str] = {}
    stage_names: dict[str, str] = {}
    pipeline_names: dict[str, str] = {}
    bound_ask_rids: set[str] = set()
    private_ask_line = ""
    if not count_only:
        from . import task_asks

        private_ask_line = task_asks.PRIVATE_LINE
        actors_needed: set[str] = set()
        stage_ids: set[str] = set()
        pipeline_ids: set[str] = set()
        ask_rids: set[str] = set()
        for it in waits:
            ask: dict[str, Any] = it.get("ask") or {}
            sender = (
                ask.get("asked_by")
                or it.get("from_id")
                or (it.get("bots") or [None])[0]
                or (oks.get(str(it["id"])) or {}).get("sender")
            )
            if sender:
                actors_needed.add(str(sender))
            task_brief: dict[str, Any] = it.get("task") or {}
            if sid := task_brief.get("stage_id"):
                stage_ids.add(str(sid))
            if pid := task_brief.get("pipeline_id"):
                pipeline_ids.add(str(pid))
            if it.get("kind") == "ask" and it.get("requirement_id"):
                ask_rids.add(str(it["requirement_id"]))
        for h in holds:
            if h.get("author"):
                actors_needed.add(str(h["author"]))
        resolved_names = _actor_names(c, actors_needed)
        if stage_ids:
            for part in H.chunks(sorted(stage_ids)):
                marks = ",".join("?" * len(part))
                for row in c.execute(f"SELECT id, name FROM stages WHERE id IN ({marks})", part):
                    if row["name"]:
                        stage_names[str(row["id"])] = str(row["name"])
        if pipeline_ids:
            for part in H.chunks(sorted(pipeline_ids)):
                marks = ",".join("?" * len(part))
                for row in c.execute(f"SELECT id, name FROM pipelines WHERE id IN ({marks})", part):
                    if row["name"]:
                        pipeline_names[str(row["id"])] = str(row["name"])
        if ask_rids and H._has_table(c, "ok_grants"):
            for part in H.chunks(sorted(ask_rids)):
                for row in c.execute(
                    "SELECT DISTINCT requirement_id FROM ok_grants "
                    "WHERE requirement_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(part),),
                ):
                    bound_ask_rids.add(str(row[0]))
    out: list[dict[str, Any]] = []
    for it in waits:
        task: dict[str, Any] = it.get("task") or {}
        ask = it.get("ask") or {}
        ok = oks.get(str(it["id"]))
        sender = ask.get("asked_by") or it.get("from_id") or (it.get("bots") or [None])[0] or (ok or {}).get("sender")
        from_name = resolved_names.get(str(sender), "") if (sender and not count_only) else ""
        stage_name = stage_names.get(str(task.get("stage_id") or "")) if not count_only else None
        pipeline_name = pipeline_names.get(str(task.get("pipeline_id") or "")) if not count_only else None
        clarity_text = ""
        if not count_only and it["kind"] == "ask":
            rid = str(it.get("requirement_id") or "")
            ask_info: dict[str, Any] = ask if isinstance(ask, dict) else {}
            raw_line = ask_info.get("line") if ask_info.get("line") is not None else it.get("line")
            if (
                rid
                and rid not in bound_ask_rids
                and not ask_info.get("shows")
                and ask_info.get("kind") != "page"
                and not ask_info.get("for_action")
                and ask_info.get("line") != private_ask_line
                and it.get("line") != private_ask_line
                and raw_line
            ):
                clarity_text = str(raw_line)
        out.append(
            {
                "item_ref": _ref(it),
                "lane": "tasks",
                "kind": it["kind"],
                "needs_id": str(it["id"]),
                "task_id": it.get("task_id") or ((it.get("task_ids") or [None])[0]),
                "requirement_id": it.get("requirement_id"),
                "title": ok["title"] if ok else _clip(task.get("title") or it.get("about") or it.get("line"), 200),
                "line": ok["line"] if ok else _clip(it.get("line")),
                **({"_clarity_text": clarity_text} if clarity_text.strip() else {}),
                "sender": sender,
                **({"_from": from_name} if from_name else {}),
                "created_at": str(it.get("since") or ""),
                "due_at": str(task.get("due_at") or ""),
                "task_number": task.get("number"),
                "pipeline_id": task.get("pipeline_id"),
                **({"stage_name": _clip(stage_name, 200)} if stage_name else {}),
                **({"pipeline_name": _clip(pipeline_name, 200)} if pipeline_name else {}),
                "snoozable": bool(it.get("snoozable")),
                "snoozed_until": it.get("snoozed_until"),
                "href": it.get("href"),
                "_tasks": [str(t) for t in (it.get("task_ids") or [it.get("task_id")]) if t],
                "_wait": it,
            }
        )
    for h in holds:
        author = h.get("author")
        from_name = resolved_names.get(str(author), "") if (author and not count_only) else ""
        role_line = HOLD_LINES.get(str(h.get("role")), "A write is held for review")
        title = (
            role_line
            if count_only
            else _hold_title(h.get("operation"), str(h.get("target") or ""), h.get("role"), h.get("to"))
        )
        line = "" if count_only else _hold_line(h, from_name, role_line)
        out.append(
            {
                "item_ref": "hold:" + str(h["id"]),
                "lane": "tasks",
                "kind": "hold",
                "hold_id": str(h["id"]),
                "title": title,
                "line": "" if title == line else line,
                "sender": author,
                **({"_from": from_name} if from_name else {}),
                "created_at": str(h.get("created_at") or ""),
                "due_at": "",
                "snoozable": False,
                "snoozed_until": None,
                "href": h["href"],
                "_tasks": [],
            }
        )
    return out


def task_item(c: Any, auth: Any, who: Any, item_ref: str) -> dict[str, Any] | None:
    """The person's Tasks-lane item `item_ref`, as they may read it now, or None."""
    return next((it for it in tasks_lane(c, auth, who, count_only=True) if it["item_ref"] == item_ref), None)


def task_version(c: Any, item: dict[str, Any]) -> str:
    """A Tasks-lane item's version, as its snooze holds it (backend/inbox_marks.py): `<asked_at>|<what it asks>`."""
    wait: dict[str, Any] | None = item.get("_wait")
    if wait is None or wait["kind"] not in inbox_marks.SNOOZABLE:
        return f"{item['created_at']}|"
    if isinstance(wait.get("item_version"), str):
        return wait["item_version"]
    if wait["kind"] in inbox_marks.TASKLESS:
        asked, version = inbox_marks.occurrence(wait)
        return f"{asked}|{version}"
    return f"{wait.get('since') or ''}|{inbox_marks._version(c, wait)}"


class Built:
    """One read of the person's Inbox: every item in its order, with its section, and the lanes' states."""

    def __init__(self) -> None:
        self.ranked: list[tuple[dict[str, Any], rank_.Ranked]] = []
        # `ranked` with the roots past the bot cap too (`_ranked`): Decide is asked about those as well, since a hide
        # frees their place in main.
        self.every: list[tuple[dict[str, Any], rank_.Ranked]] = []
        self.pairs: list[tuple[rank_.Item, rank_.Mark | None]] = []
        self.by_ref: dict[str, dict[str, Any]] = {}
        self.now = _now()
        self.mail_status = "unconfigured"
        self.mailbox: str | None = None
        self.personal_mailboxes: set[str] = set()
        self.partial = False
        self.full = False
        self.pins: dict[str, bool] = {}  # each item's pin, from the marks its section was found with
        self.ranked_by = "default"
        self.scoring = False
        self.order = (
            ""  # which of Decide's answers the order holds (`apply`): a cursor made before others landed is old
        )
        self.unscored_base = rank_.UNSCORED
        self.verdicts: dict[str, inbox_cache.Verdict] = {}
        self.folds: dict[str, str] = {}  # duplicate's ref -> the main-list card it folds under (inbox_folds)
        # Agent-raised threads quiet for inbox_tidy.AGENT_QUIET_DAYS: left out of this read, marked Done after it
        self.quiet: dict[str, str] = {}
        # Optional grounded one-shot ask rewrites keyed by item_ref (inbox_rewrite): never alters order or counts.
        self.rewrites: dict[str, dict[str, str]] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


_mark = rank_.mark_of


def build(
    c: Any,
    auth: Any,
    who: Any,
    store: Any,
    *,
    lane: str = "all",
    refresh: bool = False,
    count_only: bool = False,
    prefetched_mail: dict[str, Any] | None = None,
    threads: bool = True,
    need_cards: Callable[[dict[str, str]], bool] | None = None,
) -> Built:
    """The person's Inbox (`lane` one lane or all). `count_only` reads no more than sections need, unless `need_cards`
    asks for the thread cards whole (inbox_threads.items). `threads` False leaves the Threads lane out (a quick read:
    its walk is most of a read's time)."""
    from . import channel_hooks, inbox_marks, inbox_pass, inbox_threads, stage_order

    me = str(who.actor)
    out = Built()
    held = inbox_marks.marks(c, me)
    owner_links = inbox_pass.links_for_owner(c, me)
    passed_thread_refs = inbox_pass.active_passed_thread_refs(c, auth, who, owner_links)
    now = out.now

    def marked(root: str, version: str, mention: bool) -> str | None:
        """The section the person's mark puts a thread root in now, when it takes it out of the main list."""
        ref = "thread:" + root
        mark = _mark(held.get(ref), passed=ref in passed_thread_refs)
        if mark is None:
            return None
        item = rank_.Item(ref, "threads", "", version, open_mention=mention)
        found = rank_.section(item, mark, now)
        return found if found in ("done", "snoozed", "passed") else None

    cards: list[dict[str, Any]] = []
    source_modes = sources_of(c, me)
    if lane in ("all", "tasks"):
        task_kept = {
            ref for ref, row in held.items() if row.get("pinned") and not ref.startswith(("thread:", "mail:"))
        } | inbox_pass.active_passed_task_refs(c, auth, who, owner_links)
        cards += tasks_lane(c, auth, who, count_only=count_only, source_modes=source_modes, kept_refs=task_kept)
    if threads and lane in ("all", "threads"):
        pins = {ref.partition(":")[2] for ref, row in held.items() if ref.startswith("thread:") and row.get("pinned")}
        done_versions = {
            ref.partition(":")[2]: int(row["at_version"])
            for ref, row in held.items()
            if ref.startswith("thread:") and row.get("state") == "done" and str(row.get("at_version") or "").isdigit()
        }
        snoozes = {
            ref.partition(":")[2]
            for ref, row in held.items()
            if ref.startswith("thread:") and row.get("state") == "snoozed"
        }
        found, out.partial, out.full = inbox_threads.items(
            c,
            auth,
            who,
            marked,
            pins,
            source_modes=source_modes,
            done_versions=done_versions,
            count_only=count_only,
            snoozes=snoozes,
            held=lambda root, version: rank_.held(_mark(held.get("thread:" + root)), version, now),
            need_cards=need_cards,
            # All that `marked` and `held` read: a root in neither has no mark to keep it.
            marked_roots={ref.partition(":")[2] for ref in (*held, *passed_thread_refs) if ref.startswith("thread:")},
        )
        out.quiet = inbox_tidy.quiet_agent_threads(c, found, held, passed_thread_refs, now)
        cards += [cd for cd in found if cd["item_ref"] not in out.quiet] if out.quiet else found
    if lane in ("all", "mail"):
        mail = (
            prefetched_mail
            if prefetched_mail is not None
            else channel_hooks.mail().inbox_mail(
                c, who, demo=bool(store.settings.demo), refresh=refresh, modes=source_modes
            )
        )
        out.mail_status = str(mail.get("status") or "unavailable")
        out.mailbox = mail.get("mailbox")
        # Mail from the person's own addresses or the company's own inboxes goes to Hidden, unasked (inbox_rank).
        own_senders = channel_hooks.mail().inbox_mail_own_senders(c, who) if mail.get("threads") else {}
        for t in mail.get("threads") or []:
            t = dict(t)
            labels = t.pop("labels", None) or []
            mbox_kind = t.pop("_mailbox_kind", None)
            addr = str(t.get("mailbox") or "").strip().lower()
            if addr and mbox_kind != "shared":
                out.personal_mailboxes.add(addr)
            cards.append(
                {
                    **t,
                    "_labels": labels,
                    "lane": "mail",
                    "kind": "mail",
                    "mail_thread_id": t["thread_id"],
                    "title": _clip(t.get("subject") or "(no subject)", 200),
                    "line": "",
                    "sender": _clip(t.get("sender"), 200),
                    "direct": False,
                    "_own_sender": own_senders.get(parseaddr(str(t.get("sender") or ""))[1].strip().lower(), ""),
                }
            )
    present_refs = {str(cd["item_ref"]) for cd in cards}
    side_by_ref, active_passed, folded_tids = inbox_pass.enrich_owner_links(
        c, auth, who, owner_links, present_refs, count_only=count_only
    )
    if folded_tids:
        cards = [cd for cd in cards if not (cd["lane"] == "threads" and str(cd.get("thread_id") or "") in folded_tids)]
    holding = (
        {}
        if count_only
        else stage_order.blocking(c, auth, who, {cd["item_ref"]: cd["_tasks"] for cd in cards if cd.get("_tasks")})
    )
    pairs: list[tuple[rank_.Item, rank_.Mark | None]] = []
    by_ref: dict[str, dict[str, Any]] = {}
    for cd in cards:
        ref = cd["item_ref"]
        if ref in by_ref:
            continue
        if ref in side_by_ref:
            cd["side"] = side_by_ref[ref]
        by_ref[ref] = cd
        is_passed = ref in active_passed
        mark = _mark(held.get(ref), passed=is_passed)
        version = str(cd.get("item_version") or "")
        if cd["lane"] == "tasks":
            # Needs you holds a snooze only while its ask is the version snoozed (waiting_on.inbox_snoozes), so its
            # `snoozed_until` is the snooze; the pin is the Inbox's own.
            # An undo holds it while the task is the version it was brought back at.
            version = "needs"
            until = cd.get("snoozed_until")
            kept = mark.kept if mark is not None else None
            mark = rank_.Mark(
                "snoozed" if until else None,
                until,
                "needs" if until else None,
                bool(mark and mark.pinned),
                passed=is_passed,
                kept="needs" if kept is not None and kept == task_version(c, cd) else None,
            )
        item = rank_.Item(
            item_ref=ref,
            lane=cd["lane"],
            created_at=str(cd.get("created_at") or ""),
            item_version=version,
            due_at=str(cd.get("due_at") or ""),
            blocking=holding.get(ref, 0),
            direct=bool(cd.get("direct")),
            needs_owner=bool(cd.get("needs_owner")),
            open_mention=bool(cd.get("mention")),
            person_waits=bool(cd.get("_person")),
            mine_last=bool(cd.get("_mine_last")),
            own_sender=bool(cd.get("_own_sender")),
        )
        pairs.append((item, mark))
    out.pairs, out.by_ref = pairs, by_ref
    out.pins = {item.item_ref: bool(mark and mark.pinned) for item, mark in pairs}
    out.ranked = _ranked(out, pairs)
    return out


def _ranked(
    built: Built, pairs: list[tuple[rank_.Item, rank_.Mark | None]], *, unscored_base: float = rank_.UNSCORED
) -> list[tuple[dict[str, Any], rank_.Ranked]]:
    """Every item in its section and order, less the main list's threads past the cap on roots bots alone raised
    (inbox_threads.left_out). The cap reads sections, so a Done, snoozed or hidden root never takes a place of it, and
    a list and a count read the same items."""
    from . import inbox_threads

    ranked = [(built.by_ref[r.item.item_ref], r) for r in rank_.rank(pairs, built.now, unscored_base=unscored_base)]
    built.every = ranked
    kept = _protected(built, pairs)
    main = [cd for cd, r in ranked if r.section == "main" and cd["item_ref"] not in kept]
    out = inbox_threads.left_out(main)
    return [(cd, r) for cd, r in ranked if cd["item_ref"] not in out] if out else ranked


def _protected(built: Built, pairs: list[tuple[rank_.Item, rank_.Mark | None]]) -> set[str]:
    """The refs a pin or `rank_.protected` keeps where they are: no cap on bots' roots and no fold takes them out."""
    return {
        item.item_ref for item, mark in pairs if built.pins.get(item.item_ref) or rank_.protected(item, mark, built.now)
    }


def apply(built: Built, ranking: inbox_cache.Ranking) -> None:
    """Order the Inbox again with Decide's answers (Stage 2) on the items that have one."""
    built.ranked_by, built.scoring = ranking.ranked_by, ranking.scoring
    if not ranking.verdicts:
        return
    # With rules active, keep unscored items below scored normal items even while a new scoring pass is running,
    # so fresh Slack/email chatter never jumps to #1 ahead of scored urgent items during `scoring=True`.
    built.unscored_base = rank_.UNSCORED_SETTLED if ranking.ranked_by == "rules" else rank_.UNSCORED
    held = sorted((ref, v.priority, v.needs_me, v.hide) for ref, v in ranking.verdicts.items() if ref in built.by_ref)
    built.order = inbox_cache.digest((built.unscored_base, held))[:ORDER_CHARS]
    built.verdicts = ranking.verdicts
    _rerank(built)


def _rerank(built: Built) -> None:
    """Order the Inbox again with Decide's answers and the folds on the items they are about."""
    pairs = []
    for item, mark in built.pairs:
        found = built.verdicts.get(item.item_ref)
        if found is not None:
            item = dataclasses.replace(item, p_needs_me=found.needs_me, priority=found.priority, p_hide=found.hide)
        into = built.folds.get(item.item_ref)
        if into:
            item = dataclasses.replace(item, folded_into=into)
        pairs.append((item, mark))
    built.ranked = _ranked(built, pairs, unscored_base=built.unscored_base)


def _fold(built: Built, answers: dict[str, inbox_folds.Fold]) -> None:
    """Fold the main list's duplicates (inbox_folds.folds) into Hidden under their cards."""
    main = {cd["item_ref"] for cd, r in _visible(built) if r.section == "main"}
    built.folds = inbox_folds.folds(answers, main, inbox_folds.threshold())
    if built.folds:
        built.order = inbox_cache.digest((built.order, sorted(built.folds.items())))[:ORDER_CHARS]
        _rerank(built)


def fold(store: Any, auth: Any, who: Any, person: str, built: Built, engine: Any) -> None:
    """Fold the main list's duplicates with the answers kept, asking Decide about the rest (inbox_folds.find)."""
    main = [cd for cd, r in _visible(built) if r.section == "main"]
    planned = inbox_folds.plan(main, {ref for ref, pinned in built.pins.items() if pinned})
    inbox_folds.forget(person, {cd["item_ref"] for cd in main} - {cd["item_ref"] for cd, _w, _s in planned})
    if not planned:
        return
    with store.read() as c:
        teammates = _teammates(c) if any(cd["lane"] == "mail" for cd in main) else set()
    asks = [
        inbox_folds.ask_of(person, cd, winners, same, lambda one: score_input(one, teammates))
        for cd, winners, same in planned
    ]
    _fold(built, inbox_folds.find(store, person, asks, engine, check=fold_check(store, auth, who, person)))


def fold_check(store: Any, auth: Any, who: Any, person: str) -> inbox_folds.Check:
    """The last look a queued run of fold asks takes before it is sent: none once the person cleared their rules (folds
    ride on them), else which of them the person may still read, the item and every option."""

    def check(asks: list[inbox_folds.Ask]) -> set[str]:
        with store.read() as c:
            if not rules_of(c, person)["rules"].strip():
                return set()
            found = readable(c, auth, who, {ref for one in asks for ref in (one.item_ref, *one.options.values())})
        return {one.item_ref for one in asks if {one.item_ref, *one.options.values()} <= found}

    return check


TEXT_CHARS = inbox_cache.TEXT_CHARS
ORDER_CHARS = 12
CLARITY_ITEM_JSON_MAX = 10_000
CLARITY_ENVELOPE_RESERVE = 28_000


def _teammates(c: Any) -> set[str]:
    return {
        str(r[0]).strip().lower() for r in c.execute("SELECT email FROM humans WHERE email IS NOT NULL AND email<>''")
    }


def _clarity_item_budget(rules_chars: int = 0) -> int:
    """Per-item serialized JSON cap that guarantees a single item fits within `clients.judge`'s call limits while
    leaving room for `decide_groups` batching on normal-sized items."""
    from clients import judge as J

    state_cap = int(J.MAX_STATE_CHARS)
    call_cap = int(J.MAX_CALL_CHARS)
    rules_room = (rules_chars + 256) if rules_chars > 0 else min(CLARITY_ENVELOPE_RESERVE, state_cap // 3)
    q_room = 6_000 if call_cap >= 12_000 else max(512, call_cap // 2)
    hard_cap = min(state_cap - rules_room, call_cap - rules_room - q_room)
    return max(256, min(CLARITY_ITEM_JSON_MAX, hard_cap))


def _clarity_eligible(cd: dict[str, Any]) -> bool:
    """Fail-closed check for cards allowed to carry wider free-text clarity context into Decide."""
    lane = cd.get("lane")
    kind = cd.get("kind")
    if lane == "threads" and kind == "thread":
        return True
    if lane == "tasks" and kind == "ask":
        from . import task_asks

        raw_wait = cd.get("_wait")
        wait: dict[str, Any] = cast(dict[str, Any], raw_wait) if isinstance(raw_wait, dict) else {}
        raw_ask = wait.get("ask")
        ask: dict[str, Any] = cast(dict[str, Any], raw_ask) if isinstance(raw_ask, dict) else {}
        if (
            ask.get("shows")
            or ask.get("kind") == "page"
            or ask.get("for_action")
            or ask.get("line") == task_asks.PRIVATE_LINE
            or wait.get("line") == task_asks.PRIVATE_LINE
        ):
            return False
        return bool(cd.get("_clarity_text"))
    return False


def _clarity_item(cd: dict[str, Any], base: dict[str, Any], *, rules_chars: int = 0) -> dict[str, Any]:
    """Attach full viewer-readable focus text and visible later replies for opt-in clarity grading, strictly bounded
    to `clients.judge` serialized limits and checked for secrets before widening."""
    from clients import judge as J

    if not _clarity_eligible(cd):
        return base
    raw_text = str(cd.get("_clarity_text") or "").strip()
    clean_replies: list[tuple[str, str]] = []
    for entry in cd.get("_clarity_replies") or ():
        if isinstance(entry, (tuple, list)) and len(entry) == 2:
            role = "reader" if str(entry[0]) == "reader" else "other"
            body = str(entry[1] or "").strip()
            if body:
                clean_replies.append((role, body))

    def safe_fallback() -> dict[str, Any]:
        preview = str(base.get("text") or "")
        margin = LINE_MAX + inbox_rewrite.SECRET_SCAN_MARGIN
        if cd.get("lane") == "threads":
            first = next((p.strip() for p in raw_text.splitlines() if p.strip()), "")
            preview_window = first[:margin]
        else:
            preview_window = " ".join(raw_text[: margin * 2].split())[:margin]
        if inbox_rewrite.contains_secret(preview) or inbox_rewrite.contains_secret(preview_window):
            return {**base, "text": ""}
        return base

    if not raw_text and not clean_replies:
        return safe_fallback()
    if not raw_text:
        raw_text = str(base.get("text") or "")

    item_budget = _clarity_item_budget(rules_chars)
    candidate: dict[str, Any] = {**base, "text": raw_text}
    if clean_replies:
        candidate["replies"] = [{"from": role, "text": body} for role, body in clean_replies]
    if int(J.chars(candidate)) <= item_budget:
        if inbox_rewrite.contains_secret(raw_text) or any(
            inbox_rewrite.contains_secret(body) for _, body in clean_replies
        ):
            return safe_fallback()
        return candidate

    # Exceptional oversize fallback: reuse inbox_rewrite._excerpt (start ~30% + question tail ~70% + secret margins),
    # preserving short visible replies intact while guaranteeing serialized fit within item_budget.
    base_json = int(J.chars({**base, "text": ""}))
    avail_json = max(128, item_budget - base_json)
    reply_json_cap = max(128, avail_json - min(int(J.chars(raw_text)) + 32, (avail_json * 3) // 4))
    built_replies: list[dict[str, str]] = []
    reply_scans: list[str] = []
    if clean_replies:
        full_replies = [{"from": role, "text": body} for role, body in clean_replies]
        if int(J.chars({"replies": full_replies})) <= reply_json_cap:
            built_replies = full_replies
            reply_scans = [body for _, body in clean_replies]
        else:
            rev_kept: list[dict[str, str]] = []
            rev_scans: list[str] = []
            used = len('{"replies":[]}')
            for idx, (role, body) in enumerate(reversed(clean_replies)):
                left_n = len(clean_replies) - idx
                rem = reply_json_cap - used
                overhead = len(f'{{"from":"{role}","text":""}},')
                if rem <= overhead + 16:
                    break
                per_cap = max(32, (rem - overhead * left_n) // left_n)
                target = min(len(body), max(32, min(rem - overhead, per_cap)))
                ex_body, _, ex_scan = inbox_rewrite._excerpt(body, target)
                entry = {"from": role, "text": ex_body}
                entry_chars = int(J.chars(entry)) + 1
                if used + entry_chars > reply_json_cap:
                    shrink = max(
                        16, int(min(len(ex_body), target) * ((rem - overhead) / max(1, entry_chars - overhead)) * 0.85)
                    )
                    ex_body, _, ex_scan = inbox_rewrite._excerpt(body, shrink)
                    entry = {"from": role, "text": ex_body}
                    entry_chars = int(J.chars(entry)) + 1
                if ex_body and used + entry_chars <= reply_json_cap:
                    rev_kept.append(entry)
                    rev_scans.extend((ex_body, ex_scan))
                    used += entry_chars
            built_replies = list(reversed(rev_kept))
            reply_scans = rev_scans

    skeleton: dict[str, Any] = {**base, "text": ""}
    if built_replies:
        skeleton["replies"] = built_replies
    skeleton_json = int(J.chars(skeleton))
    focus_json_room = max(64, item_budget - skeleton_json)
    focus_chars = min(len(raw_text), focus_json_room)
    focus_text, focus_scan = "", ""
    for _ in range(4):
        focus_text, _, focus_scan = inbox_rewrite._excerpt(raw_text, focus_chars)
        candidate = {**skeleton, "text": focus_text}
        actual = int(J.chars(candidate))
        if actual <= item_budget:
            break
        focus_chars = max(
            32, int(min(len(focus_text), focus_chars) * (focus_json_room / max(1, actual - skeleton_json)) * 0.85)
        )
    if int(J.chars(candidate)) > item_budget:
        focus_text, _, focus_scan = inbox_rewrite._excerpt(raw_text, max(16, avail_json // 12))
        reply_scans = []
        candidate = {**base, "text": focus_text}
    if any(inbox_rewrite.contains_secret(s) for s in (focus_text, focus_scan, *reply_scans)):
        return safe_fallback()
    return candidate


def score_input(
    cd: dict[str, Any],
    teammates: set[str],
    *,
    include_clarity: bool = False,
    rules_chars: int = 0,
    include_board: bool = False,
) -> dict[str, Any]:
    """What Decide reads of one item (inbox_cache): only what does not change with the clock. Opted-out viewers, folds,
    daily tidy, mail (stored metadata alone), and structured approvals never carry full bodies; opt-in clarity grading
    (`include_clarity=True`) widens eligible free-text threads and unbound free-text task asks to the viewer-readable
    focus message plus visible later replies, secret-checked and bounded to Decide's serialized limits."""
    lane = cd["lane"]
    if lane == "mail":
        name, address = parseaddr(str(cd.get("sender") or ""))
        address = address.strip().lower()
        labels = list(cd.get("_labels") or []) + (["needs-owner"] if cd.get("needs_owner") else [])
        return {
            "lane": "mail",
            "from_name": _clip(name, 200),
            "from_addr": address[:200],
            "subject": _clip(cd.get("subject") or cd.get("title"), 200),
            "labels": sorted(set(labels)),
            "list_id": _clip(cd.get("list_id"), 200),
            "known_sender": bool(address) and address in teammates,
        }
    labels = [str(cd.get("kind") or "")]
    if lane == "threads":
        labels += [str(cd.get("audience") or "")] + [k for k in ("mention", "direct") if cd.get(k)]
    base = {
        "lane": lane,
        "from": str(cd.get("_from") or cd.get("sender") or ""),
        "title": _clip(cd.get("title"), 200),
        "labels": [x for x in labels if x],
        "text": _clip(cd.get("line"), TEXT_CHARS),
    }
    if include_board:
        pid = str(cd.get("pipeline_id") or cd.get("_pipeline_id") or "")
        pname = str(cd.get("pipeline_name") or cd.get("_pipeline_name") or "").strip()
        if pid and pid != H.GENERAL_PIPELINE and pname:
            base["pipeline"] = _clip(pname, 200)
    if not include_clarity:
        return base
    return _clarity_item(cd, base, rules_chars=rules_chars)


def readable(c: Any, auth: Any, who: Any, refs: set[str]) -> set[str]:
    """Which of `refs` the person may still read now: a thread root they may read, mail from an enabled mailbox, a
    Tasks item still in their Tasks lane."""
    from . import channel_hooks, inbox_threads

    out: set[str] = set()
    tasks = {ref for ref in refs if not ref.startswith(("thread:", "mail:"))}
    if tasks:
        out |= tasks & {it["item_ref"] for it in tasks_lane(c, auth, who, count_only=True)}
    mail_refs = {ref for ref in refs if ref.startswith("mail:")}
    allowed_mail = (
        channel_hooks.mail().inbox_mail_allowed_ids(c, who, modes=sources_of(c, str(who.actor))) if mail_refs else set()
    )
    for ref in refs - tasks:
        kind, _, rest = ref.partition(":")
        if kind == "thread" and inbox_threads.readable_version(c, auth, who, rest) is not None:
            out.add(ref)
        elif kind == "mail" and rest.partition(":")[0] in allowed_mail:
            out.add(ref)
    return out


def still_asked(store: Any, auth: Any, who: Any, person: str) -> inbox_cache.Check:
    """The last look a queued ask takes before it is sent (inbox_cache._job): its key's rules and active variant label
    are still the person's (cleared or changed rules ask nothing more unless opt-in clarity rewrites are enabled), and
    the person may still read its item."""

    def check(keys: list[inbox_cache.Key]) -> set[inbox_cache.Key]:
        with store.read() as c:
            saved = rules_of(c, person)
            rules = saved["rules"]
            rewrite_on = bool(saved["rewrite"]["enabled"])
            if not rules.strip() and (not rewrite_on or saved["rewrite"].get("summarize_all")):
                return set()  # Summarize all needs no clarity answers, so with no rules nothing is left to ask
            expected_label = inbox_cache.label_for(rewrite_on)
            current = [k for k in keys if k[1] == inbox_cache.digest(rules) and k[2] == expected_label]
            found = readable(c, auth, who, {k[3] for k in current}) if current else set()
        return {k for k in current if k[3] in found}

    return check


def auto_clear(store: Any, auth: Any, who: Any, person: str, built: Built) -> inbox_cache.OnVerdict:
    """Reversibly clear high-confidence Hide items (`p_hide >= AUTO_CLEAR_AT`) when their answer lands, only while the
    rules are the ones Decide read, never an item with an open @ or one `protected` (inbox_rank: a person waits on the
    reader, or the reader's mark holds it), checked again in the write:
    - Mail (non-`needs_owner`, organize enabled): archive in Gmail (remove INBOX) + audit with undo ids.
    - Threads: mark Done at the version Decide was asked about, and only while the thread is still that version (back
      on any new message), so nothing that came while it was asked is cleared unseen.
    - Tasks: never auto-closed (stay safely in Hidden)."""
    from . import channel_hooks, inbox_threads

    items = {item.item_ref: item for item, _mark in built.pairs}

    def allowed(c: Any, key: inbox_cache.Key, item: rank_.Item) -> bool:
        ref = key[3]
        row = inbox_marks.marks(c, person, [ref]).get(ref)
        return (
            key[1] == inbox_cache.digest(rules_of(c, person)["rules"])
            and not (row and row.get("state"))
            and not rank_.protected(item, rank_.mark_of(row), _now())
            and not c.execute(
                "SELECT 1 FROM inbox_item_threads WHERE owner_actor=? AND item_ref=? AND passed_at IS NOT NULL",
                (person, ref),
            ).fetchone()
        )

    def clear(key: inbox_cache.Key, verdict: inbox_cache.Verdict, asked: str) -> None:
        item_ref = key[3]
        item = items.get(item_ref)
        if verdict.hide < AUTO_CLEAR_AT or store.settings.demo or store.settings.rehearsal:
            return
        if item is None or item.lane == "tasks" or item.open_mention:
            return
        if item.lane == "threads":
            with store.transaction() as c:
                version = inbox_threads.readable_version(c, auth, who, item_ref.partition(":")[2])
                if version is None or version != asked or not allowed(c, key, item):
                    return
                inbox_marks._write(c, person, item_ref, person, state="done", version=version)
                H.event(c, person, "inbox.auto_cleared", item_ref, {"lane": "threads", "version": version})
            return
        mailbox_id, _, thread_id = item_ref[5:].partition(":")
        if not mailbox_id or not thread_id:
            return
        with store.read() as c:
            if not allowed(c, key, item):
                return
        try:  # the kept Gmail read (a new message refreshes it): nothing that came while Decide was asked is archived
            if inbox_marks._live_mail_version(store, who, item_ref, fresh=False) != asked:
                return
        except Problem:  # Gmail did not answer: archive nothing
            return
        with store.read() as c:
            if not allowed(c, key, item):
                return
            archived = channel_hooks.mail().inbox_mail_archive(c, who, mailbox_id, thread_id)
        if archived:
            with store.transaction() as c:
                H.event(
                    c,
                    person,
                    "inbox.auto_cleared",
                    item_ref,
                    {"lane": "mail", "count": len(archived), "undo": {"action": "unarchive", "ids": archived}},
                )

    return clear


def _visible(
    built: Built, lane: str = "all", rows: list[tuple[dict[str, Any], rank_.Ranked]] | None = None
) -> list[tuple[dict[str, Any], rank_.Ranked]]:
    """Items visible for `lane` (of `rows`, `built.ranked` by default): in the unified `all` feed, a task thread whose
    task already has an active Tasks card in `main` is deduplicated out (keeping pinned threads and keeping
    `lane='threads'` unchanged)."""
    rows = built.ranked if rows is None else rows
    if lane != "all":
        return [(cd, r) for cd, r in rows if cd["lane"] == lane]
    task_in_main = {
        str(cd["task_id"]) for cd, r in rows if r.section == "main" and cd["lane"] == "tasks" and cd.get("task_id")
    }
    if not task_in_main:
        return rows
    return [
        (cd, r)
        for cd, r in rows
        if not (
            r.section == "main"
            and cd["lane"] == "threads"
            and str(cd.get("task_id") or "") in task_in_main
            and not built.pins.get(cd["item_ref"])
        )
    ]


def rank_version(cd: dict[str, Any]) -> str:
    """Version for rank-cache freshness (`inbox_cache`): includes raw thread activity on mentions-mode task threads
    whose later replies feed ranking, while `item_version` stays the mark and `auto_clear` version."""
    return str(cd.get("_rank_version") or cd.get("item_version") or "")


def rank_versions(built: Built) -> dict[str, str]:
    return {ref: rank_version(cd) for ref, cd in built.by_ref.items()}


def wanted(c: Any, built: Built, *, include_clarity: bool = False, rules_chars: int = 0) -> list[inbox_cache.Wanted]:
    """Up to inbox_cache.TOP main-list visible items, round-robin interleaved across lanes in Stage-3 order (ordered by
    each lane's highest-ranked item) so the #1 overall item stays first and a large Threads backlog cannot starve Mail
    or Tasks from being ranked/hidden by Decide. The roots past the bot cap (inbox_threads.left_out) are asked too: once
    Decide hides some of main they take the freed places, and without an answer of their own they would sit in main
    unscored on every read."""
    by_lane: dict[str, list[dict[str, Any]]] = {}
    for cd, r in _visible(built, "all", built.every):
        if r.section == "main" and cd["lane"] in ("tasks", "threads", "mail"):
            by_lane.setdefault(cd["lane"], []).append(cd)
    top: list[dict[str, Any]] = []
    for group in itertools.zip_longest(*by_lane.values()):
        for cd in group:
            if cd is not None:
                top.append(cd)
                if len(top) >= inbox_cache.TOP:
                    break
        if len(top) >= inbox_cache.TOP:
            break
    teammates = _teammates(c) if any(cd["lane"] == "mail" for cd in top) else set()
    out: list[inbox_cache.Wanted] = []
    for cd in top:
        base_state = score_input(cd, teammates, include_board=True)
        state = (
            score_input(cd, teammates, include_clarity=True, rules_chars=rules_chars, include_board=True)
            if include_clarity
            else base_state
        )
        out.append(
            inbox_cache.Wanted(
                cd["item_ref"],
                cd["lane"] == "mail",
                state,
                item_version=str(cd.get("item_version") or ""),
                fallback_state=base_state if include_clarity and state != base_state else None,
                cache_version=rank_version(cd),
            )
        )
    return out


def counts(built: Built, lane: str = "all") -> dict[str, Any]:
    """Each section's count, of `lane` alone when one is asked for."""
    rows = _visible(built, lane)
    found = {s: 0 for s in SECTIONS}
    for _cd, r in rows:
        if r.section in found:
            found[r.section] += 1
    return {
        **{s: min(n, COUNT_SHOWN) for s, n in found.items()},
        # Past 99 in main, or 99 in main with the threads walk stopped at its cap (more may wait; not when rules hid
        # some of the walk's roots). A read cut short by a scan limit is `partial_coverage` on the list, never 99+.
        "capped": found["main"] > COUNT_SHOWN or (built.full and found["main"] >= COUNT_SHOWN),
        "lanes": {
            one: min(sum(1 for cd, r in rows if r.section == "main" and cd["lane"] == one), COUNT_SHOWN)
            for one in ("tasks", "threads", "mail")
        },
    }


CURSOR_VERSION = "v2"
CURSOR_OLD = "v1"  # a cursor from before `order`: read as one made with no answers of Decide's
CURSOR_MAX = 1024


def _cursor(r: rank_.Ranked, order: str) -> str:
    """The cursor after `r`: its place in the order (rank_.order_key), so a page goes on after the last item shown
    whatever came or went before it since; and `order`, which answers of Decide's that order held. Answers that land
    between two pages move items across the cursor (one shown again, one never), so a cursor whose `order` is no longer
    the Inbox's starts the list again (`reset`)."""
    found = [CURSOR_VERSION, order, r.score, r.item.created_at, r.item.item_ref]
    return base64.urlsafe_b64encode(json.dumps(found).encode()).decode().rstrip("=")


def _refuse_constant(name: str) -> Any:
    raise ValueError(name)  # NaN and Infinity are no score


def _after(cursor: str | None) -> tuple[tuple[float, datetime, str], str] | None:
    """(the order key a cursor goes on after, the `order` it was made with), or None for the first page; 400 for
    anything that is not one of ours."""
    if not cursor:
        return None
    bad = Problem("cursor", "Unknown cursor", 400)
    if len(cursor) > CURSOR_MAX:
        raise bad
    try:
        found = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)), parse_constant=_refuse_constant)
    except (ValueError, TypeError, RecursionError):
        raise bad from None
    if isinstance(found, list) and len(found) == 4 and found[0] == CURSOR_OLD:
        found = [CURSOR_VERSION, "", *found[1:]]
    if not isinstance(found, list) or len(found) != 5 or found[0] != CURSOR_VERSION or not isinstance(found[1], str):
        raise bad
    _version, order, score, created_at, item_ref = found
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise bad
    try:
        score = float(score)
    except OverflowError:
        raise bad from None
    if not math.isfinite(score) or not isinstance(created_at, str) or not isinstance(item_ref, str):
        raise bad
    return rank_.order_key(score, created_at, item_ref), order


def _hidden_by(cd: dict[str, Any]) -> str:
    """Factual, zero-cost reason cue for an item placed in `hidden` by Decide against the person's Hide rules."""
    lane = cd.get("lane")
    if lane == "mail":
        if cd.get("list_id"):
            return "Mailing list · matched Hide rules"
        labels = set(cd.get("_labels") or [])
        if "CATEGORY_PROMOTIONS" in labels:
            return "Promotion · matched Hide rules"
        if "CATEGORY_UPDATES" in labels:
            return "Automated update · matched Hide rules"
        if "CATEGORY_FORUMS" in labels:
            return "Forum · matched Hide rules"
        _name, addr = parseaddr(str(cd.get("sender") or ""))
        domain = addr.partition("@")[2].strip().lower()
        if domain:
            return f"From {domain} · matched Hide rules"
        return "Matched your Hide rules"
    if lane == "threads":
        if cd.get("audience") == "company":
            return "Company thread · matched Hide rules"
        return "Matched your Hide rules"
    if lane == "tasks":
        return "Task · matched Hide rules"
    return "Matched your Hide rules"


QUIET_MAIL_CUE = f"No new mail in {rank_.MAIL_QUIET_DAYS} days"
MINE_LAST_CUE = "You wrote last"
OWN_SENDER_CUES = {"you": "From you", "company": "From a company inbox"}


def _public(
    c: Any,
    cd: dict[str, Any],
    r: rank_.Ranked,
    pinned: bool,
    into_title: str = "",
    now: datetime | None = None,
    rewrite: dict[str, str] | None = None,
) -> dict[str, Any]:
    out = {k: v for k, v in cd.items() if not k.startswith("_") and v is not None}
    out.update(section=r.section, score=r.score, pinned=pinned)
    if r.section == "hidden" and r.item.own_sender and r.item.lane == "mail":
        out["hidden_by"] = OWN_SENDER_CUES.get(str(cd.get("_own_sender")), OWN_SENDER_CUES["you"])
    elif r.section == "hidden" and now is not None and rank_.quiet_mail(r.item, now):
        out["hidden_by"] = QUIET_MAIL_CUE
    elif r.section == "hidden" and r.item.mine_last:
        out["hidden_by"] = MINE_LAST_CUE
    elif r.section == "hidden" and r.item.folded_into:
        out["hidden_by"] = _clip("Same as " + (into_title or "a card in your Inbox"), 120)
        out["folded_into"] = r.item.folded_into
    elif r.section == "hidden":
        out["hidden_by"] = _hidden_by(cd)
    if cd["lane"] == "tasks":
        out["item_version"] = task_version(c, cd)
    if rewrite:
        out["rewrite"] = rewrite
    return out


def _page_rows(
    built: Built, section: str, cursor: str | None, limit: int, lane: str = "all"
) -> tuple[list[tuple[dict[str, Any], rank_.Ranked]], list[tuple[dict[str, Any], rank_.Ranked]], bool]:
    found = _after(cursor)
    reset = found is not None and found[1] != built.order
    after = None if found is None or reset else found[0]
    rows = [
        (cd, r)
        for cd, r in _visible(built, lane)
        if r.section == section
        and (after is None or rank_.order_key(r.score, r.item.created_at, r.item.item_ref) > after)
    ]
    return rows, rows[:limit], reset


MATCHING_MIN_CHARS = 100


def _matching_key(cd: dict[str, Any], r: rank_.Ranked, pinned: bool) -> tuple[str, str] | None:
    """A Main Threads card's (known human sender, full request text) when the text is long enough that a second card
    with the same pair is the same ask sent to another thread. The pair stays in memory and never reaches the answer."""
    if pinned or r.section != "main" or not cd.get("_matchable") or cd.get("passed_from"):
        return None
    text = cd.get("_clarity_text")
    sender = cd.get("sender")
    if not isinstance(text, str) or not isinstance(sender, str) or not sender.startswith("human:"):
        return None
    body = text.strip()
    return (sender, body) if len(body) >= MATCHING_MIN_CHARS else None


def _render_page(
    c: Any,
    built: Built,
    rows: list[tuple[dict[str, Any], rank_.Ranked]],
    shown: list[tuple[dict[str, Any], rank_.Ranked]],
    reset: bool,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    budget = PAGE_BYTES
    first_refs: dict[tuple[str, str], str] = {}
    for cd, r in shown:
        into = built.by_ref.get(r.item.folded_into) if r.item.folded_into else None
        pinned = built.pins.get(cd["item_ref"], False)
        item = _public(
            c,
            cd,
            r,
            pinned,
            str((into or {}).get("title") or ""),
            built.now,
            built.rewrites.get(cd["item_ref"]),
        )
        key = _matching_key(cd, r, pinned)
        first = first_refs.get(key) if key else None
        if first:
            item["matching_thread_ref"] = first
        budget -= len(json.dumps(item, default=str))
        if budget < 0 and items:
            break
        items.append(item)
        if key and not first:
            first_refs[key] = cd["item_ref"]
    last = shown[len(items) - 1][1] if items else None
    more = last is not None and len(items) < len(rows)
    return {"items": items, "next_cursor": _cursor(last, built.order) if more else None, "reset": reset}


def page(c: Any, built: Built, section: str, cursor: str | None, limit: int, lane: str = "all") -> dict[str, Any]:
    """One page of `section` (of `lane` alone when one is asked for), at most `limit` items and PAGE_BYTES, and the
    cursor on. A cursor made before Decide's answers moved the order starts the list again, saying `reset`. Each
    item's pin is the one its section was found with (Built.pins), never a later read."""
    rows, shown, reset = _page_rows(built, section, cursor, limit, lane)
    return _render_page(c, built, rows, shown, reset)


def rules_of(c: Any, actor: str) -> dict[str, Any]:
    """{rules, previous_rules, rewrite, rewrite_unset}: the person's Inbox Rules, the text they replaced (what Revert
    puts back), their opt-in ask rewrite setting, and whether that is only the default because they never chose one."""
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (actor, RULES_PREF)).fetchone()
    try:
        found = json.loads(row[0]) if row else {}
    except ValueError:
        found = {}
    found = found if isinstance(found, dict) else {}
    previous = found.get("previous")
    return {
        "rules": str(found.get("text") or ""),
        "previous_rules": previous if isinstance(previous, str) else None,
        "rewrite": inbox_rewrite.normalize_config(found.get("rewrite")),
        "rewrite_unset": not isinstance(found.get("rewrite"), dict),
    }


def sources_of(c: Any, actor: str) -> dict[str, str]:
    """{source_id: 'all'|'mentions'|'off'} saved for `actor` under `inbox.sources`."""
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (actor, SOURCES_PREF)).fetchone()
    try:
        found = json.loads(row[0]) if row else {}
    except ValueError:
        found = {}
    raw = found.get("modes") if isinstance(found, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip(): str(v) for k, v in raw.items() if str(k).strip() and str(v) in SOURCE_MODES}


class _PipelineInboxSource:
    """Non-General pipelines as pluggable Inbox sources: pull-only (`mentions`) by default so routine stage-gate
    asks stay on the pipeline board unless opted into `all` (or muted completely with `off`)."""

    provider = "pipeline"
    label = "Pipelines"
    default_mode = PIPELINE_DEFAULT_MODE
    modes = PIPELINE_SOURCE_MODES
    max_enabled: int | None = None

    def list_sources(self, c: Any, auth: Any, who: Any, saved_modes: dict[str, str]) -> list[dict[str, Any]]:
        rows = c.execute(
            "SELECT id, name, private FROM pipelines WHERE retired_at IS NULL AND id <> ? ORDER BY lower(name), id",
            (H.GENERAL_PIPELINE,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            pid = str(r["id"])
            sid = f"pipeline:{pid}"
            mode = (saved_modes or {}).get(sid, PIPELINE_DEFAULT_MODE)
            if mode not in PIPELINE_SOURCE_MODES:
                mode = PIPELINE_DEFAULT_MODE
            out.append(
                {
                    "id": sid,
                    "provider": self.provider,
                    "provider_label": self.label,
                    "name": str(r["name"] or pid),
                    "detail": "Private" if r["private"] else "",
                    "mode": mode,
                    "modes": list(PIPELINE_SOURCE_MODES),
                    "status": "ok",
                }
            )
        return out

    def thread_roots(self, c: Any, root_ids: list[str]) -> dict[str, str]:
        if not root_ids:
            return {}
        out: dict[str, str] = {}
        for part in H.chunks(sorted({str(r) for r in root_ids if r})):
            for row in c.execute(
                "SELECT cv.id, t.pipeline_id FROM conversations cv "
                "JOIN tasks t ON t.id = cv.task_id "
                "WHERE cv.id IN (SELECT value FROM json_each(?)) "
                "AND COALESCE(t.pipeline_id, '') NOT IN ('', ?)",
                (json.dumps(part), H.GENERAL_PIPELINE),
            ):
                out[str(row["id"])] = f"pipeline:{row['pipeline_id']}"
        return out


PIPELINE_INBOX_SOURCE = _PipelineInboxSource()


def _ensure_pipeline_source() -> None:
    from . import channel_hooks

    channel_hooks.register_inbox_source(PIPELINE_INBOX_SOURCE)


_ensure_pipeline_source()


def _sources_list(c: Any, auth: Any, who: Any, saved: dict[str, str]) -> list[dict[str, Any]]:
    from . import channel_hooks

    out: list[dict[str, Any]] = []
    for provider in channel_hooks.inbox_sources():
        out.extend(provider.list_sources(c, auth, who, saved))
    return out


def _sources_view(c: Any, auth: Any, who: Any, actor: str) -> dict[str, Any]:
    return {"sources": _sources_list(c, auth, who, sources_of(c, actor))}


def _lane(value: str) -> str:
    if value not in LANE_FILTERS:
        raise Problem("lane", "lane is all, tasks, threads or mail", 422)
    return value


router = api_routing.router()


def _prefetch_mail(
    store: Any, who: Any, me: str, *, lane: str = "all", refresh: bool = False, warm_only: bool = False
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Prepare and fetch the Mail lane outside `read_transaction()` so Gmail HTTP holds no SQLite snapshot. `warm_only`
    keeps only the mailboxes read lately (a quick read): one Gmail has to be asked about again is left for the full read."""
    from . import channel_hooks

    demo = bool(store.settings.demo)
    with store.read() as c:
        need_mail = lane in ("all", "mail")
        if not need_mail:
            rules = rules_of(c, me)["rules"]
            need_mail = bool(rules.strip()) and inbox_cache.engine_for(store, c, me) is not None
        if not need_mail:
            return None
        modes = sources_of(c, me)
        plan = channel_hooks.mail().inbox_mail_prepare(
            c, who, demo=demo, refresh=refresh, modes=modes, warm_only=warm_only
        )
    fetched = channel_hooks.mail().inbox_mail_fetch(plan)
    return plan, fetched


_MAIL_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="inbox-mail")
_MAIL_REREADS: dict[tuple[int, str], Future[None]] = {}  # (store, person) -> the last read of their mail beside a count
_MAIL_LOCK = threading.Lock()


def mail_idle(timeout: float = 10.0) -> bool:
    """Wait until no mail is being read beside a count (tests). Returns whether that happened within `timeout`."""
    with _MAIL_LOCK:
        reading = list(_MAIL_REREADS.values())
    return not futures_wait(reading, timeout).not_done


def _count_mail(store: Any, who: Any, me: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The Mail lane for a count (`_prefetch_mail`'s shape), from what is known last of each mailbox: Gmail is waited
    for only when nothing is, and one whose kept read was dropped is read again beside the count."""
    from . import channel_hooks

    mail = channel_hooks.mail()
    with store.read() as c:
        plan = mail.inbox_mail_prepare(c, who, demo=bool(store.settings.demo), modes=sources_of(c, me), warm_only=True)
    if plan.get("cold"):
        return _prefetch_mail(store, who, me)
    stale = plan.get("stale") or []
    plan = {**plan, "entries": [*(plan.get("entries") or []), *stale]}
    fetched = mail.inbox_mail_fetch(plan)
    if any(entry["stale"] for entry in stale):
        with _MAIL_LOCK:
            reading = _MAIL_REREADS.get((id(store), me))
            if reading is None or reading.done():
                _MAIL_REREADS[(id(store), me)] = _MAIL_POOL.submit(_reread_mail, store, who, me, fetched)
    return plan, fetched


def _reread_mail(store: Any, who: Any, me: str, shown: dict[str, Any]) -> None:
    """Read the person's mail from Gmail again; their open Inbox reads its badge again when it is not as `shown`."""
    from . import events

    try:
        found = _prefetch_mail(store, who, me)
        if found is not None and found[1] != shown:
            with store.transaction(notify=True) as c:
                events.inbox_ranked(c, me)
    except Exception as exc:  # noqa: BLE001 - nobody waits on this read: the next count starts another
        LOG.warning("Inbox mail not read again: %s", type(exc).__name__)


def _candidate_of(c: Any, cd: dict[str, Any]) -> inbox_rewrite.Candidate | None:
    if not inbox_rewrite.is_eligible_card(c, cd):
        return None
    version = task_version(c, cd) if cd["lane"] == "tasks" else str(cd.get("item_version") or "")
    return inbox_rewrite.Candidate(
        item_ref=str(cd["item_ref"]),
        lane=str(cd["lane"]),
        item_version=version,
        title=str(cd.get("title") or ""),
        focus_message_id=str(cd.get("focus_message_id") or ""),
        reply_thread_id=str(cd.get("reply_thread_id") or ""),
        task_id=str(cd.get("task_id") or ""),
        requirement_id=str(cd.get("requirement_id") or ""),
    )


def _select_rewrite_candidates(
    c: Any,
    shown: list[tuple[dict[str, Any], rank_.Ranked]],
    *,
    clarity_by_ref: dict[str, str | None] | None = None,
    reuse: dict[str, inbox_rewrite.Candidate] | None = None,
    limit: int = inbox_rewrite.MAX_ITEMS_PER_READ,
) -> tuple[list[inbox_rewrite.Candidate], list[dict[str, Any]]]:
    """Select at most `limit` eligible main-list candidates from the requested page slice before expensive checks."""
    cands: list[inbox_rewrite.Candidate] = []
    cards: list[dict[str, Any]] = []
    for cd, r in shown:
        if len(cands) >= limit:
            break
        if r.section != "main":
            continue
        ref = str(cd["item_ref"])
        if clarity_by_ref is not None and clarity_by_ref.get(ref) not in inbox_rewrite.CLARITY_ELIGIBLE:
            continue
        cand = reuse.get(ref) if reuse is not None else None
        if cand is None:
            cand = _candidate_of(c, cd)
        if cand is None:
            continue
        cands.append(cand)
        cards.append(cd)
    return cands, cards


def _rewrite_modes(cfg: dict[str, Any], section: str, lane: str) -> tuple[bool, bool]:
    """(unclear_page, summarize_page): which rewrite mode this page is read in, at most one of them. Summarize all
    takes every eligible card and never Decide's clarity; neither applies when off, outside main or on mail alone."""
    on = bool(cfg["enabled"]) and section == "main" and lane != "mail"
    every = bool(cfg.get("summarize_all"))
    return on and not every, on and every


def _summaries(
    store: Any,
    c: Any,
    auth: Any,
    who: Any,
    me: str,
    cfg: dict[str, Any],
    shown: list[tuple[dict[str, Any], rank_.Ranked]],
    *,
    ask: bool,
    vault: Any,
) -> dict[str, dict[str, str]]:
    """Summarize all: the page's kept summaries. Every eligible card on the page is passed, past MAX_ITEMS_PER_READ too:
    attach_and_schedule bounds the new jobs, so the later cards get theirs on the next reads."""
    cands, _ = _select_rewrite_candidates(c, shown, limit=len(shown))
    return inbox_rewrite.attach_and_schedule(store, c, auth, who, me, cfg, cands, {}, ask=ask, vault=vault)


@router.get(
    "/api/v2/inbox",
    **api_v2(
        "Inbox",
        "getInbox",
        "One page of your Inbox (`section` main, hidden or snoozed; `lane` all, tasks, threads or mail): each item with "
        "its lane, section, score and version, in the Inbox's order, paged by `cursor`, with every section's count, your Inbox "
        "Rules, `mail_status`, `ranked_by` (rules, rules_off when Decide is off or at its cap and nothing is hidden, or "
        "default with no rules) and `scoring` (answers about some items are still coming: the Inbox reads again when they "
        "land). `refresh` reads your mail from Gmail again. `quick` answers the first page at once from the Tasks lane and "
        "the mail read lately, asking Decide nothing (`quick` true, no next page): the Inbox draws it while the full read "
        "runs. Only you, or your own Assistant",
        answers.Inbox,
        responses={"400": error("cursor: not a cursor this list gave")},
    ),
)
def get_inbox(
    request: Request,
    deps: Injected,
    lane: str = "all",
    section: str = "main",
    cursor: str | None = None,
    refresh: bool = False,
    limit: int = PAGE,
    quick: bool = False,
) -> dict[str, Any]:
    from . import channel_hooks

    store: Any = deps.store
    auth: Any = deps.auth
    vault: Any = getattr(request.app.state, "vault", None)
    who = request.state.identity
    me = inbox_marks.person(who)
    if section not in SECTIONS:
        raise Problem("section", "section is main, hidden, snoozed or passed", 422)
    lane = _lane(lane)
    size = max(1, min(int(limit or PAGE), PAGE_MAX))
    if quick and cursor is None and not refresh:
        return _quick(store, auth, who, me, lane, section, size, vault=vault)
    with flight.part("mail_fetch"):
        prefetched = _prefetch_mail(store, who, me, lane=lane, refresh=refresh)
    asked_clarity: list[inbox_cache.Wanted] = []
    pre_cands: list[inbox_rewrite.Candidate] = []
    cand_by_ref: dict[str, inbox_rewrite.Candidate] = {}
    page_rows: list[tuple[dict[str, Any], rank_.Ranked]] = []
    shown_rows: list[tuple[dict[str, Any], rank_.Ranked]] = []
    page_reset = False
    with store.read_transaction() as c:
        rules = rules_of(c, me)
        has_rules = bool(rules["rules"].strip())
        rewrite_cfg = rules["rewrite"]
        rewrite_on = bool(rewrite_cfg["enabled"])
        rewrite_page, summarize_page = _rewrite_modes(rewrite_cfg, section, lane)
        engine = inbox_cache.engine_for(store, c, me) if (has_rules or rewrite_page) else None
        mail = channel_hooks.mail().inbox_mail_finish(c, *prefetched) if prefetched is not None else None
        # With rules, every lane is built and ranked: which items are asked about and which are hidden is the whole
        # Inbox's, whatever lane this page shows (the count's too).
        built = build(
            c,
            auth,
            who,
            store,
            lane="all" if (has_rules and engine is not None) else lane,
            refresh=refresh,
            prefetched_mail=mail,
        )
        if rewrite_page and engine is not None and not (has_rules and cursor):
            page_rows, shown_rows, page_reset = _page_rows(built, section, cursor, size, lane)
            pre_cands, pre_cards = _select_rewrite_candidates(c, shown_rows)
            cand_by_ref = {cand.item_ref: cand for cand in pre_cands}
        else:
            pre_cards = []
        asked = (
            wanted(c, built, include_clarity=rewrite_on, rules_chars=len(json.dumps(rules["rules"])))
            if (has_rules and engine is not None)
            else []
        )
        if not has_rules and rewrite_page and engine is not None and pre_cards:
            asked_clarity = [
                inbox_cache.Wanted(
                    cd["item_ref"],
                    False,
                    score_input(cd, set(), include_clarity=True),
                    item_version=cand.item_version,
                    cache_version=rank_version(cd),
                )
                for cand, cd in zip(pre_cands, pre_cards, strict=True)
            ]
        if not asked and not asked_clarity:
            if has_rules:
                apply(
                    built,
                    inbox_cache.rank(store, me, rules["rules"], [], engine, c=c, include_clarity=rewrite_on),
                )
            if summarize_page:
                rows, final_shown, reset = _page_rows(built, section, cursor, size, lane)
                built.rewrites = _summaries(store, c, auth, who, me, rewrite_cfg, final_shown, ask=True, vault=vault)
                shown = _render_page(c, built, rows, final_shown, reset)
            elif not has_rules and rewrite_page and engine is not None:
                shown = _render_page(c, built, page_rows, shown_rows, page_reset)
            else:
                shown = page(c, built, section, cursor, size, lane)
    # The quiet agent threads this read left out are marked Done now, outside the read (inbox_tidy).
    inbox_tidy.mark_quiet(store, auth, who, me, built.quiet)
    if asked:
        # Outside the read: the wait for Decide's answers holds no connection.
        check = still_asked(store, auth, who, me)
        clear = auto_clear(store, auth, who, me, built)
        protected_refs = _protected(built, built.pairs)
        rewrite_budget = inbox_rewrite.ReadBudget(inbox_rewrite.MAX_ITEMS_PER_READ)

        def on_verdict(key: inbox_cache.Key, verdict: inbox_cache.Verdict, asked_ver: str) -> None:
            clear(key, verdict, asked_ver)
            if (
                rewrite_page
                and (verdict.hide < rank_.HIDE_AT or key[3] in protected_refs)
                and (cand := cand_by_ref.get(key[3])) is not None
            ):
                inbox_rewrite.trigger_one(
                    store, auth, who, me, rewrite_cfg, cand, verdict.clarity, vault=vault, budget=rewrite_budget
                )

        with flight.part("decide_wait"):
            ranking = inbox_cache.rank(
                store,
                me,
                rules["rules"],
                asked,
                engine,
                check=check,
                on_verdict=on_verdict,
                include_clarity=rewrite_on,
            )
        apply(built, ranking)
        fold(store, auth, who, me, built, engine)
        clarity_by_ref = {ref: v.clarity for ref, v in built.verdicts.items()} if rewrite_page else {}
        with store.read_transaction() as c:
            rows, final_shown, reset = _page_rows(built, section, cursor, size, lane)
            if summarize_page:
                built.rewrites = _summaries(store, c, auth, who, me, rewrite_cfg, final_shown, ask=True, vault=vault)
            elif rewrite_page and clarity_by_ref:
                page_cands, _ = _select_rewrite_candidates(
                    c, final_shown, clarity_by_ref=clarity_by_ref, reuse=cand_by_ref
                )
                built.rewrites = inbox_rewrite.attach_and_schedule(
                    store,
                    c,
                    auth,
                    who,
                    me,
                    rewrite_cfg,
                    page_cands,
                    clarity_by_ref,
                    ask=True,
                    vault=vault,
                    budget=rewrite_budget,
                )
            shown = _render_page(c, built, rows, final_shown, reset)
    elif asked_clarity:
        # Opt-in rewrites with empty rules: ask Decide for clarity asynchronously (wait=0) without altering ranking,
        # hiding, folds, auto-clear, or counts.
        check = still_asked(store, auth, who, me)
        rewrite_budget = inbox_rewrite.ReadBudget(inbox_rewrite.MAX_ITEMS_PER_READ)

        def on_clarity(key: inbox_cache.Key, verdict: inbox_cache.Verdict, _asked_ver: str) -> None:
            if (cand := cand_by_ref.get(key[3])) is not None:
                inbox_rewrite.trigger_one(
                    store, auth, who, me, rewrite_cfg, cand, verdict.clarity, vault=vault, budget=rewrite_budget
                )

        clarity_ranking = inbox_cache.rank(
            store,
            me,
            "",
            asked_clarity,
            engine,
            wait=0.0,
            check=check,
            on_verdict=on_clarity,
            allow_empty_rules=True,
            include_clarity=True,
        )
        clarity_by_ref = {ref: v.clarity for ref, v in clarity_ranking.verdicts.items()}
        with store.read_transaction() as c:
            if clarity_by_ref:
                eligible_cands = [
                    cand for cand in pre_cands if clarity_by_ref.get(cand.item_ref) in inbox_rewrite.CLARITY_ELIGIBLE
                ]
                built.rewrites = inbox_rewrite.attach_and_schedule(
                    store,
                    c,
                    auth,
                    who,
                    me,
                    rewrite_cfg,
                    eligible_cands,
                    clarity_by_ref,
                    ask=True,
                    vault=vault,
                    budget=rewrite_budget,
                )
            shown = _render_page(c, built, page_rows, shown_rows, page_reset)
    return _answer(store, who, built, shown, section, lane, rules)


def _quick(
    store: Any, auth: Any, who: Any, me: str, lane: str, section: str, size: int, *, vault: Any = None
) -> dict[str, Any]:
    """The first page of a quick read, for the Inbox to draw while the full read runs: the Tasks lane and the mail
    read lately, ordered and hidden by the answers Decide already gave for each item as it is now (the full read's own
    keys, asking nothing, waiting on nothing). An item an answer kept would fold under another is left to the full
    read, which knows whether that card still shows. No Threads lane (its walk is most of a full read's time) and no
    Google call, so it may list fewer items than the full read and its `counts` count only what it read. Always
    `quick`, with no `next_cursor`."""
    from . import channel_hooks

    prefetched = _prefetch_mail(store, who, me, lane=lane, warm_only=True)
    with store.read_transaction() as c:
        rules = rules_of(c, me)
        has_rules = bool(rules["rules"].strip())
        rewrite_cfg = rules["rewrite"]
        rewrite_on = bool(rewrite_cfg["enabled"])
        rewrite_page, summarize_page = _rewrite_modes(rewrite_cfg, section, lane)
        engine = inbox_cache.engine_for(store, c, me) if (has_rules or rewrite_page) else None
        mail = channel_hooks.mail().inbox_mail_finish(c, *prefetched) if prefetched is not None else None
        built = build(c, auth, who, store, lane=lane, prefetched_mail=mail, threads=False)
        if has_rules:
            asked = (
                wanted(c, built, include_clarity=rewrite_on, rules_chars=len(json.dumps(rules["rules"])))
                if engine is not None
                else []
            )
            apply(
                built,
                inbox_cache.rank(store, me, rules["rules"], asked, engine, ask=False, c=c, include_clarity=rewrite_on),
            )
            clarity_by_ref = {ref: v.clarity for ref, v in built.verdicts.items()} if rewrite_page else {}
            if engine is not None:
                versions = {ref: str(cd.get("item_version") or "") for ref, cd in built.by_ref.items()}
                at = inbox_folds.threshold()
                kept = _protected(built, built.pairs)
                folding = {
                    ref
                    for ref, f in inbox_folds.cached(me, versions).items()
                    if f.into and f.p >= at and ref not in kept
                }
                if folding:
                    built.ranked = [(cd, r) for cd, r in built.ranked if cd["item_ref"] not in folding]
            rows, shown_rows, reset = _page_rows(built, section, None, size, lane)
            if rewrite_page and clarity_by_ref:
                page_cands, _ = _select_rewrite_candidates(c, shown_rows, clarity_by_ref=clarity_by_ref)
                built.rewrites = inbox_rewrite.attach_and_schedule(
                    store, c, auth, who, me, rewrite_cfg, page_cands, clarity_by_ref, ask=False, vault=vault
                )
        else:
            rows, shown_rows, reset = _page_rows(built, section, None, size, lane)
            if rewrite_page and engine is not None:
                page_cands, page_cards = _select_rewrite_candidates(c, shown_rows)
                if page_cards:
                    asked_clarity = [
                        inbox_cache.Wanted(
                            cd["item_ref"],
                            False,
                            score_input(cd, set(), include_clarity=True),
                            item_version=cand.item_version,
                        )
                        for cand, cd in zip(page_cands, page_cards, strict=True)
                    ]
                    cached = inbox_cache.rank(
                        store,
                        me,
                        "",
                        asked_clarity,
                        engine,
                        ask=False,
                        c=c,
                        allow_empty_rules=True,
                        include_clarity=True,
                    )
                    clarity_by_ref = {ref: v.clarity for ref, v in cached.verdicts.items()}
                    if clarity_by_ref:
                        eligible_cands = [
                            cand
                            for cand in page_cands
                            if clarity_by_ref.get(cand.item_ref) in inbox_rewrite.CLARITY_ELIGIBLE
                        ]
                        built.rewrites = inbox_rewrite.attach_and_schedule(
                            store,
                            c,
                            auth,
                            who,
                            me,
                            rewrite_cfg,
                            eligible_cands,
                            clarity_by_ref,
                            ask=False,
                            vault=vault,
                        )
        if summarize_page:
            built.rewrites = _summaries(store, c, auth, who, me, rewrite_cfg, shown_rows, ask=False, vault=vault)
        shown = _render_page(c, built, rows, shown_rows, reset)
    built.partial = True
    return {**_answer(store, who, built, {**shown, "next_cursor": None}, section, lane, rules), "quick": True}


def _answer(
    store: Any, who: Any, built: Built, shown: dict[str, Any], section: str, lane: str, rules: dict[str, Any]
) -> dict[str, Any]:
    """A read's answer: the page `shown`, with the read's counts, lanes' states and the person's rules."""
    from . import channel_hooks

    # Guard S1 (fail-closed): taint once per distinct shown non-shared mailbox (own personal OR delegated personal).
    if not store.settings.demo:
        tainted_addrs = {
            str(it.get("mailbox") or "").strip().lower() for it in shown["items"] if it["lane"] == "mail"
        } & built.personal_mailboxes
        for addr in sorted(tainted_addrs):
            channel_hooks.mail().taint_personal_read(store, who, addr)
    return {
        **shown,
        "section": section,
        "lane": lane,
        "counts": counts(built, lane),
        "mail_status": built.mail_status,
        "partial_coverage": built.partial,
        "ranked_by": built.ranked_by,
        "scoring": built.scoring,
        "quick": False,
        "rules": rules["rules"],
        "previous_rules": rules["previous_rules"],
        "can_revert": rules["previous_rules"] is not None,
    }


_COUNT_TTL = 30.0
_COUNT_MAX = 256
_COUNT_LOCK = threading.Lock()
_COUNT_CACHE: "OrderedDict[tuple[Any, ...], tuple[float, dict[str, Any]]]" = OrderedDict()


class _CountFlight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.answer: dict[str, Any] | None = None
        self.error: BaseException | None = None


_COUNT_INFLIGHT: dict[tuple[Any, ...], _CountFlight] = {}


def _build_count(
    c: Any, auth: Any, who: Any, store: Any, me: str, rules: str, engine: Any, mail: Any, rewrite_on: bool
) -> Built:
    """The person's Inbox as a count reads it; with rules, placed by the verdicts kept in inbox_cache, asking nothing.

    When a message came since a read wanted an answered item, the answers are matched by Decide's input, as the list
    does (its version alone cannot tell whether that input changed). A mail card always holds that input; a thread's
    only when read whole, so the thread cards are when one moved on. One the list no longer wants (out of its top, or
    now hidden as the person's own) is forgotten, as the list applies it no answer, so the next count does not match
    it again."""
    threads: set[str] = set()

    def need_cards(versions: dict[str, str]) -> bool:
        threads.update(inbox_cache.CACHE.moved(me, rules, versions))
        return bool(threads)

    on = engine is not None
    built = build(c, auth, who, store, count_only=True, prefetched_mail=mail, need_cards=need_cards if on else None)
    if not on:
        return built
    versions = {ref: str(cd.get("item_version") or "") for ref, cd in built.by_ref.items()}
    rv = rank_versions(built)
    moved = inbox_cache.CACHE.moved(me, rules, rv)
    if moved:
        asked = wanted(c, built, include_clarity=rewrite_on, rules_chars=len(json.dumps(rules)))[: inbox_cache.TOP]
        whole = threads | {ref for ref in moved if built.by_ref[ref]["lane"] == "mail"}
        inbox_cache.want(me, rules, [w for w in asked if w.item_ref in whole], include_clarity=rewrite_on)
        inbox_cache.CACHE.forget(me, moved - {w.item_ref for w in asked})
    apply(built, inbox_cache.rank_cached(me, rules, rv, engine))
    _fold(built, inbox_folds.cached(me, versions))
    return built


def _count_cache_key(
    c: Any,
    who: Any,
    store: Any,
    me: str,
    rules: str,
    has_engine: bool,
    *,
    rewrite_on: bool = False,
    prefetched_mail: dict[str, Any] | None = None,
) -> tuple[Any, ...] | None:
    from . import channel_hooks, inbox_pass, needs_cache, needs_share, visibility

    at = needs_share.mark(c)
    if at is None:
        return None
    held = inbox_marks.marks(c, me)
    now = H.now()
    marks_sig = tuple(
        (
            ref,
            row.get("state"),
            row.get("until"),
            # A thread's or mail's snooze ends with no write to move the mark (next_end covers only asks).
            str(row.get("until") or "") > now,
            row.get("at_version"),
            bool(row.get("pinned")),
            row.get("kept_version"),
        )
        for ref, row in sorted(held.items())
    )
    holds_row = c.execute(
        "SELECT COUNT(*) || ':' || IFNULL(MAX(rowid), 0) || ':' || SUM(state='held') FROM org_rule_holds"
    ).fetchone()
    modes = sources_of(c, me)
    mail = (
        prefetched_mail
        if prefetched_mail is not None
        else channel_hooks.mail().inbox_mail(c, who, demo=bool(store.settings.demo), refresh=False, modes=modes)
    )
    mail_sig = (
        str(mail.get("status") or "unavailable"),
        tuple(
            (str(t.get("item_ref") or ""), str(t.get("item_version") or ""), bool(t.get("needs_owner")))
            for t in (mail.get("threads") or ())
        ),
    )
    return (
        c.store_token,
        getattr(c, "pool_file", None),
        needs_cache.viewer(who),
        at,
        visibility.acl_epoch(c),
        marks_sig,
        inbox_pass.links_signature(c, me),
        inbox_marks.next_end(c, who),
        holds_row[0] if holds_row else "",
        inbox_cache.digest(rules) if rules.strip() else "",
        has_engine,
        rewrite_on if has_engine else False,
        inbox_cache.CACHE.version if has_engine else 0,
        inbox_folds.CACHE.version if has_engine else 0,
        tuple(sorted(modes.items())),
        mail_sig,
        COUNT_SHOWN,
    )


@router.get(
    "/api/v2/inbox/count",
    **api_v2(
        "Inbox",
        "getInboxCount",
        "How many items each section of your Inbox holds, at most 99 each (`capped`: more than 99 in the main list, or more may wait)",
        answers.InboxCount,
    ),
)
def get_inbox_count(request: Request, deps: Injected) -> dict[str, Any]:
    from . import channel_hooks

    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)
    prefetched = _count_mail(store, who, me)
    while True:
        wait_on: _CountFlight | None = None
        leader_flight: _CountFlight | None = None
        key: tuple[Any, ...] | None = None
        with store.read_transaction() as c:
            saved = rules_of(c, me)
            rules = saved["rules"]
            rewrite_on = bool(saved["rewrite"]["enabled"])
            engine = inbox_cache.engine_for(store, c, me) if rules.strip() else None
            mail = channel_hooks.mail().inbox_mail_finish(c, *prefetched) if prefetched is not None else None
            key = _count_cache_key(
                c, who, store, me, rules, engine is not None, rewrite_on=rewrite_on, prefetched_mail=mail
            )
            now = time.monotonic()
            if key is not None:
                with _COUNT_LOCK:
                    for old in [k for k, (began, _) in _COUNT_CACHE.items() if now - began >= _COUNT_TTL]:
                        del _COUNT_CACHE[old]
                    hit = _COUNT_CACHE.get(key)
                    if hit is not None:
                        _COUNT_CACHE.move_to_end(key)
                        return {**hit[1], "lanes": dict(hit[1]["lanes"])}
                    existing = _COUNT_INFLIGHT.get(key)
                    if existing is not None:
                        wait_on = existing
                    else:
                        leader_flight = _CountFlight()
                        _COUNT_INFLIGHT[key] = leader_flight
            if wait_on is None:
                try:
                    built = _build_count(c, auth, who, store, me, rules, engine, mail, rewrite_on)
                    answer: dict[str, Any] = {**counts(built), "mail_status": built.mail_status}
                    if key is not None and leader_flight is not None:
                        cached = {**answer, "lanes": dict(cast(dict[str, Any], answer["lanes"]))}
                        with _COUNT_LOCK:
                            _COUNT_CACHE[key] = (time.monotonic(), cached)
                            _COUNT_CACHE.move_to_end(key)
                            while len(_COUNT_CACHE) > _COUNT_MAX:
                                _COUNT_CACHE.popitem(last=False)
                        leader_flight.answer = cached
                    return answer
                except BaseException as exc:
                    if leader_flight is not None:
                        leader_flight.error = exc
                    raise
                finally:
                    # Whatever happened, those waiting are let go and the next caller builds anew.
                    if key is not None and leader_flight is not None:
                        with _COUNT_LOCK:
                            if _COUNT_INFLIGHT.get(key) is leader_flight:
                                del _COUNT_INFLIGHT[key]
                        leader_flight.done.set()
        # Wait outside read_transaction so followers hold no SQLite snapshot while coalescing on the leader's build.
        wait_on.done.wait()
        if wait_on.answer is not None:
            return {**wait_on.answer, "lanes": dict(wait_on.answer["lanes"])}
        if wait_on.error is not None:
            raise wait_on.error


def _hiding(store: Any, c: Any, person: str, rules: str) -> dict[str, Any]:
    """{hiding, hiding_off, hiding_resumes_at}: whether the rules can hide new items now, else the known reason why not.
    `no_rules`; `cap` (the month's Decide spend); `limit` (the person's own hour or day of decide.rank, read without
    taking a call; answers already kept still apply) with when it resumes; `off` (no Decide provider set up);
    `unavailable` for anything else (a demo or rehearsal)."""
    from . import judge, limits

    def off(why: str, resumes: str | None = None) -> dict[str, Any]:
        return {"hiding": False, "hiding_off": why, "hiding_resumes_at": resumes}

    if not rules.strip():
        return off("no_rules")
    if inbox_cache.engine_for(store, c, person) is None:
        if judge.over_spend_cap(c, store.settings):
            return off("cap")
        # No provider can ask at all (none set up, or a saved Gateway key missing): Decide is off (config.py).
        if not judge.live(judge.primary_engine(store.settings, store), c, store.settings):
            return off("off")
        return off("unavailable")
    full = limits.over(c, inbox_cache.scope_of(person), judge.DECIDE_RANK, at=limits.clock_ms())
    if full:
        return off("limit", limits.iso(max(o.readmit_at for o in full)))
    return {"hiding": True, "hiding_off": None, "hiding_resumes_at": None}


@router.get(
    "/api/v2/inbox/rules",
    **api_v2(
        "Inbox",
        "getInboxRules",
        "Your Inbox Rules alone, without reading the Inbox: the text, the text the last save replaced "
        "(`previous_rules`, what Revert or undo saves again), `hiding` and, when it is false, `hiding_off`: no_rules, off "
        "(no Decide provider), cap (the month's Decide spend), limit (your hour or day of Inbox Decide calls, until "
        "`hiding_resumes_at`) or unavailable. `rewrite_unset` is true only until you first save a `rewrite` setting, "
        "off included. Only you, or your own Assistant",
        answers.InboxRules,
    ),
)
def get_inbox_rules(request: Request, deps: Injected) -> dict[str, Any]:
    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)
    with store.read_transaction() as c:
        found = rules_of(c, me)
        hiding = _hiding(store, c, me, found["rules"])
        rewrite_models = inbox_rewrite.models_for(c, auth, who, store.settings)
        rewrite_pools = inbox_rewrite.pools_for(c, auth, who, store.settings)
        rewrite_status = inbox_rewrite.recent_plan_status(store, c, me, found["rewrite"])
    out: dict[str, Any] = {
        "rules": found["rules"],
        "previous_rules": found["previous_rules"],
        "can_revert": found["previous_rules"] is not None,
        **hiding,
        "rewrite": found["rewrite"],
        "rewrite_models": rewrite_models,
        "rewrite_pools": rewrite_pools,
    }
    if found["rewrite_unset"]:
        out["rewrite_unset"] = True
    if rewrite_status is not None:
        out["rewrite_status"] = rewrite_status
    return out


class InboxRewritePatch(Contract):
    enabled: bool | None = None
    model: str | None = Field(default=None, max_length=120)
    pool: str | None = Field(default=None, max_length=120)
    # While enabled: true summarizes every eligible item, false only the unclear ones. Omitted keeps the saved mode.
    summarize_all: bool | None = None


class InboxRewriteExpected(Contract):
    enabled: bool
    model: str = Field(max_length=120)
    pool: str = Field(max_length=120)
    # Omitted means false, so a client that does not know Summarize all conflicts instead of saving over it.
    summarize_all: bool | None = None


class InboxRulesBody(Contract):
    rules: str | None = Field(default=None, max_length=RULES_MAX)
    # `rules_revision` of the rules this text replaces: other rules saved since refuse it, so a save written from an
    # older read (an Assistant card confirmed later, backend/assistant.py) never overwrites them.
    expected_revision: str | None = Field(default=None, max_length=64)
    rewrite: InboxRewritePatch | None = None
    # Full `{enabled, model, pool, summarize_all?}` rewrite config this edit began from: if another session changed
    # rewrite settings since, the write is refused with 409 `revision` so stale edits never re-enable or override a
    # provider or mode.
    expected_rewrite: InboxRewriteExpected | None = None
    # The `rewrite_unset` this edit began from (absent there is false). A first explicit Off equals the default config,
    # so `expected_rewrite` alone cannot tell that another session has since made that choice.
    expected_rewrite_unset: bool | None = None


def rules_revision(text: str) -> str:
    return digest(text or "")


def _stored_rewrite(cfg: dict[str, Any]) -> dict[str, Any]:
    """Persist `server-env` with a direct (non-Tico) model under legacy `default` so a rollback to an older build still
    routes server API keys while `inbox_rewrite.normalize_config` restores `server-env`. Never rewrites Tico models."""
    model = str(cfg.get("model") or "").strip()
    if cfg.get("pool") == inbox_rewrite.ENV_POOL and model and not gateway_connection.is_tico(model):
        return {**cfg, "pool": inbox_rewrite.DEFAULT_POOL}
    return cfg


@router.put(
    "/api/v2/inbox/rules",
    **api_v2(
        "Inbox",
        "setInboxRules",
        "Save your Inbox Rules and/or opt-in ask rewrite settings (`rewrite`). Partial updates preserve omitted "
        "`rules` text or omitted `rewrite` fields. With `rewrite.enabled`, `rewrite.summarize_all` true summarizes "
        "every eligible item and false only the unclear ones; `enabled` false is off and keeps the mode. The text "
        "replaced by a rules update is kept (`previous_rules`), so Revert is saving it again; `changed` is false when "
        "neither text nor rewrite settings changed (a first `rewrite` choice is a change, off included); `hiding`, "
        "`hiding_off`, `rewrite`, `rewrite_unset`, `rewrite_models` and `rewrite_pools` as getInboxRules",
        answers.InboxRulesSaved,
    ),
)
def put_inbox_rules(request: Request, body: InboxRulesBody, deps: Injected) -> dict[str, Any]:
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)
    if body.rules is None and body.rewrite is None:
        raise Problem("rules", "Provide rules or rewrite settings", 422)

    def run(c: Any) -> dict[str, Any]:
        cur = rules_of(c, me)
        before_text = cur["rules"]
        before_prev = cur["previous_rules"]
        before_rewrite = cur["rewrite"]
        if body.expected_revision is not None and body.expected_revision != rules_revision(before_text):
            raise Problem("revision", "Your Inbox Rules changed since this was written: read them again", 409)
        rewrite_stale = body.expected_rewrite_unset is not None and body.expected_rewrite_unset != cur["rewrite_unset"]
        if body.expected_rewrite is not None:
            exp_model = (
                str(gateway_tiers.new_id(body.expected_rewrite.model.strip()))
                if body.expected_rewrite.model.strip()
                else ""
            )
            exp_pool = body.expected_rewrite.pool.strip()
            rewrite_stale = (
                rewrite_stale
                or body.expected_rewrite.enabled != before_rewrite["enabled"]
                or exp_model != before_rewrite["model"]
                or exp_pool != before_rewrite["pool"]
                or bool(body.expected_rewrite.summarize_all) != bool(before_rewrite.get("summarize_all"))
            )
        if rewrite_stale:
            raise Problem(
                "revision",
                "Your LLM rewrite settings changed in another session: reopen Inbox rules and try again",
                409,
            )
        next_text = before_text if body.rules is None else body.rules.strip()
        text_changed = body.rules is not None and next_text != before_text
        if body.rewrite is None:
            next_rewrite = dict(before_rewrite)
        else:
            next_enabled = before_rewrite["enabled"] if body.rewrite.enabled is None else bool(body.rewrite.enabled)
            asked_all = body.rewrite.summarize_all
            next_all = bool(before_rewrite.get("summarize_all")) if asked_all is None else asked_all
            raw_model = before_rewrite["model"] if body.rewrite.model is None else body.rewrite.model
            raw_pool = before_rewrite["pool"] if body.rewrite.pool is None else body.rewrite.pool
            norm_model = str(gateway_tiers.new_id(raw_model.strip())) if raw_model.strip() else ""
            norm_pool = raw_pool.strip() or inbox_rewrite.DEFAULT_POOL
            target_changed = (body.rewrite.model is not None and norm_model != before_rewrite["model"]) or (
                body.rewrite.pool is not None and norm_pool != before_rewrite["pool"]
            )
            reset_default = (
                not next_enabled
                and norm_pool == inbox_rewrite.DEFAULT_POOL
                and norm_model == inbox_rewrite.DEFAULT_MODEL
            )
            if next_enabled or (target_changed and not reset_default):
                norm_pool, norm_model = inbox_rewrite.validate_choice(
                    c, auth, who, deps.store.settings, raw_pool, raw_model
                )
            else:
                norm_model = norm_model or inbox_rewrite.DEFAULT_MODEL
            if next_enabled and not next_all:
                # Only the unclear mode reads Decide's clarity; Summarize all runs on the chosen model alone.
                from . import judge

                if not judge.live(judge.primary_engine(deps.store.settings, deps.store), c, deps.store.settings):
                    raise Problem(
                        "rewrite",
                        "Summarizing only unclear items requires Decide to be configured "
                        "(connect Tico AI Gateway, or set a TypeSafe key or TICO_DECIDE_PROVIDER)",
                        422,
                    )
            next_rewrite = {"enabled": next_enabled, "model": norm_model, "pool": norm_pool}
            if next_all:
                next_rewrite["summarize_all"] = True
        # Choosing the default (off) for the first time is still a choice to keep; a patch that names no field is not.
        chose_rewrite = body.rewrite is not None and bool(body.rewrite.model_dump(exclude_none=True))
        still_unset = cur["rewrite_unset"] and not chose_rewrite
        rewrite_changed = next_rewrite != before_rewrite or (cur["rewrite_unset"] and chose_rewrite)
        changed = text_changed or rewrite_changed
        next_prev = before_text if text_changed else before_prev
        hiding = _hiding(deps.store, c, me, next_text)
        if changed:
            stored: dict[str, Any] = {"text": next_text, "previous": next_prev}
            if not still_unset:
                stored["rewrite"] = _stored_rewrite(next_rewrite)
            c.execute(
                "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (me, RULES_PREF, json.dumps(stored), H.now()),
            )
            if text_changed:
                # The rules are the person's own words: the company's audit (events, read by its owner) says only
                # that they changed, never what they say.
                H.event(c, inbox_marks.by_of(who), "inbox.rules", me, {"changed": True, "length": len(next_text)})
                inbox_cache.forget_rules(c, me, next_text)
            if rewrite_changed:
                H.event(
                    c,
                    inbox_marks.by_of(who),
                    "inbox.rewrite_settings",
                    me,
                    {
                        "enabled": next_rewrite["enabled"],
                        "model": next_rewrite["model"],
                        "pool": next_rewrite["pool"],
                        "summarize_all": bool(next_rewrite.get("summarize_all")),
                    },
                )
                inbox_rewrite.forget_viewer(deps.store, me, c=c)
        out: dict[str, Any] = {
            "rules": next_text,
            "previous_rules": next_prev,
            "can_revert": next_prev is not None,
            "changed": changed,
            **hiding,
            "rewrite": next_rewrite,
            "rewrite_models": inbox_rewrite.models_for(c, auth, who, deps.store.settings),
            "rewrite_pools": inbox_rewrite.pools_for(c, auth, who, deps.store.settings),
        }
        if still_unset:
            out["rewrite_unset"] = True
        return out

    return deps.mutate(request, body, run)


@router.get(
    "/api/v2/inbox/sources",
    **api_v2(
        "Inbox",
        "getInboxSources",
        "External feeds and channels that can land in your Inbox, each with its provider, display name, allowed modes "
        "and current mode (`all`, `mentions`, or `off`). Native Tico tasks, threads and direct messages always appear",
        answers.InboxSources,
    ),
)
def get_inbox_sources(request: Request, deps: Injected) -> dict[str, Any]:
    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)
    with store.read_transaction() as c:
        return _sources_view(c, auth, who, me)


class InboxSourcesBody(Contract):
    modes: dict[str, answers.InboxSourceMode] = Field(default_factory=dict)


@router.put(
    "/api/v2/inbox/sources",
    **api_v2(
        "Inbox",
        "setInboxSources",
        "Update which external feeds and channels land in your Inbox: pass `modes` (`{source_id: 'all'|'mentions'|'off'}`) "
        "to merge into your saved Inbox source settings. Unknown source ids or unsupported modes are refused (422)",
        answers.InboxSources,
    ),
)
def put_inbox_sources(request: Request, body: InboxSourcesBody, deps: Injected) -> dict[str, Any]:
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)

    def run(c: Any) -> dict[str, Any]:
        from . import channel_hooks

        cur = sources_of(c, me)
        providers = channel_hooks.inbox_sources()
        live = _sources_list(c, auth, who, cur)
        by_id = {s["id"]: s for s in live}
        # Preserve saved modes for temporarily suspended thread-backed sources so an unrelated save doesn't wipe them.
        keep_ids = set(by_id)
        stale_candidates = [k for k in cur if k not in by_id and ":" in k]
        if stale_candidates:
            rids = [k.partition(":")[2] for k in stale_candidates if not k.startswith("pipeline:")]
            if rids:
                for provider in providers:
                    if provider.provider != "pipeline":
                        keep_ids.update(provider.thread_roots(c, rids).values())
        merged = {k: v for k, v in cur.items() if k in keep_ids}
        for sid, mode in body.modes.items():
            key = str(sid or "").strip()
            src = by_id.get(key)
            if src is None:
                raise Problem("source", f"Unknown Inbox source: {key}", 422)
            if mode not in src["modes"]:
                raise Problem("mode", f"{src['name']} does not support mode '{mode}'", 422)
            merged[key] = mode
        for provider in providers:
            if provider.max_enabled is not None:
                enabled_count = sum(
                    1 for s in live if s["provider"] == provider.provider and merged.get(s["id"], s["mode"]) != "off"
                )
                if enabled_count > provider.max_enabled:
                    raise Problem(
                        "limit",
                        f"At most {provider.max_enabled} {provider.label.lower()} sources can feed your Inbox at once",
                        422,
                    )
        # Setting a thread-backed source (such as a linked Slack channel) to `all` subscribes the person to that thread
        # at `live` when not already following, so non-mention messages enter their Inbox walk.
        follow_tids = []
        for sid, mode in body.modes.items():
            key = str(sid or "").strip()
            if mode == "all" and ":" in key and not key.startswith("pipeline:"):
                tid = key.partition(":")[2]
                if any(p.provider != "pipeline" and tid in p.thread_roots(c, [tid]) for p in providers):
                    follow_tids.append(tid)
        if follow_tids:
            from . import threads as T

            v = T.viewer(auth, who)
            for tid in follow_tids:
                row = c.execute(
                    "SELECT following, notify FROM thread_followers WHERE thread_id=? AND actor=?",
                    (tid, v.actor),
                ).fetchone()
                if not row or not row["following"] or row["notify"] != "live":
                    T.follow(c, v, tid, notify="live")
        value = json.dumps({"modes": merged})
        c.execute(
            "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (me, SOURCES_PREF, value, H.now()),
        )
        H.event(c, inbox_marks.by_of(who), "inbox.sources", me, {"count": len(merged)})
        return {"sources": _sources_list(c, auth, who, merged)}

    return deps.mutate(request, body, run)
