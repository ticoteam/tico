"""Transactions over the existing Hub domain layer."""

import hashlib
import heapq
import logging
import json
import os
import sqlite3
import threading
import time
import weakref
from collections import deque
from contextlib import ExitStack, contextmanager
from typing import cast

import yaml

from . import bot_settings as BS
from . import hubdb as H
from . import message_links
from . import people as P
from . import sources as SRC

# A message to a bot queues its job in Python, in the writer's transaction: backend/enqueue.py.


def reject_probe(who, text):
    from .models_base import is_probe_text

    if H.is_bot(who.actor) and is_probe_text(text):
        raise Problem("probe_text", "Give the actual message or note. Use --dry-run to check a CLI write.", 422)


class _PreviewRollback(Exception):
    """Leave the transaction through its rollback path, including its after-commit hooks."""


def refused(c, identity, exc, savepoint="domain_write"):
    """Undo a refused domain write, keep its audit (and rule 8's count), and say what answers it. `savepoint` is the
    write undone: the whole request's, or one task's of a bulk change (app.py task_bulk), which goes on to the next."""
    c.execute("ROLLBACK TO " + savepoint)
    c.execute("RELEASE " + savepoint)
    # Preserve refusal auditing, but never a partial domain operation.
    token = H.PRIVATE_WRITE.set(getattr(exc, 'private', False))
    try:
        H.refuse(
            c,
            identity.actor,
            exc.rule,
            exc.detail,
            exc.severity,
            task=getattr(exc, 'task', None),
            scope=getattr(exc, 'scope', None),
            context=getattr(exc, 'context', None),
            stored=getattr(exc, 'stored', None),
        )
    except H.Refused:
        pass
    finally:
        H.PRIVATE_WRITE.reset(token)
    return refusal_problem(exc)


def refusal_problem(exc):
    """The Problem a refusal answers with, for a write that does not go through `mutate` (it has no savepoint to undo
    and keeps no audit of its own): a refusal is always a clean 4xx, never an uncaught error."""
    # The engine's refusals (a rule that starts with `task_`) are 409: the task is not where the caller thought, or
    # the move is not allowed now. What is missing, the commands allowed next and the task's version ride in `extra`
    # (docs/dev/pipelines-v3-cutover.md, "HTTP").
    if str(exc.rule).startswith("task_"):
        status = 409
    elif exc.rule == "not-found":
        status = 404
    elif exc.rule in ("identity", "label", "escape", "quarantined", "close"):
        status = 403
    else:
        status = 422
    return Problem(
        exc.rule, exc.detail, status, retryable=getattr(exc, "retryable", False), extra=getattr(exc, "extra", None)
    )


def replayed_refusal(c, principal, result):
    """A replayed receipt. One of a refusal that kept less than its caller was told (a private task's words, the name
    of a private sub-task) says what is missing and the commands allowed next again, from the task as it is now, when
    `principal` may read it (task_engine.refusal_extra). Anything else is the receipt as kept."""
    refusal = result.get("_refusal") if isinstance(result, dict) else None
    again = refusal.get("again") if isinstance(refusal, dict) else None
    if not again or not isinstance(refusal, dict):
        return result
    from . import task_engine

    extra = task_engine.refusal_extra(c, principal, again)
    if extra is None:
        return result
    kept = {**(refusal.get("extra") or {}), **extra}
    if "next" not in extra:
        kept.pop("next", None)  # said again or not at all: the kept list may offer what is no longer allowed
    return {**result, "_refusal": {**refusal, "extra": kept}}


# A client retries a failed write with the same Idempotency-Key within seconds, so two
# days of stored responses is generous. Without a bound the table kept every mutating
# request's response forever: most of the database file. Operation bindings share the table
# (binding is not NULL) and are never swept: an ambiguous external call is never repeated.
IDEMPOTENCY_RETENTION_HOURS = 48


# Polls carry nothing a retry could double: a replayed heartbeat or lease renewal just
# answers again, and an empty claim handed out no lease. They arrive every 15 s per runner
# (the heartbeat reply carries every assignment), and grew to most of the database file. A claim that leased a job stays replayable so a lost reply cannot
# strand the lease.
# A running turn asks for steering input every few seconds, and almost every answer is empty; an answer that
# took input stays replayable. Output events replay by their own sequence numbers (execution.events), so a
# stored receipt for each batch only grew the table: together they were most of its writes.
# A turn refused a start place asks again under a new key until it gets one, and asking again is safe; a grant stays
# replayable so a lost reply returns the same start.
def is_poll(operation, result):
    if operation in ("/api/v2/runners/heartbeat", "/api/v2/runners/performance"):
        return True
    if operation == "/api/v2/jobs/claim":
        return isinstance(result, dict) and result.get("attempt") is None
    if not operation.startswith("/api/v2/attempts/"):
        return False
    if operation.endswith("/inputs"):
        return isinstance(result, dict) and not result.get("messages")
    if operation.endswith("/start-place"):
        return isinstance(result, dict) and not result.get("reserved")
    if operation.endswith("/complete"):
        from .channel_hooks import CLOSED_COMPLETION

        # A call's closed lease has a content-free, repeatable acknowledgement.
        return result == CLOSED_COMPLETION
    return operation.endswith(("/renew", "/events"))


