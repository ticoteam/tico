# pyright: strict
"""A conversation as the chat reads it: its page options, the newest run's live reply cut to LIVE_PARTS_MAX pieces
(`live_parts`), and the snapshot and run state a chat shows while a bot works (`conversation_snapshot`,
`conversation_execution`).

Split out of views.py, which re-exports every name here, so `views.conversation_snapshot` and `from .views import ...`
callers are unchanged. This module imports nothing from views at load, so views can import it; it reaches views' names
(its own moved ones too) through `_V()` when it runs, typed as the views module itself, so a test that patches
`views.queued_label` patches every caller.
"""

import json
from typing import Any, cast

from . import login_holds, start_places, task_privacy as privacy, turns
from .store import H, message_page  # pyright: ignore[reportUnknownVariableType] - store is partly untyped: H, message_page

# What views re-exports: the private ones too, which views itself and its callers use.
__all__ = [
    "LIVE_PARTS_MAX",
    "LIVE_PART_CHARS",
    "page_options",
    "live_parts",
    "conversation_snapshot",
    "conversation_execution",
]


def _V():  # typed by inference as the views module itself, so moved code is checked against it
    from . import views

    return views


# A run's live reply in a snapshot: its newest pieces, each cut to a length. A long run has hundreds of steps and the
# snapshot is read again as it works; the finished reply arrives as a message.
LIVE_PARTS_MAX = 40
LIVE_PART_CHARS = 8000


def page_options(limit: Any = None, max_bytes: Any = None) -> dict[str, int]:
    """A conversation page's `limit` (1 to 200, default 200) and `max_bytes` (at least 16 KB, at most 1 MB, default
    none) from a request: the web app opens a chat at 50 messages and 160 KB; other callers keep the old page."""
    out = {"limit": max(1, min(int(limit), 200)) if limit else 200}
    if max_bytes:
        out["max_bytes"] = max(16_384, min(int(max_bytes), 1 << 20))
    return out


def live_parts(parts: Any) -> tuple[list[dict[str, Any]], int]:
    """The newest LIVE_PARTS_MAX pieces of a run's reply, each at most LIVE_PART_CHARS (its end kept: the newest text),
    and how many earlier pieces were left out."""
    V = _V()
    kept: list[dict[str, Any]] = parts[-V.LIVE_PARTS_MAX :]
    cut: list[dict[str, Any]] = [
        p if len(p["text"]) <= V.LIVE_PART_CHARS else {**p, "text": "…" + p["text"][-V.LIVE_PART_CHARS :]} for p in kept
    ]
    return cut, len(parts) - len(kept)


def conversation_snapshot(
    c: Any, cid: Any, who: Any = None, settings: Any = None, page_args: Any = None, auth: Any = None, room: Any = None
) -> dict[str, Any]:
    V = _V()
    page = cast(
        "dict[str, Any]",
        privacy.page(c, who, cid, chat=(auth, room) if room else None, **cast("dict[str, Any]", page_args or {}))  # pyright: ignore[reportUnknownMemberType] - untyped privacy.page
        if who
        else message_page(c, cid),
    )
    from .chat_goals import current  # pyright: ignore[reportUnknownVariableType] - chat_goals is partly untyped: current

    return {**page, "execution": V.conversation_execution(c, cid, who, settings, auth=auth), "goal": current(c, cid)}


