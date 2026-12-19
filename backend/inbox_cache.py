"""Stage 2 of the Inbox's order: Decide (Jev, `questions/inbox-rank.json`) reads each item against the person's own Inbox
Rules, and its answer (`priority`, `needs_me`, `hide`) is kept in this process's memory.

Only while the person has rules: with none, the Inbox never asks (`ranked_by` "default", no cost). With rules but no
Decide (off, a demo, rehearsal, the month's spend at its cap: judge.server_engine), nothing is applied and nothing is
hidden (`ranked_by` "rules_off"). Otherwise (`ranked_by` "rules") a read of the Inbox asks about the first TOP items of
its main list in Stage-3 order (backend/inbox_rank.py) that have no answer kept, waits at most WAIT_SECONDS for them,
and answers with what it has (`scoring` while some are still asked); the rest are scored on at most WORKERS threads,
and each job, once done, tells the person's open Inbox to read again (events.inbox_ranked). An item without an answer (not asked yet, failed, refused
by its rate, past TOP) is never hidden.

One plain LRU of at most SIZE answers, each kept TTL_SECONDS, keyed by
`(person, sha256(rules), label, item_ref, sha256(item's input))`: the input holds only what does not change with the
clock (`age`, `due` and `blocking` are Stage 3's), so a key changes only when the item or the rules do. A failed item is
kept apart as failed for NEGATIVE_SECONDS. Each key is asked once at a time (`_flights`), and an answer that lands after
its item or the rules moved on (`_wanted`) is dropped.

Each item's newest answer is also written to `inbox_answers` with its whole key, in the same write as the calls' audit
rows, so a restart or a deploy does not ask about the whole Inbox again. A read loads a row only when every part of its
key matches the item as it is now (a changed item or rules is asked again, never answered from an older row) and it is
younger than TTL_SECONDS. A count, which builds no inputs, applies a row only for an item this process has not looked up
since it started, under the same rules and label and at the same non-empty item version. Rows past TTL_SECONDS and a
person's rows under other rules or another label are deleted as answers land; an item that is gone is never read again,
so its row goes within TTL_SECONDS.

What each item's input holds: a task's or a thread's lane, kind, sender, title, labels and at most TEXT_CHARS of its
line, never a body; a mail's stored metadata (sender name and address, subject, Gmail's system labels, list id, whether
the sender is a teammate), never a snippet or any of the body, and never a Gmail read of its own. Mail is outside text:
each mail is asked in a call of its own, so one hostile message never sways another's answer. Tasks and threads share
a call, up to decide_groups.MOST. The calls are queued in Stage-3 order of their first item, so the top of the list is
answered first whatever its lane, and a run of mail never spends the hour's room before the tasks above it.

Every provider attempt (a Gateway try, then TypeSafe after it) is reserved on `decide.rank` under `inbox:<person>`
(backend/limits.py), so one person's Inbox never uses another's room, and every call goes through the team's monthly
cap for callers that are not gates (judge.metered)."""

import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from clients import judge as J
from . import decide_groups as DG
from . import judge, limits
from .store import H

LOG = logging.getLogger("tico.inbox_cache")

QUESTION_SET = "inbox-rank"
LABEL = "inbox-rank@3"
SIZE = 20_000
TTL_SECONDS = 7 * 86400
NEGATIVE_SECONDS = 600
TOP = 1000  # main-list items one read asks about at most, interleaved across lanes in Stage-3 order
WAIT_SECONDS = 0.3  # how long a read waits for answers before it answers without them
WORKERS = 4
TEXT_CHARS = 400
THREAD_NAME = "inbox-rank"
KEPT_CHUNK = 500  # item refs one read of `inbox_answers` asks about at once

Key = tuple[str, str, str, str, str]
V = TypeVar("V")


@dataclass(frozen=True)
class Verdict:
    priority: float  # 0 (can wait) to 3 (urgent), the probability-weighted level
    needs_me: float
    hide: float


@dataclass(frozen=True)
class Wanted:
    """One item a read wants an answer for: its ref, whether it is outside mail, and its input."""

    item_ref: str
    mail: bool
    state: dict[str, Any]
    item_version: str = ""