def encode(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# Health rows nothing writes any more. The old snapshot backup timers (backend/operations.py) are
# replaced by Litestream wherever the container entrypoint sets TICO_BACKUP_MODE, and Health reads
# that from backend/replication.py; `processing:<runner>` has no writer at all.
SNAPSHOT_BACKUP_ROWS = ("backup", "backup-daily", "backup-monthly", "restore-check")


def retire_health_rows(c):
    """Delete health rows from retired mechanisms so they are neither shown nor alerted on. Idempotent."""
    c.execute("DELETE FROM service_health WHERE service LIKE 'processing:%'")
    if os.environ.get("TICO_BACKUP_MODE"):
        c.execute(
            f"DELETE FROM service_health WHERE service IN ({','.join('?' * len(SNAPSHOT_BACKUP_ROWS))})",
            SNAPSHOT_BACKUP_ROWS,
        )


SWEEP_BATCH = 500  # rows a clean-up with its own loop takes per write transaction
# A clean-up's write holds the one writer and every save queues behind it, so it is bounded by time, not by rows: a
# deletion is 0.2 ms a row on warm pages and 9 ms on cold ones (six indexes on `events`), and no one row count fits both.
SWEEP_HOLD = 0.03  # seconds after which a write commits and lets the saves already waiting go first
SWEEP_STEP = 10  # rows deleted between two looks at the clock
# Then it rests. Back to back, a clean-up's writes keep the backup (Litestream) from checkpointing until the last one is
# done: about 27,000 pages were waiting by then on TIDY, and one checkpoint wrote them all while holding the writer for
# 3-5 s, every hour. Resting in proportion keeps that backlog small on a slow disk too.
SWEEP_REST = 3  # times as long as a write took, commit included
SWEEP_REST_MAX = 1.0  # seconds


def delete_rows(store, table, rowids, still="1", args=()):
    """Delete these rows of `table`, found outside the write lock, where `still` holds, in writes of about SWEEP_HOLD
    with a rest after each; returns the count."""
    deleted = at = 0
    while at < len(rowids):
        with store.transaction() as c:
            began = time.perf_counter()
            until = began + SWEEP_HOLD
            while True:
                part = rowids[at : at + SWEEP_STEP]
                at += len(part)
                sql = f"DELETE FROM {table} WHERE rowid IN ({','.join('?' * len(part))}) AND {still}"
                deleted += c.execute(sql, (*part, *args)).rowcount
                if at >= len(rowids) or time.perf_counter() >= until:
                    break
        _sleep(min(SWEEP_REST * (time.perf_counter() - began), SWEEP_REST_MAX))
    return deleted


def delete_where(store, table, where, args, batch=5000):
    """Delete the rows of `table` that `where` holds for, found `batch` at a time; returns the count."""
    deleted = 0
    while True:
        with store.read() as c:
            sql = f"SELECT rowid FROM {table} WHERE {where} LIMIT ?"
            found = [row[0] for row in c.execute(sql, (*args, batch))]
        deleted += delete_rows(store, table, found, where, args)
        if len(found) < batch:
            return deleted


def sweep_idempotency(store, now=None):
    """Delete idempotency rows past the retry window; returns the count."""
    cutoff = H.shift(now or H.now(), hours=-IDEMPOTENCY_RETENTION_HOURS)
    return delete_where(store, "idempotency", "binding IS NULL AND created_at<?", (cutoff,))


DELTA_RETENTION_DAYS = 1
DELTA_SWEEP_MAX = 200_000  # rows one hourly pass deletes at most, so a first backlog drains over hours
# A run the creation-order walk passes before it can be swept (still running, finished inside the retention, held for
# review, not yet settled) waits in a list beside the walk's mark and is looked at again first on each pass. The list
# keeps the newest SWEEP_WAITING_MAX and lets go of a run begun more than SWEEP_WAITING_DAYS ago, which keeps its rows.
SWEEP_WAITING_MAX = 2000
SWEEP_WAITING_DAYS = 30
SWEEP_RUN_PAGE = 200  # runs read per read transaction
_UNCERTAIN = "EXISTS(SELECT 1 FROM jobs j WHERE j.attempt_id=a.id AND j.state='uncertain')"


def _sweep_runs(store, key, ready, wait, pieces, created_before, cutoff, at, batch, most):
    """Delete the attempt_events `pieces` (SQL over that table) holds for, of every run that `ready` (SQL over
    `attempts a`, `:cutoff` bound) holds for; returns the count.

    Runs begun before `created_before` are walked in creation order from the mark kept under `key`, so a pass never
    rescans the table. A run passed while `wait` holds (it may still become ready) is kept under `<key>-waiting` and
    read again by id at the start of each pass, until it is swept, can no longer become ready, or is let go."""
    waiting_key = key + "-waiting"
    with store.read() as c:
        saved = dict(
            tuple(row)
            for row in c.execute("SELECT key,value FROM registry_metadata WHERE key IN (?,?)", (key, waiting_key))
        )
    # On first run after upgrade (before `<key>-waiting` exists), start from ["", ""] once so late-finishing
    # historical runs passed by an earlier cursor are swept in bounded hourly batches.
    mark = json.loads(saved[key]) if key in saved and waiting_key in saved else ["", ""]
    waiting = {ident: created for created, ident in json.loads(saved.get(waiting_key) or "[]")}
    columns = f"SELECT a.id,a.created_at,coalesce({ready},0) AS ready,coalesce({wait},0) AS wait FROM attempts a"
    deleted = 0

    def drain(ids):
        """Delete the runs' rows; whether none were left behind by the cap."""
        nonlocal deleted
        while ids and deleted < most:
            limit = min(batch, most - deleted)
            sql = f"SELECT id FROM attempt_events WHERE attempt_id IN ({','.join('?' * len(ids))}) AND {pieces} LIMIT ?"
            with store.read() as c:
                found = [row[0] for row in c.execute(sql, (*ids, limit))]
            deleted += delete_rows(store, "attempt_events", found)
            if len(found) < limit:
                return True
        return not ids

    def save():
        give_up = H.shift(at, days=-SWEEP_WAITING_DAYS)
        kept = sorted(((created, ident) for ident, created in waiting.items() if created >= give_up), reverse=True)
        with store.transaction() as c:
            for name, value in ((key, mark), (waiting_key, kept[:SWEEP_WAITING_MAX])):
                c.execute(
                    "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (name, json.dumps(value)),
                )

    names = list(waiting)
    for start in range(0, len(names), SWEEP_RUN_PAGE):
        part = names[start : start + SWEEP_RUN_PAGE]
        holes = ",".join(f":w{n}" for n in range(len(part)))
        with store.read() as c:
            rows = c.execute(
                f"{columns} WHERE a.id IN ({holes})", {"cutoff": cutoff, **{f"w{n}": v for n, v in enumerate(part)}}
            ).fetchall()
        found = {row["id"]: row for row in rows}
        for ident in part:
            if ident not in found or not (found[ident]["ready"] or found[ident]["wait"]):
                del waiting[ident]  # gone, or passed for good (its reply is not whole anywhere, nothing settled it)
        swept = [row["id"] for row in rows if row["ready"]]
        if drain(swept):
            for ident in swept:
                del waiting[ident]
    while deleted < most:
        with store.read() as c:
            rows = c.execute(
                f"{columns} WHERE a.created_at<:before AND (a.created_at,a.id)>(:at,:id) "
                f"ORDER BY a.created_at,a.id LIMIT {SWEEP_RUN_PAGE}",
                {"cutoff": cutoff, "before": created_before, "at": mark[0], "id": mark[1]},
            ).fetchall()
        if not rows or not drain([row["id"] for row in rows if row["ready"]]):
            break  # done, or the cap was reached inside this page: it is taken up again next pass
        waiting.update((row["id"], row["created_at"]) for row in rows if row["wait"] and not row["ready"])
        mark = [rows[-1]["created_at"], rows[-1]["id"]]
        if len(rows) < SWEEP_RUN_PAGE:
            break
    save()
    return deleted


def sweep_deltas(store, now=None, batch=5000, most=DELTA_SWEEP_MAX):
    """Delete the streamed text pieces (`attempt_events` kind 'delta', not a model's thought) of runs finished more
    than DELTA_RETENTION_DAYS ago, in short transactions like `sweep_idempotency`; returns the count.

    A run's pieces go only when its reply is whole elsewhere: `attempts.final_text` or a final `message` event holds
    it. A run still held for review (a job 'uncertain') keeps them: review_jobs shows its output, and
    auto_reconcile reads the deltas (hop_failed, empty_fallback_interruption) to decide. The pieces only typed the
    live reply (turns.reply_parts, read while a run is live). Thought deltas stay: a turn's steps show them (turns.py).
    Runs are walked from the mark 'delta-sweep-mark' (`_sweep_runs`); one still running, finished inside the day or
    held for review when the walk passes it waits under 'delta-sweep-mark-waiting' and is swept once it may be. One
    finished with no whole reply keeps its pieces."""
    at = now or H.now()
    whole = (
        "((a.final_text IS NOT NULL AND a.final_text<>'') OR EXISTS(SELECT 1 FROM attempt_events m "
        "WHERE m.attempt_id=a.id AND m.kind='message' AND json_valid(m.payload) "
        "AND json_extract(m.payload,'$.final')=1))"
    )
    return _sweep_runs(
        store,
        "delta-sweep-mark",
        f"a.finished_at<:cutoff AND {whole} AND NOT {_UNCERTAIN}",
        f"a.finished_at IS NULL OR a.finished_at>=:cutoff OR {_UNCERTAIN}",
        "kind='delta' AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.delta_kind') END IS NOT 'thought'",
        H.shift(at, days=-DELTA_RETENTION_DAYS - 1),  # a run finishing a day after it began is late
        H.shift(at, days=-DELTA_RETENTION_DAYS),
        at,
        batch,
        most,
    )


TOKEN_RETENTION_DAYS = 7


def sweep_tokens(store, now=None, batch=5000, most=DELTA_SWEEP_MAX):
    """Delete the `attempt_events` kind 'tokens' rows of runs finished more than TOKEN_RETENTION_DAYS ago, in short
    transactions like `sweep_deltas`; returns the count.

    Money and usage never come from these rows: a run's totals are its attempts row (input_tokens, cached_tokens,
    output_tokens, est_cost_usd, written by turn_finish), usage_facts and attempts.result. The rows go only
    once that run is settled with its totals written, and no job of the run is 'uncertain': auto_reconcile's hop_failed
    and review_jobs read them there. Runs are walked from the mark 'tokens-sweep-mark' as sweep_deltas does; one not
    yet finished a week, settled or out of review waits under 'tokens-sweep-mark-waiting'."""
    at = now or H.now()
    return _sweep_runs(
        store,
        "tokens-sweep-mark",
        "a.finished_at<:cutoff AND a.settled_at IS NOT NULL "
        f"AND (a.input_tokens IS NOT NULL OR a.usage_reason IS NOT NULL) AND NOT {_UNCERTAIN}",
        f"a.finished_at IS NULL OR a.finished_at>=:cutoff OR a.settled_at IS NULL OR {_UNCERTAIN}",
        "kind='tokens'",
        H.shift(at, days=-TOKEN_RETENTION_DAYS - 1),  # a run finishing a day after it began is late
        H.shift(at, days=-TOKEN_RETENTION_DAYS),
        at,
        batch,
        most,
    )


# The `events` log keeps every action except these bookkeeping ones, which the hourly sweep drops once they are older
# than their tier's days. Not swept, because a reader needs old rows of them: `attempt.input.moved` (the privacy
# and provenance of an old run: live_privacy, read_deps, provenance_clock), `attempt.limited` (login_holds names the
# runtime of an old limited run that kept no limit_source), `judge.call` (a decision's `ref` names it for its outcome,
# judge.record_outcome, and finance attributes Gateway decision costs from it for months awaiting reconciliation),
# `mcp.call` (tool-call stats up to 90 days, and the weekly SQL view's totals), `credential.proxied` (each proxied use's
# attempt and tool; credential_uses keeps only the last), `github.token` and `inbound.read` (security and read audits,
# like `mail.read`). `credential.revealed` and `credential.sent_to_computer` are not swept: they are the credential's
# audit trail, and their repeats are written less often (credentials.record_use). Old rows of them stay; credential_uses
# keeps each last use, so nothing reads them for it.
# Seven days: writers only, or readers that look back no further than a week (bot.drain: deploy_draining reads the
# last hour, release_deploy_drains a week at most).
EVENT_NOISE_ACTIONS = (
    "sql.query",
    "wake.skipped",
    "message.delivered",
    "message.read",
    "status.set",
    "turn.start",
    "turn.finish",
    "github.checks_read",
    "rate_limit.set",
    "attempt.fallback",
    "attempt.lease-held",
    "job.suppress",
    "bot.drain",
    "operator.deployment-undrain",
    "bot.repository_read",
)
EVENT_NOISE_RETENTION_DAYS = 7
# Thirty days: `message.notice` as before, and `github.pull_request`. Its own mark, since the old one had walked past
# every github.pull_request row already on disk.
EVENT_SWEEP_ACTIONS = ("message.notice", "github.pull_request")
EVENT_RETENTION_DAYS = 30
# Tiers added later, each with its own mark for the same reason. `visibility.chain_read` is no longer written (the
# audit_log row is the record) and nothing reads it: all of it goes. `judge.spend`: sixty-two days, the month the spend
# cap counts and the one before it (the Decide readout reads 31 days).
EVENT_LATER_TIERS = (
    ("events-retired-mark", ("visibility.chain_read",), 0),
    ("events-judge-spend-mark", ("judge.spend",), 62),
)
EVENT_SWEEP_MAX = 20000  # rows one hourly pass deletes at most; a larger backlog drains over later passes


EVENT_TIER_SQL = (
    "SELECT rowid,id,created_at FROM events INDEXED BY events_action_created_id WHERE action=? "
    "AND created_at>=? AND created_at<? ORDER BY created_at,id LIMIT ?"
)


def sweep_events(store, now=None, batch=1000, most=EVENT_SWEEP_MAX):
    """Delete the bookkeeping rows past their tier's days (EVENT_NOISE_ACTIONS after EVENT_NOISE_RETENTION_DAYS,
    EVENT_SWEEP_ACTIONS after EVENT_RETENTION_DAYS, then EVENT_LATER_TIERS); returns the count. The tiers share no
    action and keep separate marks, so each one's walk is its own. The tiers go in that order within the one `most`
    budget, so a large first backlog drains there and the next ones follow on later passes."""
    at = now or H.now()
    deleted = 0
    for key, actions, days in (
        ("events-noise-mark", EVENT_NOISE_ACTIONS, EVENT_NOISE_RETENTION_DAYS),
        ("events-sweep-30-mark", EVENT_SWEEP_ACTIONS, EVENT_RETENTION_DAYS),
        *EVENT_LATER_TIERS,
    ):
        deleted += _sweep_event_tier(store, key, actions, H.shift(at, days=-days), batch, most - deleted)
    return deleted


def _sweep_event_tier(store, key, actions, cutoff, batch, most):
    """One tier of sweep_events: the `actions` rows older than `cutoff`, walked forward in time from the mark kept
    under `key`; returns the count.

    The scan walks the index from the mark, so a pass reads only the time since the last one (and not the kept rows
    before it again). Each action is read on `events_action_created_id(action, created_at, id)`, in its order, which
    holds all the scan needs (the rowid too), so it never sorts, reads the wide audit rows nor steps past the actions it
    keeps; the first `batch` of each action, merged by (created_at, id), are the first `batch` of the tier. Events are
    only ever written with the current time, so once a pass has reached the cutoff, nothing older than it is left
    behind."""
    if most <= 0:
        return 0
    with store.read() as c:
        saved = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    mark = json.loads(saved[0]) if saved else ""
    deleted = 0
    while deleted < most:
        size = min(batch, most - deleted)  # the pass's budget is a bound, never passed by a last full batch
        with store.read() as c:
            found = []
            for action in actions:
                found += c.execute(EVENT_TIER_SQL, (action, mark, cutoff, size)).fetchall()
        rows = sorted(found, key=lambda row: (row["created_at"], row["id"]))[:size]
        if not rows:
            mark = cutoff
            break
        removed = delete_rows(store, "events", [row["rowid"] for row in rows])
        deleted += removed
        mark = rows[-1]["created_at"]
        if len(rows) < size:
            mark = cutoff
            break
        if not removed:
            break  # the rows left the table under the scan: the next pass starts again from the mark
    with store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(mark)),
        )
    return deleted


