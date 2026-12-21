"""Sending outgoing webhooks (backend/webhooks.py makes the sends; this module delivers them).

A send is one event for one endpoint, with the exact body it will carry. Four daemon threads take due sends, a
doorbell wakes them after a commit that queued one, and a short poll covers a missed ring. A worker claims a send
(`ready` to `sending`, committed), posts outside any transaction, then records the attempt.

Delivery is at least once. A crash between the post and the record puts the send back in `ready` two minutes later,
so a receiver may see one send twice and drops the repeat by its `webhook-id`, which is the send's id and never
changes. Each claim stamps its own token: a worker that was cut off and comes back after that (a stall past the two
minutes) finds another claim on its send, and its answer is kept in the attempt log only. It settles nothing and
changes neither the endpoint's health nor a task rule. `webhook-timestamp` is new on every attempt and the signature covers it (Standard Webhooks:
`v1,<base64 HMAC-SHA256 of "id.timestamp.body">` under the decoded `whsec_` key; a second `v1,` signature while a
replaced secret is still in its day of grace).

A 2xx answer delivers. `webhook-delivery: abort-message` cancels. Anything else, a redirect included, is tried again
at 5 s, 5 min, 30 min, 2 h, 5 h, 10 h and 10 h (each within 10 %), after which the send is `failed`.
"""

import base64
import hashlib
import hmac
import logging
import random
import time
from typing import NamedTuple

from . import background, egress
from . import hubdb as H
from . import outbox as O
from . import runs

log = logging.getLogger(__name__)

WORKERS = 4
SWEEP = 5.0  # seconds a worker sleeps when work is active without a ring
IDLE_SWEEP = 60.0  # seconds a worker sleeps when no sends are queued or in flight (ring() wakes immediately)
PER_HOST = 2  # sends in flight to one host at once
STALE = 120  # seconds a `sending` row may sit before it returns to `ready`
RETRY_AFTER = (5, 300, 1800, 7200, 18000, 36000, 36000)  # seconds after the 1st, 2nd... failed attempt
JITTER = 0.10
SCHEDULE = O.Waits(RETRY_AFTER, jitter=JITTER)
MAX_ATTEMPTS = SCHEDULE.max_attempts
TABLE = O.Table(
    "webhook_sends",
    due="ready",
    flight="sending",
    due_at="next_attempt_at",
    lease="claimed_at",
    attempts="attempts",
    error="last_error",
    token="claim_token",
)
GRACE_HOURS = 24
NOTIFY_HOURS = 24
KEEP_DAYS = 30
KEEP_ATTEMPTS = 200
PREFIX = "whsec_"
TERMINAL = ("delivered", "failed", "canceled", "withheld")


def sealed_as(webhook_id, previous=False):
    return f"webhooks:{webhook_id}" + (":prev" if previous else "")


def key_of(secret):
    """The signing key inside a `whsec_` secret: its base64 payload, decoded."""
    return base64.b64decode(secret[len(PREFIX) :] if secret.startswith(PREFIX) else secret)


def signature(secret, send_id, timestamp, body):
    """`v1,<signature>` for one attempt. `body` is bytes."""
    signed = f"{send_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key_of(secret), signed, hashlib.sha256).digest()).decode()


def headers_for(secrets_, send_id, timestamp, body, custom=None):
    """The headers of one attempt. The endpoint's own headers (lowercase names) go under Tico's: they can add or
    replace the user-agent, never the content type or the signing headers (webhooks.clean_headers refuses those)."""
    return {
        "user-agent": "Tico-Webhooks/1",
        **(custom or {}),
        "content-type": "application/json",
        "webhook-id": send_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": " ".join(signature(s, send_id, timestamp, body) for s in secrets_),
    }


def retry_delay(failed, rng=random):
    """Seconds until the next attempt after `failed` failed attempts (1 after the first), or None when none are left."""
    return SCHEDULE.after(failed, rng)


# ----------------------------------------------------------------------------------------------------- the workers
def ring():
    BELL.ring()


BELL = background.Bell()
_workers = background.Loop("webhook-delivery", ring)
_state = {"recovered": 0.0, "args": None}