@dataclass
class Ranking:
    verdicts: dict[str, Verdict]
    ranked_by: str  # default | rules | rules_off
    scoring: bool  # answers are still being asked for: the Inbox reads again when they land


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class Cache(Generic[V]):
    """The answers, the failures, the keys being asked and the newest key each item wants, under one lock."""

    def __init__(
        self, size: int = SIZE, ttl: float = TTL_SECONDS, negative: float = NEGATIVE_SECONDS, clock=time.monotonic
    ):
        self.size, self.ttl, self.negative, self.clock = size, ttl, negative, clock
        self._lock = threading.Lock()
        self._found: OrderedDict[Key, tuple[float, V]] = OrderedDict()
        self._failed: OrderedDict[Key, float] = OrderedDict()
        self._flights: dict[Key, threading.Event] = {}
        self._wanted: OrderedDict[tuple[str, str], Key] = OrderedDict()
        self._wanted_versions: OrderedDict[tuple[str, str], tuple[Key, str]] = OrderedDict()
        self.version = 0

    @staticmethod
    def _keep(table: OrderedDict, key: Any, value: Any, size: int) -> None:
        table[key] = value
        table.move_to_end(key)
        while len(table) > size:
            table.popitem(last=False)

    def _answer(self, key: Key) -> V | None:
        found = self._found.get(key)
        if found is None:
            return None
        if found[0] <= self.clock():
            del self._found[key]
            return None
        self._found.move_to_end(key)
        return found[1]

    def _refused(self, key: Key) -> bool:
        until = self._failed.get(key)
        if until is None:
            return False
        if until <= self.clock():
            del self._failed[key]
            return False
        return True

    def get(self, key: Key) -> V | None:
        with self._lock:
            return self._answer(key)

    def failed(self, key: Key) -> bool:
        with self._lock:
            return self._refused(key)

    def lookup(
        self, key: Key, ask: bool = True, item_version: str = ""
    ) -> tuple[V | None, threading.Event | None, bool]:
        """(the kept answer, the key's flight, whether this caller started it and so must ask), all under one hold of
        the lock, so a key is asked once at a time and never again after its answer landed. `ask` also marks the key as
        the newest its item wants, a kept one too: an answer still out for a key the item moved off is then dropped. A
        failed key, or one looked up without `ask`, has no flight."""
        with self._lock:
            if ask:
                self._keep(self._wanted, (key[0], key[3]), key, self.size)
                self._keep(self._wanted_versions, (key[0], key[3]), (key, item_version), self.size)
            found = self._answer(key)
            if found is not None or not ask or self._refused(key):
                return found, None, False
            flight = self._flights.get(key)
            if flight is not None:
                return None, flight, False
            flight = self._flights[key] = threading.Event()
            return None, flight, True

    def seed(self, key: Key, verdict: V, ttl: float) -> None:
        """Keep an answer read back from `inbox_answers` (its key matched the item as it is now) for its `ttl` left,
        unless one is already kept. The item's wanted key is the lookup's to set."""
        with self._lock:
            if self._answer(key) is None and ttl > 0:
                self._keep(self._found, key, (self.clock() + ttl, verdict), self.size)

    def missing(self, keys: Mapping[str, Key]) -> dict[str, Key]:
        """The keys with no answer kept, not failed lately and not being asked: the ones worth a look in the database."""
        with self._lock:
            return {
                ref: key
                for ref, key in keys.items()
                if key not in self._flights and not self._refused(key) and self._answer(key) is None
            }

    def unseen(self, person: str, refs: Mapping[str, Any]) -> list[str]:
        """The refs this process has never been asked to rank for `person` (since it started, or since `forget`)."""
        with self._lock:
            return [ref for ref in refs if (person, ref) not in self._wanted]

    def wanted_version(self, key: Key) -> str | None:
        """The item version `key` was wanted at, or None when its item no longer wants it."""
        with self._lock:
            if self._wanted.get((key[0], key[3])) != key:
                return None
            entry = self._wanted_versions.get((key[0], key[3]))
            return entry[1] if entry is not None and entry[0] == key else ""

    def cached_verdicts(self, person: str, rules: str, versions: Mapping[str, str], label: str = LABEL) -> dict[str, V]:
        """Kept verdicts for `person`'s current `rules`, looked up by item_ref and version without rebuilding full
        scoring inputs (used by `GET /api/v2/inbox/count`)."""
        rules_digest = digest(rules)
        out: dict[str, V] = {}
        with self._lock:
            for ref, current_version in versions.items():
                entry = self._wanted_versions.get((person, ref))
                if entry is None:
                    key = self._wanted.get((person, ref))
                    scored_version = ""
                else:
                    key, scored_version = entry
                if key is None or key[1] != rules_digest or key[2] != label:
                    continue
                if scored_version and current_version and scored_version != current_version:
                    continue
                found = self._answer(key)
                if found is not None:
                    out[ref] = found
        return out

    def land(self, key: Key, verdict: V | None) -> bool:
        """Keep the key's answer, or its failure, and end its flight. Returns whether an answer was kept: one for a key
        its item no longer wants (the item or the rules moved on while it was asked) is dropped."""
        with self._lock:
            kept = False
            if verdict is None:
                self._keep(self._failed, key, self.clock() + self.negative, self.size)
            elif self._wanted.get((key[0], key[3])) == key:
                self._keep(self._found, key, (self.clock() + self.ttl, verdict), self.size)
                self.version += 1
                kept = True
            flight = self._flights.pop(key, None)
        if flight is not None:
            flight.set()
        return kept

    def cancel(self, key: Key) -> None:
        """End a superseded flight without marking the key failed."""
        with self._lock:
            flight = self._flights.pop(key, None)
        if flight is not None:
            flight.set()

    def forget(self, person: str, refs: set[str]) -> None:
        """Drop the keys these items last wanted, so a count no longer applies their answers (the answers stay)."""
        with self._lock:
            for ref in refs:
                self._wanted.pop((person, ref), None)
                self._wanted_versions.pop((person, ref), None)

    def clear(self) -> None:
        with self._lock:
            self._found.clear()
            self._failed.clear()
            self._wanted.clear()
            self._wanted_versions.clear()
            self.version += 1
            flights, self._flights = list(self._flights.values()), {}
        for flight in flights:
            flight.set()