# Credential use rows written before credentials.record_use kept one per run, not one per USE_WINDOW. This one-time
# trim brings them to that grain: per (credential, actor, bot), in ts order, a row is kept when it is the pair's first
# or USE_WINDOW after the last kept one, which is the rule record_use applies from now on. A row record_use always
# writes (a reveal with no attempt, a computer send by a model key) is kept and counts as the pair's last write, as it
# did then. Person reveals are never touched. Rows at or after the first pass's time are not walked: the deploy's rows
# are already at the new grain. Passes resume from the credential after the last finished one (registry_metadata).
# Paced, not back to back: a batch of 500 deletes plus the WAL checkpoint it triggers held the writer gate for 5-7 s on
# TIDY's first pass (scheduler.py:437), so writers waited up to 9 s against the 10 s WRITE_WAIT. 200 rows per write, then
# a pause, lets writers in between batches.
TRIM_BATCH = 200  # deletes per write transaction
TRIM_PAUSE = 0.5  # seconds slept after each write transaction
TRIM_PAGE = 2000  # rows read per read transaction
TRIM_READ_PAUSE = 0.05  # seconds slept between read pages
TRIM_MAX = 50_000  # deletes one hourly pass makes at most


def _sleep(seconds):
    """The pauses go through here, so a test replaces this and not time.sleep for the whole process."""
    time.sleep(seconds)


TRIM_ACTIONS = ("credential.revealed", "credential.sent_to_computer")
TRIM_MARK = "credential-use-trim"


def _use_key(actor, detail_json):
    """(bot, windowed) of one row, as credentials.record_use keys it and decides whether it writes."""
    try:
        detail = json.loads(detail_json) if detail_json else {}
    except ValueError:
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    bot = str(detail.get("bot") or "") or (actor[4:] if actor.startswith("bot:") else "")
    windowed = detail.get("use") == "watcher" or bool(detail.get("attempt"))
    return bot, windowed


def _trim_stream(store, action, target, before, page):
    """One action's rows of one credential before `before`, oldest first, a page per read transaction. Keyset on ts
    (events_action_target: action, target, ts); ids already yielded at the page's last ts are skipped on the next."""
    last, seen = "", set()
    while True:
        limit = page + len(seen)
        with store.read() as c:
            rows = c.execute(
                "SELECT rowid,id,created_at,actor,detail FROM events WHERE action=? AND target=? "
                "AND created_at>=? AND created_at<? ORDER BY created_at LIMIT ?",
                (action, target, last, before, limit),
            ).fetchall()
        fresh = [row for row in rows if not (row["created_at"] == last and row["id"] in seen)]
        yield from fresh
        if len(rows) < limit or not fresh:
            return
        _sleep(TRIM_READ_PAUSE)
        last = rows[-1]["created_at"]
        seen = {row["id"] for row in rows if row["created_at"] == last}


def _trim_target(store, target, before, batch, budget, page):
    """Walk one credential's rows in ts order and delete the ones record_use would not have written. Returns
    (deleted, finished). When `budget` runs out first the walk stops, and the next pass walks the credential again:
    the rows it kept decide the same again, so nothing already passed is deleted twice."""
    from .credentials import USE_WINDOW

    last, doomed, deleted = {}, [], 0
    streams = [_trim_stream(store, action, target, before, page) for action in TRIM_ACTIONS]
    for row in heapq.merge(*streams, key=lambda row: (row["created_at"], row["id"])):
        actor = row["actor"] or ""
        if actor.startswith("human:"):
            continue
        bot, windowed = _use_key(actor, row["detail"])
        key = (actor, bot)
        prev = last.get(key)
        gap = None
        if prev is not None and windowed:
            at, was = H.parse_ts(row["created_at"]), H.parse_ts(prev)
            gap = (at - was).total_seconds() if at and was else None
        if not windowed or prev is None or gap is None or gap >= USE_WINDOW:
            last[key] = row["created_at"]
            continue
        doomed.append(row["rowid"])
        if len(doomed) >= min(batch, budget - deleted):
            deleted += _trim_flush(store, doomed)
            doomed = []
            if deleted >= budget:
                return deleted, False
    if doomed:
        deleted += _trim_flush(store, doomed)
    return deleted, True


def _trim_flush(store, rowids):
    with store.transaction() as c:
        deleted = c.execute(f"DELETE FROM events WHERE rowid IN ({','.join('?' * len(rowids))})", rowids).rowcount
    _sleep(TRIM_PAUSE)
    return deleted


def _trim_next_target(store, after):
    """The next credential after `after` (in id order) with a row of a trimmed action, or None."""
    found = []
    for action in TRIM_ACTIONS:
        with store.read() as c:
            row = c.execute(
                "SELECT target FROM events WHERE action=? AND target>? ORDER BY target LIMIT 1", (action, after)
            ).fetchone()
        if row:
            found.append(row[0])
    return min(found) if found else None


def _trim_save(store, mark):
    with store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (TRIM_MARK, json.dumps(mark)),
        )


def sweep_credential_uses(store, now=None, batch=TRIM_BATCH, most=TRIM_MAX, page=TRIM_PAGE):
    """One pass of the credential-use trim (see TRIM_BATCH above): deletes at most `most` rows and returns the count.
    The mark holds the pass's `before` (fixed at the first pass), the last finished credential, and `done` once every
    credential is finished; a finished trim costs one read. Each pass is a few read transactions and one short write
    per `batch` rows, so writers wait about as long as they do for sweep_events."""
    with store.read() as c:
        saved = c.execute("SELECT value FROM registry_metadata WHERE key=?", (TRIM_MARK,)).fetchone()
    mark = json.loads(saved[0]) if saved else None
    if mark and mark.get("done"):
        return 0
    if mark is None:
        mark = {"before": now or H.now(), "after": ""}
        _trim_save(store, mark)
    before, after, deleted = mark["before"], mark["after"], 0
    while deleted < most:
        target = _trim_next_target(store, after)
        if target is None:
            _trim_save(store, {"before": before, "after": after, "done": True})
            break
        count, finished = _trim_target(store, target, before, batch, most - deleted, page)
        deleted += count
        if not finished:
            break
        after = target
        _trim_save(store, {"before": before, "after": after})
    return deleted


# Pages returned to the disk per write transaction: 200 x 4 KB = 800 KB. The writer gate is held for one step at a time,
# and each page may be a read and a write of its own, so a step is kept to what cold pages can bear.
VACUUM_STEP_PAGES = 200
# Free pages kept in the file for reuse, so the next writes take them without growing the file again.
VACUUM_FLOOR_PAGES = 1000
VACUUM_PASS_MAX = 256 * 1024 * 1024  # bytes one hourly pass returns at most; the rest waits for the next pass
_vacuum_hint_logged = False


def reclaim_free_pages(store, step=VACUUM_STEP_PAGES, floor=VACUUM_FLOOR_PAGES, most=VACUUM_PASS_MAX):
    """Return the free pages the sweeps leave behind to the disk (PRAGMA incremental_vacuum); returns the pages returned.

    Only a file with auto_vacuum=INCREMENTAL (hubdb.connect sets it on every new file) is touched, and any other file
    costs one read. Never a full VACUUM. Each step is its own write transaction with a rest after it, as in `delete_rows`,
    and the pass stops at `floor` free pages or `most` bytes, whichever comes first."""
    global _vacuum_hint_logged
    with store.read() as c:
        mode = c.execute("PRAGMA auto_vacuum").fetchone()[0]
        if mode != 2:
            if not _vacuum_hint_logged:
                _vacuum_hint_logged = True
                logging.getLogger(__name__).info(
                    "hub database has auto_vacuum=%s: a VACUUM would let the sweeps' freed pages go back to the disk",
                    mode,
                )
            return 0
        page = c.execute("PRAGMA page_size").fetchone()[0]
    budget = most // page
    returned = 0
    while returned < budget:
        # The freelist is read inside the write transaction, so a concurrent delete's pages are counted too.
        with store.transaction() as c:
            began = time.perf_counter()
            free = c.execute("PRAGMA freelist_count").fetchone()[0]
            n = min(step, free - floor, budget - returned)
            if n <= 0:
                break
            removed = len(c.execute(f"PRAGMA incremental_vacuum({int(n)})").fetchall())
        returned += removed
        if not removed:
            break
        _sleep(min(SWEEP_REST * (time.perf_counter() - began), SWEEP_REST_MAX))
    return returned


def readiness_document(value):
    """Return the canonical runner-readiness shape, including legacy heartbeats: a new document on every call, which
    the caller may change. A reader asking for a stored computer's document again in one snapshot uses
    read_cache.readiness instead, which parses it once."""
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = {}
    value = value if isinstance(value, dict) else {}
    if value.get("schema_version") in (0, 1) and isinstance(value.get("bots"), dict):
        return value
    return {
        "schema_version": 0,
        "runtimes": {},
        "bots": {
            str(bot): {
                "ready": ready is True,
                "runtime": "",
                "model": "",
                "repository_present": ready is True,
                "repository_revision": "",
                "configuration_valid": ready is True,
                "problems": [],
            }
            for bot, ready in value.items()
            if isinstance(ready, bool)
        },
    }


def bot_readiness(value, bot):
    row = readiness_document(value).get("bots", {}).get(bot)
    return row if isinstance(row, dict) else {"ready": False, "problems": ["No readiness report from this computer"]}


def repo_url(repo, github_owner=""):
    """The browsable Git address of a stored bot repository: a URL as given, `owner/name`
    under github.com, or a bare name under the environment's GitHub owner."""
    repo = str(repo or "").strip()
    if repo.startswith("http://") or repo.startswith("https://"):
        return repo
    if "/" in repo:
        return "https://github.com/" + repo
    if repo and github_owner:
        return "https://github.com/" + github_owner + "/" + repo
    return ""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def message_page(c, cid, *, before=None, since=None, limit=200):
    """Newest page, in display order; rowid breaks ties for messages in the same millisecond. A
    deleted task comment is left out: this page is also what a bot's run is handed. `cid` may be
    a list of conversations (a task's history across a merged room and its Home)."""
    cids = list(cid) if isinstance(cid, (list, tuple)) else [cid]
    where = "conversation_id IN (%s)" % ",".join("?" * len(cids))
    clauses, args = [where, "deleted_at IS NULL"], list(cids)
    if before:
        anchor = c.execute("SELECT rowid FROM messages WHERE id=? AND " + where, (before, *cids)).fetchone()
        if not anchor:
            raise Problem("cursor", "Message cursor does not belong to this conversation", 422)
        clauses.append("rowid<?")
        args.append(anchor[0])
    if since:
        clauses.append("created_at>?")
        args.append(since)
    rows = c.execute(
        "SELECT * FROM messages WHERE " + " AND ".join(clauses) + " ORDER BY rowid DESC LIMIT ?", (*args, limit + 1)
    ).fetchall()
    more = len(rows) > limit
    messages = [{**dict(r), "refs": json.loads(r["refs"] or "{}")} for r in reversed(rows[:limit])]
    return {"messages": messages, "has_more": more, "next_before": messages[0]["id"] if more and messages else None}


