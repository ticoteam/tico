# pyright: strict
"""Read-only Monitor for owners and admins: people's queries, issues, refusals, and run traces.

Every primary table (messages, jobs, attempts, attempt_inputs, refusals, events, conversations, bots, humans) is read
through the caller's own `sql.connect` visibility views so private DMs, Home threads, and non-owner Admin refusals keep
their exact access boundaries. Auxiliary rows (`message_deliveries`, `feedbacks`, `attempt_diagnostics`) are looked up
only for already-authorized message and attempt ids.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Literal, cast

from fastapi import Request

from . import api_routing
from . import hubdb as _hubdb
from . import execution_retry_facts, org_rule_check, queue_refusals, run_diagnostics, sql, threads
from .api_answers.monitor import (
    MonitorActivityDetail,
    MonitorActivityItem,
    MonitorActivityPage,
    MonitorBotOption,
    MonitorCounts,
    MonitorPeopleResponse,
    MonitorPersonRow,
    MonitorRefusalRow,
    MonitorRefusalsResponse,
    MonitorStatus,
    MonitorTraceStep,
)
from .api_contract import api_v2, error
from .deps import Injected
from .store import Problem

H: Any = _hubdb

RangeKey = Literal["24h", "7d", "30d"]
FilterKey = Literal["all", "issues", "refusals"]

RANGES: dict[RangeKey, int] = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}
LIMIT = 50
MAX_LIMIT = 100
SCAN_CAP = 2500
LIST_BYTES = 256 * 1024
QUERY_CLIP = 280
DETAIL_TEXT_CLIP = 8000
ERROR_CLIP = 240
RETRY_WINDOW_S = 120
STUCK_WINDOW = timedelta(hours=1)

FAILED_STATES = frozenset({"failed", "interrupted", "expired"})
FAILED_EXITS = frozenset({"failed", "interrupted", "expired", "error"})
LIVE_STATES = frozenset({"leased", "running"})

SOFT_REFUSAL_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "soft:false_no_access",
        "Claimed no access to a tool or system",
        re.compile(
            r"\b(?:don['’]?t|do not|doesn['’]?t|does not)\s+have\s+access\s+to\b[^.!?\n]{0,60}"
            r"|\bcannot\s+access\b[^.!?\n]{0,60}"
            r"|\bno\s+access\s+to\b[^.!?\n]{0,60}",
            re.IGNORECASE,
        ),
    ),
    (
        "soft:capability_refusal",
        "Declined an action instead of handling or escalating it",
        re.compile(
            r"\bas\s+an\s+ai\b[^.!?\n]{0,60}"
            r"|\bi\s+(?:can['’]?t|cannot|am\s+(?:not\s+able|unable)\s+to)\s+"
            r"(?:send|access|open|read|write|check|pull|fetch|run|execute|connect|view|modify|update|delete|create)\b"
            r"[^.!?\n]{0,60}",
            re.IGNORECASE,
        ),
    ),
)

RETRY_CUE = re.compile(
    r"^\s*(?:no[,.]?\s+(?:i\s+meant|not\s+that|that['’]?s)|try\s+again\b|you\s+already\s+have\b|actually[,.]?\s+i\s+meant\b)",
    re.IGNORECASE,
)

STATUS_LABELS: dict[MonitorStatus, str] = {
    "ok": "OK",
    "soft_refusal": "Soft Refusal",
    "hard_refusal": "Hard Refusal",
    "queue_refused": "Queue Refused",
    "tool_error": "Tool Error",
    "failed": "Failed",
    "silent": "Silent Run",
    "user_retry": "User Retry",
    "running": "Running",
    "queued": "Queued",
}

ISSUE_STATUSES = frozenset(
    {"soft_refusal", "hard_refusal", "queue_refused", "tool_error", "failed", "silent", "user_retry"}
)
REFUSAL_STATUSES = frozenset({"soft_refusal", "hard_refusal", "queue_refused"})

_MONITOR_TABLES = (
    "SELECT id FROM messages WHERE 0; "
    "SELECT id FROM jobs WHERE 0; "
    "SELECT id FROM attempts WHERE 0; "
    "SELECT attempt_id FROM attempt_inputs WHERE 0; "
    "SELECT id FROM refusals WHERE 0; "
    "SELECT id FROM events WHERE 0; "
    "SELECT id FROM conversations WHERE 0; "
    "SELECT id FROM bots WHERE 0; "
    "SELECT id FROM humans WHERE 0;"
)

router = api_routing.router()


def _require_admin(auth: Any, who: Any) -> None:
    if who.role not in ("owner", "human") or not auth.bot_admin(who):
        raise Problem("forbidden", "The owner and the Admins read Monitor", 403)


def _parse_range(raw: str | None) -> RangeKey:
    if raw == "7d":
        return "7d"
    if raw == "30d":
        return "30d"
    return "24h"


def _parse_filter(raw: str | None) -> FilterKey:
    if raw == "issues":
        return "issues"
    if raw == "refusals":
        return "refusals"
    return "all"


def _parse_cursor(before: str | None) -> tuple[str, str] | None:
    if not before:
        return None
    at, sep, msg_id = before.partition("|")
    if not sep or not at or not msg_id:
        raise Problem("invalid", "before must be <timestamp>|<id>", 422)
    return at, msg_id


def _since_iso(window: RangeKey) -> str:
    return str(H.shift(H.now(), hours=-RANGES[window]))


def _clip(text: Any, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _parse_dt(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def _latency_ms(start: str | None, end: str | None) -> int | None:
    s, e = _parse_dt(start), _parse_dt(end)
    if not s or not e:
        return None
    ms = int((e - s).total_seconds() * 1000)
    return ms if ms >= 0 else None


_SURFACE_VIA: dict[str, str] = {
    "slack": "Slack",
    "email": "Email",
    "mail": "Email",
    "ios": "iOS",
    "mcp": "MCP",
    "cli": "CLI",
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
    "sms": "SMS",
    "voice": "Voice",
}
_BASH_BLOCK_MARKERS = ("<tool_use_error>Blocked:", "Permission to use Bash", "has been denied")


def _channel_label(channel: str | None, refs: Any = None) -> str:
    raw = (channel or "").strip().lower()
    if raw and raw not in ("web", "app", "hub", "internal"):
        if raw in _SURFACE_VIA:
            return _SURFACE_VIA[raw]
        return raw.title()
    via = str(_json_obj(refs).get("via") or "").strip().lower()
    if via in _SURFACE_VIA:
        return _SURFACE_VIA[via]
    return "Web"


_SHELL_TOOLS = frozenset(name.lower() for name in execution_retry_facts.SHELL_CALLS)


def _model_label(model_raw: Any, handed_model: Any = None) -> str:
    """Resolve the model that actually ran for an attempt, never returning a raw task-model decision JSON blob."""
    handed = str(handed_model or "").strip()
    text = str(model_raw or "").strip()
    if text.startswith("{"):
        if handed:
            return handed
        parsed = _json_obj(text)
        ran_model = parsed.get("ran_model")
        if isinstance(ran_model, dict) and ran_model.get("model"):
            return str(ran_model["model"])
        if parsed.get("source") == "task":
            asked = parsed.get("asked")
            if isinstance(asked, dict) and asked.get("model"):
                return str(asked["model"])
        if parsed.get("model"):
            return str(parsed["model"])
        return ""
    return text or handed


def _is_actionable_tool_failure(ft: dict[str, Any], *, replied: bool) -> bool:
    """Distinguish real tool errors from benign recovered shell retries on completed runs that posted a reply."""
    if not replied:
        return True
    name = str(ft.get("tool") or ft.get("name") or "").strip().lower()
    if name not in _SHELL_TOOLS:
        return True
    if ft.get("exit_code") is None:
        return True
    tail = str(ft.get("output_tail") or "")
    return any(marker in tail for marker in _BASH_BLOCK_MARKERS)


def _soft_refusal(reply_text: str) -> tuple[str, str, str] | None:
    if not reply_text:
        return None
    for code, desc, pattern in SOFT_REFUSAL_PATTERNS:
        m = pattern.search(reply_text)
        if m:
            return code, desc, m.group(0).strip()
    return None


def _json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return cast(dict[str, Any], raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _json_list(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        return [x for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def _chunks(values: list[str], size: int = 400) -> list[list[str]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


def _in_query(conn: Any, template: str, ids: list[str], extra: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    uniq = list(dict.fromkeys(v for v in ids if v))
    for part in _chunks(uniq):
        marks = ",".join("?" * len(part))
        out.extend(dict(r) for r in conn.execute(template.format(marks=marks), (*part, *extra)))
    return out


def _open_reader_sql(app: Any, store: Any, auth: Any, c: Any, who: Any) -> tuple[Any, float, float]:
    _, seconds = sql.LIMITS[who.role if who.role in sql.LIMITS else "human"]
    deadline = time.monotonic() + seconds
    conn = sql.connect(
        store.settings.db_path,
        c,
        auth,
        who,
        seconds=seconds,
        statement=_MONITOR_TABLES,
        pool=getattr(app.state, "sql_pool", None),
        pool_age=store.pool_age,
        assistant_bot=store.settings.assistant_bot,
    )
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
    return conn, deadline, seconds


def _may_read_raw_tool(c: Any, who: Any, attempt: dict[str, Any], conv_id: str) -> bool:
    """Match stream_capture.export raw-tool visibility: owner only, never hides_run or audience='entity'."""
    if who.role != "owner":
        return False
    if org_rule_check.hides_run(c, attempt):
        return False
    if conv_id:
        root = threads.root_of(c, conv_id)
        if root and threads.audience_of(root) == "entity":
            return False
    aid = str(attempt.get("id") or "")
    if (
        aid
        and c.execute(
            "SELECT 1 FROM attempt_conversations ac JOIN conversations t ON t.id=ac.conversation_id "
            "JOIN conversations r ON r.id=coalesce(t.root_id,t.id) WHERE ac.attempt_id=? AND r.audience='entity' LIMIT 1",
            (aid,),
        ).fetchone()
    ):
        return False
    return True


def _load_snapshot(
    app: Any,
    store: Any,
    auth: Any,
    c: Any,
    who: Any,
    since: str,
    *,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Read bounded, per-reader authorized records via `sql.connect` and enrich only authorized ids."""
    conn, deadline, seconds = _open_reader_sql(app, store, auth, c, who)
    try:
        if message_id is not None:
            messages = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel, seq, refs "
                    "FROM messages WHERE id=? AND kind IN ('say','steer') AND sender_id LIKE 'human:%' "
                    "AND deleted_at IS NULL",
                    (message_id,),
                )
            ]
        else:
            messages = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, conversation_id, sender_id, recipient_id, kind, body, created_at, channel, seq, refs "
                    "FROM messages WHERE kind IN ('say','steer') AND sender_id LIKE 'human:%' "
                    "AND deleted_at IS NULL AND created_at>=? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (since, SCAN_CAP + 1),
                )
            ]
        capped = len(messages) > SCAN_CAP
        messages = messages[:SCAN_CAP]

        if message_id is not None and not messages:
            return {
                "messages": [],
                "capped": False,
                "refusals_partial": who.role != "owner",
                "humans": {},
                "bots": {},
                "convs": {},
                "deliveries": [],
                "jobs": [],
                "attempt_inputs": [],
                "attempts": {},
                "replies_by_run": {},
                "replies_by_parent": {},
                "refusals": [],
                "queue_events": [],
                "feedbacks_by_subject": {},
                "feedbacks_by_attempt": {},
                "diags_by_attempt": {},
                "raw_tool_allowed": set(),
                "runners": {},
                "live_qref": {},
                "prior_retry_msgs": set(),
            }

        humans = {
            "human:" + str(r["id"]): str(r["name"] or r["email"] or r["id"])
            for r in conn.execute("SELECT id, name, email FROM humans")
        }
        bots = {
            str(r["id"]): str(r["display_name"] or r["slug"] or r["id"])
            for r in conn.execute("SELECT id, slug, display_name FROM bots")
        }

        msg_ids = [str(m["id"]) for m in messages]
        conv_ids = [str(m["conversation_id"]) for m in messages if m.get("conversation_id")]
        convs = {
            str(r["id"]): r
            for r in _in_query(
                conn,
                "SELECT id, root_id, task_id FROM conversations WHERE id IN ({marks})",
                conv_ids,
            )
        }

        # Enrich deliveries ONLY for authorized message_ids (message_deliveries is not a sql.py view).
        deliveries = _in_query(
            c,
            "SELECT id, message_id, recipient, carrier_id, root_id, mode, state, reason, error, created_at, delivered_at "
            "FROM message_deliveries WHERE message_id IN ({marks}) AND recipient LIKE 'bot:%' "
            "AND cause='human' AND state<>'moot' ORDER BY created_at ASC",
            msg_ids,
        )

        # Follow thread_bot_status.py join paths through sql.connect: direct job, carrier job, attempt_inputs, direct attempt.
        job_msg_ids = list(dict.fromkeys(msg_ids + [str(d["carrier_id"]) for d in deliveries if d.get("carrier_id")]))
        jobs = _in_query(
            conn,
            "SELECT id, message_id, bot_id, state, created_at, attempt_id FROM jobs WHERE message_id IN ({marks})",
            job_msg_ids,
        )
        attempt_inputs = _in_query(
            conn,
            "SELECT attempt_id, message_id FROM attempt_inputs WHERE message_id IN ({marks})",
            msg_ids,
        )
        candidate_attempt_ids = [str(j["attempt_id"]) for j in jobs if j.get("attempt_id")] + [
            str(ai["attempt_id"]) for ai in attempt_inputs if ai.get("attempt_id")
        ]
        candidate_job_ids = [str(j["id"]) for j in jobs]

        attempts_by_id: dict[str, dict[str, Any]] = {}
        for row in _in_query(
            conn,
            "SELECT id, job_id, bot_id, runner_id, state, created_at, started_at, finished_at, "
            "result, final_text, model, handed_model, exit, writes, outcome, did_nothing, message_id, task_id "
            "FROM attempts WHERE id IN ({marks})",
            candidate_attempt_ids,
        ):
            attempts_by_id[str(row["id"])] = row
        for row in _in_query(
            conn,
            "SELECT id, job_id, bot_id, runner_id, state, created_at, started_at, finished_at, "
            "result, final_text, model, handed_model, exit, writes, outcome, did_nothing, message_id, task_id "
            "FROM attempts WHERE job_id IN ({marks})",
            candidate_job_ids,
        ):
            attempts_by_id.setdefault(str(row["id"]), row)
        for row in _in_query(
            conn,
            "SELECT id, job_id, bot_id, runner_id, state, created_at, started_at, finished_at, "
            "result, final_text, model, handed_model, exit, writes, outcome, did_nothing, message_id, task_id "
            "FROM attempts WHERE message_id IN ({marks})",
            msg_ids,
        ):
            attempts_by_id.setdefault(str(row["id"]), row)

        attempt_ids = list(attempts_by_id.keys())

        # Look up reply ids on the indexed base table for already-authorized attempt/message ids,
        # then read those ids back through `conn` (`sql.connect`) so per-reader visibility and masking apply.
        run_reply_hits = _in_query(
            c,
            "SELECT id, COALESCE(json_extract(refs,'$.by_run'), json_extract(refs,'$.turn_id')) AS run_id "
            "FROM messages INDEXED BY messages_reply_run "
            "WHERE COALESCE(json_extract(refs,'$.by_run'), json_extract(refs,'$.turn_id')) IN ({marks}) "
            "AND sender_id LIKE 'bot:%' AND deleted_at IS NULL "
            "AND COALESCE(json_extract(refs,'$.by_run'), json_extract(refs,'$.turn_id')) IS NOT NULL",
            attempt_ids,
        )
        parent_reply_hits = _in_query(
            c,
            "SELECT id, in_reply_to FROM messages "
            "WHERE in_reply_to IN ({marks}) AND sender_id LIKE 'bot:%' AND deleted_at IS NULL",
            msg_ids,
        )
        run_by_reply_id = {str(r["id"]): str(r["run_id"]) for r in run_reply_hits if r.get("run_id")}
        candidate_reply_ids = list(
            dict.fromkeys([str(r["id"]) for r in run_reply_hits] + [str(r["id"]) for r in parent_reply_hits])
        )
        visible_replies = _in_query(
            conn,
            "SELECT id, sender_id, body, created_at, in_reply_to FROM messages "
            "WHERE id IN ({marks}) AND deleted_at IS NULL ORDER BY created_at DESC",
            candidate_reply_ids,
        )
        replies_by_run: dict[str, dict[str, Any]] = {}
        replies_by_parent: dict[tuple[str, str], dict[str, Any]] = {}
        for row in visible_replies:
            rid = run_by_reply_id.get(str(row["id"]), "")
            if rid and rid not in replies_by_run:
                replies_by_run[rid] = row
            parent_id = str(row.get("in_reply_to") or "")
            if parent_id:
                replies_by_parent.setdefault((parent_id, str(row.get("sender_id") or "")), row)

        # Refusals and historical queue-refusal events read through sql.connect per-reader views.
        prior_retry_msgs: set[str] = set()
        if message_id is not None:
            m0 = messages[0]
            m0_conv = str(m0.get("conversation_id") or "")
            m0_sender = str(m0.get("sender_id") or "")
            m0_at = str(m0.get("created_at") or "")
            if m0_conv and m0_sender and m0_at and RETRY_CUE.search(str(m0.get("body") or "")):
                win_start = str(H.shift(m0_at, seconds=-RETRY_WINDOW_S))
                prior = conn.execute(
                    "SELECT 1 FROM messages WHERE conversation_id=? AND sender_id=? AND id<>? "
                    "AND deleted_at IS NULL AND created_at>=? AND created_at<? LIMIT 1",
                    (m0_conv, m0_sender, str(m0["id"]), win_start, m0_at),
                ).fetchone()
                if prior:
                    prior_retry_msgs.add(str(m0["id"]))

            starts = [
                str(a.get("started_at") or a.get("created_at") or "")
                for a in attempts_by_id.values()
                if a.get("started_at") or a.get("created_at")
            ]
            ends = [str(a.get("finished_at") or H.now()) for a in attempts_by_id.values()]
            if starts:
                refusals_rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, created_at, actor, rule, detail, severity FROM refusals "
                        "WHERE created_at>=? AND created_at<=? ORDER BY created_at ASC LIMIT ?",
                        (min(starts), max(ends), SCAN_CAP + 1),
                    )
                ]
            else:
                refusals_rows = []
            if len(refusals_rows) > SCAN_CAP:
                capped = True
            refusals = refusals_rows[:SCAN_CAP]

            q_targets = list(
                dict.fromkeys(
                    [str(j["id"]) for j in jobs]
                    + [str(j["message_id"]) for j in jobs]
                    + msg_ids
                    + [str(d["carrier_id"]) for d in deliveries if d.get("carrier_id")]
                )
            )
            queue_events: list[dict[str, Any]] = []
            if q_targets:
                marks = ",".join("?" * len(q_targets))
                queue_events = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT id, created_at, actor, target, detail FROM events "
                        f"WHERE action=? AND target IN ({marks}) ORDER BY created_at DESC LIMIT ?",
                        (queue_refusals.EVENT, *q_targets, SCAN_CAP),
                    )
                ]
        else:
            refusals_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, created_at, actor, rule, detail, severity FROM refusals "
                    "WHERE created_at>=? ORDER BY created_at DESC LIMIT ?",
                    (since, SCAN_CAP + 1),
                )
            ]
            if len(refusals_rows) > SCAN_CAP:
                capped = True
            refusals = refusals_rows[:SCAN_CAP]
            queue_events = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, created_at, actor, target, detail FROM events "
                    "WHERE action=? AND created_at>=? ORDER BY created_at DESC LIMIT ?",
                    (queue_refusals.EVENT, since, SCAN_CAP),
                )
            ]
    except sqlite3.Error as exc:
        conn._tainted = True
        if time.monotonic() > deadline or "interrupted" in str(exc):
            raise Problem("timeout", f"Monitor stopped after {seconds:g} s; narrow the range or filters", 422) from exc
        raise
    finally:
        conn.close()

    # Auxiliary lookups ONLY for already-authorized ids (not in sql.py views).
    reply_ids = [str(r["id"]) for r in replies_by_run.values()] + [str(r["id"]) for r in replies_by_parent.values()]
    fb_subjects = list(dict.fromkeys(msg_ids + reply_ids))
    feedbacks_by_subject: dict[str, list[dict[str, Any]]] = {}
    feedbacks_by_attempt: dict[str, list[dict[str, Any]]] = {}
    for row in _in_query(
        c,
        "SELECT id, person_id, subject_type, subject_id, bot_id, attempt_id, rating, reason, updated_at "
        "FROM feedbacks WHERE subject_id IN ({marks})",
        fb_subjects,
    ):
        feedbacks_by_subject.setdefault(str(row["subject_id"]), []).append(row)
    for row in _in_query(
        c,
        "SELECT id, person_id, subject_type, subject_id, bot_id, attempt_id, rating, reason, updated_at "
        "FROM feedbacks WHERE attempt_id IN ({marks})",
        attempt_ids,
    ):
        feedbacks_by_attempt.setdefault(str(row["attempt_id"]), []).append(row)

    diags_by_attempt: dict[str, dict[str, Any]] = {}
    for row in _in_query(
        c,
        "SELECT attempt_id, failed_tools, end_reason, stalled_at FROM attempt_diagnostics WHERE attempt_id IN ({marks})",
        attempt_ids,
    ):
        diags_by_attempt[str(row["attempt_id"])] = row

    msg_conv_by_id = {str(m["id"]): str(m.get("conversation_id") or "") for m in messages}
    raw_tool_allowed: set[str] = set()
    for aid_k, att_row in attempts_by_id.items():
        if aid_k in diags_by_attempt and diags_by_attempt[aid_k].get("failed_tools"):
            conv_for_att = msg_conv_by_id.get(str(att_row.get("message_id") or ""), "")
            if _may_read_raw_tool(c, who, att_row, conv_for_att):
                raw_tool_allowed.add(aid_k)

    runner_ids = list(dict.fromkeys(str(a["runner_id"]) for a in attempts_by_id.values() if a.get("runner_id")))
    runners = {
        str(r["id"]): str(r["label"] or r["id"])
        for r in _in_query(c, "SELECT id, label FROM runners WHERE id IN ({marks})", runner_ids)
    }

    bot_ids = list(bots.keys())
    live_qref = {
        bid: st
        for bid, st in queue_refusals.states(c, bot_ids).items()
        if st and st.get("reason") not in queue_refusals.ON_PURPOSE
    }

    return {
        "messages": messages,
        "capped": capped,
        "refusals_partial": who.role != "owner",
        "humans": humans,
        "bots": bots,
        "convs": convs,
        "deliveries": deliveries,
        "jobs": jobs,
        "attempt_inputs": attempt_inputs,
        "attempts": attempts_by_id,
        "replies_by_run": replies_by_run,
        "replies_by_parent": replies_by_parent,
        "refusals": refusals,
        "queue_events": queue_events,
        "feedbacks_by_subject": feedbacks_by_subject,
        "feedbacks_by_attempt": feedbacks_by_attempt,
        "diags_by_attempt": diags_by_attempt,
        "raw_tool_allowed": raw_tool_allowed,
        "runners": runners,
        "live_qref": live_qref,
        "prior_retry_msgs": prior_retry_msgs,
    }