def start(store, vault, *, rehearsal=False, transport=None, workers=WORKERS):
    """Start (or restart, the ones that died) the delivery threads. Safe to call again on every scheduler tick."""
    _state["args"] = (store, vault, rehearsal, transport, workers)
    _workers.start(_loop, store, vault, rehearsal, transport, count=workers)


def ensure():
    """Restart a worker that died. The scheduler's tick calls it; it does nothing before the first `start`."""
    if _state["args"] and not _workers.stopped():
        store, vault, rehearsal, transport, workers = _state["args"]
        start(store, vault, rehearsal=rehearsal, transport=transport, workers=workers)


def stop():
    _workers.stop()


def next_due(store, *, rehearsal=False):
    """Seconds until the next due send or stale-claim recovery, or None when the queue is completely empty."""
    with store.read() as c:
        if rehearsal:
            at = c.execute("SELECT min(next_attempt_at) FROM webhook_sends WHERE state='ready'").fetchone()[0]
        else:
            at = c.execute(
                "SELECT min(s.next_attempt_at) FROM webhook_sends s JOIN webhooks w ON w.id=s.webhook_id "
                "WHERE s.state='ready' AND w.deleted_at IS NULL AND w.enabled=1"
            ).fetchone()[0]
        in_flight = c.execute("SELECT 1 FROM webhook_sends WHERE state='sending' LIMIT 1").fetchone() is not None
    when = H.parse_ts(at) if at else None
    wait = None if when is None else max(0.0, when.timestamp() - _now())
    if in_flight:
        return 30.0 if wait is None else min(wait, 30.0)
    return wait


def _loop(store, vault, rehearsal, transport, halt):
    while not halt.is_set():
        seen = BELL.rung
        try:
            worked = step(store, vault, rehearsal=rehearsal, transport=transport)
            due = None if worked else next_due(store, rehearsal=rehearsal)
        except Exception:
            log.exception("webhook delivery step failed")
            worked, due = False, None
        if not worked:
            BELL.wait(seen, IDLE_SWEEP if due is None else min(IDLE_SWEEP, max(0.05, due)))


def step(store, vault, *, rehearsal=False, transport=None, now=None):
    """Claim one due send and deliver it. True when it did one (so the caller looks again at once)."""
    stamp = now or H.now()
    if time.monotonic() - _state["recovered"] > 30:
        _state["recovered"] = time.monotonic()
        recover(store, stamp)
    if rehearsal:
        withhold(store, stamp)
        return False
    claimed = claim(store, stamp)
    if not claimed:
        return False
    deliver(store, vault, claimed, transport=transport)
    return True


# ------------------------------------------------------------------------------------------------------ state moves
# Four workers poll every few seconds: an idle queue is read, never written, so the writer is taken only when a row may
# move (each write still checks its own rows under the lock). Both seek webhook_sends_due (state, next_attempt_at).
DUE_SQL = (
    "SELECT 1 FROM webhook_sends s JOIN webhooks w ON w.id=s.webhook_id WHERE s.state='ready' "
    "AND s.next_attempt_at<=? AND w.deleted_at IS NULL AND w.enabled=1 LIMIT 1"
)
STALE_SQL = "SELECT 1 FROM webhook_sends WHERE state='sending' AND claimed_at<? LIMIT 1"


def _any(store, sql, params):
    with store.read() as c:
        return c.execute(sql, params).fetchone() is not None


def recover(store, now=None):
    """`sending` rows whose worker never recorded an answer (a crash, a restart) go back to `ready`."""
    now = now or H.now()
    before = H.shift(now, seconds=-STALE)
    if not _any(store, STALE_SQL, (before,)):
        return 0
    with store.transaction() as c:
        back = O.reclaim_stale(c, TABLE, before=before, now=now)
    if back:
        log.warning("%d webhook sends were in flight when their worker stopped; trying them again", back)
        ring()
    return back