CACHE: "Cache[Verdict]" = Cache()


def key_of(person: str, rules: str, item_ref: str, state: dict[str, Any]) -> Key:
    return (person, digest(rules), LABEL, item_ref, digest(state))


def scope_of(person: str) -> str:
    return f"inbox:{person}"


def _reserving(store: Any, person: str, step: Any) -> Callable[..., Any]:
    """`step` (one provider) with its attempt reserved on `decide.rank` under the person's scope first, and given back
    when the attempt never reached the provider."""

    def attempt(state: Any, questions: Any, label: Any = None) -> Any:
        # Too little of the chain's time left to ask: refused here, before anything is reserved.
        J.time_left(judge.JEV_TIMEOUT)
        taken = judge.reserve_call(store, scope_of(person), judge.DECIDE_RANK)
        if isinstance(taken, limits.Limited):
            raise J.JudgeError("budget", "This Inbox's Decide calls for the hour are used up", 429)
        try:
            return step(state, questions, label)
        except J.JudgeError as exc:
            unsent = exc.code in DG.UNSENT_CODES or exc.sent is False
            if unsent and not getattr(exc, "paid", None):
                judge.release_call(store, taken)
            raise

    for name in ("saved", "model", "provider"):
        if hasattr(step, name):
            setattr(attempt, name, getattr(step, name))
    return attempt


def engine_for(store: Any, c: Any, person: str) -> Any:
    """The decision model for the person's Inbox, each provider attempt reserved for them; None when Decide is off,
    unavailable or at the month's cap (judge.server_engine)."""
    primary = judge.primary_engine(store.settings, store)
    steps = list(getattr(primary, "steps", None) or ([primary] if primary else []))
    return judge.server_engine(store, c, judge.ordered([_reserving(store, person, s) for s in steps]))