def seed_operator(slug, team, roster, owner):
    """Who runs a bot's machines on a first import: the person who claims that bot or its team
    in people.yaml, else the environment owner. A company-wide `*` claim is not a team claim."""
    wanted = {x for x in (slug, team) if x}
    claimed = [p for p in roster["people"] if wanted & set(p["primary_for"])]
    return claimed[0]["id"] if claimed else owner


class Problem(Exception):
    """A refusal the caller can act on. `extra` carries the one fact the page needs to offer the
    next move - the card a duplicate feature request already has, for instance - and is serialized
    beside the code and the detail. Nothing secret goes in it."""

    def __init__(self, code, detail, status=400, retryable=False, extra=None):
        super().__init__(detail)
        self.code, self.detail, self.status, self.retryable = code, detail, status, retryable
        self.extra = extra or {}


# The 40 request threads (anyio's default): a burst reuses warm connections instead of opening ones that parse the whole
# schema first. Each keeps up to CACHE_MIB of page cache (cache_size below), so this also bounds that memory.
POOL_IDLE = 64  # read connections kept open between reads
POOL_WARM = 16  # of those, the ones that keep their page cache


def _cache_mib():
    """Each connection's page cache in MiB (TICO_SQLITE_CACHE_MIB, 8 by default): every open connection may fill its
    own, so 40 busy readers hold up to 40 times this."""
    try:
        return max(1, int(os.environ.get("TICO_SQLITE_CACHE_MIB", "8")))
    except ValueError:
        return 8


def _argument(args, kwargs, at, name):
    return args[at] if len(args) > at else kwargs.get(name)


# A caller's progress handler, authorizer or function, and whether the call clears it: what one caller installs for its
# own read and clears again before giving the connection back. A connection still holding one is closed, not reused.
_SCOPED = {
    "set_progress_handler": lambda a, k: ("progress", _argument(a, k, 0, "progress_handler") is None),
    "set_authorizer": lambda a, k: ("authorizer", _argument(a, k, 0, "authorizer_callback") is None),
    "create_function": lambda a, k: (
        ("function", str(_argument(a, k, 0, "name")).lower(), _argument(a, k, 1, "narg")),
        _argument(a, k, 2, "func") is None,
    ),
}


def _pooled(base):
    """`base` for pooled reads: one a caller changed (an aggregate, a collation, a trace, a pragma that lasts) is closed
    after its read instead of reused, so no state reaches another caller's read. A progress handler, an authorizer or a
    function the caller cleared again goes back to the pool; one left installed, or whose clearing failed, does not."""

    def scoped(name):
        method = getattr(base, name)

        def changed(self, *args, **kwargs):
            key, clears = _SCOPED[name](args, kwargs)
            if hasattr(self, "read_cache"):
                self.read_cache.clear()
            if not clears:
                self.installed = self.installed | {key}
                return method(self, *args, **kwargs)
            # Counted as cleared only once SQLite accepted it: removing a function a statement still runs fails.
            result = method(self, *args, **kwargs)
            self.installed = self.installed - {key}
            return result

        return changed

    def taint(name):
        method = getattr(base, name)

        def changed(self, *args, **kwargs):
            self.tainted = True
            if hasattr(self, "read_cache"):
                self.read_cache.clear()
            return method(self, *args, **kwargs)

        return changed

    names = (
        "create_aggregate",
        "create_window_function",
        "create_collation",
        "set_trace_callback",
        "enable_load_extension",
        "setlimit",
        "executescript",
    )
    body = {name: taint(name) for name in names if hasattr(base, name)}
    body.update({name: scoped(name) for name in _SCOPED})

    def clear(self):
        if hasattr(self, "read_cache"):
            self.read_cache.clear()

    def execute(self, statement, *args, **kwargs):
        # Nested savepoints and releases keep the snapshot. An outer SAVEPOINT can start a new one immediately
        # after RELEASE, before read_cache sees autocommit. ROLLBACK TO undoes rows without moving total_changes.
        op = (statement.lstrip().split(None, 1) or [""])[0].rstrip(";").upper()
        if op in ("BEGIN", "COMMIT", "END", "ROLLBACK", "CREATE", "ALTER", "DROP") or (
            op == "SAVEPOINT" and not self.in_transaction
        ):
            clear(self)
        return base.execute(self, statement, *args, **kwargs)

    def finish(name):
        def completed(self, *args, **kwargs):
            clear(self)
            return getattr(base, name)(self, *args, **kwargs)

        return completed

    body.update(execute=execute, commit=finish("commit"), rollback=finish("rollback"))
    body["tainted"] = False
    body["installed"] = frozenset()  # the progress handler, authorizer and functions a caller has not cleared
    body["pool_file"] = None
    body["tables_seen"] = {}  # {pool_file: tables seen to exist}, shared by this store's connections (hubdb._has_table)
    return type("Pooled" + base.__name__, (base,), body)


# Seconds a writer waits for the gate, then for SQLite's lock (busy_timeout, other processes). Together they bound a
# request's wait for the lock: past that it answers 503 `busy` with Retry-After (app.py storage_handler) instead of
# holding one of the 40 request threads for a minute while client retries queue behind it.
WRITE_WAIT = 10
# Bytes of WAL not yet in the database file before a checkpoint starts (SQLite's own default is 1000 pages, about
# this), and the seconds between two looks at it.
WAL_CHECKPOINT_BYTES = 4 * 1024 * 1024
WAL_LOOK_SECONDS = 1.0


class StoreClosed(sqlite3.ProgrammingError):
    """A worker fenced to a run of the store (Store.fenced) asked for a connection after that run closed."""


# Each thread's fence (Store.fenced): (the store's token, the run of it the thread belongs to), or unset.
_FENCE = threading.local()


class _HoldWriter:
    """Wraps an after-commit callback that must run before WriterGate is released."""

    hold_writer = True

    def __init__(self, fn):
        self._fn = fn

    def __call__(self):
        return self._fn()


def hold_writer(fn):
    """Mark an after-commit callback to run inside Store.transaction()'s writer gate."""
    return _HoldWriter(fn)


class WriterGate:
    """FIFO admission: a scheduler opening its next transaction goes behind already waiting requests."""

    def __init__(self, timeout=WRITE_WAIT):
        self.lock = threading.Lock()
        self.queue = deque()
        self.timeout = timeout

    def acquire(self):
        ready = threading.Event()
        with self.lock:
            self.queue.append(ready)
            if len(self.queue) == 1:
                ready.set()
        try:
            if not ready.wait(self.timeout):
                raise sqlite3.OperationalError("database is locked")
        except BaseException:
            with self.lock:
                first = self.queue[0] is ready
                self.queue.remove(ready)
                if first and self.queue:
                    self.queue[0].set()
            raise

    def release(self):
        with self.lock:
            self.queue.popleft()
            if self.queue:
                self.queue[0].set()


def _close_idle(conns):
    """Closes a store's idle read connections once the store is freed (weakref.finalize in Store.__init__). An open
    sqlite connection that the garbage collector frees warns, so the store closes its own first."""
    while conns:
        try:
            conns.pop().close()
        except sqlite3.Error:
            pass


# Secrets an answer shows once: never kept with the idempotency record, so a replay answers without them.
SHOWN_ONCE = ("requester_token", "push_addresses", "push_address", "signing_secret")
# The same for one route's own field, where the name alone is too common to drop everywhere: a new personal API token
# (backend/personal_tokens.py) is shown once, to the person who made it, and a replay answers without it.
SHOWN_ONCE_AT = {"/api/v2/me/tokens": ("token",)}