def withhold(store, now=None):
    """A rehearsal copy sends nothing: due sends end as `withheld`."""
    now = now or H.now()
    if not _any(store, "SELECT 1 FROM webhook_sends WHERE state='ready' AND next_attempt_at<=? LIMIT 1", (now,)):
        return 0
    with store.transaction() as c:
        return c.execute(
            "UPDATE webhook_sends SET state='withheld', next_attempt_at=?, "
            "last_error='Rehearsal: nothing is sent from a copy' "
            "WHERE state='ready' AND next_attempt_at<=?",
            (now, now),
        ).rowcount


class Claimed(NamedTuple):
    """A send this worker holds, and the claim's token that every write about it must carry."""

    id: str
    token: str


def claim(store, now):
    """The next due send, now `sending` and committed (`Claimed`), or None. Skips a host that already has PER_HOST in flight (before
    the candidate limit, so a busy host's backlog never hides another host's due send) and holds an endpoint past its
    hourly rate until its hour is over (its sends wait; none is dropped)."""
    if not _any(store, DUE_SQL, (now,)):
        return None
    with store.transaction() as c:
        rows = c.execute(
            "SELECT s.id, s.webhook_id, w.host, w.rate_per_hour, w.window_start, w.window_count FROM webhook_sends s "
            "JOIN webhooks w ON w.id=s.webhook_id WHERE s.state='ready' AND s.next_attempt_at<=? AND w.deleted_at IS NULL "
            "AND w.enabled=1 AND w.host NOT IN (SELECT bw.host FROM webhook_sends bs JOIN webhooks bw ON bw.id=bs.webhook_id "
            "WHERE bs.state='sending' GROUP BY bw.host HAVING count(*) >= ?) ORDER BY s.next_attempt_at LIMIT 100",
            (now, PER_HOST),
        ).fetchall()
        for row in rows:
            start_, count = row["window_start"], row["window_count"]
            if not start_ or start_ <= H.shift(now, hours=-1):
                start_, count = now, 0
            if count >= row["rate_per_hour"]:
                c.execute(
                    "UPDATE webhook_sends SET next_attempt_at=? WHERE id=?", (H.shift(start_, hours=1), row["id"])
                )
                continue
            token = O.new_token()
            if not O.claim(c, TABLE, row["id"], now, token):
                continue
            c.execute(
                "UPDATE webhooks SET window_start=?, window_count=? WHERE id=?", (start_, count + 1, row["webhook_id"])
            )
            return Claimed(row["id"], token)
    return None


def _now():
    """Every webhook-timestamp is read here, so a test replaces this and not time.time for the whole process."""
    return time.time()


def deliver(store, vault, claimed, *, transport=None):
    """Post one claimed send and record what came back. Nothing is posted once the claim is no longer this worker's."""
    send_id, token = claimed
    with store.read() as c:
        send = c.execute(
            "SELECT s.*, w.url, w.allow_http, w.secret, w.secret_prev, w.secret_prev_until, w.deleted_at, "
            "w.headers, w.created_by "
            "FROM webhook_sends s JOIN webhooks w ON w.id=s.webhook_id WHERE s.id=? AND s.state=? AND s.claim_token=?",
            (send_id, TABLE.flight, token),
        ).fetchone()
        if not send:
            log.warning("webhook send %s: its claim lapsed before the post; nothing was sent", send_id)
            return
        keys = []
        if send["secret"]:
            keys.append(vault.cipher.unseal(c, sealed_as(send["webhook_id"]), send["secret"]))
        if send["secret_prev"] and (send["secret_prev_until"] or "") > H.now():
            keys.append(vault.cipher.unseal(c, sealed_as(send["webhook_id"], True), send["secret_prev"]))
        from . import webhooks

        stored = webhooks.headers_of(send)
        custom = webhooks.open_headers(c, vault, send["webhook_id"], stored)
        # The body was built under the owner's read view when it was queued. Checked again now: a person who left or
        # lost sign-in, or can no longer read the subject, is sent nothing more.
        readable = webhooks.readable_send(c, send["created_by"], send)
    if not readable:
        with store.transaction() as c:
            O.finish(
                c,
                TABLE,
                send_id,
                "canceled",
                attempts=send["attempts"],
                error=webhooks.GONE,
                due_at=H.now(),
                token=token,
            )
        return
    if webhooks.needs_value(stored):
        # A secret header whose value was cleared when the address changed: never sent without it. The send waits for
        # the value (the endpoint is paused until then, so it is not claimed again).
        with store.transaction() as c:
            O.release(c, TABLE, send_id, token)
        return
    # A body queued before the API v2 rename still says attempt_id: it leaves as a run, like one queued after it.
    body = runs.public_json(send["body"]).encode()
    timestamp = int(_now())
    started = time.monotonic()
    status, head, error, abort = None, "", "", False
    try:
        answer = egress.post(
            send["url"],
            body,
            headers_for(keys, send_id, timestamp, body, custom),
            allow_http=bool(send["allow_http"]),
            transport=transport,
        )
        status, head = answer.status, answer.head
        abort = answer.headers.get("webhook-delivery", "").strip().lower() == "abort-message"
    except egress.Blocked as exc:
        error = exc.reason
    except Exception as exc:  # a network error of any kind is a failed attempt, never a dead worker
        error = f"{type(exc).__name__}: {exc}"[:300]
    record(store, send, timestamp, status, head, error, abort, int((time.monotonic() - started) * 1000))