def _unit(value: Any) -> float:
    found = float(value)
    if not math.isfinite(found):
        raise ValueError("not a number")
    return max(0.0, min(1.0, found))


def verdict_of(reply: Any) -> Verdict | None:
    """The item's answer from its reply, or None when the call failed or the answer cannot be read."""
    if not isinstance(reply, dict):
        return None
    try:
        answers = reply.get("answers") or {}
        priority = float(J.score(answers, "priority")[0])
        if not math.isfinite(priority):
            return None
        return Verdict(max(0.0, min(3.0, priority)), _unit(J.noul(answers, "needs_me")), _unit(J.noul(answers, "hide")))
    except (KeyError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------- the workers
_POOL = threading.Condition()
_QUEUE: deque[Callable[[], None]] = deque()
_LOW: deque[Callable[[], None]] = deque()  # run only when no job waits in _QUEUE (the Inbox's duplicate asks)
_RUNNING = [0]


def _work() -> None:
    while True:
        with _POOL:
            if not _QUEUE and not _LOW:
                _RUNNING[0] -= 1
                _POOL.notify_all()
                return
            job = (_QUEUE or _LOW).popleft()
        try:
            job()
        except Exception as exc:  # noqa: BLE001 - a failed job is its items' failure, never a dead worker
            LOG.warning("Inbox scoring failed: %s", type(exc).__name__)


def _submit(job: Callable[[], None], *, low: bool = False) -> None:
    """Run `job` on one of at most WORKERS threads, each ending when no job waits; a `low` job after every other."""
    with _POOL:
        (_LOW if low else _QUEUE).append(job)
        if _RUNNING[0] >= WORKERS:
            return
        _RUNNING[0] += 1
    threading.Thread(target=_work, name=THREAD_NAME, daemon=True).start()


def idle(timeout: float = 10.0) -> bool:
    """Wait until no job runs or waits (tests, shutdown). Returns whether that happened within `timeout`."""
    with _POOL:
        return _POOL.wait_for(lambda: not _QUEUE and not _LOW and not _RUNNING[0], timeout)


def _tell(store: Any, person: str) -> None:
    from . import events

    with store.transaction(notify=True) as c:
        events.inbox_ranked(c, person)


# ---------------------------------------------------------------- kept answers (inbox_answers)
def _wall() -> float:
    return time.time()


def _rows(c: Any, person: str, refs: list[str]) -> list[Any]:
    out: list[Any] = []
    for start in range(0, len(refs), KEPT_CHUNK):
        part = refs[start : start + KEPT_CHUNK]
        out += c.execute(
            "SELECT item_ref, rules_digest, label, input_digest, item_version, priority, needs_me, hide, answered_at "
            f"FROM inbox_answers WHERE person_id=? AND item_ref IN ({','.join('?' * len(part))})",
            (person, *part),
        ).fetchall()
    return out


def _load(c: Any, person: str, keys: Mapping[str, Key]) -> None:
    """Keep each row whose whole key is `keys`' for its item, and young enough, in memory: a row under other rules,
    another label or another input is never read."""
    if not keys:
        return
    now = _wall()
    for ref, rules_digest, label, input_digest, _version, priority, needs_me, hide, answered_at in _rows(
        c, person, list(keys)
    ):
        key = keys.get(ref)
        if key is None or (rules_digest, label, input_digest) != (key[1], key[2], key[4]):
            continue
        CACHE.seed(
            key, Verdict(float(priority), float(needs_me), float(hide)), TTL_SECONDS - (now - float(answered_at))
        )


def load(store: Any, person: str, keys: Mapping[str, Key], c: Any = None) -> None:
    """Read back the kept answers `keys` have none for in memory. A database that cannot answer only means asking
    again."""
    missing = CACHE.missing(keys)
    if not missing:
        return
    try:
        if c is not None:
            _load(c, person, missing)
        else:
            with store.read() as conn:
                _load(conn, person, missing)
    except sqlite3.Error as exc:
        LOG.warning("Inbox kept answers unread: %s", type(exc).__name__)


def kept_for_count(c: Any, person: str, rules: str, versions: Mapping[str, str]) -> dict[str, Verdict]:
    """A count's answers for items this process has not ranked since it started: the row's rules and label are these
    and its item version is the item's (never an empty one)."""
    refs = [ref for ref in CACHE.unseen(person, versions) if versions[ref]]
    if not refs:
        return {}
    rules_digest, oldest, out = digest(rules), _wall() - TTL_SECONDS, {}
    try:
        rows = _rows(c, person, refs)
    except sqlite3.Error as exc:
        LOG.warning("Inbox kept answers unread: %s", type(exc).__name__)
        return {}
    for ref, row_rules, label, _input, version, priority, needs_me, hide, answered_at in rows:
        if (row_rules, label) == (rules_digest, LABEL) and version == versions.get(ref) and float(answered_at) > oldest:
            out[ref] = Verdict(float(priority), float(needs_me), float(hide))
    return out


def _keep(c: Any, person: str, answers: list[tuple[Key, str, Verdict]]) -> None:
    """Write each item's newest answer with its whole key, then prune: rows past TTL_SECONDS, and the person's rows
    under rules or a label other than these answers'."""
    now = _wall()
    for key, version, v in answers:
        c.execute(
            "INSERT INTO inbox_answers(person_id, item_ref, rules_digest, label, input_digest, item_version, priority, "
            "needs_me, hide, answered_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(person_id, item_ref) DO UPDATE SET "
            "rules_digest=excluded.rules_digest, label=excluded.label, input_digest=excluded.input_digest, "
            "item_version=excluded.item_version, priority=excluded.priority, needs_me=excluded.needs_me, "
            "hide=excluded.hide, answered_at=excluded.answered_at",
            (person, key[3], key[1], key[2], key[4], version, v.priority, v.needs_me, v.hide, now),
        )
    if answers:
        key = answers[-1][0]
        c.execute(
            "DELETE FROM inbox_answers WHERE person_id=? AND (rules_digest<>? OR label<>?)", (person, key[1], key[2])
        )
    c.execute("DELETE FROM inbox_answers WHERE answered_at<?", (now - TTL_SECONDS,))


Check = Callable[[list[Key]], set[Key]]
OnVerdict = Callable[[str, Verdict], None]


def _job(
    store: Any,
    engine: Any,
    person: str,
    entries: list[tuple[Key, dict[str, Any]]],
    size: int,
    check: Check | None = None,
    on_verdict: OnVerdict | None = None,
) -> Callable[[], None]:
    """One queued ask. Right before each call, `check` says which of its keys may still be asked (the person's rules
    are still these, and they may still read the item): the others are never sent, and nothing is reserved for them."""

    def run() -> None:
        done: set[int] = set()
        try:
            qset = J.load_set(QUESTION_SET)
            questions, label = qset["questions"], qset["label"]
            pairs = [(state, questions) for _key, state in entries]
            for places in DG.packs(pairs, size):
                allowed = check([entries[n][0] for n in places]) if check else {entries[n][0] for n in places}
                for n in places:
                    if entries[n][0] not in allowed:
                        done.add(n)
                        CACHE.cancel(entries[n][0])
                places = [n for n in places if entries[n][0] in allowed]
                if not places:
                    continue
                calls: list[DG.Call] = []
                replies = DG.ask_run(engine, [pairs[n] for n in places], label, calls, places)
                verdicts = [verdict_of(reply) for reply in replies]
                # Kept across restarts in the calls' own write: only answers whose item still wants this key.
                keeping = []
                for n, verdict in zip(places, verdicts, strict=True):
                    version = CACHE.wanted_version(entries[n][0]) if verdict is not None else None
                    if verdict is not None and version is not None:
                        keeping.append((entries[n][0], version, verdict))
                with store.transaction() as c:
                    for call in calls:
                        H.event(c, H.TICO_ACTOR, "judge.call", label, DG.audit_row(call, label, about="inbox"))
                    _keep(c, person, keeping)
                for n, verdict in zip(places, verdicts, strict=True):
                    done.add(n)
                    kept = CACHE.land(entries[n][0], verdict)
                    if kept and verdict is not None and on_verdict is not None:
                        try:
                            on_verdict(entries[n][0][3], verdict)
                        except Exception as exc:  # noqa: BLE001 - auto-clear failure never breaks scoring
                            LOG.warning("Inbox auto-clear failed: %s", type(exc).__name__)
        finally:
            for n, (key, _state) in enumerate(entries):
                if n not in done:
                    CACHE.land(key, None)
            # Answered or failed, the person's open Inbox reads again: a read that answered while these were asked
            # said `scoring`, and only a new read says it is over. A failed key stays failed for NEGATIVE_SECONDS, so
            # that read asks nothing again.
            _tell(store, person)

    return run


def rank(
    store: Any,
    person: str,
    rules: str,
    wanted: list[Wanted],
    engine: Any,
    *,
    wait: float | None = None,
    ask: bool = True,
    check: Check | None = None,
    on_verdict: OnVerdict | None = None,
    c: Any = None,
) -> Ranking:
    """The kept answers for `wanted` (at most TOP of them), asking about the rest when `ask` (a read of the Inbox; a
    count only looks) and waiting at most `wait` seconds (WAIT_SECONDS) for them. `check` is each queued ask's last
    look before it is sent (_job). Answers not in memory are read back from `inbox_answers` first (on `c` when the
    caller holds a read)."""
    if not rules.strip():
        return Ranking({}, "default", False)
    if engine is None:
        return Ranking({}, "rules_off", False)
    keys = {w.item_ref: key_of(person, rules, w.item_ref, w.state) for w in wanted[:TOP]}
    load(store, person, keys, c)
    found: dict[str, Verdict] = {}
    flights: dict[str, threading.Event] = {}
    # Each call to queue: (its first item's place in the list, its entries, how many items a call holds).
    jobs: list[tuple[int, list[tuple[Key, dict[str, Any]]], int]] = []
    internal: list[tuple[int, tuple[Key, dict[str, Any]]]] = []
    for place, w in enumerate(wanted[:TOP]):
        key = keys[w.item_ref]
        verdict, flight, mine = CACHE.lookup(key, ask, item_version=w.item_version)
        if verdict is not None:
            found[w.item_ref] = verdict
        if flight is None:
            continue
        flights[w.item_ref] = flight
        if mine:
            entry = (key, {"rules": rules, "item": w.state})
            if w.mail:
                jobs.append((place, [entry], 1))
            else:
                internal.append((place, entry))
    for start in range(0, len(internal), DG.MOST):
        pack = internal[start : start + DG.MOST]
        jobs.append((pack[0][0], [entry for _place, entry in pack], DG.MOST))
    for _place, entries, size in sorted(jobs, key=lambda job: job[0]):
        _submit(_job(store, engine, person, entries, size, check, on_verdict))
    deadline = time.monotonic() + max(0.0, WAIT_SECONDS if wait is None else wait)
    for flight in flights.values():
        if not flight.wait(max(0.0, deadline - time.monotonic())):
            break
    for ref in flights:
        verdict = CACHE.get(keys[ref])
        if verdict is not None:
            found[ref] = verdict
    return Ranking(found, "rules", any(not flight.is_set() for flight in flights.values()))


def rank_cached(person: str, rules: str, versions: Mapping[str, str], engine: Any, c: Any = None) -> Ranking:
    """Kept rule verdicts for `person`'s current items without asking Decide or building full scoring inputs; with `c`,
    also the kept rows of items this process has not ranked since it started (kept_for_count)."""
    if not rules.strip():
        return Ranking({}, "default", False)
    if engine is None:
        return Ranking({}, "rules_off", False)
    found = kept_for_count(c, person, rules, versions) if c is not None else {}
    return Ranking({**found, **CACHE.cached_verdicts(person, rules, versions)}, "rules", False)