class Store:
    def __init__(self, settings, recorder=None, *, background_checkpoints=True):
        self.settings = settings
        self._background_checkpoints = background_checkpoints
        path = getattr(settings, "db_path", None)
        # The server's file reader, set by the app once it has one (backend/media.py); None until then.
        self.blobs = None
        self.credential_vault = None
        self._replay_auth = None
        # The flight recorder (backend/flight.py) times every statement and write transaction when one is given.
        self.recorder = recorder
        self.factory = sqlite3.Connection
        if recorder is not None:
            from . import flight

            self.factory = flight.connection_class(recorder)
            flight.ACTIVE = recorder  # times write transactions on connections opened outside the Store
        # Reads reuse their connections (`read`): a new one parses the whole schema before its first statement,
        # which on a large install cost more than most reads themselves.
        self.pooled = _pooled(self.factory)
        self.pool, self.pool_file, self.pool_lock = [], None, threading.Lock()
        self._fenced_connecting = 0
        self._fenced_idle = threading.Event()
        self._fenced_idle.set()
        self.pool_age = 0  # retire_pool's count, part of the pool's identity
        # Which run of the store this is: close() moves it on, so a worker fenced to an earlier run (`fenced`) opens no
        # connection to the store a later start reopened.
        self.epoch = 0
        # This store's own, on each connection it hands out: what a list kept for its readers is keyed by
        # (backend/needs_share.py). A file's device and inode are not enough: a new file can take a deleted one's.
        self.token = object()
        self._pool_finalizer = weakref.finalize(self, _close_idle, self.pool)
        # In-process writers queue before BEGIN instead of competing in SQLite's busy-handler sleeps.
        # Reads still use independent WAL snapshots; other processes remain governed by busy_timeout.
        self.writer = WriterGate()
        self._checkpoint_lock, self._checkpoint_due, self._checkpointer = threading.Lock(), 0.0, None
        self.plan_exit_policy = (False, 0)
        self.burst_rehome = False
        self.plan_exit_lock = threading.Lock()
        # Requests in another app must neither drain this store's runs nor consume its pending wakeup.
        self.automation_bell = threading.Event()
        from .provenance_clock import Cache

        self.provenance_cache = Cache()
        self.roster_rows = {}  # {statement: (roster_clock count, rows)}, shared by this store's connections
        from .row_clock import Cache as RowCache

        self.row_cache = RowCache()
        if path is not None:
            from . import store_hooks

            store_hooks.opened(self)  # a new Store on this file starts with no store hooks (backend/store_hooks.py)
        from . import module_state

        # How each optional module runs in this process: read from the database once, at the first start
        # (boot_modules: create_app, before it adds routes, or initialize).
        self.module_boot = dict(module_state.BOOT_DEFAULT)
        self.module_checks: dict[str, str] = {}  # what each module's final check at this start came to (A-6)
        self.modules_booted = False

    def connect(self, factory=None, check_same_thread=True):
        path = self.settings.db_path
        if not path.exists() or path.stat().st_size == 0:
            # A new file takes the baseline before anything opens it: code that makes a table on first use must never
            # leave it a file with a few tables and no schema record, which the next start refuses as not Tico's.
            self.migrate()
        c = sqlite3.connect(
            str(self.settings.db_path),
            timeout=WRITE_WAIT,
            isolation_level=None,
            factory=factory or self.factory,
            check_same_thread=check_same_thread,
        )
        try:
            self._configure(c)
        except BaseException:
            # The caller never receives the connection, so nothing else would close it.
            c.close()
            raise
        return c

    def _configure(self, c):
        H.leave_wal_for_litestream(c)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        # A writer waits out a backup checkpoint or another process's pass, but not so long that requests pile up
        # (WRITE_WAIT). hubdb.connect keeps 30 s: it opens the file at start-up, for migrations.
        c.execute(f"PRAGMA busy_timeout={WRITE_WAIT * 1000}")
        # In WAL mode NORMAL syncs at checkpoints, not on every commit inside the writer gate, where a sync
        # waiting behind other disk writes on the host held every writer for seconds. The database cannot
        # corrupt; an OS crash or power loss can lose the last commits, as with hubdb.connect.
        c.execute(f"PRAGMA synchronous={H.synchronous('NORMAL')}")
        # The 2 MB default page cache re-read hot index pages on every read of a multi-GB file. CACHE_MIB per
        # connection (POOL_WARM keep theirs, a few dozen at peak) fills lazily; the mmap is the OS page cache, shared by
        # all of them.
        c.execute(f"PRAGMA cache_size=-{_cache_mib() * 1024}")
        c.execute("PRAGMA temp_store=MEMORY")
        c.execute("PRAGMA mmap_size=268435456")
        # The WAL file is cut back to this size after a checkpoint; a large write (a migration) otherwise keeps its peak.
        c.execute(f"PRAGMA journal_size_limit={H.WAL_SIZE_LIMIT}")
        # Live stores checkpoint outside the writer gate. A deterministic offline replay uses SQLite's default
        # of 1000 pages to keep maintenance in the caller's commit.
        c.execute(f"PRAGMA wal_autocheckpoint={0 if self._background_checkpoints else 1000}")

    def _checkpoint_soon(self, run):
        """After a write of the store's `run` has left the writer gate: start a checkpoint on its own thread when the
        WAL has grown enough and none is running. A run closed since starts none: close() has already waited for it."""
        if not self._background_checkpoints or time.monotonic() < self._checkpoint_due:
            return
        with self._checkpoint_lock:
            if run != self.fence():
                return
            if time.monotonic() < self._checkpoint_due or (self._checkpointer and self._checkpointer.is_alive()):
                return
            self._checkpoint_due = time.monotonic() + WAL_LOOK_SECONDS
            try:
                if os.stat(f"{self.settings.db_path}-wal").st_size < WAL_CHECKPOINT_BYTES:
                    return
                thread = threading.Thread(target=self._checkpoint, args=(run,), name="wal-checkpoint", daemon=True)
                thread.start()
            except (OSError, RuntimeError):  # no file, or no thread to be had: the write is committed all the same
                return
            self._checkpointer = thread

    def _checkpoint(self, run):
        """Copy the WAL into the database file. PASSIVE takes no write lock and waits for no reader, Litestream's
        included, so writers keep committing beside it."""
        from . import flight

        try:
            with self.fenced(run), self.read() as c:
                page = c.execute("PRAGMA page_size").fetchone()[0]
                # The file keeps its size when SQLite starts the WAL over; NOOP counts the frames in use, copying none.
                if sqlite3.sqlite_version_info >= (3, 51, 0):  # an older SQLite takes NOOP for PASSIVE
                    _, frames, copied = c.execute("PRAGMA wal_checkpoint(NOOP)").fetchone()
                    if (frames - copied) * page < WAL_CHECKPOINT_BYTES:
                        return
                _, frames, copied = c.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                # SQLite starts the WAL over only when a write finds all of it copied, which steady writes beside each
                # pass prevent. Past the size limit, one pass over what is left keeps them out, or it would grow forever.
                # The short one before it syncs the database file, which a pass skips when a write lands beside it.
                if frames == copied and frames * page > H.WAL_SIZE_LIMIT:
                    c.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    with flight.gate_held(self.writer, "WAL checkpoint", self.recorder):
                        c.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        except StoreClosed:
            pass
        except sqlite3.Error:
            logging.getLogger(__name__).exception("WAL checkpoint failed; the next write tries again")

    @SRC.scoped("system:migration")
    def migrate(self):
        """The preflight and the pending migrations only (hubdb.connect runs them), for create_app before its installs."""
        from . import migrations as Migrations

        Migrations.preflight(self.settings.db_path)
        H.connect(self.settings.db_path, migration_progress=os.environ.get("TICO_MIGRATION_PROGRESS")).close()

    def initialize(self):
        self.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Refuses a database this code must not open, before anything writes to it (backend/migrations).
        from . import migrations as Migrations

        Migrations.preflight(self.settings.db_path)
        with H.connect(self.settings.db_path) as c:
            # hubdb.connect gave a new file the baseline schema and ran the pending migration files: every table, index
            # and trigger below is there. What follows are the startup steps on the rows.
            from . import start_places as _start_places

            _start_places.restore_waits(c)
            from . import teammate_access as _teammate_access

            _teammate_access.ensure(c)  # people's and groups' See/Read/Write (docs/permissions.md)
            from . import rules as _rules

            _rules.ensure_schema(c)
            from . import docs as _docs

            _docs.ensure_schema(c, self.settings)
            from . import doc_sources as _doc_sources

            _doc_sources.ensure_schema(c)
            from . import performance as _performance

            c.execute("BEGIN IMMEDIATE")
            try:
                # The memory hold, last sample time and a restart under way are runner_states columns; a computer that
                # sampled before its last-sample mark existed takes its newest kept sample's.
                _performance.backfill_last_sampled(c)
                from .agents import wipe_unclaimable

                wipe_unclaimable(c)
                # The person a Slack DM mapping was opened for, and the person a queued copy is for. A DM with no verified
                # inbound message yet has none: its copies fail closed. A backfill reads each DM's verified history once.
                for (channel,) in c.execute(
                    "SELECT DISTINCT channel FROM slack_threads WHERE channel LIKE 'D%' AND recipient_actor IS NULL"
                ).fetchall():
                    actors = {
                        r[0]
                        for r in c.execute(
                            "SELECT DISTINCT actor FROM slack_events WHERE channel=? AND actor LIKE 'human:%' "
                            "AND state IN ('routed','recorded')",
                            (channel,),
                        )
                    }
                    if len(actors) == 1:
                        c.execute(
                            "UPDATE slack_threads SET recipient_actor=? WHERE channel=? AND recipient_actor IS NULL",
                            (actors.pop(), channel),
                        )
                # The provider choice goes in first: seeding the roster and the curator resolve
                # their runtime and model from it.
                from . import providers

                providers.seed_from_env(c, self.settings, H.now())
                from . import access

                access.seed(c, self.settings, H.now())
                access.retire_bot_lists(c, self.settings, H.now())
                access.raise_bot_limit(c, H.now())
                from . import plan_exits

                plan_exits.initialize(c)
                # Every module fills Core's hooks first (backend/api_routing.py `register_modules`: no database work), so
                # the steps below reach them through their hooks. Every process that initializes registers here, a
                # standalone backup restore or `manage.py init` included.
                from .api_routing import register_modules

                register_modules()
                self.seed_goals(c)
                # Notes a completed run carried are settled (hubdb.notes_settle): one pass settles the ones from before the
                # column, in one UPDATE. Unversioned and idempotent; it reads only the small unsettled-carried index.
                H.notes_settle_catch_up(c, None)
                # Setup commands cleared in Settings before a clear released the row (backend/repositories.py).
                # Idempotent: it matches nothing once those rows are released.
                from .repositories import release_cleared_overrides

                release_cleared_overrides(c)
                # The built-in rule "Asks to a person", once per team (org_rules.ensure_builtin).
                from .org_rules import ensure_builtin as ensure_builtin_rules

                ensure_builtin_rules(c)
                # Temporary task assignments are retired (#420): their actors are archived and off every computer,
                # their open tasks back with the role. Idempotent; the tables stay inert.
                from .shared_bots import retire_assignments

                retire_assignments(c)
                # Triggers made from lists in the code, so a start brings them in line with this release: the wake hold
                # (backend/wake_presets.py) and the change log live events are read from (backend/events.py). A module's
                # own (Finance's org-chart triggers) are its custody's start step, below.
                from .wake_presets import ensure as ensure_wake_presets

                ensure_wake_presets(c)
                from .events import ensure as ensure_changes

                ensure_changes(c)
                # The channels' own start-up steps (backend/channel_hooks.py started): Calls finishes a meeting left
                # waiting on audio or transcription with what it has. Idempotent, no migration number. Every process
                # that initializes registers first, a standalone backup restore or `manage.py init` included, so the
                # step runs before a restore requeues service jobs (backend/backup.py restore_snapshot).
                from .channel_hooks import started as channels_started

                # Each module's schema compatibility step (backend/custody_hooks.py `on_init`), whether or not it runs
                # for this company: Finance's org-chart triggers (backend/modules/finance/finance/store/tico.py watch_org).
                from . import custody_hooks

                custody_hooks.on_init(c)
                channels_started(c)
                retire_health_rows(c)
                # The Directory's boot step: flags our company/self as self, and the kind of each organization written
                # without one (backend/entities/store.py boot). Idempotent.
                from .entities import store as Directory

                Directory.boot(c)
                # Teams, org groups and derived departments become groups, once (backend/groups.py). Idempotent,
                # so no migration number to collide with another branch's.
                from . import groups as Groups

                Groups.migrate(c, self.settings)
                # Every bot gets a profile by its name, once; a bot that has one is left alone (backend/profiles.py).
                from . import profiles as Profiles

                Profiles.migrate(c)
                from . import releases as Releases

                Releases.record_start(c, H.now())
                from .credentials import FILE_MIGRATION, HUB_MIGRATION

                if not c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (FILE_MIGRATION,)).fetchone():
                    pending = [r[0] for r in c.execute("SELECT slug FROM bots")]
                    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (FILE_MIGRATION, encode(pending)))
                    c.execute("INSERT OR IGNORE INTO registry_metadata VALUES(?,?)", (HUB_MIGRATION, encode([])))
                record = c.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
                if record:
                    choices = H._json(record[0], {})
                    if (
                        isinstance(choices, dict)
                        and isinstance(choices.get("answers"), dict)
                        and "never_without_person" in choices["answers"]
                    ):
                        choices["answers"].pop("never_without_person")
                        c.execute("UPDATE registry_metadata SET value=? WHERE key='onboarding'", (encode(choices),))
                c.commit()
            except Exception:
                c.rollback()
                raise
            from . import provenance_clock, roster_clock

            provenance_clock.ensure(c)
            roster_clock.ensure(c)
            from . import row_clock

            row_clock.ensure(c)
            # Every start, in short batches of their own: rows written since the last pass, including any an
            # older server wrote after a rollback, get their task links (backend/message_links.py).
            message_links.backfill(c)
            # Last: the status and state constraints, derived from the lists (backend/status_values.py). Migration 0002
            # checked and rewrote the stored values; this installs the triggers and CHECKs on tables the module code
            # above created on a new file, and refreshes them when a list changes. Idempotent.
            from . import status_values as _status_values

            _status_values.enforce(c)
        c.close()
        # Last: how each optional module runs from this start (backend/module_state.py). Every entry point that starts
        # a store reads it here, if create_app did not already: the server and the demo (backend/app.py), manage.py.
        self.boot_modules()

    def boot_modules(self):
        """How each optional module runs on this store, read from its database once (backend/module_state.py `boot`),
        and a module booted off bound Off for this store alone (backend/api_routing.py `boot_store`): Finance keeps
        only its custody. Later calls change nothing, so the routes create_app added and the hooks the store bound
        always agree with `module_boot`; a stored change takes effect at the next start. A store started again after
        close (which drops its hooks) binds the modes it booted with again, without reading the database."""
        if self.modules_booted:
            from . import api_routing

            api_routing.boot_store(self)
            return self.module_boot
        from . import api_routing, module_state

        # A module turning off with its restart confirmed is checked first, in one BEGIN IMMEDIATE write before any of
        # its workers or routes: it boots off below only when its final check found nothing open (A-6).
        self.module_checks = module_state.final_checks(self)
        with self.read() as c:
            self.module_boot = module_state.boot(c)
        self.modules_booted = True
        api_routing.boot_store(self)
        return self.module_boot

    def module_state(self, module=None):
        """The stored state of every optional module by id, or of one (backend/module_state.py)."""
        from . import module_state

        return module_state.of(self, module)

    def update_module_state(self, module, actor, *, state=None, off_at_restart=None):
        """Move a module's state, or set its off_at_restart, in one write (backend/module_state.py `update`)."""
        from . import module_state

        return module_state.change(self, module, actor, state=state, off_at_restart=off_at_restart)

    def close(self):
        """Closes the store's idle read connections now, as the finalizer does once the store is freed. A connection
        still in use is closed when _give receives it, since the finalizer is no longer alive."""
        closed = False
        while True:
            with self.pool_lock:
                if not closed:
                    self.epoch += 1
                    closed = True
                if self._fenced_connecting == 0:
                    self._pool_finalizer()
                    break
            self._fenced_idle.wait()
        with self._checkpoint_lock:
            checkpointer = self._checkpointer
        if checkpointer is not None:
            checkpointer.join()  # it gives its connection back, closed, before it ends
        sql_pool = getattr(self, "_sql_pool", None)
        if sql_pool is not None:
            sql_pool.close()
        self._replay_auth = None
        if getattr(self.settings, "db_path", None) is not None:
            from . import store_hooks

            store_hooks.closed(self)  # the hooks this store bound go with it (backend/store_hooks.py)

    def fence(self):
        """This run of the store, for a worker started now to carry onto its thread (`fenced`)."""
        with self.pool_lock:
            return self.epoch

    def thread_fence(self):
        """The run of this store the calling thread is fenced to, or None: for a thread it starts to carry on."""
        bound = getattr(_FENCE, "bound", None)
        return bound[1] if bound is not None and bound[0] is self.token else None

    @contextmanager
    def fenced(self, epoch):
        """While inside, the calling thread opens no connection of this store once the run `epoch` (`fence`) has closed:
        it gets StoreClosed instead. A background worker the way out could not wait for (backend/lifespan_workers.py's
        deadline) must not reach the store a later start opened: a connection it opened while the next start's
        migration preflight held the file read-only kept that start from writing (#6521). None fences nothing."""
        before = getattr(_FENCE, "bound", None)
        if epoch is not None:
            _FENCE.bound = (self.token, epoch)
        try:
            yield
        finally:
            _FENCE.bound = before

    @contextmanager
    def read(self):
        c = self._take()
        try:
            yield c
        finally:
            self._give(c)

    @contextmanager
    def read_transaction(self):
        """A consistent SQLite snapshot for multi-query authorization without taking a write lock. The chain reads its
        checks find are audited together in one write as it ends, even by an error (whose text may name what was read):
        the rows are committed before the caller can answer, and a failed write raises instead of the answer."""
        audits = []
        try:
            with self.read() as c:
                c.execute("BEGIN")
                try:
                    c._deferred_chain_audits = audits  # pyright: ignore[reportAttributeAccessIssue]
                    yield c
                    c.commit()
                except Exception:
                    c.rollback()
                    raise
                finally:
                    c._deferred_chain_audits = None  # pyright: ignore[reportAttributeAccessIssue]
        finally:
            if audits:
                from .visibility import commit_chain_reads

                commit_chain_reads(self, audits)

    def write_if_due(self, work, *, notify=False):
        """`work(c)`'s answer, in a write transaction only when it writes. It runs first on a read snapshot that refuses
        any write, so a periodic pass with nothing to change never takes the writer, and what decides that is the pass
        itself. A pass that would write runs again from the start on live rows, so what it does outside the database must
        bear a second run, and it must let the refusal through. `notify` is the write transaction's."""
        from . import provenance_clock

        with self.read() as c:
            reset = False
            try:
                c.execute("BEGIN")
                c.execute("PRAGMA query_only=1")
                # Reads then answer as they would in the write, and record nothing on another connection.
                c.write_transaction = True
                c.provenance_start = provenance_clock.current(c)
                return work(c)
            except sqlite3.OperationalError as refused:
                # One raised in Python carries no code.
                if (getattr(refused, "sqlite_errorcode", 0) or 0) & 0xFF != sqlite3.SQLITE_READONLY:
                    raise
            finally:
                try:
                    c.rollback()
                    c.execute("PRAGMA query_only=0")
                    reset = True
                finally:
                    if not reset:
                        c.tainted = True  # it may still refuse writes: closed, never lent to the next caller
        with self.transaction(notify=notify) as c:
            return work(c)

    @contextmanager
    def read_plan_upkeep(self):
        """Upkeep needs a consistent routing snapshot when exits are in use."""
        with self.read() as c:
            if c.plan_exit_policy[0]:  # pyright: ignore[reportAttributeAccessIssue]
                c.execute("BEGIN")
            yield c

    def plan_exit_current(self, c):
        """Check a credential read against the policy at the cutover commit."""
        with self.plan_exit_lock:
            return c.plan_exit_policy == self.plan_exit_policy

    def _file(self):
        try:
            stat = os.stat(self.settings.db_path)
        except OSError:
            return None
        return stat.st_dev, stat.st_ino

    def retire_pool(self):
        """Every connection opened before now is closed instead of reused: the idle ones at the next read, the rest when
        given back. A connection reads the planner statistics when it opens and keeps them (backend/planner_stats.py)."""
        with self.pool_lock:
            self.pool_age += 1

    def set_burst_rehome(self, enabled):
        with self.pool_lock:
            self.burst_rehome = enabled

    def _take(self):
        bound = getattr(_FENCE, "bound", None)
        fence = bound[1] if bound is not None and bound[0] is self.token else None
        while True:
            to_close = []
            # Stat the database path outside pool_lock so concurrent readers never serialize behind filesystem calls.
            current_file = self._file()
            with self.pool_lock:
                if fence is not None and fence != self.epoch:
                    raise StoreClosed("this worker's run of the store has closed")
                seen_pool_file = self.pool_file
                identity = (current_file, self.pool_age)
                if identity != self.pool_file:
                    # A restored or replaced database file, or retire_pool: connections opened before are not reused.
                    to_close = list(self.pool)
                    self.pool.clear()
                    c = None
                else:
                    c = self.pool.pop(self._warmest()) if self.pool else None
                if c is not None:
                    policy, burst = self.plan_exit_policy, self.burst_rehome
                    prov, roster, rowc = self.provenance_cache, self.roster_rows, self.row_cache
                    break
                if fence is not None:
                    self._fenced_connecting += 1
                    self._fenced_idle.clear()
            if to_close:
                _close_idle(to_close)
            # Connect outside pool_lock so concurrent readers do not serialize behind SQLite schema parsing.
            c = None
            try:
                c = self.connect(factory=self.pooled, check_same_thread=False)
                after_file = self._file()
            except BaseException:
                if c is not None:
                    c.close()
                if fence is not None:
                    with self.pool_lock:
                        self._fenced_connecting -= 1
                        if self._fenced_connecting == 0:
                            self._fenced_idle.set()
                raise
            with self.pool_lock:
                if fence is not None:
                    stale = fence != self.epoch
                    if stale:
                        c.close()
                    self._fenced_connecting -= 1
                    if self._fenced_connecting == 0:
                        self._fenced_idle.set()
                    if stale:
                        raise StoreClosed("this worker's run of the store has closed")
                if after_file != identity[0] or self.pool_age != identity[1]:
                    c.close()
                    continue
                if identity != self.pool_file:
                    if self.pool_file != seen_pool_file:
                        # Another thread updated pool_file while we connected; re-stat outside pool_lock before replacing.
                        c.close()
                        continue
                    from . import compute_pool, plan_exits
                    from .provenance_clock import Cache
                    from .row_clock import Cache as RowCache

                    previous_file = self.pool_file[0] if self.pool_file is not None else None
                    try:
                        with self.plan_exit_lock:
                            flags = plan_exits.stored_flags(c, compute_pool.SETTING)
                            self.burst_rehome = flags.get(compute_pool.SETTING) == "true"
                            enabled = flags.get(plan_exits.SETTING) == "true"
                            was_enabled, counter = self.plan_exit_policy
                            if identity[0] != previous_file or enabled != was_enabled:
                                self.plan_exit_policy = (enabled, counter + 1)
                            self.pool_file = identity
                    except BaseException:
                        c.close()
                        raise
                    # Only a database file replacement invalidates process caches; retire_pool keeps them warm.
                    if identity[0] != previous_file:
                        self.provenance_cache = Cache()
                        self.roster_rows = {}
                        self.row_cache = RowCache()
                        self._replay_auth = None
                policy, burst = self.plan_exit_policy, self.burst_rehome
                prov, roster, rowc = self.provenance_cache, self.roster_rows, self.row_cache
            break
        c.store_token = self.token  # pyright: ignore[reportAttributeAccessIssue] - the pooled subclass carries this field
        c.pool_file = identity  # pyright: ignore[reportAttributeAccessIssue] - the pooled subclass carries this field
        # The server's file reader as the app has it configured now (media.wire): work that holds only the
        # connection reads a company page's logo through it, so one saved in the company's own places is found.
        c.burst_rehome = burst  # pyright: ignore[reportAttributeAccessIssue] - the pooled subclass carries this field
        c.blobs = self.blobs
        c.credential_cipher = (  # pyright: ignore[reportAttributeAccessIssue] - the pooled subclass carries this field
            self.credential_vault.cipher if self.credential_vault else None
        )
        # The vault itself, for what needs more than its cipher (Finance's sealing, backend/modules/finance/finance/store/tico.py).
        c.credential_vault = self.credential_vault  # pyright: ignore[reportAttributeAccessIssue] - the pooled subclass carries this field
        c.read_cache = {}
        c.provenance_cache = prov
        c.roster_rows = roster
        c.row_cache = rowc
        c.write_transaction = False
        c._store_ref = weakref.ref(self)  # pyright: ignore[reportAttributeAccessIssue] - weakref avoids keeping a freed store alive through idle connections
        c.plan_exit_policy = policy  # pyright: ignore[reportAttributeAccessIssue]
        c.after_commit = []
        c.automation_bell = self.automation_bell
        c.provenance_changes = c.total_changes
        c.provenance_start = None
        c.settings = self.settings  # the server's own settings, for work that holds only the connection
        c.screen_sessions = getattr(self, "screen_sessions", None)  # pyright: ignore[reportAttributeAccessIssue] - pooled connections carry the relay registry
        return c

    def _give(self, c):
        c.read_cache.clear()
        # The vault and store ref hold the store: an idle connection still carrying them would keep a freed store alive.
        c.credential_vault = None  # pyright: ignore[reportAttributeAccessIssue] - the pooled subclass carries this field
        c._store_ref = None  # pyright: ignore[reportAttributeAccessIssue]
        # Only a connection left as it was handed out goes back: no open transaction, nothing per-caller installed.
        try:
            if c.in_transaction:
                c.rollback()
            if c.row_factory is not sqlite3.Row:
                c.row_factory = sqlite3.Row
        except sqlite3.Error:
            c.tainted = True
        shrink = False
        with self.pool_lock:
            # Once the store is freed, its finalizer has closed the idle connections: one given back after that would
            # wait in a dead pool, open, until the garbage collector frees it (and warns).
            if (
                self._pool_finalizer.alive
                and not c.tainted
                and not c.installed
                and c.pool_file is not None
                and c.pool_file == self.pool_file
                and c.pool_file[1] == self.pool_age
                and len(self.pool) < POOL_IDLE
            ):
                warm = sum(1 for idle in self.pool if getattr(idle, "pool_warm", False))
                c.pool_warm = warm < POOL_WARM  # pyright: ignore[reportAttributeAccessIssue] - the pooled subclass carries this field
                if c.pool_warm:
                    self.pool.append(c)
                    return
                shrink = True
        if shrink:
            # Past POOL_WARM warm ones, an idle connection keeps its parsed schema (the costly part of opening one)
            # but hands back its page cache outside pool_lock so other readers never wait behind shrink_memory.
            try:
                c.execute("PRAGMA shrink_memory")
            except sqlite3.Error:
                pass
            with self.pool_lock:
                if (
                    self._pool_finalizer.alive
                    and not c.tainted
                    and not c.installed
                    and c.pool_file is not None
                    and c.pool_file == self.pool_file
                    and c.pool_file[1] == self.pool_age
                    and len(self.pool) < POOL_IDLE
                ):
                    self.pool.append(c)
                    return
        c.close()

    def _warmest(self):
        """Where in the idle pool the most recently given back warm connection is (the last one when none is warm):
        a read takes it before a cold one, whose page cache was handed back, so the warm ones stay the working set.
        Called under the pool lock."""
        for at in range(len(self.pool) - 1, -1, -1):
            if getattr(self.pool[at], "pool_warm", False):
                return at
        return -1

    def _commit_plan_exit(self, c):
        """Commit a write that changed plan exit routing, and publish the new policy with it."""
        from . import plan_exits

        with self.plan_exit_lock:
            # A savepoint can roll back the policy change, and an old file can no longer publish one.
            assert self.pool_file is not None
            policy = None
            if c.pool_file[0] == self.pool_file[0]:
                enabled = plan_exits.stored_enabled(c)
                was_enabled, counter = self.plan_exit_policy
                # A selected exit can change while routing stays on.
                if enabled != was_enabled or (enabled and c.plan_exit_policy[0]):
                    policy = (enabled, counter + 1)
            c.commit()
            if policy is not None:
                self.plan_exit_policy = policy

    @contextmanager
    def transaction(self, durable=False, *, notify=False):
        """One write transaction. `durable` makes its commit reach the disk before the call returns, for a write
        that authorises an outside effect (finance's claim of a money transfer before the provider is called): the
        connection runs synchronous=FULL for this transaction and goes back to the pool at its default. SQLite refuses
        to change the setting inside a transaction, so it is set before BEGIN, from `checkout`.
        `notify` wakes open streams after background writes that produce changes. Request writes handle this in
        `write` or `mutate`, which also record the caller."""
        from . import events
        from .flight import begin

        logged = None
        deferred_hooks = []
        fence = self.thread_fence()
        run = self.fence() if fence is None else fence
        # The gate is released once commit/rollback, message-link maintenance, barriers, and writer-serialized hooks finish.
        with ExitStack() as stack:
            c = None

            def checkout():
                nonlocal c
                c = stack.enter_context(self.read())
                if durable:
                    c.execute("PRAGMA synchronous=FULL")
                    # Registered after the read, so it runs before the connection is given back, even when BEGIN fails.
                    stack.callback(c.execute, f"PRAGMA synchronous={H.synchronous('NORMAL')}")
                return c

            done = begin(None, self.recorder, gate=self.writer, checkout=checkout)
            try:
                c.write_transaction = True
                from .auth import CURRENT_CONFIRMED_IDENTITY, validate_identity

                confirmed_who = CURRENT_CONFIRMED_IDENTITY.get()
                if confirmed_who is not None:
                    validate_identity(c, confirmed_who)
                initial_policy = c.plan_exit_policy  # pyright: ignore[reportAttributeAccessIssue] - checkout holds a pooled connection
                from . import provenance_clock

                c.provenance_start = provenance_clock.current(c)
                since = events.mark(c) if notify else None
                yield c
                message_links.refresh_dirty(c)
                H.owed_sync(c)
                if notify:
                    logged = events.claim(c, since, None)
                if c.plan_exit_policy != initial_policy:  # pyright: ignore[reportOptionalMemberAccess, reportAttributeAccessIssue]
                    self._commit_plan_exit(c)  # pyright: ignore[reportArgumentType] - checkout holds a connection
                else:
                    c.commit()  # pyright: ignore[reportOptionalMemberAccess, reportAttributeAccessIssue]
                # A barrier (hubdb.durable_commit's WAL sync) runs first inside the writer gate and its error is the
                # request's: the write is not answered as done until it is on disk. Hooks marked `hold_writer=True`
                # also stay inside the gate so in-memory state updates stay ordered with committed writes. Everything
                # else (doorbells, notifications, push) runs below once the gate and pooled connection are released.
                assert c is not None
                hooks = list(c.after_commit)
                c.after_commit.clear()
                barriers = [after for after in hooks if getattr(after, "barrier", False)]
                serialized = [
                    after
                    for after in hooks
                    if not getattr(after, "barrier", False) and getattr(after, "hold_writer", False)
                ]
                deferred_hooks = [
                    after
                    for after in hooks
                    if not getattr(after, "barrier", False) and not getattr(after, "hold_writer", False)
                ]
                for after in barriers:
                    after()
                for after in serialized:
                    try:
                        after()
                    except Exception:
                        logging.getLogger(__name__).exception("after-commit callback failed")
            except BaseException:
                c.rollback()
                c.after_commit.clear()
                deferred_hooks.clear()
                raise
            finally:
                done()
        self._checkpoint_soon(run)
        for after in deferred_hooks:
            try:
                after()
            except Exception:
                logging.getLogger(__name__).exception("after-commit callback failed")
        if logged:
            self.ring(logged)

    def seed_goals(self, c):
        """`registry/goals.yaml`, once per goal (backend/goals.py `seed`): the first draft of the
        company and team goals. After that the hub's rows are the goals, and the
        file is never read for a goal that already exists. A goal whose owner is not on the
        roster yet is skipped and tried again at the next start, so the order of seeding bots
        and goals does not matter. None when there is no goals file to read (missing or not YAML)."""
        path = self.settings.registry_dir / "goals.yaml"
        if not path.exists():
            return None
        try:
            document = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError:
            return None
        from . import goals as G  # local: keeps goals out of the selector's fan-in

        return G.seed(c, document, lambda owner: H.resolve_actor(c, owner))

    def seed(self, entries=None, roster=None):
        """Explicit initial import only; stale local checkouts never overwrite assignments."""
        path = self.settings.registry_dir
        registry = yaml.safe_load((path / "employees.yaml").read_text())
        roster = roster or yaml.safe_load((path / "people.yaml").read_text())
        entries = entries or {e["name"]: {**registry.get("defaults", {}), **e} for e in registry["employees"]}
        people = P.load(roster, owner={"email": self.settings.owner_email})
        owner = (P.person_by_email(self.settings.owner_email, people) or {}).get("id") or people["default_user"]
        with self.transaction() as c:
            if c.execute("SELECT 1 FROM bot_config LIMIT 1").fetchone():
                raise Problem("already_initialized", "Registry already imported; use explicit updates", 409)
            previous_states = {r["slug"]: r["state"] for r in H.bots(c)}
            # A roster entry with no runtime or model follows the company's provider choice;
            # with none made yet it stays unresolved and turns refuse to start until it is.
            from . import providers

            choice = providers.load(c, self.settings)
            entries = {slug: providers.fill(choice, entry) for slug, entry in entries.items()}
            H.sync_registry(c, entries, roster)
            c.execute("INSERT INTO registry_metadata VALUES('people',?)", (encode(people),))
            for slug, state in previous_states.items():
                c.execute("UPDATE bots SET state=? WHERE slug=?", (state, slug))
            from . import company_pause

            conn = cast(sqlite3.Connection, c)  # pyright reads transaction()'s connection as its initial None
            for (bot,) in conn.execute("SELECT id FROM bots WHERE state='paused'").fetchall():
                company_pause.pause_bot(conn, H.TICO_ACTOR, bot)  # a registry's paused bot: its own pause is a hold
            for slug, entry in entries.items():
                team = P.team_of(slug, entries, people)
                operator = seed_operator(slug, team, people, owner)
                mode = str(
                    entry.get("thread_mode")
                    or ("personal" if slug == "assistant" else "shared" if slug == "cpo" else "personal")
                )
                c.execute(
                    "INSERT INTO bot_config(bot,team,owner_id,description,reports_to,repo,"
                    "thread_mode,definition_updated_at,definition_updated_by) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        slug,
                        team,
                        operator,
                        str(entry.get("description") or ""),
                        entry.get("reports_to"),
                        str(entry.get("repo") or ("emp-" + slug)),
                        mode,
                        H.now(),
                        H.TICO_ACTOR,
                    ),
                )
                if entry.get("repo"):
                    from .repositories import note_named

                    # The registry names it: chosen, unless it is the name Tico would give the bot anyway.
                    named = str(entry.get("slug") or slug)  # Agent Ops' repository is named for its slug
                    note_named(
                        c, entry["repo"], ("emp-" + slug, "bot-" + slug, "bot-" + named), self.settings.github_owner
                    )
                declared = json.loads(encode(entry))
                if "repo_access_mode" not in declared:
                    from .repositories import NEW_BOT_ACCESS, new_bot_default

                    # A first import's agents are new agents: New agents get, unless the registry names their access.
                    declared.update(NEW_BOT_ACCESS[new_bot_default(c)])
                BS.write(c, slug, declared)
                from . import turn_budgets

                turn_budgets.seed_declared(c, slug, declared)
            self.seed_goals(c)
            from . import groups as Groups

            Groups.migrate(c, self.settings)

    @staticmethod
    def _principal(identity):
        return identity.actor + (":" + identity.attempt_id if identity.role == "bot" else "")

    def saved(self, c, identity, operation, key):
        """Whether this Idempotency-Key already has a saved answer here: `mutate` replays it (or refuses other content
        under the key) without running the write again, so a check made before `mutate` must not refuse it."""
        return (
            bool(key)
            and len(key) <= 200
            and c.execute(
                "SELECT 1 FROM idempotency WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
                (self._principal(identity), operation, key),
            ).fetchone()
            is not None
        )

    def _replay_authenticator(self):
        """Cached Auth for idempotency replays so repeated replays do not re-parse YAML from disk."""
        auth = self._replay_auth
        if auth is None:
            from .auth import Auth

            auth = Auth(self)
            self._replay_auth = auth
        return auth

    def _replay(self, identity, operation, body, row, hashed, retry_body, receipt):
        """The saved answer `row` keeps for a reused Idempotency-Key, as its caller may read it now. It reads only: it
        runs on a read snapshot opened once `mutate`'s write transaction, which validated the caller and ran the
        route's `check`, has ended, so a retry never holds the writer while its answer is checked."""
        with self.read_transaction() as c:
            result = json.loads(row["response"])
            if hashed is None:
                hashed = digest(encode(body))
            if row["request_hash"] != hashed:
                legacy = retry_body(c, result) if retry_body else None
                if legacy is None or row["request_hash"] != digest(encode(legacy)):
                    raise Problem("idempotency_conflict", "This key was used for different content", 409)
            from . import task_privacy as privacy

            replay_auth = self._replay_authenticator()
            replay_auth.sync_access(c)
            aid = saved = None
            if identity.role == "runner" and isinstance(result, dict):
                saved = result.get("attempt")
                aid = result.get("attempt_id") or (saved.get("id") if isinstance(saved, dict) else None)
                # Several receipts contain only an acknowledgement; the route or file request still binds the turn.
                if operation.startswith("/api/v2/attempts/"):
                    aid = operation.split("/")[4]
                elif operation in ("/api/v2/files/uploads", "/api/v2/files/imports", "/api/v2/files/dates"):
                    aid = body.get("attempt") or aid
            replay_principal = (receipt and receipt(result)) or replay_auth.runner_receipt_principal(c, identity, aid)
            if identity.role == "runner" and operation == "/api/v2/jobs/claim" and isinstance(saved, dict):
                # A compact receipt keeps no task context: the claim route builds it with the rest of the prompt
                # (Execution.finalize_claim_prompt) and checks the whole answer again.
                if not saved.get("_deferred"):
                    from . import task_context

                    task = (saved.get("make_page") or {}).get("task") or saved.get("task")
                    saved["task_context"] = task_context.for_turn(c, replay_auth, replay_principal, task)
                from .rooms import scoped_wake

                # What the run reads now, a claim saved before it included. A compact receipt's too: the checks below
                # read every task its wake lists to reconcile with, and refuse one the run may not read.
                scoped_wake(c, replay_auth, saved)
            # Cached results keep their retry semantics, but access is current on every retry.
            task_ids = set()
            for part in operation.split("/"):
                if part not in ("", "api", "v2") and H.task_untagged(c, part):
                    task_ids.add(part)

            def referenced(value):
                if isinstance(value, dict):
                    if "requester_id" in value and "owner_id" in value and value.get("id"):
                        task_ids.add(value["id"])
                    for name, item in value.items():
                        if (
                            name in ("task", "task_id", "parent_id", "blocked_by")
                            and isinstance(item, str)
                            and H.task_untagged(c, item)
                        ):
                            task_ids.add(item)
                        referenced(item)
                elif isinstance(value, list):
                    for item in value:
                        referenced(item)

            referenced(result)
            if operation == "/api/v2/task-bulk":
                for rows in result.get("tasks", {}).values():
                    task_ids.update(task["id"] for task in rows)
            for task_id in task_ids:
                replay_auth.task(c, replay_principal, task_id, tags=False)
            # A replayed claim is checked as the first answer was (task_privacy.require_payload): a person's own
            # Assistant room turn as that person, its room history without what the run no longer reads.
            reader = privacy.attempt_reader(c, replay_principal, aid)
            if operation == "/api/v2/jobs/claim":
                privacy.drop_unreadable_history(c, replay_principal, result, reader)
            privacy.require_payload(c, replay_principal, result, reader)
            if '/meetings/' in operation or operation.endswith('/meetings'):
                from .channel_hooks import calls

                result = calls().redact(c, replay_principal, replay_auth, result)
            if operation.startswith('/api/v2/products'):
                from .products import replayed as products_replayed

                result = products_replayed(replay_auth, c, replay_principal, result)
            result = replayed_refusal(c, replay_principal, result)
            from .files import readable_page_refs

            return readable_page_refs(c, replay_auth, replay_principal, result)

    def mutate(self, identity, operation, key, body, fn, check=None, durable=False, retry_body=None, receipt=None):
        """`receipt(result)`: who a saved answer is read back as on a retry, when not `identity` (the person a turn of
        their own Assistant filed a private handoff for, task_privacy.as_the_person); `identity` is still validated."""
        if not key or len(key) > 200:
            raise Problem("idempotency_key", "Provide an Idempotency-Key of 1–200 characters", 422)
        # Unconditional polls never store new receipts, so defer body hashing until a legacy stored receipt matches.
        defer_hash = (
            operation in ("/api/v2/runners/heartbeat", "/api/v2/runners/performance")
            or (operation.startswith("/api/v2/attempts/") and operation.endswith(("/renew", "/events")))
        ) and is_poll(operation, None)
        hashed = None if defer_hash else digest(encode(body))
        principal = self._principal(identity)
        result = refusal = logged = None
        # Only a money write asks for the durable commit; every other keyed write keeps the plain call.
        with self.transaction(durable=True) if durable else self.transaction() as c:
            # Authenticate leases again under the same write lock as the mutation.
            from .auth import validate_identity

            validate_identity(c, identity)
            if check:
                check(c)
            row = c.execute(
                "SELECT * FROM idempotency WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
                (principal, operation, key),
            ).fetchone()
            if row is None:
                # Who made the changes this write logs (backend/events.py).
                from . import events as changes

                c.execute("SAVEPOINT domain_write")
                since = changes.mark(c)
                try:
                    result = fn(c)
                    logged = changes.claim(c, since, identity.actor)
                    c.execute("RELEASE domain_write")
                except H.Refused as exc:
                    logged = None  # rolled back with the write
                    refusal = refused(c, identity, exc)
                    # What is missing and the commands allowed next ride with a refusal (Problem.extra). A private
                    # task's are its own words, so its receipt keeps only the version; any other keeps what may be kept
                    # on record (Refused.stored: a private sub-task it names is not named).
                    kept = getattr(exc, "stored", None) or {"detail": refusal.detail, "extra": refusal.extra}
                    private = getattr(exc, "private", False)
                    # What kept less than the caller was told also keeps how to say it again (replayed_refusal).
                    again = getattr(exc, "again", None) if private or getattr(exc, "stored", None) else None
                    result = {
                        "_refusal": {
                            "code": refusal.code,
                            "detail": "Private task write refused" if private else kept["detail"],
                            "status": refusal.status,
                            "extra": (
                                {k: v for k, v in refusal.extra.items() if k == "version"}
                                if private
                                else dict(kept["extra"])
                            ),
                            **({"again": again} if again else {}),
                        }
                    }
                if not is_poll(operation, result):
                    if hashed is None:
                        hashed = digest(encode(body))
                    cached = (
                        {k: v for k, v in result.items() if k not in SHOWN_ONCE + SHOWN_ONCE_AT.get(operation, ())}
                        if isinstance(result, dict)
                        else result
                    )
                    if identity.attempt_id:
                        from .credential_cards import scrub_answer

                        # Saving a key cleans the answers kept before it, so a later one is never kept with the key in
                        # it.
                        cached = scrub_answer(identity.attempt_id, cached)
                    c.execute(
                        "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (principal, operation, key, hashed, encode(cached), H.now()),
                    )
        if row is not None:
            return self._replay(identity, operation, body, row, hashed, retry_body, receipt)
        self.ring(logged)
        if refusal:
            # This key now records a rolled-back operation, not an earlier successful delivery.
            refusal.extra["idempotency_refused"] = True
            raise refusal
        return result

    @contextmanager
    def rehearsal(self):
        """Read prospective state on the writer connection and discard its rows and commit hooks on exit."""
        try:
            with self.transaction() as c:
                yield c
                raise _PreviewRollback
        except _PreviewRollback:
            pass

    def preview(self, identity, check, fn):
        """Check a database-only write with the real actor and then discard its effects and receipts."""
        from .auth import validate_identity

        try:
            with self.rehearsal() as c:
                validate_identity(c, identity)
                check(c)
                result = fn(c)
                held = result.get("held") if isinstance(result, dict) else None
                if held:
                    reason = held.get("reason") or held.get("text") if isinstance(held, dict) else ""
                    raise Problem("rule_held", reason or "A rule would hold this write", 409)
        except H.Refused as exc:
            raise refusal_problem(exc) from None
        return {"dry_run": True, "allowed": True}

    def write(self, identity, fn, *, validate=True):
        """`mutate` without an idempotency record, for a route whose request is its own: the same
        identity check under the write lock, and the same all-or-nothing refusal. `validate=False` is for a write the
        server makes for itself on a bot's behalf (backend/files.py, a review page): it has no credential to check, and
        `fn` checks the records it writes."""
        refusal = logged = None
        with self.transaction() as c:
            if validate:
                from .auth import validate_identity

                validate_identity(c, identity)
            # Who made the changes this write logs (backend/events.py).
            from . import events as changes

            c.execute("SAVEPOINT domain_write")
            since = changes.mark(c)
            try:
                result = fn(c)
                logged = changes.claim(c, since, identity.actor)
                c.execute("RELEASE domain_write")
            except H.Refused as exc:
                logged = None  # rolled back with the write
                refusal = refused(c, identity, exc)
        self.ring(logged)
        if refusal:
            raise refusal
        return result

    def ring(self, seq):
        """After a commit that logged changes: wake the open event streams (backend/events.py)."""
        from .events import ring

        ring(self, seq)

    def enqueue_existing(self):
        from .enqueue import external_bot_sql

        with self.transaction() as c:
            c.execute(
                "INSERT OR IGNORE INTO jobs(id,message_id,bot_id,created_at) "
                "SELECT m.id,m.id,substr(m.recipient_id,5),m.created_at FROM messages m "
                "LEFT JOIN conversations cv ON cv.id=m.conversation_id "
                "WHERE m.recipient_id LIKE 'bot:%' AND m.delivered_at IS NULL AND m.deleted_at IS NULL AND NOT "
                + external_bot_sql("m.recipient_id")
            )