def conversation_execution(
    c: Any, cid: Any, who: Any = None, settings: Any = None, bot: Any = None, auth: Any = None, people: Any = False
) -> dict[str, Any] | None:
    """The newest run in this conversation as the chat shows it while it works: its state, a label and its reply so
    far, or None. `bot` keeps to that bot's runs (a task's page follows its owner's session); `people` also takes the
    run for a message a person sent, whichever bot it went to (a person's task answered by the bot that asked it).
    A run waiting for memory says so in `waiting` and its label."""
    V = _V()
    person = H.in_person_name_sql()
    which = (
        f" AND (j.bot_id=? OR {person})"
        if bot and people
        else " AND j.bot_id=?"
        if bot
        else f" AND {person}"
        if people
        else ""
    )
    # A send the duplicate trigger dismissed (wake_presets.HOLD_TRIGGER) repeats a run still going: the chat shows that run.
    # person_sent: the message is a person's, or Tico carrier of one (the sender alone is Tico).
    # The room's messages are walked newest first, stopping at the first that has such a job. INDEXED BY and CROSS JOIN
    # hold that order: with rooms of thousands of messages the planner's statistics favour reading every job and sorting.
    # One CASE holds every test of a job and its message. `refs` is stored after the body, so the maintenance mark is
    # read only once a job fits, and a quiet room's walk costs one job lookup a message. A test of `j` on its own would
    # also let the planner read every job into a Bloom filter first.
    job = c.execute(
        f"SELECT j.*,m.sender_id AS sender,{person} AS person_sent,a.state AS attempt_state,a.lease_until,"
        "a.stop_requested_at,a.started_at AS attempt_started_at,p.wait_reason AS start_wait_reason "
        "FROM messages m INDEXED BY messages_room_rowid CROSS JOIN jobs j ON j.message_id=m.id "
        "LEFT JOIN attempts a ON a.id=j.attempt_id LEFT JOIN start_places p ON p.attempt_id=a.id "
        "WHERE m.conversation_id=? "
        "AND CASE WHEN NOT (j.state='canceled' AND coalesce(j.wake_class,'')='duplicate')"
        + which
        + " THEN coalesce(json_extract(m.refs,'$.maintenance'),'')!='checkpoint' END "
        "ORDER BY m.rowid DESC LIMIT 1",
        (cid, bot) if bot else (cid,),
    ).fetchone()
    execution: dict[str, Any] | None = None
    message: dict[str, Any] | None = H.message(c, job["message_id"]) if job else None
    if (
        job
        and who
        and (
            not privacy.message_readable(c, privacy.actor(who), message)  # pyright: ignore[reportUnknownMemberType] - untyped privacy.message_readable, privacy.actor
            or job["attempt_id"]
            and not privacy.attempt_readable(c, privacy.actor(who), job["attempt_id"])  # pyright: ignore[reportUnknownMemberType] - untyped privacy.attempt_readable, privacy.actor
        )
    ):
        job = None
    if job:
        state = job["state"]
        input_added = state == "input"
        if state in ("running", "leased", "input") and job["lease_until"] <= H.now():
            state = "uncertain" if state in ("running", "input") else "queued"
        elif state == "input":
            state = "running"
        location = V.machine(c, job["bot_id"])
        label = {
            "queued": "Saved — queued",
            "leased": "Starting",
            "running": "Working",
            "completed": "Complete",
            "canceled": "Delivery dismissed",
            "uncertain": "Stopped — saved for later",
        }.get(state, state)
        if state == "canceled" and job["stop_requested_at"]:
            label = "Stopped"
        if input_added and state == "running":
            label = "Working — follow-up added"
        if state == "uncertain" and job["attempt_state"] == "failed":
            label = "Reply failed — your message is saved"
        waiting = None
        if state in ("leased", "running") and job["attempt_id"]:
            if state == "leased" and (job["start_wait_reason"] or "").startswith(start_places.MEMORY_HOLD):
                waiting = "Waiting: " + job["start_wait_reason"]
            label = waiting or label
        readiness_reason = ""
        if state == "queued":
            # From the company's live runs, a handful, rather than the bot's jobs or the room's messages.
            behind = c.execute(
                "SELECT 1 FROM attempts a INDEXED BY attempts_live_lease CROSS JOIN jobs j ON j.attempt_id=a.id "
                "CROSS JOIN messages m ON m.id=j.message_id "
                "WHERE m.conversation_id=? AND j.bot_id=? AND a.state IN ('leased','running') LIMIT 1",
                (cid, job["bot_id"]),
            ).fetchone()
            label, readiness_reason = V.queued_label(
                c,
                job["bot_id"],
                location,
                settings,
                human=bool(job["person_sent"]),
                behind=bool(behind),
                queued=cast("dict[str, Any]", (message or {}).get("refs") or {}).get("delivery") == "queue",
                job=job,
                message=message,
            )
            if cast("dict[str, Any]", H.status(c, job['bot_id']) or {}).get('state') == 'limited' and (
                reason := login_holds.fallback_resume_reason(c, job['attempt_id'])  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.fallback_resume_reason
            ):
                label = 'Saved — ' + reason
        parts: list[dict[str, Any]] = []
        if state in ("leased", "running"):
            steps = [
                dict(e)
                for e in c.execute("SELECT * FROM attempt_events WHERE attempt_id=? ORDER BY seq", (job["attempt_id"],))
            ]
            reader = privacy.actor(who) if who else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped privacy.actor
            decoded = [e | {"payload": json.loads(e["payload"])} for e in steps]
            if reader is not None:
                privacy.prime_references(c, decoded)  # pyright: ignore[reportUnknownMemberType] - untyped privacy.prime_references; the tasks and pages the steps name, looked up together
            shown: list[tuple[Any, Any, Any]] = []
            for e, d in zip(steps, decoded, strict=True):
                # Each step under the check the stream applies before it sends one (events._step_shown): a step that
                # names what this reader may not read (a restricted page, a private task) is left out here too.
                if reader is None or privacy.content_readable(c, reader, e, d):  # pyright: ignore[reportUnknownMemberType] - untyped privacy.content_readable
                    shown.append((e["kind"], d["payload"], e["created_at"]))
            parts = cast("list[dict[str, Any]]", turns.reply_parts(shown))  # pyright: ignore[reportUnknownMemberType] - untyped turns.reply_parts
        if parts:
            # A bot that org rules apply to shows that it works and its tool steps, never its reply before the reply
            # is checked and delivered (backend/org_rule_check.py).
            from .org_rule_check import watched  # pyright: ignore[reportUnknownVariableType] - org_rule_check is partly untyped: watched

            if watched(c, job["bot_id"]):
                parts = [p for p in parts if p["kind"] == "tool"]
        parts, omitted = V.live_parts(parts)
        execution = {
            "job_id": job["id"],
            "message_id": job["message_id"],
            "bot_id": job["bot_id"],
            "attempt_id": job["attempt_id"],
            "state": state,
            "label": label,
            "text": "\n\n".join(p["text"] for p in parts if p["kind"] != "tool"),
            "parts": parts,
            "from_person": bool(job["person_sent"]),
            **location,
        }
        if omitted:
            execution["parts_omitted"] = omitted
        if waiting:
            execution["waiting"] = waiting
        if readiness_reason:
            execution["readiness_reason"] = readiness_reason
        if state in ("leased", "running") and job["attempt_started_at"]:
            execution["started_at"] = job["attempt_started_at"]  # the chat counts the turn's time from it
    return execution
