"""How long a thread keeps its messages (docs/threads.md, contract §5). A root may set `conversations.retention_days`;
this worker deletes what is past it, in the root and every sub-thread, in short batches, so no write waits long behind it.

A message past its time is deleted the way its author would delete it (threads._revise): its text, its revisions and
what was copied from it go in the same transaction (mentions, reactions, search, runs not started, carriers and notes,
Slack posts not sent, stored retry answers, a sub-thread's title). The row stays as a tombstone, so a sub-thread under
it and the thread's sequence numbers still hold; its refs keep only its origin. Its files go too, by the file delete path
(file_library.release_message_files): the rows here, and the bytes from storage within a minute or so (file_library.periodic).
A file another message, a task, a meeting or the Library still holds stays, for that holder.

The purge is local. An outside destination already holds its own copy, so no tombstone goes out, and a copy not sent yet
never goes. What a bot's run already read lives in that run's transcript, under the transcript's own retention.

Plain code: nothing past its time reads a little and writes nothing. Each batch records one event and one audit row: how
many messages, never which words.

Each run of the app's lifespan keeps its own worker (`Retention`, a loop of backend/loops.py): it looks every LOOK
seconds and runs once EVERY has passed since the last run started (Automations > Routines' record, or this worker's own
mark when that record could not be written), as the scheduler's fixed-cadence jobs are timed. Its cursor (where the
last run stopped) is its own, so two apps in one process never skip each other's roots. A run's failure goes on the
scheduler's next health row (`take_failures`), as when the scheduler ran it.
"""

import logging
import threading
from datetime import datetime, timedelta, timezone

from . import file_library
from . import hubdb as H
from . import loops, threads
from . import system_routines as SR

LOG = logging.getLogger("tico.thread_retention")

BATCH = 200  # messages one transaction deletes
MAX_BATCHES = 10  # batches one run takes; the rest wait for the next run
MAX_ROOTS = 200  # roots one run looks at; the next run goes on after the last one it reached
EVERY = timedelta(minutes=15)  # between a run's start and the next
LOOK = 10  # seconds between looks for a due run: the scheduler's beat, which timed it before


def _due(c, root_id, cutoff):
    """Up to BATCH message ids of this root's tree past `cutoff` (a carrier has no seq and goes with its message). Each
    thread's index (messages_conversation) is read only as far as the cutoff."""
    return [
        r[0]
        for r in c.execute(
            "SELECT m.id FROM conversations s CROSS JOIN messages m ON m.conversation_id=s.id AND m.created_at<? "
            "WHERE s.root_id=? AND m.deleted_at IS NULL AND m.seq IS NOT NULL LIMIT ?",
            (cutoff, root_id, BATCH),
        ).fetchall()
    ]


def purge(c, root_id, ids, days):
    """Delete these messages, in the caller's transaction, skipping any that went since they were read. Returns how many."""
    gone = 0
    for message_id in ids:
        message = H.message(c, message_id)
        if not message:
            continue
        threads._revise(c, message, H.TICO_ACTOR, deleted=True, purge=True)
        origin = (message.get("refs") or {}).get("origin")
        c.execute("UPDATE messages SET refs=? WHERE id=?", (H._dump({"origin": origin} if origin else {}), message_id))
        file_library.release_message_files(c, H.TICO_ACTOR, message_id)
        gone += 1
    if gone:
        threads._event(c, H.TICO_ACTOR, "thread.purged", root_id, {"messages": gone})
        threads._audit(c, H.TICO_ACTOR, "thread:" + root_id, None, {"purged": gone, "retention_days": int(days)})
    return gone


def sweep(store, now=None, after=None):
    """One run: the roots with a policy, finding each batch on a read connection (the write lock is held only to delete
    it), one transaction per batch. `after` is the caller's cursor ({"root": id}: where its last run stopped), moved on
    for its next run; without one the run starts at the first root. Returns how many messages went."""
    now = now or H.now()
    cursor = {"root": ""} if after is None else after
    with store.read() as c:
        roots = c.execute(
            "SELECT id, retention_days FROM conversations WHERE retention_days IS NOT NULL AND id>? "
            "ORDER BY id LIMIT ?",
            (cursor["root"], MAX_ROOTS),
        ).fetchall()
    cursor["root"] = roots[-1]["id"] if len(roots) == MAX_ROOTS else ""
    total = batches = 0
    for n, root in enumerate(roots):
        if batches >= MAX_BATCHES:  # the next run starts with the roots this one never reached
            cursor["root"] = roots[n - 1]["id"]
            break
        cutoff = H.shift(now, days=-int(root["retention_days"]))
        while batches < MAX_BATCHES:
            with store.read() as c:
                ids = _due(c, root["id"], cutoff)
            if not ids:
                break
            with store.transaction() as c:
                total += purge(c, root["id"], ids, root["retention_days"])
            batches += 1
    return total


class Retention:
    """One app's retention worker: its schedule, its cursor and the failures the scheduler's health row still has to
    show (see the module)."""

    def __init__(self, store):
        self.store = store
        self.after = {"root": ""}  # where this worker's last run stopped (a restart starts over, which only reads)
        self.mark = None  # this worker's last start, for when its record could not be written
        self.lock = threading.Lock()
        self.failures = []

    def periodic(self):
        return loops.Periodic("thread_retention", self.one_pass, every=LOOK, on_error=self._failed)

    def one_pass(self, at=None):
        """A run when one is due (EVERY after the newer of the last recorded start and this worker's mark), else
        nothing. A failed run is recorded on its Automations > Routines row and kept for the scheduler's health row."""
        at = at or datetime.now(timezone.utc)
        try:
            with self.store.read() as c:
                last = SR.last_started(c, ["thread_retention"]).get("thread_retention")
        except Exception as exc:  # noqa: BLE001 - as the scheduler did: the run waits, the read's failure goes on its row
            self._keep([{"system_routines": type(exc).__name__}])
            return
        mark = max([t for t in (self.mark, last) if t], default=None)
        if mark is not None and at - mark < EVERY:
            return
        self.mark = at
        failures = []
        with SR.recording(self.store, "thread_retention", failures, "helper") as run:
            purged = sweep(self.store, after=self.after)
            run.did(SR.words_of(purged, "message", "Nothing past its time"), quiet=not purged)
        self._keep(failures)

    def take_failures(self):
        """The failures since the last call, for the scheduler's health row; each is handed on once."""
        with self.lock:
            taken, self.failures = self.failures, []
        return taken

    def _keep(self, failures):
        if failures:
            with self.lock:
                self.failures.extend(failures)

    def _failed(self, exc):
        LOG.warning("Thread retention pass failed: %s", type(exc).__name__)
        self._keep([{"thread_retention": type(exc).__name__}])
