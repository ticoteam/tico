# pyright: strict
"""Schedules, runs and limits: the hosted bots' crons, each run's record on `attempts`, its streamed text, and the
rate-limit window a runner reports.

Split out of hubdb.py, which re-exports every name here, so `H.turn_start` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's helpers
(`now`, `new_id`, `refuse`, `event`...) through `_H()` when it runs, so a test that patches `H.now` patches them too.
"""

from typing import Any, cast

from . import hubdb_core
from .hubdb_core import hub as _H

_core: Any = hubdb_core  # its actor helpers are untyped: bound as Any, as strict modules read them
actor_id = _core.actor_id
actor_kind = _core.actor_kind
is_bot = _core.is_bot


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "schedule_sync",
    "schedule_fired",
    "schedules",
    "rate_limit_set",
    "rate_limits",
    "TURN_SELECT",
    "LEASE",
    "turn",
    "turn_start",
    "USAGE_REASONS",
    "NO_USAGE",
    "turn_finish",
    "delta_append",
    "deltas",
    "prune_deltas",
]


def schedule_sync(conn: Any, actor: Any, entries: list[dict[str, Any]] | None):
    """The hosted bots' crons, from their `bot.yaml`. Replaces the rows for the bots named."""
    H = _H()
    H._writer(conn, actor)
    # A schedule names its bot by id; a computer may still send the slug.
    entries = [
        {
            **e,
            "bot": cast("dict[str, Any]", H.resolve_bot(conn, str(e["bot"])) or {}).get("id", actor_id(str(e["bot"]))),
        }
        for e in (entries or [])
        if (e or {}).get("bot")
    ]
    touched = sorted({str(e["bot"]) for e in entries})
    for slug in touched:
        conn.execute("DELETE FROM schedules WHERE bot=?", (slug,))
    out: list[dict[str, Any]] = []
    for e in entries:
        row = {
            "id": H.new_id(),
            "bot": str(e["bot"]),
            "cron": str(e.get("cron") or ""),
            "title": str(e.get("title") or ""),
            "playbook": str(e.get("playbook") or ""),
            "last_fired_at": e.get("last_fired_at"),
            "next_due_at": e.get("next_due_at"),
        }
        conn.execute(
            "INSERT INTO schedules (id, bot, cron, title, playbook, last_fired_at, next_due_at) "
            "VALUES (:id, :bot, :cron, :title, :playbook, :last_fired_at, :next_due_at)",
            row,
        )
        out.append(row)
    H.event(conn, actor, "schedule.sync", ",".join(touched), {"count": len(out)})
    return out


def schedule_fired(conn: Any, actor: Any, schedule_id: Any, next_due: Any = None):
    H = _H()
    H._writer(conn, actor)
    conn.execute(
        "UPDATE schedules SET last_fired_at=?, next_due_at=COALESCE(?, next_due_at) WHERE id=?",
        (H.now(), next_due, schedule_id),
    )
    H.event(conn, actor, "schedule.fired", schedule_id)
    return H._one(conn, "SELECT * FROM schedules WHERE id=?", (schedule_id,))


def schedules(conn: Any, bot_slug: Any = None):
    H = _H()
    if bot_slug:
        found: dict[str, Any] | None = H.resolve_bot(conn, bot_slug)
        return H._rows(
            conn.execute(
                "SELECT * FROM schedules WHERE bot=? ORDER BY title", ((found or {}).get("id") or actor_id(bot_slug),)
            )
        )
    return H._rows(conn.execute("SELECT * FROM schedules ORDER BY bot, title"))