def _build_records(snap: dict[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = snap["messages"]
    humans: dict[str, str] = snap["humans"]
    bots: dict[str, str] = snap["bots"]
    convs: dict[str, dict[str, Any]] = snap["convs"]
    attempts: dict[str, dict[str, Any]] = snap["attempts"]
    replies_by_run: dict[str, dict[str, Any]] = snap["replies_by_run"]
    replies_by_parent: dict[tuple[str, str], dict[str, Any]] = snap["replies_by_parent"]
    refusals: list[dict[str, Any]] = snap["refusals"]
    queue_events: list[dict[str, Any]] = snap["queue_events"]
    fb_subj: dict[str, list[dict[str, Any]]] = snap["feedbacks_by_subject"]
    fb_att: dict[str, list[dict[str, Any]]] = snap["feedbacks_by_attempt"]
    diags: dict[str, dict[str, Any]] = snap["diags_by_attempt"]
    raw_tool_allowed: set[str] = snap["raw_tool_allowed"]
    runners: dict[str, str] = snap["runners"]
    live_qref: dict[str, dict[str, Any]] = snap["live_qref"]
    prior_retry_msgs: set[str] = snap["prior_retry_msgs"]

    deliveries_by_msg: dict[str, list[dict[str, Any]]] = {}
    for d in snap["deliveries"]:
        deliveries_by_msg.setdefault(str(d["message_id"]), []).append(d)

    jobs_by_msg_bot: dict[tuple[str, str], dict[str, Any]] = {}
    jobs_by_msg: dict[str, list[dict[str, Any]]] = {}
    for j in snap["jobs"]:
        key = (str(j["message_id"]), str(j["bot_id"]))
        jobs_by_msg_bot[key] = j
        jobs_by_msg.setdefault(str(j["message_id"]), []).append(j)

    inputs_by_msg_bot: dict[tuple[str, str], dict[str, Any]] = {}
    inputs_by_msg: dict[str, list[dict[str, Any]]] = {}
    for ai in snap["attempt_inputs"]:
        att = attempts.get(str(ai["attempt_id"]))
        if att:
            inputs_by_msg_bot[(str(ai["message_id"]), str(att["bot_id"]))] = att
            inputs_by_msg.setdefault(str(ai["message_id"]), []).append(att)

    attempts_by_job: dict[str, dict[str, Any]] = {}
    attempts_by_msg_bot: dict[tuple[str, str], dict[str, Any]] = {}
    attempts_by_msg: dict[str, list[dict[str, Any]]] = {}
    for a in attempts.values():
        if a.get("job_id"):
            prev = attempts_by_job.get(str(a["job_id"]))
            if not prev or str(a["created_at"]) > str(prev["created_at"]):
                attempts_by_job[str(a["job_id"])] = a
        if a.get("message_id"):
            mk = (str(a["message_id"]), str(a["bot_id"]))
            prev = attempts_by_msg_bot.get(mk)
            if not prev or str(a["created_at"]) > str(prev["created_at"]):
                attempts_by_msg_bot[mk] = a
            attempts_by_msg.setdefault(str(a["message_id"]), []).append(a)

    refusals_by_actor: dict[str, list[dict[str, Any]]] = {}
    refusal_times_by_actor: dict[str, list[str]] = {}
    for r in refusals:
        refusals_by_actor.setdefault(str(r.get("actor") or ""), []).append(r)
    for actor_key, rows in refusals_by_actor.items():
        rows.sort(key=lambda r: str(r.get("created_at") or ""))
        refusal_times_by_actor[actor_key] = [str(r.get("created_at") or "") for r in rows]

    qevents_by_target: dict[str, list[dict[str, Any]]] = {}
    for ev in queue_events:
        qevents_by_target.setdefault(str(ev.get("target") or ""), []).append(ev)

    # Pre-index human messages by (conversation_id, sender_id) for fast retry-cue detection.
    prior_human_ts: dict[tuple[str, str], list[tuple[datetime, str]]] = {}
    for m in messages:
        dt = _parse_dt(m.get("created_at"))
        cid = str(m.get("conversation_id") or "")
        sid = str(m.get("sender_id") or "")
        if dt and cid and sid:
            prior_human_ts.setdefault((cid, sid), []).append((dt, str(m["id"])))

    records: list[dict[str, Any]] = []
    for m in messages:
        mid = str(m["id"])
        sender = str(m.get("sender_id") or "")
        person_name = humans.get(sender, sender.removeprefix("human:"))
        conv = convs.get(str(m.get("conversation_id") or ""), {})
        channel = _channel_label(m.get("channel"), m.get("refs"))
        body = str(m.get("body") or "")

        # Determine each bot this human message targeted (deliveries, direct jobs, attempt_inputs, direct attempts, or DM recipient).
        target_bots: dict[str, dict[str, Any] | None] = {}
        for d in deliveries_by_msg.get(mid, []):
            bid = str(d["recipient"]).removeprefix("bot:")
            target_bots[bid] = d
        for j in jobs_by_msg.get(mid, []):
            target_bots.setdefault(str(j["bot_id"]), None)
        for att in inputs_by_msg.get(mid, []):
            target_bots.setdefault(str(att["bot_id"]), None)
        for att in attempts_by_msg.get(mid, []):
            target_bots.setdefault(str(att["bot_id"]), None)
        recip = str(m.get("recipient_id") or "")
        if not target_bots and recip.startswith("bot:"):
            target_bots[recip.removeprefix("bot:")] = None
        if not target_bots:
            # Pure human-to-human message that woke no bot: still skip from bot-debug activity unless it targeted a bot.
            continue

        # Detect implicit user correction cue within RETRY_WINDOW_S of a prior message by same human in same thread.
        is_retry_cue = mid in prior_retry_msgs
        m_dt = _parse_dt(m.get("created_at"))
        if not is_retry_cue and m_dt and RETRY_CUE.search(body):
            peers = prior_human_ts.get((str(m.get("conversation_id") or ""), sender), [])
            for p_dt, p_id in peers:
                if p_id != mid and 0 < (m_dt - p_dt).total_seconds() <= RETRY_WINDOW_S:
                    is_retry_cue = True
                    break

        for bid, delivery in sorted(target_bots.items(), key=lambda kv: kv[0], reverse=True):
            bot_actor = "bot:" + bid
            bot_name = bots.get(bid, bid)
            carrier_id = str(delivery["carrier_id"]) if delivery and delivery.get("carrier_id") else None
            job = (jobs_by_msg_bot.get((carrier_id, bid)) if carrier_id else None) or jobs_by_msg_bot.get((mid, bid))
            attempt: dict[str, Any] | None = None
            if job and job.get("attempt_id"):
                attempt = attempts.get(str(job["attempt_id"]))
            if not attempt and job:
                attempt = attempts_by_job.get(str(job["id"]))
            if not attempt:
                attempt = inputs_by_msg_bot.get((mid, bid)) or attempts_by_msg_bot.get((mid, bid))

            aid = str(attempt["id"]) if attempt else None
            reply_row = replies_by_run.get(aid) if aid else None
            if not reply_row:
                reply_row = replies_by_parent.get((mid, bot_actor))
            reply_text = str(reply_row["body"]) if reply_row else str((attempt or {}).get("final_text") or "")

            # Match refusals for this bot during the attempt window, skipping transient writing-lint retries when replied.
            matched_refusals: list[dict[str, Any]] = []
            if attempt:
                a_start = str(attempt.get("started_at") or attempt.get("created_at") or "")
                a_end = str(attempt.get("finished_at") or H.now())
                a_task = str(attempt.get("task_id") or conv.get("task_id") or "")
                actor_refs = refusals_by_actor.get(bot_actor, [])
                actor_times = refusal_times_by_actor.get(bot_actor, [])
                lo = bisect_left(actor_times, a_start)
                hi = bisect_right(actor_times, a_end)
                for r in actor_refs[lo:hi]:
                    rd = _json_obj(r.get("detail"))
                    r_rule = str(r.get("rule") or "")
                    r_detail = str(rd.get("detail") or "")
                    if reply_text and H.writing_refusal(r_rule, r_detail):
                        continue
                    r_task = str(rd.get("task") or "")
                    if not a_task or not r_task or r_task == a_task:
                        matched_refusals.append(r)

            # Queue refusals (live registry_metadata + historical job.refusal-observed events targeting job/message id).
            qref_reason = ""
            qref_detail = ""
            if job and job.get("state") == "queued":
                live = live_qref.get(bid)
                if live and str(live.get("job") or "") in (str(job["id"]), str(job["message_id"])):
                    qref_reason = str(live.get("reason") or "queued")
                    qref_detail = f"Queued since {live.get('refused_since') or live.get('since') or job['created_at']}"
            if not qref_reason:
                for tid in [
                    str(job["id"]) if job else "",
                    str(job["message_id"]) if job else "",
                    mid,
                    carrier_id or "",
                ]:
                    if tid and tid in qevents_by_target:
                        ev = qevents_by_target[tid][0]
                        evd = _json_obj(ev.get("detail"))
                        reason = str(evd.get("reason") or "")
                        if reason and reason not in queue_refusals.ON_PURPOSE:
                            qref_reason = reason
                            qref_detail = str(evd.get("detail") or f"Observed {ev.get('created_at')}")
                            break

            # Tool failures from attempt_diagnostics.failed_tools (never tool_calls time-window guessing).
            diag = diags.get(aid) if aid else None
            failed_tools = _json_list(diag.get("failed_tools")) if diag else []

            # Feedbacks linked to user message, bot reply, or attempt.
            fbs: list[dict[str, Any]] = []
            fbs.extend(fb_subj.get(mid, []))
            if reply_row:
                fbs.extend(fb_subj.get(str(reply_row["id"]), []))
            if aid:
                fbs.extend(fb_att.get(aid, []))
            seen_fb: set[str] = set()
            uniq_fbs: list[dict[str, Any]] = []
            for fb in fbs:
                fid = str(fb["id"])
                if fid not in seen_fb:
                    seen_fb.add(fid)
                    uniq_fbs.append(fb)
            thumbs_down = [fb for fb in uniq_fbs if fb.get("rating") == "down"]
            thumbs_up = [fb for fb in uniq_fbs if fb.get("rating") == "up"]

            # Soft LLM refusal regex check on visible reply text.
            soft = _soft_refusal(reply_text)

            # Classify status (attempts.exit is a word: 'completed'/'failed'/'interrupted').
            att_state = str((attempt or {}).get("state") or "")
            att_exit = str((attempt or {}).get("exit") or "")
            att_final = str((attempt or {}).get("final_text") or "")
            job_state = str((job or {}).get("state") or "")
            delivery_state = str((delivery or {}).get("state") or "")
            delivery_mode = str((delivery or {}).get("mode") or "")
            attempt_replied = bool(
                (aid and aid in replies_by_run)
                or (
                    reply_row
                    and attempt
                    and str(reply_row.get("created_at") or "")
                    >= str(attempt.get("started_at") or attempt.get("created_at") or "")
                )
            )
            replied_clean = bool(attempt_replied and att_state == "completed" and att_exit not in FAILED_EXITS)
            actionable_tools = [ft for ft in failed_tools if _is_actionable_tool_failure(ft, replied=replied_clean)]

            status: MonitorStatus = "ok"
            rule = ""
            issue_title = ""
            issue_body = ""
            reply_highlight = ""

            if matched_refusals:
                status = "hard_refusal"
                top = matched_refusals[0]
                rule = "hard:" + str(top.get("rule") or "refused")
                rd = _json_obj(top.get("detail"))
                scope = str(rd.get("scope") or "")
                issue_title = f"Hard refusal: {top.get('rule') or 'rule'}"
                issue_body = run_diagnostics.scrub(str(rd.get("detail") or "Action blocked by policy rule"))
                if scope:
                    issue_body = f"{issue_body} (scope: {scope})"
            elif qref_reason and (not attempt or att_state not in ("completed",)):
                status = "queue_refused"
                rule = "queue:" + qref_reason
                issue_title = f"Queue refused: {qref_reason.replace('_', ' ')}"
                issue_body = qref_detail or f"{bot_name}'s queued job was not claimed ({qref_reason})."
            elif actionable_tools:
                status = "tool_error"
                first_tool = actionable_tools[0]
                t_name = str(first_tool.get("tool") or first_tool.get("name") or "tool")
                rule = f"tool:{t_name}"
                issue_title = f"Tool error in {t_name}" + (
                    f" ({len(actionable_tools)} failed)" if len(actionable_tools) > 1 else ""
                )
                allow_raw = bool(aid and aid in raw_tool_allowed)
                err_txt = (
                    run_diagnostics.scrub(str(first_tool.get("output_tail") or first_tool.get("command") or ""))
                    if allow_raw
                    else ""
                )
                issue_body = _clip(err_txt, ERROR_CLIP) or f"{bot_name} hit a failed tool call during this run."
            elif (
                att_state in FAILED_STATES
                or att_exit in FAILED_EXITS
                or att_final in run_diagnostics.UNSTARTED_CATEGORIES
            ):
                status = "failed"
                rule = "run:" + (att_exit or att_state or "failed")
                issue_title = (
                    "Run failed" if att_state == "failed" or att_exit == "failed" else f"Run {att_exit or att_state}"
                )
                issue_body = _clip(
                    run_diagnostics.scrub(
                        str(
                            (diag or {}).get("end_reason")
                            or att_final
                            or f"Attempt ended with state={att_state or 'unknown'}"
                        )
                    ),
                    ERROR_CLIP,
                )
            elif soft:
                status = "soft_refusal"
                rule, desc, reply_highlight = soft
                issue_title = desc
                issue_body = f'{bot_name} replied with "{reply_highlight}". Check tool grants or agent instructions.'
            elif (
                attempt
                and delivery_mode != "digest"
                and (
                    attempt.get("did_nothing") == 1
                    or (att_state == "completed" and not reply_text and (attempt.get("writes") or 0) == 0)
                )
            ):
                status = "silent"
                rule = "run:silent"
                issue_title = "Silent run (no reply or writes)"
                issue_body = f"{bot_name} finished this run without posting a reply or making any writes."
            elif thumbs_down or is_retry_cue:
                status = "user_retry"
                rule = "signal:thumbs_down" if thumbs_down else "signal:user_retry"
                if thumbs_down:
                    rater_id = str(thumbs_down[0].get("person_id") or "")
                    rater_name = humans.get(rater_id, rater_id.removeprefix("human:") or person_name)
                    reason = str(thumbs_down[0].get("reason") or "").strip()
                    issue_title = "Thumbs down from " + rater_name
                    issue_body = reason or "Person rated this response negatively."
                else:
                    issue_title = "User correction within 2 minutes"
                    issue_body = f"{person_name} followed up with a correction cue shortly after the prior turn."
            elif att_state in LIVE_STATES:
                status = "running"
            elif (not attempt or att_state != "completed") and (
                job_state == "queued" or delivery_state in ("pending", "capped", "held")
            ):
                status = "queued"
                if delivery_state in ("capped", "held"):
                    status = "queue_refused"
                    rule = f"queue:{delivery_state}"
                    issue_title = f"Delivery {delivery_state}"
                    issue_body = _clip(
                        run_diagnostics.scrub(
                            str((delivery or {}).get("error") or f"Delivery to {bot_name} is {delivery_state}.")
                        ),
                        ERROR_CLIP,
                    )

            latency_ms = _latency_ms(
                str(
                    (attempt or {}).get("started_at") or (attempt or {}).get("created_at") or m.get("created_at") or ""
                ),
                str((attempt or {}).get("finished_at") or (reply_row or {}).get("created_at") or ""),
            )
            model = _model_label((attempt or {}).get("model"), (attempt or {}).get("handed_model"))
            computer = runners.get(str((attempt or {}).get("runner_id") or ""), "")
            task_id = str((attempt or {}).get("task_id") or conv.get("task_id") or "") or None
            root_id = str((delivery or {}).get("root_id") or conv.get("root_id") or m.get("conversation_id") or "")
            thread_link = f"/tasks/{task_id}" if task_id else (f"/threads/{root_id}" if root_id else "")

            steps: list[MonitorTraceStep] = []
            if delivery:
                d_state = str(delivery.get("state") or "pending")
                d_step: MonitorTraceStep = {
                    "state": "bad" if d_state in ("failed",) else ("warn" if d_state in ("capped", "held") else "ok"),
                    "text": f"Delivered via {channel} ({delivery.get('mode') or 'queue'}, {d_state})",
                    "meta": str(delivery.get("reason") or ""),
                }
                if delivery.get("error"):
                    d_step["error"] = _clip(run_diagnostics.scrub(str(delivery["error"])), ERROR_CLIP)
                steps.append(d_step)
            else:
                steps.append(
                    {"state": "ok", "text": f"Message received via {channel}", "meta": str(m.get("kind") or "say")}
                )

            if qref_reason:
                steps.append(
                    {
                        "state": "warn",
                        "text": f"Queue refused: {qref_reason}",
                        "meta": "blocked",
                        **({"error": _clip(run_diagnostics.scrub(qref_detail), ERROR_CLIP)} if qref_detail else {}),
                    }
                )

            if attempt:
                a_st: Literal["ok", "warn", "bad"] = (
                    "bad" if status == "failed" else ("warn" if status == "silent" else "ok")
                )
                lat_txt = f"{latency_ms / 1000:.1f}s" if latency_ms is not None else (att_state or "pending")
                writes = attempt.get("writes")
                w_txt = f" · writes={writes}" if writes is not None else ""
                steps.append(
                    {
                        "state": a_st,
                        "text": f"Run {att_exit or att_state or 'recorded'}{w_txt}",
                        "meta": lat_txt,
                    }
                )

            allow_raw_tools = bool(aid and aid in raw_tool_allowed)
            for ft in failed_tools[:5]:
                t_name = str(ft.get("tool") or ft.get("name") or "tool")
                t_cmd = _clip(run_diagnostics.scrub(str(ft.get("command") or "")), 100) if allow_raw_tools else ""
                t_tail = (
                    _clip(run_diagnostics.scrub(str(ft.get("output_tail") or "")), ERROR_CLIP)
                    if allow_raw_tools
                    else ""
                )
                exit_code = ft.get("exit_code")
                meta = f"exit {exit_code}" if exit_code is not None else "error"
                step_t: MonitorTraceStep = {
                    "state": "bad" if _is_actionable_tool_failure(ft, replied=replied_clean) else "warn",
                    "text": f"Tool failed: {t_name}" + (f" ({t_cmd})" if t_cmd else ""),
                    "meta": meta,
                }
                if t_tail:
                    step_t["error"] = t_tail
                steps.append(step_t)

            for r in matched_refusals[:5]:
                rd = _json_obj(r.get("detail"))
                r_err = _clip(run_diagnostics.scrub(str(rd.get("detail") or "")), ERROR_CLIP)
                step_r: MonitorTraceStep = {
                    "state": "bad",
                    "text": f"Refused by rule {r.get('rule') or 'rule'}",
                    "meta": str(r.get("severity") or "warn"),
                }
                if r_err:
                    step_r["error"] = r_err
                steps.append(step_r)

            if soft:
                steps.append(
                    {
                        "state": "soft",
                        "text": f"Soft refusal pattern matched ({soft[0]})",
                        "meta": "regex",
                    }
                )

            if thumbs_down:
                rater_id = str(thumbs_down[0].get("person_id") or "")
                rater_name = humans.get(rater_id, rater_id.removeprefix("human:") or person_name)
                reason = _clip(str(thumbs_down[0].get("reason") or ""), ERROR_CLIP)
                step_fb: MonitorTraceStep = {
                    "state": "bad",
                    "text": f"{rater_name} rated thumbs down",
                    "meta": "feedback",
                }
                if reason:
                    step_fb["error"] = reason
                steps.append(step_fb)
            elif thumbs_up:
                rater_id = str(thumbs_up[0].get("person_id") or "")
                rater_name = humans.get(rater_id, rater_id.removeprefix("human:") or person_name)
                steps.append({"state": "ok", "text": f"{rater_name} rated thumbs up", "meta": "feedback"})
            elif is_retry_cue:
                steps.append(
                    {"state": "warn", "text": "Correction cue detected shortly after prior turn", "meta": "retry"}
                )

            item_id = f"{mid}:{bid}"
            records.append(
                {
                    "id": item_id,
                    "message_id": mid,
                    "at": str(m.get("created_at") or ""),
                    "person_id": sender,
                    "person_name": person_name,
                    "bot_id": bid,
                    "bot_name": bot_name,
                    "channel": channel,
                    "status": status,
                    "status_label": STATUS_LABELS[status],
                    "is_issue": status in ISSUE_STATUSES,
                    "is_refusal": status in REFUSAL_STATUSES,
                    "query_full": _clip(body, DETAIL_TEXT_CLIP),
                    "query": _clip(body, QUERY_CLIP),
                    "reply": _clip(reply_text, DETAIL_TEXT_CLIP),
                    "reply_highlight": reply_highlight,
                    "latency_ms": latency_ms,
                    "model": model,
                    "computer": computer,
                    "rule": rule,
                    "issue_title": issue_title,
                    "issue_body": issue_body,
                    "thread_link": thread_link,
                    "steps": steps,
                    "attempt_id": aid,
                    "task_id": task_id,
                }
            )
    return records


def _counts(
    records: list[dict[str, Any]], refusals_raw: list[dict[str, Any]], capped: bool, refusals_partial: bool
) -> MonitorCounts:
    people = {r["person_id"] for r in records if r.get("person_id")}
    issues = sum(1 for r in records if r["is_issue"])
    soft_count = sum(1 for r in records if r["status"] == "soft_refusal")
    queue_count = sum(1 for r in records if r["status"] == "queue_refused")
    return {
        "activity": len(records),
        "people": len(people),
        "refusals": len(refusals_raw) + soft_count + queue_count,
        "issues": issues,
        "capped": capped,
        "refusals_partial": refusals_partial,
    }


def _to_list_item(r: dict[str, Any]) -> MonitorActivityItem:
    return {
        "id": r["id"],
        "message_id": r["message_id"],
        "at": r["at"],
        "person_id": r["person_id"],
        "person_name": r["person_name"],
        "bot_id": r["bot_id"],
        "bot_name": r["bot_name"],
        "channel": r["channel"],
        "status": r["status"],
        "status_label": r["status_label"],
        "is_issue": r["is_issue"],
        "is_refusal": r["is_refusal"],
        "query": r["query"],
        "latency_ms": r["latency_ms"],
        "model": r["model"],
        "rule": r["rule"],
    }


@router.get(
    "/api/v2/debug/activity",
    **api_v2(
        "Monitor",
        "listMonitorActivity",
        "Paged human-to-bot activity, issues, and refusals for owners and admins.",
        MonitorActivityPage,
        responses={"403": error("Owner or Admin access required")},
    ),
)
def list_activity(
    request: Request,
    deps: Injected,
    range: str = "24h",
    filter: str = "all",
    person: str | None = None,
    bot: str | None = None,
    q: str | None = None,
    before: str | None = None,
    limit: int = LIMIT,
) -> MonitorActivityPage:
    who = request.state.identity
    _require_admin(deps.auth, who)
    window = _parse_range(range)
    filt = _parse_filter(filter)
    cursor = _parse_cursor(before)
    page_limit = max(1, min(int(limit or LIMIT), MAX_LIMIT))
    since = _since_iso(window)

    with deps.store.read() as c:
        snap = _load_snapshot(request.app, deps.store, deps.auth, c, who, since)
    records = _build_records(snap)
    counts = _counts(records, snap["refusals"], snap["capped"], snap["refusals_partial"])

    bots_seen: dict[str, str] = {}
    for r in records:
        bots_seen[r["bot_id"]] = r["bot_name"]
    bot_options: list[MonitorBotOption] = [
        {"id": bid, "name": name} for bid, name in sorted(bots_seen.items(), key=lambda kv: kv[1].lower())
    ]

    filtered: list[dict[str, Any]] = []
    q_norm = (q or "").strip().lower()
    for r in records:
        if cursor and (r["at"], r["id"]) >= cursor:
            continue
        if filt == "issues" and not r["is_issue"]:
            continue
        if filt == "refusals" and not r["is_refusal"]:
            continue
        if person and r["person_id"] != person:
            continue
        if bot and r["bot_id"] != bot:
            continue
        if q_norm:
            hay = (
                f"{r['person_name']} {r['bot_name']} {r['query']} {r['issue_title']} {r['rule']} {r['channel']}".lower()
            )
            if q_norm not in hay:
                continue
        filtered.append(r)

    shown: list[MonitorActivityItem] = []
    used = 512
    more = False
    for r in filtered:
        if len(shown) >= page_limit:
            more = True
            break
        item = _to_list_item(r)
        size = len(json.dumps(item, default=str).encode()) + 1
        if shown and used + size > LIST_BYTES:
            more = True
            break
        used += size
        shown.append(item)

    next_cursor = f"{shown[-1]['at']}|{shown[-1]['id']}" if more and shown else None
    return {
        "range": window,
        "items": shown,
        "next": next_cursor,
        "counts": counts,
        "bots": bot_options,
    }


@router.get(
    "/api/v2/debug/activity/{item_id}",
    **api_v2(
        "Monitor",
        "getMonitorActivity",
        "Full execution trace for one human-to-bot activity item.",
        MonitorActivityDetail,
        responses={
            "403": error("Owner or Admin access required"),
            "404": error("Activity item not found or not readable"),
        },
    ),
)
def get_activity(request: Request, item_id: str, deps: Injected) -> MonitorActivityDetail:
    who = request.state.identity
    _require_admin(deps.auth, who)
    msg_id, sep, wanted_bot = item_id.partition(":")
    if not msg_id:
        raise Problem("not_found", "Activity item not found", 404)

    with deps.store.read() as c:
        snap = _load_snapshot(request.app, deps.store, deps.auth, c, who, _since_iso("30d"), message_id=msg_id)
    records = _build_records(snap)
    match = next((r for r in records if (not sep or r["bot_id"] == wanted_bot)), None)
    if not match:
        raise Problem("not_found", "Activity item not found", 404)

    return {
        "id": match["id"],
        "message_id": match["message_id"],
        "at": match["at"],
        "person_id": match["person_id"],
        "person_name": match["person_name"],
        "bot_id": match["bot_id"],
        "bot_name": match["bot_name"],
        "channel": match["channel"],
        "status": match["status"],
        "status_label": match["status_label"],
        "is_issue": match["is_issue"],
        "is_refusal": match["is_refusal"],
        "latency_ms": match["latency_ms"],
        "model": match["model"],
        "computer": match["computer"],
        "query": match["query_full"],
        "reply": match["reply"],
        "reply_highlight": match["reply_highlight"],
        "issue_title": match["issue_title"],
        "issue_body": match["issue_body"],
        "thread_link": match["thread_link"],
        "steps": match["steps"],
        "attempt_id": match["attempt_id"],
        "task_id": match["task_id"],
        "rule": match["rule"],
    }


@router.get(
    "/api/v2/debug/people",
    **api_v2(
        "Monitor",
        "listMonitorPeople",
        "Per-person activity, surfaces, issues, and refusal counts.",
        MonitorPeopleResponse,
        responses={"403": error("Owner or Admin access required")},
    ),
)
def list_people(request: Request, deps: Injected, range: str = "24h") -> MonitorPeopleResponse:
    who = request.state.identity
    _require_admin(deps.auth, who)
    window = _parse_range(range)
    since = _since_iso(window)

    with deps.store.read() as c:
        snap = _load_snapshot(request.app, deps.store, deps.auth, c, who, since)
    records = _build_records(snap)
    counts = _counts(records, snap["refusals"], snap["capped"], snap["refusals_partial"])

    by_person: dict[str, dict[str, Any]] = {}
    for r in records:
        pid = r["person_id"]
        row = by_person.setdefault(
            pid,
            {
                "person_id": pid,
                "name": r["person_name"],
                "last_active": r["at"],
                "surfaces": [],
                "queries": 0,
                "issues": 0,
                "refusals": 0,
            },
        )
        if r["at"] > row["last_active"]:
            row["last_active"] = r["at"]
        if r["channel"] not in row["surfaces"]:
            row["surfaces"].append(r["channel"])
        row["queries"] += 1
        if r["is_issue"]:
            row["issues"] += 1
        if r["is_refusal"]:
            row["refusals"] += 1

    people: list[MonitorPersonRow] = [
        {
            "person_id": p["person_id"],
            "name": p["name"],
            "last_active": p["last_active"],
            "surfaces": p["surfaces"],
            "queries": p["queries"],
            "issues": p["issues"],
            "refusals": p["refusals"],
        }
        for p in by_person.values()
    ]
    people.sort(key=lambda x: (x["issues"], x["refusals"], x["last_active"]), reverse=True)
    return {"range": window, "people": people, "counts": counts}


@router.get(
    "/api/v2/debug/refusals",
    **api_v2(
        "Monitor",
        "listMonitorRefusals",
        "Grouped hard, queue, and soft bot refusals with recovery signals.",
        MonitorRefusalsResponse,
        responses={"403": error("Owner or Admin access required")},
    ),
)
def list_refusals(request: Request, deps: Injected, range: str = "24h") -> MonitorRefusalsResponse:
    who = request.state.identity
    _require_admin(deps.auth, who)
    window = _parse_range(range)
    since = _since_iso(window)

    with deps.store.read() as c:
        snap = _load_snapshot(request.app, deps.store, deps.auth, c, who, since)
    records = _build_records(snap)
    counts = _counts(records, snap["refusals"], snap["capped"], snap["refusals_partial"])
    bots: dict[str, str] = snap["bots"]
    humans: dict[str, str] = snap["humans"]

    # Map successful bot completion timestamps so we can tell if a hard refusal left a bot stuck.
    ok_times_by_bot: dict[str, list[datetime]] = {}
    for a in snap["attempts"].values():
        if a.get("state") == "completed" and (a.get("writes") or 0) > 0:
            dt = _parse_dt(a.get("finished_at"))
            if dt:
                ok_times_by_bot.setdefault("bot:" + str(a["bot_id"]), []).append(dt)

    groups: dict[tuple[Literal["hard", "soft", "queue"], str], dict[str, Any]] = {}

    # 1. Hard refusals directly from sql.connect-filtered `refusals` table.
    sample_by_rule: dict[str, str] = {}
    for rec in records:
        if rec["rule"]:
            sample_by_rule.setdefault(rec["rule"], rec["id"])

    now_dt = _parse_dt(H.now())
    for r in snap["refusals"]:
        raw_rule = str(r.get("rule") or "refused")
        key = ("hard", raw_rule)
        g = groups.setdefault(
            key,
            {
                "kind": "hard",
                "rule": raw_rule,
                "description": "",
                "bots": [],
                "count": 0,
                "stuck": 0,
                "sample_id": sample_by_rule.get("hard:" + raw_rule),
            },
        )
        g["count"] += 1
        actor = str(r.get("actor") or "")
        if actor.startswith("bot:"):
            label = bots.get(actor.removeprefix("bot:"), actor)
        elif actor.startswith("human:"):
            label = humans.get(actor, actor.removeprefix("human:"))
        else:
            label = actor
        if label and label not in g["bots"]:
            g["bots"].append(label)
        if not g["description"]:
            rd = _json_obj(r.get("detail"))
            g["description"] = _clip(run_diagnostics.scrub(str(rd.get("detail") or f"Blocked by {raw_rule}")), 140)
        r_dt = _parse_dt(r.get("created_at"))
        if r_dt and now_dt and actor.startswith("bot:") and (r_dt + STUCK_WINDOW) <= now_dt:
            later = ok_times_by_bot.get(actor, [])
            if not any(r_dt < dt <= r_dt + STUCK_WINDOW for dt in later):
                g["stuck"] += 1

    # 2. Soft & Queue refusals observed on activity items.
    for rec in records:
        if rec["status"] == "soft_refusal":
            key_s: tuple[Literal["hard", "soft", "queue"], str] = ("soft", rec["rule"])
            g = groups.setdefault(
                key_s,
                {
                    "kind": "soft",
                    "rule": rec["rule"],
                    "description": rec["issue_title"] or "Soft refusal reply",
                    "bots": [],
                    "count": 0,
                    "stuck": 0,
                    "sample_id": rec["id"],
                },
            )
            g["count"] += 1
            if rec["bot_name"] not in g["bots"]:
                g["bots"].append(rec["bot_name"])
        elif rec["status"] == "queue_refused":
            key_q: tuple[Literal["hard", "soft", "queue"], str] = ("queue", rec["rule"])
            g = groups.setdefault(
                key_q,
                {
                    "kind": "queue",
                    "rule": rec["rule"],
                    "description": rec["issue_title"] or "Queued run refused",
                    "bots": [],
                    "count": 0,
                    "stuck": 0,
                    "sample_id": rec["id"],
                },
            )
            g["count"] += 1
            g["stuck"] += 1
            if rec["bot_name"] not in g["bots"]:
                g["bots"].append(rec["bot_name"])

    rows: list[MonitorRefusalRow] = [
        {
            "kind": g["kind"],
            "rule": g["rule"],
            "description": g["description"],
            "bots": g["bots"],
            "count": g["count"],
            "stuck": g["stuck"],
            "sample_id": g["sample_id"],
        }
        for g in sorted(groups.values(), key=lambda x: (-x["count"], -x["stuck"], x["rule"]))
    ]
    return {"range": window, "refusals": rows, "counts": counts}