def record(store, send, timestamp, status, head, error, abort, ms):
    """The attempt `send` (the row as its claim read it) made, logged; then settled only while that claim still holds
    the send. True when it settled."""
    now = H.now()
    token = send["claim_token"]
    with store.transaction() as c:
        n = (c.execute("SELECT max(n) FROM webhook_attempts WHERE send_id=?", (send["id"],)).fetchone()[0] or 0) + 1
        c.execute(
            "INSERT INTO webhook_attempts(send_id,webhook_id,n,created_at,timestamp_sent,status,ms,response_head,error) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (send["id"], send["webhook_id"], n, now, timestamp, status, ms, head[:1024], error[:300]),
        )
        now_row = c.execute(
            "SELECT state, attempts FROM webhook_sends WHERE id=? AND state=? AND claim_token=?",
            (send["id"], TABLE.flight, token),
        ).fetchone()
        if not now_row:
            # Deleted, or its claim lapsed and the send went back to ready (and maybe to another worker) while the post
            # was out: the attempt stays logged and nothing else changes.
            log.warning(
                "webhook send %s: a late answer (status %s) from a lapsed claim was logged only", send["id"], status
            )
            return False
        if status is not None and 200 <= status < 300:
            c.execute(
                "UPDATE webhooks SET failing_since=NULL WHERE id=? AND failing_since IS NOT NULL", (send["webhook_id"],)
            )
        else:
            c.execute(
                "UPDATE webhooks SET failing_since=? WHERE id=? AND failing_since IS NULL", (now, send["webhook_id"])
            )
        attempts = now_row["attempts"] + 1
        shown = error or f"HTTP {status}"
        if status is not None and 200 <= status < 300:
            O.finish(
                c,
                TABLE,
                send["id"],
                "delivered",
                attempts=attempts,
                error="",
                due_at=now,
                extra={"last_status": status, "delivered_at": now},
                token=token,
            )
        elif abort:
            O.finish(
                c,
                TABLE,
                send["id"],
                "canceled",
                attempts=attempts,
                error="The receiver asked not to be sent this message again",
                due_at=now,
                extra={"last_status": status},
                token=token,
            )
        elif O.settle_failure(
            c,
            TABLE,
            send["id"],
            attempts=attempts,
            error=shown,
            schedule=SCHEDULE,
            now=now,
            later=lambda at, seconds: H.shift(at, seconds=seconds),
            give_up_state="failed",
            extra={"last_status": status},
            token=token,
        ):
            exhausted(c, send, attempts, status, shown, now)
        else:
            c.after_commit.append(ring)
    return True