def rate_limit_set(
    conn: Any, actor: Any, runtime: Any, used_percent: Any = None, window_minutes: Any = None, resets_at: Any = None
):
    """What a daemon reports about its account's window."""
    H = _H()
    H._writer(conn, actor)
    row = {
        "runtime": str(runtime),
        "used_percent": used_percent,
        "window_minutes": window_minutes,
        "resets_at": resets_at,
        "updated_at": H.now(),
    }
    conn.execute(
        "INSERT INTO rate_limits (runtime, used_percent, window_minutes, resets_at, updated_at) "
        "VALUES (:runtime, :used_percent, :window_minutes, :resets_at, :updated_at) "
        "ON CONFLICT(runtime) DO UPDATE SET "
        "used_percent=COALESCE(:used_percent, used_percent), "
        "window_minutes=COALESCE(:window_minutes, window_minutes), "
        "resets_at=COALESCE(:resets_at, resets_at), updated_at=:updated_at",
        row,
    )
    H.event(conn, actor, "rate_limit.set", runtime, {"used_percent": used_percent})
    return H._one(conn, "SELECT * FROM rate_limits WHERE runtime=?", (str(runtime),))


def rate_limits(conn: Any):
    H = _H()
    return H._rows(conn.execute("SELECT * FROM rate_limits ORDER BY runtime"))


# A run's record as it reads in answers (`/api/turns`, H.turns, turn_start/turn_finish): its attempts row under the
# names a run record had before it moved onto `attempts` (migration 0072). `job_id IS NULL OR trigger IS NOT NULL`
# marks a run that has a record: the claim writes `trigger` with the lease, and a run recorded with no lease has no job.
# An attempt with a job and no trigger failed before its record was written (old history) and has none.
TURN_SELECT = (
    "id, bot_id AS bot, thread_id, created_at AS started_at, settled_at AS finished_at, trigger, "
    "message_id, task_id, exit, summary, input_tokens, cached_tokens, cache_write_tokens, output_tokens, "
    "usage_model AS model, "
    "provider, est_cost_usd, billing, trigger_kind, trigger_source, writes, outcome, did_nothing, purpose, "
    "rotated, session_kind, session_why, prompt_tokens, usage_reason, rule_id, "
    # The run's notes lists (backend/run_triggers.py notes): a table of its own, keyed by the run.
    "(SELECT offered FROM attempt_notes WHERE attempt_id=attempts.id) AS notes_offered, "
    "(SELECT sent FROM attempt_notes WHERE attempt_id=attempts.id) AS notes_sent"
)


LEASE = ("job_id", "runner_id", "generation", "token_hash", "state", "lease_until", "lane")


def turn(conn: Any, turn_id: Any):
    """One run's record (TURN_SELECT), or None."""
    H = _H()
    return H._one(
        conn, f"SELECT {TURN_SELECT} FROM attempts WHERE id=? AND (job_id IS NULL OR trigger IS NOT NULL)", (turn_id,)
    )


def turn_start(
    conn: Any,
    actor: Any,
    bot_slug: Any,
    thread_id: Any = None,
    trigger: Any = "message",
    message_id: Any = None,
    task_id: Any = None,
    trigger_kind: Any = None,
    trigger_source: Any = None,
    purpose: Any = None,
    rule_id: Any = None,
    lease: dict[str, Any] | None = None,
    attempt_id: Any = None,
):
    """A run on a bot's thread: its attempts row, with what woke it. Replaces the legacy dispatcher's `runs.jsonl`
    record. `trigger_kind` is what woke it (backend/run_triggers.py TRIGGERS) and `trigger_source` the event that did.
    `purpose` is what the run is for; the caller names it, or the bot and trigger map in run_triggers does.
    `rule_id` is the wake rule that started it (backend/rules.py). `lease` is the claim's lease (LEASE: job_id,
    runner_id, generation, token_hash, state, lease_until, lane), written in the same row; without it (the demo seed)
    the run has no lease. `attempt_id` is the id the claim already charged the run's limits by (limits.take)."""
    H = _H()
    H._writer(conn, actor)
    slug = actor_id(bot_slug) if actor_kind(bot_slug) else str(bot_slug).strip()
    if is_bot(actor) and actor_id(actor) != slug:
        H.refuse(conn, actor, "identity", f"{actor_id(actor)} may only record its own turns")
    row = {
        "id": attempt_id or H.new_id(),
        "bot_id": slug,
        "thread_id": thread_id,
        "created_at": H.now(),
        # A run record is told from a bare lease by its trigger, so it always has one.
        "trigger": trigger or "message",
        "message_id": message_id,
        "task_id": task_id,
        "trigger_kind": trigger_kind or "other",
        "trigger_source": trigger_source,
        "purpose": H.RT.clean_purpose(purpose) or H.RT.purpose_for(slug, trigger_kind or "other"),
        "rule_id": (str(rule_id)[:80] if rule_id else None),
        "writes": 0,
        **{k: v for k, v in (lease or {}).items() if k in LEASE},
    }
    conn.execute(f"INSERT INTO attempts ({', '.join(row)}) VALUES ({', '.join(':' + k for k in row)})", row)
    H.event(
        conn,
        actor,
        "turn.start",
        row["id"],
        {"bot": slug, "trigger": trigger, "trigger_kind": row["trigger_kind"], "purpose": row["purpose"]},
    )
    return turn(conn, row["id"])