def exhausted(c, send, attempts, status, shown, now):
    """The last attempt failed: one audit row (no payload), and at most one Needs-you line a day per endpoint to the
    person who owns it. Health shows the failure from the rows themselves."""
    H.event(
        c,
        H.TICO_ACTOR,
        "webhook.exhausted",
        send["id"],
        {"webhook": send["webhook_id"], "type": send["type"], "attempts": attempts, "status": status},
    )
    hook = c.execute("SELECT * FROM webhooks WHERE id=?", (send["webhook_id"],)).fetchone()
    if not hook or hook["deleted_at"]:
        return
    if hook["notified_at"] and hook["notified_at"] > H.shift(now, hours=-NOTIFY_HOURS):
        return
    c.execute("UPDATE webhooks SET notified_at=? WHERE id=?", (now, hook["id"]))
    try:
        # One savepoint: a refusal to file the line must not undo the failed send's record.
        c.execute("SAVEPOINT webhook_notice")
        from . import person_asks

        task = person_asks.task_for(
            c,
            H.TICO_ACTOR,
            f"Webhook {hook['name']} is not receiving events",
            f"Tico gave up on a {send['type']} event after {attempts} attempts ({shown}). "
            f"Check the endpoint, then retry the send from Tools › Webhooks or "
            f"`tico webhook retry {send['id']}`.",
            hook["created_by"],
            question=f"Can you check the endpoint of webhook {hook['name']}?",
            why=f"Tico gave up on an event after {attempts} attempts.",
        )
        c.execute("UPDATE webhooks SET notify_task=? WHERE id=?", (task["id"], hook["id"]))
        c.execute("RELEASE webhook_notice")
    except Exception:
        c.execute("ROLLBACK TO webhook_notice")
        c.execute("RELEASE webhook_notice")
        log.warning("Could not file the Needs-you line for webhook %s", hook["id"], exc_info=True)


# --------------------------------------------------------------------------------------------------------- retention
def _drain_batches(target, sql, params, batch):
    """Run a bounded `LIMIT ?` delete until fewer than `batch` rows go, yielding the writer between batches when
    `target` is a Store."""
    while True:
        if hasattr(target, "transaction"):
            with target.transaction() as tx:
                took = tx.execute(sql, (*params, batch)).rowcount
        else:
            took = target.execute(sql, (*params, batch)).rowcount
        if took < batch:
            return


def prune(target, now=None, batch=None):
    """The hourly cleanup: events and finished sends after KEEP_DAYS, attempts to KEEP_ATTEMPTS an endpoint, and a
    deleted endpoint once nothing of it is left, in short batches."""
    from .store import SWEEP_BATCH

    step = SWEEP_BATCH if batch is None else batch
    cutoff = H.shift(now or H.now(), days=-KEEP_DAYS)
    for sql, params in (
        (
            "DELETE FROM webhook_events WHERE rowid IN (SELECT rowid FROM webhook_events WHERE created_at<? LIMIT ?)",
            (cutoff,),
        ),
        (
            f"DELETE FROM webhook_sends WHERE rowid IN (SELECT rowid FROM webhook_sends "
            f"WHERE state IN ({','.join('?' * len(TERMINAL))}) AND next_attempt_at<? LIMIT ?)",
            (*TERMINAL, cutoff),
        ),
        (
            "DELETE FROM webhook_attempts WHERE rowid IN (SELECT rowid FROM webhook_attempts a "
            "WHERE NOT EXISTS (SELECT 1 FROM webhook_sends s WHERE s.id=a.send_id) LIMIT ?)",
            (),
        ),
        (
            "DELETE FROM webhook_attempts WHERE rowid IN (SELECT rowid FROM (SELECT rowid, row_number() OVER "
            "(PARTITION BY webhook_id ORDER BY created_at DESC, n DESC) AS rank FROM webhook_attempts) "
            "WHERE rank>? LIMIT ?)",
            (KEEP_ATTEMPTS,),
        ),
        (
            "DELETE FROM webhooks WHERE rowid IN (SELECT rowid FROM webhooks "
            "WHERE deleted_at IS NOT NULL AND deleted_at<? "
            "AND NOT EXISTS(SELECT 1 FROM webhook_sends s WHERE s.webhook_id=webhooks.id) LIMIT ?)",
            (cutoff,),
        ),
    ):
        _drain_batches(target, sql, params, step)