# Why a finished run's usage says 0 tokens or no cost (`attempts.usage_reason`). Usage is written on every finish, so a
# sum over input_tokens, cached_tokens, cache_write_tokens, output_tokens and est_cost_usd counts every run, failed and
# stopped ones too. cache_write_tokens is NULL on a run whose runner did not count cache writes apart (an older runner):
# its input_tokens include them.
USAGE_REASONS = {
    "usage_unreported": "its runner sent a result with no token counts (the harness reported none)",
    "usage_limited": "the runtime refused the turn on a usage limit and reported no tokens",
    "no_result": "its runner never sent a result (the lease ran out, or a restore ended it)",
    "cost_unpriced": "tokens were counted, but its model has no list price, so est_cost_usd is null",
}


NO_USAGE = {"input_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "est_cost_usd": 0.0}


# A run that ends without having started or done anything: no start, no write, no tool call.
UNSTARTED_SQL = (
    "SELECT 1 FROM attempts a WHERE a.id=? AND a.started_at IS NULL AND coalesce(a.writes,0)=0 "
    "AND NOT EXISTS (SELECT 1 FROM attempt_events e WHERE e.attempt_id=? AND e.kind='tool')"
)


# What a finished run's usage sets on its `attempts` row, by the name the usage gives each figure.
USAGE_COLUMNS = {
    "input_tokens": "input_tokens",
    "cached_tokens": "cached_tokens",
    "cache_write_tokens": "cache_write_tokens",
    "output_tokens": "output_tokens",
    "usage_model": "model",
    "provider": "provider",
    "est_cost_usd": "est_cost_usd",
    "billing": "billing",
    "prompt_tokens": "prompt_tokens",
}
USAGE_SET = "".join(f", {column}=:{name}" for column, name in USAGE_COLUMNS.items()) + ", usage_reason=:usage_reason"


def turn_finish(
    conn: Any,
    actor: Any,
    turn_id: Any,
    exit_code: Any = "ok",
    summary: Any = None,
    usage: Any = None,
    usage_reason: Any = "usage_unreported",
    attempt: Any = None,
):
    """Close a turn. `exit_code` is the `exit` column (`exit` is a builtin, not a keyword here).
    `usage` is what the run cost in tokens: input_tokens (uncached, without cache writes), cached_tokens,
    cache_write_tokens (None when its runner did not count them apart), output_tokens, model, provider,
    est_cost_usd and billing (see USAGE_SCHEMA), and prompt_tokens, its newest request's prompt when known.
    Without `usage` the run is recorded at 0 tokens and $0 with `usage_reason` (USAGE_REASONS) saying why; never
    left blank. `attempt`: the run's `attempts` row as a caller that needs no record back read it in this transaction.
    What it says of the run before it ended (its bot, task and start) is then not read again, and None is returned."""
    H = _H()
    H._writer(conn, actor)
    ts = H.now()
    # Once a run's usage is kept as facts the first report stands for its own row too: a late result (or a lease
    # that ran out after the result) leaves the columns the facts were taken from as they are.
    recorded = conn.execute(
        "SELECT 1 FROM usage_facts WHERE run_id=? AND source='estimate' LIMIT 1", (turn_id,)
    ).fetchone()
    measured = usage or None
    if usage:
        reason = "cost_unpriced" if usage.get("est_cost_usd") is None else None
    else:
        reason, usage = usage_reason, NO_USAGE
    ended = {"settled_at": ts, "exit": exit_code, "summary": summary, "id": turn_id}
    if not recorded:
        ended |= {key: usage.get(key) for key in USAGE_COLUMNS.values()} | {"usage_reason": reason}
    # One write for the whole end. SETTLE_SQL is whether it acted, from what it wrote and its task's state as it ends
    # (backend/run_triggers.py): neither is among the columns set here, so it reads them as they stand.
    conn.execute(
        f"UPDATE attempts SET settled_at=:settled_at, exit=:exit, summary=:summary, {H.RT.SETTLE_SQL}"
        + ("" if recorded else USAGE_SET)
        + " WHERE id=:id",
        ended,
    )
    if (attempt is None or attempt["started_at"] is None) and conn.execute(
        UNSTARTED_SQL, (turn_id, turn_id)
    ).fetchone():
        from . import limits

        limits.release_action(conn, turn_id)  # it ended before it started: the limits it was charged give the run back
    if attempt is None:
        row = record = turn(conn, turn_id)
    else:
        record = None
        # The same runs `turn` finds a record for, under the names it gives them (TURN_SELECT).
        row = (
            {
                "id": turn_id,
                "bot": attempt["bot_id"],
                "task_id": attempt["task_id"],
                "started_at": attempt["created_at"],
            }
            if attempt["job_id"] is None or attempt["trigger"] is not None
            else None
        )
    if measured and not recorded:
        # One append-only fact per segment it measured (backend/usage_facts.py); every usage reader sums those.
        from . import usage_facts

        facts: Any = usage_facts  # untyped: read through Any, as strict modules read it
        facts.record_run(conn, row, measured, ts, unrecorded=True)
    if row:
        conn.execute("UPDATE bots SET last_turn_at=? WHERE id=?", (ts, row["bot"]))
        conn.execute("UPDATE bot_status SET last_turn_at=?, updated_at=? WHERE bot=?", (ts, ts, row["bot"]))
    from . import run_diagnostics

    diagnostics: Any = run_diagnostics  # untyped: read through Any, as strict modules read it
    diagnostics.finish(conn, turn_id, exit_code, summary)
    H.event(conn, actor, "turn.finish", turn_id, {"exit": exit_code, "est_cost_usd": usage.get("est_cost_usd")})
    return record


def delta_append(conn: Any, actor: Any, turn_id: Any, text: Any, kind: Any = "text"):
    """Streamed text or thought while a run goes. Pruned after an hour by `prune_deltas`."""
    H = _H()
    seq = (
        conn.execute("SELECT COALESCE(MAX(seq), 0) FROM deltas WHERE attempt_id=?", (turn_id,)).fetchone()[0] or 0
    ) + 1
    row = {
        "id": H.new_id(),
        "attempt_id": turn_id,
        "seq": seq,
        "kind": kind,
        "text": str(text or ""),
        "created_at": H.now(),
    }
    conn.execute(
        "INSERT INTO deltas (id, attempt_id, seq, kind, text, created_at) "
        "VALUES (:id, :attempt_id, :seq, :kind, :text, :created_at)",
        row,
    )
    return row


def deltas(conn: Any, turn_id: Any, since_seq: Any = 0):
    H = _H()
    return H._rows(conn.execute("SELECT * FROM deltas WHERE attempt_id=? AND seq>? ORDER BY seq", (turn_id, since_seq)))


def prune_deltas(conn: Any, before: Any = None):
    """Deltas are the only rows that go: they are a stream, not a record (rule 9)."""
    H = _H()
    cutoff = before or H.shift(H.now(), hours=-1)
    n = conn.execute("DELETE FROM deltas WHERE created_at < ?", (cutoff,)).rowcount
    return n
