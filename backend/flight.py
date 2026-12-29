"""The flight recorder: this server's own request, process and database history, kept in a database file of its own
beside the server's (`<hub stem>.flight.db`, see `path`), never in the server's database.

An incident (a server pinned at 100% CPU for hours) should be one query, and a release should be comparable with the one
before it, without installing profilers on the server. So the server keeps, per minute: requests per route template and
caller kind (count, 5xx, p50/p95/max, bytes), process CPU, memory, threads, open files and event-loop lag, and the write
transactions' lock waits and hold times; per hour: SQL time by query shape and database totals, with table sizes daily; and as
events: each start (release, commit, dependency and settings hashes, whether the image is the published release) and
each stall of the event loop with every thread's stack at that moment, the stall's class (cpu, memory, disk, lock or
unknown) and the resource counters it was read from.

Stalls, slow requests and the per-minute rows go first to a local NDJSON file beside the database
(backend/flight_file.py), which `python -m backend.flight summary --since 30m` reads with the server stopped or stuck;
the tables here are written after, with a short lock wait on the flight database's own lock, for the Health page.

The request path pays for two clock reads and a deque append (`Recorder.request`, `Recorder.query`); everything else
(bucketing, fingerprinting SQL, writing) happens in one background thread (`Flight`), which writes once a minute in one
short transaction. Nothing leaves the server: no query text with values (SQL is reduced to its shape), no request paths
with ids (route templates only), no bodies, no setting values. Owners, admins and the team's bots read it at
`GET /api/v2/system/metrics` (bots without the slow requests' actors), and owners and admins on the Health page.
People's browsers add their own first-load and interaction times (LCP, INP) per screen through
`POST /api/v2/web-timings`, kept as histogram buckets only (`flight_web`, made by its migration).
Retention: minutes for two days, then hours; requests, browser timings, slow requests and process rows 14 days, SQL,
database and events 90 days (`sweep`, run by the scheduler's hourly sweep).
"""

import bisect
import collections
import contextlib
import contextvars
import hashlib
import itertools
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from pathlib import Path

from fastapi import Request
from starlette.datastructures import MutableHeaders

from . import api_routing, background, hubdb
from .deps import Injected
from .store import Problem


def _now():
    """The wall clock (epoch seconds): a test replaces this and not time.time for the whole process."""
    return time.time()


def _monotonic():
    """The monotonic clock: a test replaces this and not time.monotonic for the whole process."""
    return time.monotonic()


LOG = logging.getLogger("tico.flight")

SLOW_MS = 1000  # a request this slow is logged on its own
SLOW_PER_MINUTE = 50
SLOW_KEEP = 5000
TOP_STATEMENTS = 5  # a slow request names its costliest statement shapes, this many
ERROR_KEYS = 200  # distinct (route, caller, client, status) error answers counted a minute; later new ones as "(other)"
STATEMENT_KEYS = 400  # distinct statement texts kept per request; later new ones are only counted
STALL_S = 2.0  # the event loop late by this much is a stall
STACK_GAP = 60  # every thread's stack with a stall, at most this often
TICK = 0.25
DRAIN_TICK = 1.0  # seconds between background sample drains on the default tick (buffer holds 200k samples)
USAGE_TICK = 1.0  # seconds between routine /proc resource counter reads when no stall is active
DB_WAIT = 2.0  # seconds the recorder's own database writes wait for the write lock; the file has it all
PENDING_MAX = 120  # table writes kept for the next try while the lock is busy (about two hours of minutes)
LONG_HOLD_MS = 5000  # a write transaction holding the lock this long is logged with its route and code site
LONG_HOLD_PER_MINUTE = 20
EVENTS_PER_MINUTE = 20  # events a request raises (`note`) kept a minute; the rest are counted as `dropped` in theirs
# A person's requests to the routes that read Needs you, each kept whole (`needs_request` events, SHORT_DAYS): the spec
# "Build Needs you once per change" bounds each app open's requests on these routes (task #6168). Their own allowance a
# minute, never the events' 20; past it they are counted (`needs_dropped`) and the `needs` section says it is incomplete.
NEEDS_ROUTES = frozenset(
    {"GET /api/v2/needs-you", "GET /api/v2/events", "GET /api/v2/company/floor", "GET /api/v2/places/{place}"}
)
NEEDS_PER_MINUTE = 600
NEEDS_READ_MAX = 200_000  # needs_request rows one read adds up, at most; past it the read says it is incomplete
# Who made a request is kept as a pseudonym, never an id: a keyed hash under a key this process draws, so a reader of
# the recorder (a bot, or an older release's events feed) can tell one person's requests apart and never who they
# were. It changes when the server restarts: an app open (OPEN_SECONDS) never spans one.
_PSEUDONYM_KEY = secrets.token_bytes(16)


def pseudonym(actor):
    """A person's stable-for-this-process stand-in in the recorder: 12 hex characters, not reversible."""
    return hashlib.blake2b(str(actor or "").encode(), key=_PSEUDONYM_KEY, digest_size=6).hexdigest()


NEEDS_KINDS = ("needs_request", "needs_dropped")
LOG_HOLD_MS = 250  # a write transaction holding the lock this long goes to the server log with its code site
LOG_HOLD_PER_MINUTE = 30
# A statement or write refused as locked goes to the server log with its shape, route and code site: each route and shape
# at most once in LOCKED_GAP seconds, and LOCKED_PER_MINUTE in all.
LOCKED_GAP = 10
LOCKED_PER_MINUTE = 30
MINUTE_DAYS = 2  # request minutes older than this become hours
SHORT_DAYS = 14  # requests, slow requests, process minutes
LONG_DAYS = 90  # SQL hours, database sizes, events
SQL_TOP = 100  # query shapes kept per hour; the rest are one "(other)" row
SIZES_EVERY = 86400  # minimum interval between table/index size estimates
SAMPLE_WINDOWS = 3  # runs of rows sampled per table for its record size, spread over its rowid range
SAMPLE_ROWS = 100  # rows per sampled run
BUFFER = 200_000  # samples waiting for the background thread, at most
# The tables that grow, counted each hour; with the column that dates their oldest row, read by rowid or an index.
BIG = {
    "events": "created_at",
    "messages": "created_at",
    "attempt_events": "created_at",
    "attempts": "created_at",
    "jobs": "created_at",
    "idempotency": "created_at",
    "changes": "created_at",
    "tasks": "created_at",
}
# Histogram bucket edges in milliseconds: 25% apart from 0.05 ms to about a minute. A percentile is its bucket's upper
# edge, so it reads at most a quarter high and never low.
EDGES = [0.05 * 1.25**i for i in range(64)]
# What people's browsers measure (web/src/data/vitals.ts): first-load LCP and the slowest interaction (INP) per screen
# visit, per screen template. A reading is only its metric, screen and histogram bucket in the minute it came; never
# who, which device, the URL or the element. `dropped` counts readings over a person's per-minute allowance.
WEB_METRICS = ("lcp", "inp")
# The app's screens (web/src/data/vitals.ts screenOf, from the router's route templates): `/<screen>`, or
# `/<screen>/<placeholder>` for its pages, never with an id. Older screens stay so their kept readings still name one.
WEB_SCREENS = (
    "assistant automations bot calendar call changelog chat company company-page computers credentials decide docs file "
    "finance flow getting-started learned needs-you "
    "goals growth health help home inbox integrations learnings library listening mail market meetings messaging notes "
    "overview page person recordings replay repositories roadmap rules runs seat settings skills sql strategy style-guide "
    "subscriptions tag tags task tasks team thread threads tools triggers updates usage webhooks welcome"
).split()
_PLACEHOLDERS = {"bot": ":bot", "person": ":person", "task": ":task", "thread": ":thread"}
WEB_ROUTES = frozenset(
    route for screen in WEB_SCREENS for route in ("/" + screen, f"/{screen}/{_PLACEHOLDERS.get(screen, ':sub')}")
)
WEB_TIMINGS_ROUTE = "POST /api/v2/web-timings"  # the browsers' own sends: listed apart from people's routes
WEB_MAX_MS = 60_000
WEB_PER_MINUTE = 120  # readings one person sends in a minute, at most; the rest are dropped and counted
WEB_BATCH = 20  # readings in one request, at most

_LITERAL = re.compile(r"'(?:[^']|'')*'")
_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
_LIST = re.compile(r"\(\s*\?(?:\s*,\s*\?)+\s*\)")
_SPACE = re.compile(r"\s+")


def fingerprint(sql):
    """A statement's shape: literals, numbers and lists of placeholders folded, so one query is one row."""
    text = _SPACE.sub(" ", _NUMBER.sub("N", _LITERAL.sub("'?'", str(sql)))).strip()
    return _LIST.sub("(?,…)", text)[:300]


def top_statements(statements, fingerprints=None):
    """A request's TOP_STATEMENTS costliest statement shapes, [{sql, n, ms}], literals folded as in flight_sql."""
    if not statements:
        return []
    shapes = {}
    for sql, (n, ms) in list(statements.items()):
        fp = fingerprints.get(sql) if fingerprints is not None else None
        fp = fp or fingerprint(sql)
        row = shapes.setdefault(fp, [0, 0.0])
        row[0] += n
        row[1] += ms
    ranked = sorted(shapes.items(), key=lambda kv: -kv[1][1])[:TOP_STATEMENTS]
    return [{"sql": fp, "n": n, "ms": round(ms, 1)} for fp, (n, ms) in ranked]


def quantile(hist, q):
    total = sum(hist.values())
    if not total:
        return 0
    seen, target = 0, q * total
    for i in sorted(hist):
        seen += hist[i]
        if seen >= target:
            return round(EDGES[min(i, len(EDGES) - 1)], 2)
    return 0


def _add(hist, ms):
    i = bisect.bisect_left(EDGES, ms)
    hist[i] = hist.get(i, 0) + 1


def _merge(into, hist):
    for k, v in hist.items():
        into[int(k)] = into.get(int(k), 0) + v


# Per request: SQL milliseconds, write-lock wait milliseconds, statements, {statement: [n, ms]}, {part: ms} and when it
# started (perf_counter), added to by the request's own threads. The middleware sets a fresh list; threads the request runs on copy the context, so they
# add to the same list. The statements let a slow request name where its SQL time went (TOP_STATEMENTS), and the parts a
# route names (`part`) where the rest went.
_COST = contextvars.ContextVar("tico_flight_cost", default=None)
# The request's method and ASGI scope, so a write transaction that holds the lock too long can name its route.
_ROUTE = contextvars.ContextVar("tico_flight_route", default=None)
_TOKENS = itertools.count()
ACTIVE = None  # the server's recorder, for write transactions on connections it did not open


def request_started(method=None, scope=None):
    cost = [0.0, 0.0, 0, {}, {}, time.perf_counter()]
    return cost, (_COST.set(cost), _ROUTE.set((method, scope) if scope is not None else None))


def request_finished(token):
    cost, route = token
    _COST.reset(cost)
    _ROUTE.reset(route)


@contextlib.contextmanager
def part(name):
    """Time a named part of this request's work (`walk`, `encode`) into its slow sample's `parts`; a part named twice adds
    up. Outside a recorded request it times nothing."""
    cost = _COST.get()
    if cost is None or len(cost) < 5:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        cost[4][name] = cost[4].get(name, 0.0) + (time.perf_counter() - started) * 1000


def handler_started():
    """Mark the handler's first line: the request's `before` part is the time since it reached the server, less its
    sign-in (the middleware takes that out), so a request that waited for a worker thread says so."""
    cost = _COST.get()
    if cost is not None and len(cost) > 5:
        cost[4]["before"] = (time.perf_counter() - cost[5]) * 1000


def statements_now():
    """How many statements this request has run so far, or None outside a recorded request."""
    cost = _COST.get()
    return cost[2] if cost is not None else None


def route_now():
    """`GET /api/v2/needs-you` on a request's threads, else None (a background job)."""
    return _route_now()


def _route_now():
    """`POST /api/v2/runners/performance` when called on a request's threads, else None (a background job)."""
    held = _ROUTE.get()
    if not held:
        return None
    method, scope = held
    found = scope.get("route")
    return f"{method} {getattr(found, 'path', None) or 'unmatched'}"


_PLUMBING = {"flight.py", "store.py", "contextlib.py", "threading.py"}


def _site(frames):
    """The innermost frame of this code base outside the transaction plumbing: `backend/performance.py:477 report`."""
    for f in reversed(frames):
        if (
            f.filename.startswith(ROOT)
            and "site-packages" not in f.filename
            and os.path.basename(f.filename) not in _PLUMBING
        ):
            return f"{_where(f.filename)}:{f.lineno} {f.name}"
    return None


def begin(conn, recorder=None, *, gate=None, checkout=None):
    """`BEGIN IMMEDIATE`, timed for the flight recorder: how long the write lock took to get (counted while it is still
    being waited for, so a stall can see it) and, when the returned `done` is called after COMMIT or ROLLBACK, how
    long it was held. `checkout` borrows a connection after queue admission, so waiters do not drain the read pool."""
    rec = recorder or getattr(conn, "recorder", None) or ACTIVE
    if rec is None:
        if gate is not None:
            gate.acquire()
        try:
            if checkout is not None:
                conn = checkout()
            conn.execute("BEGIN IMMEDIATE")
        except BaseException:
            if gate is not None:
                gate.release()
            raise
        return gate.release if gate is not None else _nothing
    token = next(_TOKENS)
    started = time.monotonic()
    rec.waiting[token] = started
    acquired = False
    try:
        if gate is not None:
            gate.acquire()
            acquired = True
        if checkout is not None:
            conn = checkout()
        conn.execute("BEGIN IMMEDIATE")
    except BaseException as exc:
        if acquired:
            gate.release()
        waited, locked = (time.monotonic() - started) * 1000, _is_locked(exc)
        rec.transaction(waited, 0.0, locked)
        # A timed connection's own statement has said so, unless the wait ended at the gate and it never ran.
        if locked and ((gate is not None and not acquired) or not isinstance(conn, TimedConnection)):
            _log_locked("BEGIN IMMEDIATE", exc, waited)
        raise
    finally:
        rec.waiting.pop(token, None)
    return _holding(rec, gate, token, started, _route_now())


def _holding(rec, gate, token, started, route):
    """The write lock was just got after a wait from `started`: returns what to call when it is given back."""
    held = time.monotonic()
    rec.holding[token] = (held, route, threading.get_ident())

    def done():
        rec.holding.pop(token, None)
        hold_ms = (time.monotonic() - held) * 1000
        if gate is not None:
            gate.release()
        rec.transaction((held - started) * 1000, hold_ms)
        site = _log_hold(route, hold_ms, (held - started) * 1000) if hold_ms >= LOG_HOLD_MS else None
        if hold_ms >= LONG_HOLD_MS:  # who held it: the call site is read only for a long hold
            rec.long_hold(route, site or _site(traceback.extract_stack()), hold_ms, (held - started) * 1000)

    return done


@contextlib.contextmanager
def gate_held(gate, name, recorder=None):
    """Hold the writer gate for work that is no write transaction (a WAL checkpoint), timed as `begin` times one: every
    writer waits behind it all the same. `name` stands where a request's route does."""
    rec = recorder or ACTIVE
    if rec is None:
        gate.acquire()
        try:
            yield
        finally:
            gate.release()
        return
    token = next(_TOKENS)
    started = time.monotonic()
    rec.waiting[token] = started
    try:
        gate.acquire()
    except BaseException as exc:
        waited, locked = (time.monotonic() - started) * 1000, _is_locked(exc)
        rec.transaction(waited, 0.0, locked)
        if locked:
            _log_locked(name, exc, waited)
        raise
    finally:
        rec.waiting.pop(token, None)
    done = _holding(rec, gate, token, started, name)
    try:
        yield
    finally:
        done()


def _nothing():
    pass


_logged = [0, 0]  # [minute, holds logged in it]


def _log_hold(route, hold_ms, wait_ms):
    minute = int(time.time() // 60)
    if _logged[0] != minute:
        _logged[:] = [minute, 0]
    if _logged[1] >= LOG_HOLD_PER_MINUTE:
        return None
    _logged[1] += 1
    site = _site(traceback.extract_stack())
    LOG.warning("write lock held %.0f ms (waited %.0f ms) at %s %s", hold_ms, wait_ms, site, route or "")
    return site


def _is_locked(exc):
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc)


_locked_lock = threading.Lock()
_locked_said = {}  # (route or code site, statement shape) -> [when it may be logged again, times left out since]
_locked_minute = [0, 0]  # [minute, refusals logged in it]


def _log_locked(sql, exc, ms):
    """Name who was refused: the statement's shape, never its values. SQLite's own code tells a wait that ran out
    (SQLITE_BUSY) from a refusal at once, which no busy timeout helps: a read transaction that turns to writing after
    another write (SQLITE_BUSY_SNAPSHOT), or a table in use on the same connection (SQLITE_LOCKED). The writer gate's
    own time-out has no code."""
    now = _monotonic()
    minute = int(now // 60)
    with _locked_lock:
        if _locked_minute[0] != minute:
            _locked_minute[:] = [minute, 0]
            for key in [key for key, (until, _) in _locked_said.items() if until <= now]:
                del _locked_said[key]
        if _locked_minute[1] >= LOCKED_PER_MINUTE:
            return
    route, site, shape = _route_now(), _site(traceback.extract_stack()), fingerprint(sql)
    with _locked_lock:
        if _locked_minute[1] >= LOCKED_PER_MINUTE:  # others may have reached it while the lock was free
            return
        said = _locked_said.setdefault((route or site, shape), [now, 0])
        if now < said[0]:
            said[1] += 1
            return
        left_out, said[:] = said[1], [now + LOCKED_GAP, 0]
        _locked_minute[1] += 1
    LOG.warning(
        "database is locked (%s) after %.0f ms at %s %s%s: %s",
        getattr(exc, "sqlite_errorname", None) or "writer gate",
        ms,
        site,
        route or "",
        f" ({left_out} more like it since the last)" if left_out else "",
        shape,
    )


def caller_kind(who):
    role = getattr(who, "role", "") if who is not None else ""
    return {"owner": "human", "human": "human", "bot": "bot", "runner": "runner", "service": "service"}.get(
        role, "anonymous"
    )


# The programs a User-Agent may name in the recorder, first match wins; anything else is "other". A caller writes this
# header itself, so only these names and a version made of digits and dots are kept, never its text.
_PROGRAMS = {
    "bot-desk": "bot-desk",
    "botdesk": "bot-desk",
    "tico-client": "tico",
    "tico-runner": "runner",
    "tico-hermes-agent": "hermes-agent",
    "tico-slack-connector": "slack-connector",
    "python-requests": "python",
    "python-urllib": "python",
    "python-httpx": "python",
    "node": "node",
    "axios": "node",
    "curl": "curl",
    "mozilla": "web",  # last: an app built on a browser names itself after it
}
_PRODUCT = re.compile(r"([a-z-]+)(?:/(\d{1,5}(?:\.\d{1,5}){0,3})(?![\w.]))?")


def client_of(who, agent=""):
    """The program behind a request and its version, from the User-Agent it sent: "web", "tico/0.2.1" (the `tico`
    command), "runner/0.2.1", "bot-desk", "other", or "" when it sent none. "token:" goes before it for a personal API
    token and "assistant:" for the Assistant acting for a person. Never the token's label, which a person wrote."""
    sent = dict(_PRODUCT.findall(agent.lower()))
    known = next((name for name in _PROGRAMS if name in sent), None)
    program = _PROGRAMS[known] if known else "other" if agent else ""
    if program == "tico" and getattr(who, "role", "") == "runner":  # both send Tico-Client
        program = "runner"
    if known and sent[known] and program != "web":  # every browser says Mozilla/5.0
        program += "/" + sent[known]
    if getattr(who, "via_token", False):
        return "token:" + program
    return "assistant:" + program if getattr(who, "via", "") == "assistant" else program


def _pct(values, q):
    if not values:
        return 0
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 1)


class Timing:
    """Where a request's time goes (is it the backend or the frontend?), in memory since the start: per route, the last
    300 requests' sign-in time (it waits for a worker thread) and whole answer time on the server; how late the event
    loop wakes (a blocked loop delays every request); and how many requests are in flight. Numbers only: no paths with
    ids, no bodies, no people. `GET /api/v2/operations/timing` reads it, every answer carries `Server-Timing`, and with
    the recorder on each request and loop wake is also handed to it, which keeps the history."""

    def __init__(self, keep=300):
        self.lock = threading.Lock()
        self.routes = collections.defaultdict(lambda: collections.deque(maxlen=keep))
        self.lag = collections.deque(maxlen=keep)
        self.inflight = self.peak = 0
        self.since = time.time()
        self.recorder = None

    def begin(self):
        with self.lock:
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)

    def end(self, route, auth_ms, total_ms, caller="anonymous", status=200, nbytes=0, actor="", cost=None, client=""):
        with self.lock:
            self.inflight -= 1
            self.routes[route].append((auth_ms, total_ms))
        if self.recorder is not None:
            self.recorder.request(route, caller, status, total_ms, nbytes, actor, cost, client)

    def summary(self):
        with self.lock:
            rows = []
            for route, samples in self.routes.items():
                auth = [a for a, _ in samples]
                total = [t for _, t in samples]
                rows.append(
                    {
                        "route": route,
                        "n": len(samples),
                        "auth_p50": _pct(auth, 0.5),
                        "auth_p95": _pct(auth, 0.95),
                        "p50": _pct(total, 0.5),
                        "p95": _pct(total, 0.95),
                        "max": round(max(total), 1),
                    }
                )
            lag = list(self.lag)
            return {
                "since": self.since,
                "inflight": self.inflight,
                "peak_inflight": self.peak,
                "loop_lag_p50": _pct(lag, 0.5),
                "loop_lag_p95": _pct(lag, 0.95),
                "loop_lag_max": round(max(lag), 1) if lag else 0,
                "routes": sorted(rows, key=lambda r: -r["p95"] * r["n"]),
            }


def watch(timing, every=0.5):
    """The lag probe's loop (backend/loops.py): how late the event loop wakes from a short rest, anything blocking it
    shows here. It rests first, then records that rest's lag, on the event loop itself, never a thread; the stop ends a
    rest at once. A failure ends it, as before. As it ends, the recorder stops calling the loop stalled."""
    from . import loops

    late = [0.0]

    async def rest(stop, seconds):
        started = time.perf_counter()
        stopped = await loops.rest(stop, seconds)
        late[0] = (time.perf_counter() - started - seconds) * 1000
        return stopped

    def record():
        timing.lag.append(late[0])
        if timing.recorder is not None:
            timing.recorder.tick(late[0])

    def finish():
        if timing.recorder is not None:
            timing.recorder.beat = None  # a probe that stopped is not a stalled loop

    return loops.Periodic(
        "timing", record, every=every, wait_first=True, rest=rest, catches=(), on_loop=True, finish=finish
    )


def install_middleware(app, recorder):
    app.add_middleware(RequestTiming, recorder=recorder)


class RequestTiming:
    """Pure ASGI middleware: each HTTP request's time, from its arrival until its answer starts (a stream's or a
    download's body is not the request running), in the answer's Server-Timing header and the app's `timing`, with its
    SQL time and write-lock wait from `recorder` (None: the flight recorder is off). Anything but HTTP passes untouched."""

    def __init__(self, app, *, recorder):
        self.app = app
        self.recorder = recorder

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        timing = request.app.state.timing
        started = time.perf_counter()
        request.state.auth_ms = 0.0
        timing.begin()
        # This request's SQL time and write-lock wait, added to by the threads it runs on.
        cost, cost_token = request_started(request.method, scope) if self.recorder is not None else (None, None)
        recorded = False

        def record(headers, status):
            nonlocal recorded
            recorded = True
            found = scope.get("route")
            # Refused before its route was found: over its client's budget (backend/fair_share.py), or for another reason.
            refused = "rate-limited" if status == 429 else "unmatched"
            none = refused if request.url.path.startswith("/api") else "static"
            key = f"{request.method} {getattr(found, 'path', None) or none}"
            # The recorder's caller kind, status and size; a raised error counts as a 500.
            who = getattr(request.state, "identity", None)
            size = headers.get("content-length") if headers is not None else None
            # Screen long-polls wait for new pixels; retain SQL/lock/processing time, exclude only deliberate sleeps.
            active_ms = max(0, (time.perf_counter() - started) * 1000 - getattr(request.state, "idle_wait_ms", 0))
            if cost is not None and cost[4]:  # a route that names its parts: the sign-in is one of them
                parts = cost[4]
                parts["auth"] = request.state.auth_ms
                if "before" in parts:
                    parts["before"] = max(0.0, parts["before"] - request.state.auth_ms)
            timing.end(
                key,
                request.state.auth_ms,
                active_ms,
                caller_kind(who),
                status,
                int(size) if size and size.isdigit() else 0,
                getattr(who, "actor", "") or "",
                cost,
                client_of(who, request.headers.get("user-agent", "")) if status >= 400 or active_ms >= SLOW_MS else "",
            )

        async def timed(message):
            if message["type"] == "http.response.start" and not recorded:
                total = (time.perf_counter() - started) * 1000
                extra = getattr(request.state, "server_timing", "")
                headers = MutableHeaders(scope=message)
                headers["Server-Timing"] = (
                    f"auth;dur={request.state.auth_ms:.1f}, app;dur={total:.1f}"
                    + (f", sql;dur={cost[0]:.1f}, wait;dur={cost[1]:.1f}" if cost is not None else "")
                    + (", " + extra if extra else "")
                )
                record(headers, message["status"])
                # The request is recorded: what a stream's body runs after this is no longer its cost or its route.
                _COST.set(None)
                _ROUTE.set(None)
            await send(message)

        try:
            await self.app(scope, receive, timed)
        finally:
            if not recorded:
                record(None, 500)
            if cost_token is not None:
                request_finished(cost_token)


# The request timings' route, added right after the app's route class is set (backend/app.py).
timing_router = api_routing.router()


@timing_router.get("/api/v2/operations/timing")
def request_timings(request: Request):
    """Where requests spend their time (`Timing`): the owner, or Agent Ops."""
    who = request.state.identity
    if who.role != "owner" and who.actor != "bot:botops":
        raise Problem("forbidden", "Request timings are for the owner and Agent Ops", 403)
    return request.app.state.timing.summary()


class Recorder:
    """In-memory collection. The request and SQL paths only append; `drain` (the background thread) does the rest."""

    def __init__(self):
        self.samples = collections.deque(maxlen=BUFFER)
        self.lock = threading.Lock()
        self.fingerprints = {}
        self._reset()
        self.sql = {}  # hour -> fingerprint -> [n, total, max, hist]
        self.beat = None  # monotonic time the event loop last woke
        self.loop_thread = None
        self.cpu = (time.monotonic(), time.process_time())
        self.dropped = 0
        self.waiting = {}  # write-lock waits still going: token -> monotonic start
        self.holding = {}  # write locks held now: token -> (monotonic start, route, thread id)
        self.wait_total = 0.0  # write-lock wait finished since the start, ms
        self.slow_file = []  # slow requests not yet in the file
        self._drainer = None  # the thread that drains `samples` (start_drain)
        self._drain_halt = None

    def _reset(self):
        self.requests = {}  # (route, caller) -> [n, errors, bytes, total, max, hist, bytes_max, sql, wait]
        self.errors = {}  # (route, caller, client, status) -> answers of 400 and over
        self.slow = []
        self.wait_sum = 0.0
        self.lag = {}
        self.lag_max = 0.0
        self.queries = 0
        self.sql_ms = 0.0
        self.txns = 0
        self.wait_max = self.hold_max = 0.0
        self.hold = {}
        self.locked = 0
        self.long_holds = []
        self.events = []  # (ts, kind, detail) raised by requests (`note`), written to flight_events
        self.events_dropped = 0
        self.needs = []  # (arrived, detail) of a person's requests to NEEDS_ROUTES, written as `needs_request` events
        self.needs_dropped = {}  # arrival minute -> requests past NEEDS_PER_MINUTE, written as `needs_dropped` there
        self.web = {}  # (metric, route) -> hist
        self.web_dropped = 0

    # The hot paths: one append each, safe from any thread. A full buffer (the background thread is not keeping up)
    # discards the oldest sample; `dropped` counts them, approximately, so the gap shows in the minute's row.
    def request(self, route, caller, status, ms, nbytes=0, actor="", cost=None, client=""):
        if len(self.samples) >= BUFFER:
            self.dropped += 1
        sql_ms, wait_ms, queries = cost[:3] if cost else (0.0, 0.0, 0)
        statements = cost[3] if cost is not None and len(cost) > 3 else None
        parts = cost[4] if cost is not None and len(cost) > 4 else None
        self.samples.append(
            ("r", route, caller, status, ms, nbytes, actor, sql_ms, wait_ms, queries, statements, client, parts)
        )
        if caller == "human" and route in NEEDS_ROUTES:
            if len(self.samples) >= BUFFER:
                self.dropped += 1
            built = parts.get("needs_build") if parts else None
            self.samples.append(("n", time.time() - ms / 1000, route, actor, queries, ms, built))

    def query(self, sql, ms, locked=False):
        if len(self.samples) >= BUFFER:
            self.dropped += 1
        self.samples.append(("q", sql, ms, locked))
        cost = _COST.get()
        if cost is not None:
            cost[0] += ms
            cost[2] += 1
            if len(cost) > 3:
                seen = cost[3].get(sql)
                if seen is not None:
                    seen[0] += 1
                    seen[1] += ms
                elif len(cost[3]) < STATEMENT_KEYS:
                    cost[3][sql] = [1, ms]

    def transaction(self, wait_ms, hold_ms, locked=False):
        if len(self.samples) >= BUFFER:
            self.dropped += 1
        self.samples.append(("t", wait_ms, hold_ms, locked))
        self.wait_total += wait_ms
        cost = _COST.get()
        if cost is not None:
            cost[1] += wait_ms

    def web_timing(self, metric, route, ms):
        """One reading from a person's browser, already checked (`install`, POST /api/v2/web-timings)."""
        if len(self.samples) >= BUFFER:
            self.dropped += 1
        self.samples.append(("w", metric, route, ms))

    def web_drop(self, n=1):
        self.samples.append(("wd", n))

    def long_hold(self, route, site, hold_ms, wait_ms):
        """A write transaction that held the lock for LONG_HOLD_MS or more, from the thread that held it."""
        self.samples.append(("h", int(time.time()), route, site, hold_ms, wait_ms))

    def event(self, kind, detail):
        """Something a request saw that a reading of the recorder needs later (`note`): one append."""
        self.samples.append(("e", int(time.time()), kind, detail))

    def tick(self, lag_ms):
        """The event loop woke `lag_ms` late (`watch`)."""
        self.beat = time.monotonic()
        if self.loop_thread is None:
            self.loop_thread = threading.get_ident()
        if len(self.samples) >= BUFFER:
            self.dropped += 1
        self.samples.append(("l", lag_ms))

    def drain(self, now=None):
        if not self.samples:
            return
        hour = int((now or time.time()) // 3600 * 3600)
        edges, fingerprints, find = EDGES, self.fingerprints, bisect.bisect_left
        with self.lock:
            shapes = None  # this hour's shapes, once a query sample lands in it (an empty hour is not kept)
            while True:
                try:
                    s = self.samples.popleft()
                except IndexError:
                    return
                kind = s[0]
                if kind == "q":
                    _, sql, ms, locked = s
                    if shapes is None:
                        shapes = self.sql.setdefault(hour, {})
                    fp = fingerprints.get(sql)
                    if fp is None:
                        if len(fingerprints) > 5000:
                            fingerprints.clear()
                        fp = fingerprints[sql] = fingerprint(sql)
                    row = shapes.get(fp)
                    if row is None:
                        row = shapes[fp] = [0, 0.0, 0.0, {}]
                    row[0] += 1
                    row[1] += ms
                    if ms > row[2]:
                        row[2] = ms
                    hist = row[3]
                    i = find(edges, ms)
                    hist[i] = hist.get(i, 0) + 1
                    self.queries += 1
                    self.sql_ms += ms
                    if locked:
                        self.locked += 1
                elif kind == "r":
                    _, route, caller, status, ms, nbytes, actor, sql_ms, wait_ms, queries, statements, client, parts = s
                    row = self.requests.get((route, caller))
                    if row is None:
                        row = self.requests[(route, caller)] = [0, 0, 0, 0.0, 0.0, {}, 0, 0.0, 0.0]
                    row[0] += 1
                    row[1] += status >= 500
                    row[2] += nbytes or 0
                    row[3] += ms
                    row[4] = max(row[4], ms)
                    _add(row[5], ms)
                    row[6] = max(row[6], nbytes or 0)
                    row[7] += sql_ms
                    row[8] += wait_ms
                    if status >= 400:
                        error = (route, caller, client, status)
                        if error not in self.errors and len(self.errors) >= ERROR_KEYS:
                            error = ("(other)", "", "", 0)
                        self.errors[error] = self.errors.get(error, 0) + 1
                    if ms >= SLOW_MS and len(self.slow) < SLOW_PER_MINUTE:
                        top = top_statements(statements, fingerprints)
                        parts = {k: round(v, 1) for k, v in parts.items()} if parts else None
                        slow = (
                            int(time.time()),
                            route,
                            caller,
                            actor,
                            round(ms, 1),
                            nbytes or 0,
                            status,
                            round(sql_ms, 1),
                            round(wait_ms, 1),
                            queries,
                            json.dumps(top, separators=(",", ":")) if top else None,
                            json.dumps(parts, separators=(",", ":")) if parts else None,
                        )
                        self.slow.append(slow)
                        self.slow_file.append(
                            {
                                "kind": "slow",
                                "route": route,
                                "caller": caller,
                                "actor": actor,
                                **({"client": client} if client else {}),
                                "ms": slow[4],
                                "bytes": slow[5],
                                "status": status,
                                "sql_ms": round(sql_ms, 1),
                                "wait_ms": round(wait_ms, 1),
                                "queries": queries,
                                **({"top": top} if top else {}),
                                **({"parts": parts} if parts else {}),
                            }
                        )
                elif kind == "t":
                    _, wait, hold, locked = s
                    self.txns += 1
                    self.wait_sum += wait
                    self.wait_max = max(self.wait_max, wait)
                    self.hold_max = max(self.hold_max, hold)
                    _add(self.hold, hold)
                    self.locked += bool(locked)
                elif kind == "h":
                    _, ts, route, site, hold, wait = s
                    if len(self.long_holds) < LONG_HOLD_PER_MINUTE:
                        self.long_holds.append(
                            {
                                "ts": ts,
                                "route": route,
                                "site": site,
                                "hold_s": round(hold / 1000, 1),
                                "wait_s": round(wait / 1000, 1),
                            }
                        )
                elif kind == "e":
                    if len(self.events) < EVENTS_PER_MINUTE:
                        self.events.append(s[1:])
                    else:
                        self.events_dropped += 1
                elif kind == "n":
                    _, arrived, route, actor, queries, ms, built = s
                    if len(self.needs) < NEEDS_PER_MINUTE:
                        detail = {
                            "arrived": round(arrived, 3),
                            "person": pseudonym(actor),
                            "route": route,
                            "statements": queries,
                            "ms": round(ms, 1),
                            "build_ms": round(built, 1) if built is not None else None,
                        }
                        self.needs.append((int(arrived), "needs_request", detail))
                    else:
                        at = int(arrived) // 60 * 60
                        self.needs_dropped[at] = self.needs_dropped.get(at, 0) + 1
                elif kind == "l":
                    _add(self.lag, s[1])
                    self.lag_max = max(self.lag_max, s[1])
                elif kind == "w":
                    _, metric, route, ms = s
                    _add(self.web.setdefault((metric, route), {}), ms)
                elif kind == "wd":
                    self.web_dropped += s[1]

    def start_drain(self, every=TICK):
        """Drains `samples` on a thread of its own, every `every` seconds, so nothing that waits on the database (a
        flush, a stall's record, the hourly size pass) can leave the buffer to fill and drop samples. Idempotent."""
        if self._drainer is not None:
            return
        halt = self._drain_halt = threading.Event()

        def loop():
            while not halt.wait(every):
                try:
                    self.drain()
                except Exception as exc:
                    LOG.warning("Flight recorder drain failed: %s", type(exc).__name__)

        self._drainer = background.start("tico-flight-drain", loop)

    def stop_drain(self):
        if self._drainer is None:
            return
        self._drain_halt.set()
        self._drainer.join(timeout=5)
        self._drainer = None

    def pop_slow(self):
        with self.lock:
            out, self.slow_file = self.slow_file, []
        return out

    def open_holds(self, now=None):
        """Write locks held LONG_HOLD_MS or more and still held, each with its route and where its thread is now."""
        now = time.monotonic() if now is None else now
        frames = None
        out = []
        for since, route, ident in list(self.holding.values()):
            if (now - since) * 1000 < LONG_HOLD_MS:
                continue
            frames = sys._current_frames() if frames is None else frames
            frame = frames.get(ident)
            out.append(
                {
                    "ts": int(time.time()),
                    "route": route,
                    "open": True,
                    "hold_s": round(now - since, 1),
                    "site": _site(traceback.extract_stack(frame)) if frame is not None else None,
                }
            )
        return out[:LONG_HOLD_PER_MINUTE]

    def take(self, minute):
        """The minute's rows, and the SQL hours, ready to write; the minute's counters start again."""
        self.drain()  # everything recorded so far is in this minute, drained or not
        with self.lock:
            requests, slow, lag, lag_max = self.requests, self.slow, self.lag, self.lag_max
            web, web_dropped = self.web, self.web_dropped
            long_holds = self.long_holds + self.open_holds()
            events = (
                self.events
                + ([(minute, "events_dropped", {"n": self.events_dropped})] if self.events_dropped else [])
                + self.needs
                + [(at, "needs_dropped", {"n": n}) for at, n in sorted(self.needs_dropped.items())]
                + (
                    [(minute, "error_answers", {"rows": [[*k, n] for k, n in self.errors.items()]})]
                    if self.errors
                    else []
                )
            )
            totals = (self.queries, self.sql_ms, self.txns, self.wait_max, self.hold_max, self.hold, self.locked)
            wait_sum = self.wait_sum
            self._reset()
            dropped, self.dropped = self.dropped, 0
            sql = {
                hour: {fp: [r[0], r[1], r[2], dict(r[3])] for fp, r in shapes.items()}
                for hour, shapes in self.sql.items()
                if shapes
            }
            current = max(self.sql) if self.sql else None
            self.sql = {current: self.sql[current]} if current is not None else {}
        mono, cpu = time.monotonic(), time.process_time()
        then = self.cpu
        self.cpu = (mono, cpu)
        process = process_stats()
        queries, sql_ms, txns, wait_max, hold_max, hold, locked = totals
        rows = [
            (
                minute,
                60,
                route,
                caller,
                r[0],
                r[1],
                r[2],
                round(r[3], 1),
                quantile(r[5], 0.5),
                quantile(r[5], 0.95),
                round(r[4], 1),
                json.dumps(r[5], separators=(",", ":")),
            )
            for (route, caller), r in requests.items()
        ]
        proc = (
            minute,
            round(100 * (cpu - then[1]) / max(mono - then[0], 1e-6), 1),
            process["rss"],
            process["threads"],
            process["fds"],
            process["sockets"],
            quantile(lag, 0.95),
            round(lag_max, 1),
            sum(r[0] for r in requests.values()),
            queries,
            round(sql_ms, 1),
            txns,
            round(wait_max, 1),
            round(hold_max, 1),
            quantile(hold, 0.95),
            locked,
            dropped,
        )
        # The file's copy (backend/flight_file.py): the same numbers, with each route's largest answer, SQL time and
        # write-lock wait, and the minute's total lock wait.
        names = (
            "ts",
            "cpu",
            "rss",
            "threads",
            "fds",
            "sockets",
            "lag_p95",
            "lag_max",
            "requests",
            "queries",
            "sql_ms",
            "txns",
            "wait_max",
            "hold_max",
            "hold_p95",
            "locked",
            "dropped",
        )
        minute_record = {"kind": "minute", **dict(zip(names, proc, strict=True)), "wait_ms": round(wait_sum, 1)}
        routes_record = {
            "kind": "routes",
            "ts": minute,
            "span": 60,
            "routes": [
                {
                    "route": route,
                    "caller": caller,
                    "n": r[0],
                    "errors": r[1],
                    "bytes": r[2],
                    "bytes_max": r[6],
                    "total_ms": round(r[3], 1),
                    "p50": quantile(r[5], 0.5),
                    "p95": quantile(r[5], 0.95),
                    "max_ms": round(r[4], 1),
                    "sql_ms": round(r[7], 1),
                    "wait_ms": round(r[8], 1),
                }
                for (route, caller), r in requests.items()
            ],
        }
        sql_rows = []
        for hour, shapes in sql.items():
            ranked = sorted(shapes.items(), key=lambda kv: -kv[1][1])
            other = [0, 0.0, 0.0, {}]
            for _, (n, total, peak, hist) in ranked[SQL_TOP:]:
                other[0] += n
                other[1] += total
                other[2] = max(other[2], peak)
                _merge(other[3], hist)
            kept = ranked[:SQL_TOP] + ([("(other)", other)] if other[0] else [])
            sql_rows += [
                (
                    hour,
                    fp,
                    n,
                    round(total, 1),
                    quantile(hist, 0.95),
                    round(peak, 2),
                    json.dumps(hist, separators=(",", ":")),
                )
                for fp, (n, total, peak, hist) in kept
            ]
        holds = [{"kind": "long_hold", **h} for h in long_holds]
        web_rows = [
            (minute, 60, metric, route, sum(hist.values()), json.dumps(hist, separators=(",", ":")))
            for (metric, route), hist in web.items()
        ]
        if web_dropped:
            web_rows.append((minute, 60, "dropped", "", web_dropped, "{}"))
        return {
            "requests": rows,
            "web": web_rows,
            "slow": slow,
            "process": proc,
            "sql": sql_rows,
            "long_holds": long_holds,
            "events": events,
            "file": ([minute_record, routes_record] if requests else [minute_record]) + holds,
        }


def write(c, taken):
    c.executemany("INSERT OR REPLACE INTO flight_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", taken["requests"])
    c.executemany(
        "INSERT INTO flight_slow(created_at,route,caller,actor,ms,bytes,status,sql_ms,wait_ms,queries,top,parts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        taken["slow"],
    )
    c.execute("INSERT OR REPLACE INTO flight_process VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", taken["process"])
    c.executemany("INSERT OR REPLACE INTO flight_sql VALUES(?,?,?,?,?,?,?)", taken["sql"])
    c.executemany("INSERT OR REPLACE INTO flight_web VALUES(?,?,?,?,?,?)", taken.get("web") or [])
    for hold in taken.get("long_holds") or []:
        _event(c, "long_hold", {k: v for k, v in hold.items() if k != "ts"}, hold["ts"])
    for ts, kind, detail in taken.get("events") or []:
        _event(c, kind, detail, ts)


def process_stats():
    from .flight_file import rss_now

    out = {"rss": rss_now(), "threads": threading.active_count(), "fds": None, "sockets": None}
    try:
        fds = os.listdir("/proc/self/fd")
        out["fds"] = len(fds)
        sockets = 0
        for fd in fds:
            try:
                sockets += os.readlink("/proc/self/fd/" + fd).startswith("socket:")
            except OSError:
                pass
        out["sockets"] = sockets
    except OSError:
        try:
            out["fds"] = len(os.listdir("/dev/fd"))  # macOS: open files only, no socket count
        except OSError:
            pass
    return out


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IDLE = {
    ("threading.py", "wait"),
    ("queue.py", "get"),
    ("selectors.py", "select"),
    ("thread.py", "_worker"),
    ("threading.py", "_wait_for_tstate_lock"),
}


def _where(filename):
    if filename.startswith(ROOT):
        return os.path.relpath(filename, ROOT)
    parts = filename.replace("\\", "/").split("/")
    if "site-packages" in parts:
        return "/".join(parts[parts.index("site-packages") + 1 :])
    return "/".join(parts[-2:])


def stacks(loop_thread=None, depth=14, limit=24):
    """Every thread's innermost frames as `file:line function`: where each one is, never its values. Idle pool threads
    are counted, not listed."""
    names = {t.ident: t.name for t in threading.enumerate()}
    me = threading.get_ident()
    out, idle = [], 0
    for ident, frame in sys._current_frames().items():
        if ident == me:
            continue
        frames = traceback.extract_stack(frame)[-depth:]
        inner = frames[-1] if frames else None
        loop = ident == loop_thread
        if not loop and inner and (os.path.basename(inner.filename), inner.name) in IDLE:
            idle += 1
            continue
        out.append(
            {
                "thread": names.get(ident, str(ident)),
                "loop": loop,
                "stack": [f"{_where(f.filename)}:{f.lineno} {f.name}" for f in frames],
            }
        )
    out.sort(key=lambda t: not t["loop"])
    return {"busy": out[:limit], "idle": idle}


_clock = time.perf_counter


class TimedCursor(sqlite3.Cursor):
    """A statement's cursor that adds the time spent fetching its rows to the statement's one sample, recorded when the
    rows run out, at `fetchall`, or when the cursor is dropped. Iteration is timed row by row, never the caller's work
    between rows."""

    recorder = None
    _sql = None
    _ms = 0.0

    def _record(self):
        sql = self._sql
        if sql is not None:
            self._sql = None
            self.recorder.query(sql, self._ms)

    def fetchone(self):
        started = _clock()
        row = super().fetchone()
        self._ms += (_clock() - started) * 1000
        if row is None:
            self._record()
        return row

    def fetchall(self):
        started = _clock()
        rows = super().fetchall()
        self._ms += (_clock() - started) * 1000
        self._record()
        return rows

    def fetchmany(self, size=None):
        started = _clock()
        rows = super().fetchmany() if size is None else super().fetchmany(size)
        self._ms += (_clock() - started) * 1000
        if len(rows) < (self.arraysize if size is None else size):
            self._record()
        return rows

    def __iter__(self):
        return self._rows()

    def _rows(self):
        # Rows are stepped in small batches so the clock is read per batch, not per row.
        fetch = sqlite3.Cursor.fetchmany
        while True:
            started = _clock()
            rows = fetch(self, 32)
            self._ms += (_clock() - started) * 1000
            if not rows:
                self._record()
                return
            yield from rows

    def __del__(self):
        if self._sql is not None:
            self._record()


class TimedConnection(sqlite3.Connection):
    """A Store connection whose statements are timed, rows fetched included, for the flight recorder."""

    recorder = None
    cursor_class = TimedCursor

    def execute(self, sql, parameters=()):
        cursor = self.cursor(self.cursor_class)
        started = _clock()
        try:
            cursor.execute(sql, parameters)
        except sqlite3.OperationalError as exc:
            ms, locked = (_clock() - started) * 1000, _is_locked(exc)
            self.recorder.query(sql, ms, locked)
            if locked:
                _log_locked(sql, exc, ms)
            raise
        except Exception:
            self.recorder.query(sql, (_clock() - started) * 1000)
            raise
        cursor._ms = (_clock() - started) * 1000
        cursor._sql = sql
        return cursor

    def executemany(self, sql, parameters):
        started = _clock()
        try:
            return super().executemany(sql, parameters)
        finally:
            self.recorder.query(sql, (_clock() - started) * 1000)


def connection_class(recorder):
    cursor = type("RecordedCursor", (TimedCursor,), {"recorder": recorder})
    return type("RecordedConnection", (TimedConnection,), {"recorder": recorder, "cursor_class": cursor})


# ---------------------------------------------------------------------------- what this server is

SECRET = re.compile(r"secret|token|password|key|dsn|credential|arn|identities|email|url|issuer|audience|owner", re.I)


def config_fingerprint(settings):
    """Per non-secret setting a short hash (so two starts show which changed), and one hash of them all. Fields kept out
    of repr, and any whose name could hold a secret or an address, are left out entirely: no value is ever recorded."""
    import dataclasses

    fields = {}
    for f in dataclasses.fields(settings):
        if not f.repr or SECRET.search(f.name):
            continue
        fields[f.name] = hashlib.sha256(repr(getattr(settings, f.name, None)).encode()).hexdigest()[:10]
    whole = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:16]
    return whole, fields


def dependency_hash():
    try:
        from importlib import metadata

        pins = sorted(f"{d.metadata['Name']}=={d.version}" for d in metadata.distributions() if d.metadata["Name"])
    except Exception:
        return ""
    return hashlib.sha256("\n".join(pins).encode()).hexdigest()[:16]


def code_state(root=ROOT):
    """`modified` when the code differs from what the image was built with (files copied over a release image), `match`
    when it is the same, None when the image recorded no hash (a source checkout, or an image from before the hash)."""
    try:
        with open(os.path.join(root, "release-manifest.json")) as manifest:
            expected = json.load(manifest).get("code")
    except (OSError, ValueError, AttributeError):
        return None
    if not expected:
        return None
    from .code_hash import digest

    return "match" if digest(root) == expected else "modified"


def provenance(settings, version, root=ROOT):
    """Whether this image runs the code it was built with, from the commit its release tag names on GitHub. `modified`
    is code changed after the build (files copied over a release image); `mismatch` an image built elsewhere and
    labelled as a release; `unverified` a release label with no commit to check."""
    from . import releases

    if code_state(root) == "modified":
        return "modified"
    if not releases.parse(version) or settings.rehearsal or not releases.Checker.enabled():
        return "unknown"
    if not settings.release_commit or not settings.release_repo:
        return "unverified"
    try:
        with releases._client(timeout=5) as http:
            reply = http.get(
                f"https://api.github.com/repos/{settings.release_repo}/commits/v{version}",
                headers={"Accept": "application/vnd.github.sha"},
            )
        if reply.status_code != 200:
            return "unknown"
        published = reply.text.strip()
    except Exception:
        return "unknown"
    return "match" if published == settings.release_commit else "mismatch"


def start_event(settings, check=True):
    from . import releases

    version = releases.version()
    whole, fields = config_fingerprint(settings)
    return {
        "version": version,
        "commit": settings.release_commit,
        "repository": settings.release_repo,
        "python": sys.version.split()[0],
        "gil": getattr(sys, "_is_gil_enabled", lambda: True)(),  # Python 3.12 always has the GIL
        "sqlite": sqlite3.sqlite_version,
        "dependencies": dependency_hash(),
        "config": whole,
        "config_fields": fields,
        "provenance": provenance(settings, version) if check else "unknown",
    }


def _event(c, kind, detail, now=None):
    c.execute(
        "INSERT INTO flight_events(created_at,kind,detail) VALUES(?,?,?)",
        (int(now or time.time()), kind, json.dumps(detail, separators=(",", ":"))),
    )


def _update_start_event(c, at, detail):
    c.execute(
        "UPDATE flight_events SET detail=? WHERE rowid="
        "(SELECT rowid FROM flight_events WHERE kind='start' AND created_at=? ORDER BY rowid DESC LIMIT 1)",
        (json.dumps(detail, separators=(",", ":")), int(at)),
    )


def note(conn, kind, detail):
    """Record an event from inside a request, read or write, without writing there: the recorder keeps it and the
    minute's write puts it in flight_events. Nothing happens with the recorder off."""
    rec = getattr(conn, "recorder", None) or ACTIVE
    if rec is not None:
        rec.event(kind, detail)


# ---------------------------------------------------------------------------- its own database file
# The recorder's tables live in `<hub stem>.flight.db` beside the server's database (hub.sqlite -> hub.flight.db), not
# in it: telemetry written every minute no longer takes the server's one write lock, grows its file or its backups.
# The file is disposable. Its schema is SCHEMA_VERSION in `PRAGMA user_version`, never a hub migration: another version
# drops and remakes the seven tables, and a file SQLite cannot read is replaced. Backups, the dev copy and Litestream
# copy the server's database only, so they never carry it. Readers that hold the server's connection (Health,
# invariants, maintenance) pass it to the helpers below, which open this file themselves: a missing or unreadable file
# reads as empty, never as an error.

SUFFIX = ".flight.db"
SCHEMA_VERSION = 1
TABLES = ("flight_events", "flight_requests", "flight_process", "flight_db", "flight_slow", "flight_sql", "flight_web")
SCHEMA = (
    "CREATE TABLE flight_requests(created_at INTEGER NOT NULL, span INTEGER NOT NULL, route TEXT NOT NULL, "
    "caller TEXT NOT NULL, n INTEGER NOT NULL, errors INTEGER NOT NULL, bytes INTEGER NOT NULL, total_ms REAL NOT NULL, "
    "p50 REAL, p95 REAL, max_ms REAL, hist TEXT, PRIMARY KEY(created_at, span, route, caller)) WITHOUT ROWID",
    "CREATE TABLE flight_slow(id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL, route TEXT, caller TEXT, actor TEXT, "
    "ms REAL, bytes INTEGER, status INTEGER, sql_ms REAL, wait_ms REAL, queries INTEGER, top TEXT, parts TEXT)",
    "CREATE TABLE flight_process(created_at INTEGER PRIMARY KEY, cpu REAL, rss INTEGER, threads INTEGER, fds INTEGER, "
    "sockets INTEGER, lag_p95 REAL, lag_max REAL, requests INTEGER, queries INTEGER, sql_ms REAL, txns INTEGER, "
    "wait_max REAL, hold_max REAL, hold_p95 REAL, locked INTEGER, dropped INTEGER)",
    "CREATE TABLE flight_sql(created_at INTEGER NOT NULL, fingerprint TEXT NOT NULL, n INTEGER NOT NULL, "
    "total_ms REAL NOT NULL, p95 REAL, max_ms REAL, hist TEXT, PRIMARY KEY(created_at, fingerprint)) WITHOUT ROWID",
    "CREATE TABLE flight_db(created_at INTEGER PRIMARY KEY, bytes INTEGER, wal_bytes INTEGER, free_bytes INTEGER, "
    "detail TEXT)",
    "CREATE TABLE flight_events(id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL, kind TEXT NOT NULL, "
    "detail TEXT NOT NULL)",
    "CREATE INDEX flight_events_kind ON flight_events(kind, created_at)",
    "CREATE TABLE flight_web(created_at INTEGER NOT NULL, span INTEGER NOT NULL, metric TEXT NOT NULL, "
    "route TEXT NOT NULL, n INTEGER NOT NULL, hist TEXT NOT NULL, PRIMARY KEY(created_at, span, metric, route)) "
    "WITHOUT ROWID",
)
# A new file takes the server database's recorder rows from these last seconds (what the release comparison
# reads, or most of it), two days of the hourly size samples (Health's 24-hour growth), and every start.
SEED_SECONDS = 6 * 3600
SEED_LONGER = {"flight_db": 2 * 86400}
SEED_BATCH = 1000
WAL_LIMIT = 64 * 1024 * 1024  # bytes the -wal file is cut back to after a checkpoint
# One schema check, reset, replacement or seed at a time in this process; re-entrant, as `_ensure` replaces a file.
_LOCK = threading.RLock()
_READY: set = set()  # flight files this process has brought to SCHEMA_VERSION


class FlightConnection(sqlite3.Connection):
    """A connection to a flight database: the readers below use it as it is. Any other connection is taken as the
    server database's, and they open the flight database beside it. `file` is (device, inode, change time) of the file `connect`
    opened: a repair removes only that file, never a new one another connection made meanwhile."""

    file: tuple[int, int, int] | None = None


def _identity(target):
    try:
        st = os.stat(target)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_ctime_ns)  # an inode number is reused at once; with its change time it is not


def path(db_path):
    """The flight database beside the server's database `db_path` (hub.sqlite -> hub.flight.db), symlinks resolved so
    the writers and a reader holding SQLite's own path for the file (`PRAGMA database_list`) name the same one. Never
    `db_path` itself (company.flight.db -> company.flight.flight.db). None for an in-memory or unnamed database."""
    text = str(db_path or "")
    if text in ("", ":memory:") or text.startswith("file::memory:") or "mode=memory" in text:
        return None
    hub = Path(text).resolve()
    return hub.with_name(hub.stem + SUFFIX)


def _secure(target):
    """Owner-only, the file and its -wal and -shm: SQLite makes those with the file's own mode, this keeps it so."""
    for name in (str(target), f"{target}-wal", f"{target}-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.chmod(name, 0o600)


def _replace(target, file=None):
    """Remove a flight database SQLite cannot read, with its -wal and -shm, so the next write makes a new one. Under
    `_LOCK`, after the caller closed its own connection to it: no `_ensure` in this process makes a file meanwhile.
    With `file` (the caller connection's `file`), only while the path still holds that file: when another connection
    already replaced it, the new file and its rows stay. A file that cannot be removed stays, logged: the next
    `connect` finds it damaged again and fails that write."""
    with _LOCK:
        if file is not None and _identity(target) != file:
            return
        _READY.discard(str(target))
        for name in (str(target), f"{target}-wal", f"{target}-shm"):
            try:
                os.remove(name)
            except FileNotFoundError:
                pass
            except OSError as exc:
                LOG.warning("Flight database %s not removed: %s", Path(name).name, type(exc).__name__)


def _damaged(exc):
    """A file SQLite cannot read as a database (not a lock, a constraint or a missing table): it is replaced."""
    return type(exc) is sqlite3.DatabaseError


def _schema(target, timeout=30.0):
    """Bring `target` to SCHEMA_VERSION in one write transaction: another version, or the right one with any of the
    seven tables gone, drops them all and makes them again. Waits at most `timeout` seconds for the file's lock.
    Raises sqlite3.DatabaseError when the file is not a readable database."""
    c = sqlite3.connect(f"{target.as_uri()}?mode=rw", uri=True, timeout=timeout, isolation_level=None)
    try:
        hubdb.wal_mode(c, wait=timeout)
        c.execute("BEGIN IMMEDIATE")
        try:
            have = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if c.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION or not set(TABLES) <= have:
                for table in TABLES:
                    c.execute(f"DROP TABLE IF EXISTS {table}")
                for statement in SCHEMA:
                    c.execute(statement)
                c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    finally:
        c.close()


def _create(target):
    """Make the empty file owner-only. False when another process made it first (that one seeds it)."""
    try:
        os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    except FileExistsError:
        return False
    return True


def _ensure(target, hub_path=None, timeout=30.0):
    """Make `target` if it is missing (owner-only), bring its schema to SCHEMA_VERSION, replace it when it is not a
    database, and seed a new one from the server's database (`_seed`). Once per file per process, under `_LOCK`."""
    key = str(target)
    if key in _READY and target.exists():
        return
    with _LOCK:
        if key in _READY and target.exists():
            return
        fresh = not target.exists() and _create(target)
        try:
            _schema(target, timeout)
        except sqlite3.DatabaseError as exc:
            if not _damaged(exc):
                raise
            LOG.warning("Flight database %s unreadable (%s): starting a new one", target.name, exc)
            _replace(target)
            fresh = _create(target)
            _schema(target, timeout)
        _secure(target)
        if fresh and hub_path is not None:
            _seed(target, hub_path, timeout=timeout)
        _READY.add(key)


def _seed(target, hub_path, now=None, timeout=30.0):
    """A new flight database starts with the server database's recorder rows from the last SEED_SECONDS (SEED_LONGER
    for the size samples), and every start event, read once from the tables the recorder used before it had its own
    file. The release comparison (`speed`) then still has the hours before the update, and Health its starts. Nothing
    when the server's database has no such tables; a failure leaves the new file empty (the comparison reads an empty
    baseline) and is logged."""
    now = int(now or _now())
    if not os.path.exists(hub_path):
        return {}
    copied = {}
    hub = out = None
    try:
        hub = hubdb.leave_wal_for_litestream(
            sqlite3.connect(f"{Path(hub_path).resolve().as_uri()}?mode=rw", uri=True, timeout=1)
        )
        hub.execute("PRAGMA query_only=1")
        out = sqlite3.connect(f"{target.as_uri()}?mode=rw", uri=True, timeout=timeout, isolation_level=None)
        present = {r[0] for r in hub.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        out.execute("BEGIN IMMEDIATE")
        for table in TABLES:
            if table not in present:
                continue
            columns = [r[1] for r in out.execute(f"PRAGMA table_info({table})")]
            have = {r[1] for r in hub.execute(f"PRAGMA table_info({table})")}
            columns = [col for col in columns if col in have]
            where = "created_at>=? OR kind='start'" if table == "flight_events" else "created_at>=?"
            since = now - SEED_LONGER.get(table, SEED_SECONDS)
            rows = hub.execute(f"SELECT {','.join(columns)} FROM {table} WHERE {where}", (since,))
            insert = f"INSERT OR IGNORE INTO {table}({','.join(columns)}) VALUES({','.join('?' * len(columns))})"
            while batch := rows.fetchmany(SEED_BATCH):
                out.executemany(insert, batch)
                copied[table] = copied.get(table, 0) + len(batch)
        if copied:
            _event(out, "seeded", {"from": Path(hub_path).name, "since": now - SEED_SECONDS, "rows": copied})
        out.execute("COMMIT")
    except sqlite3.Error as exc:
        if out is not None and out.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                out.execute("ROLLBACK")
        LOG.warning("Flight database seed failed, starting empty: %s", type(exc).__name__)
        copied = {}
    finally:
        for c in (out, hub):
            if c is not None:
                c.close()
    return copied


def connect(db_path, timeout=DB_WAIT):
    """A connection of its own (autocommit, rows by name) to the flight database beside the server's database
    `db_path`, made and brought to SCHEMA_VERSION first. It never makes the file itself (`mode=rw`), so a file
    replaced meanwhile is an error here, not a new file without tables. sqlite3.OperationalError for an in-memory
    database; OSError when the folder cannot take the file."""
    target = path(db_path)
    if target is None:
        raise sqlite3.OperationalError("an in-memory database has no flight database beside it")
    _ensure(target, Path(str(db_path)), timeout)
    c = sqlite3.connect(
        f"{target.as_uri()}?mode=rw", uri=True, timeout=timeout, isolation_level=None, factory=FlightConnection
    )
    try:
        c.file = _identity(target)
        c.row_factory = sqlite3.Row
        c.execute(f"PRAGMA journal_size_limit={WAL_LIMIT}")
    except BaseException:
        c.close()
        raise
    return c


@contextlib.contextmanager
def tables(store, write=False):
    """A connection to the recorder's tables for a caller that opens its own (`record_event`, `size_db`, `sweep`,
    tests): the flight database beside the store's. A write is one transaction, committed when the block ends. A file
    SQLite cannot read is replaced once this connection is closed."""
    c = connect(store.settings.db_path, timeout=30)
    damaged = False
    try:
        if not write:
            yield c
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")
    except sqlite3.DatabaseError as exc:
        damaged = _damaged(exc)
        raise
    finally:
        c.close()
        if damaged:
            _replace(path(store.settings.db_path), c.file)


def record_event(store, kind, detail, now=None):
    with tables(store, write=True) as c:
        _event(c, kind, detail, now)


def _main_file(c):
    for row in c.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return row[2] or ""
    return ""


@contextlib.contextmanager
def _reading(c):
    """(connection, state) for a reader holding `c`: `c` itself when it is a FlightConnection, else a short read-only
    connection of its own to the flight database beside the server database `c` holds. state is "ok", "missing" (no
    file: an in-memory database, a server that has not written its first minute) or "unreadable" (it is there and
    cannot be opened), with None for the connection."""
    if isinstance(c, FlightConnection):
        yield c, "ok"
        return
    target = path(_main_file(c))
    if target is None or not target.exists():
        yield None, "missing"
        return
    f = None
    try:
        f = sqlite3.connect(f"{target.as_uri()}?mode=rw", uri=True, timeout=1, factory=FlightConnection)
        f.row_factory = sqlite3.Row
        f.execute("PRAGMA query_only=1")
        f.execute("PRAGMA schema_version").fetchone()  # reads the header: a file that is not a database fails here
    except sqlite3.Error as exc:
        LOG.warning("Flight database unreadable: %s", type(exc).__name__)
        if f is not None:
            f.close()
        yield None, "unreadable"
        return
    try:
        yield f, "ok"
    finally:
        f.close()


@contextlib.contextmanager
def reading(c):
    """The flight database for a reader holding the server database's connection `c` (or a FlightConnection), or None
    when it is missing or cannot be opened: a reader then answers empty."""
    with _reading(c) as (f, _):
        yield f


def state(c):
    """'ok', 'missing' (no flight database yet) or 'unreadable', for a reader holding the server's connection `c`."""
    with _reading(c) as (f, found):
        if f is None:
            return found
        try:
            for table in TABLES:  # every one: a file missing any of them is not what the readers can trust
                f.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
        except sqlite3.DatabaseError:
            return "unreadable"
    return "ok"


def _read(c, empty, query):
    """`query(flight connection)`, or `empty` when the flight database is missing or cannot be read."""
    with reading(c) as f:
        if f is None:
            return empty
        try:
            return query(f)
        except (sqlite3.DatabaseError, ValueError) as exc:
            LOG.warning("Flight database read failed: %s", type(exc).__name__)
            return empty


def _loads(text, default=None):
    """A stored JSON value of `default`'s shape ({} when None), or `default` for a row whose text is not JSON or holds
    another shape (a list where an object belongs): one bad row never fails a read or a sweep."""
    empty = {} if default is None else default
    try:
        value = json.loads(text or "null")
    except ValueError:
        return empty
    return value if isinstance(value, type(empty)) else empty


def _blank():
    """An in-memory database holding the recorder's empty tables: what a reader reads when the file is not there."""
    c = sqlite3.connect(":memory:", factory=FlightConnection)
    c.row_factory = sqlite3.Row
    for statement in SCHEMA:
        c.execute(statement)
    return c


def _last_start(f):
    row = f.execute(
        "SELECT created_at,detail FROM flight_events WHERE kind='start' ORDER BY created_at DESC,id DESC LIMIT 1"
    ).fetchone()
    return {"at": row[0], **_loads(row[1])} if row else None


def last_start(c):
    """The newest start event ({at, version, commit, ...}), or None: none kept, or no flight database to read."""
    return _read(c, None, _last_start)


# ---------------------------------------------------------------------------- reads for Health and invariants
# Health (backend/health.py, backend/maintenance_health.py) and the invariant sweep (backend/invariants.py) read the
# recorder's tables only through these, on the server database's connection they hold; each opens the flight database
# beside it (`reading`) and reads empty when it cannot, so where the tables live is this module's business.


def start_times(c):
    """Every kept start event's time, as epoch seconds."""
    return _read(
        c, [], lambda f: [row[0] for row in f.execute("SELECT created_at FROM flight_events WHERE kind='start'")]
    )


def long_hold_count(c, since):
    """Write-lock holds of LONG_HOLD_MS or more logged since `since` (epoch seconds)."""
    return _read(
        c,
        0,
        lambda f: f.execute(
            "SELECT count(*) FROM flight_events WHERE kind='long_hold' AND created_at>=?", (since,)
        ).fetchone()[0],
    )


def long_hold_sites(c, since, limit):
    """Those holds per route and code site, most first: rows of route, site, n and worst (the longest, in seconds)."""
    return _read(
        c,
        [],
        lambda f: f.execute(
            "SELECT json_extract(detail,'$.route') AS route, json_extract(detail,'$.site') AS site, "
            "count(*) AS n, max(json_extract(detail,'$.hold_s')) AS worst FROM flight_events "
            "WHERE kind='long_hold' AND created_at>=? GROUP BY route, site ORDER BY n DESC LIMIT ?",
            (since, limit),
        ).fetchall(),
    )


def route_totals(c, since, routes):
    """Requests and 5xx answers per route in `routes` from one-minute rows since `since`, every caller summed: rows of
    route, n and errors."""
    marks = ",".join("?" * len(routes))
    return _read(
        c,
        [],
        lambda f: f.execute(
            f"SELECT route, sum(n) AS n, sum(errors) AS errors FROM flight_requests "
            f"WHERE span=60 AND created_at>=? AND route IN ({marks}) GROUP BY route",
            (since, *routes),
        ).fetchall(),
    )


def route_minutes(c, since, routes):
    """The one-minute rows (route, hist) of `routes` since `since`; None when there is no flight database to read."""
    marks = ",".join("?" * len(routes))
    return _read(
        c,
        None,
        lambda f: f.execute(
            f"SELECT route,hist FROM flight_requests WHERE created_at>=? AND span=60 AND route IN ({marks})",
            (since, *routes),
        ).fetchall(),
    )


def drop_totals(c, since):
    """Samples the recorder dropped and requests it kept, summed over the process minutes since `since`: one row of
    dropped and requests, 0 when there are none."""
    return _read(
        c,
        {"dropped": 0, "requests": 0},
        lambda f: f.execute(
            "SELECT coalesce(sum(dropped),0) AS dropped, coalesce(sum(requests),0) AS requests "
            "FROM flight_process WHERE created_at>=?",
            (since,),
        ).fetchone(),
    )


def worst_drop_minutes(c, since, limit):
    """The process minutes since `since` that dropped samples, most dropped first: rows of created_at and dropped."""
    return _read(
        c,
        [],
        lambda f: f.execute(
            "SELECT created_at, dropped FROM flight_process WHERE created_at>=? AND dropped>0 "
            "ORDER BY dropped DESC LIMIT ?",
            (since, limit),
        ).fetchall(),
    )


# ---------------------------------------------------------------------------- the database itself


def _is_virtual(sql):
    words = str(sql or "").upper().split()
    return words[:3] == ["CREATE", "VIRTUAL", "TABLE"]


def _segments(low, high):
    """Non-empty inclusive `[s_i, hi]` rowid segments partitioning `[low, high + 1)` into at most SAMPLE_WINDOWS
    slices (skipping empty slices when `high == low` or `high - low + 1 < SAMPLE_WINDOWS`)."""
    span = high - low + 1
    out = []
    for i in range(SAMPLE_WINDOWS):
        s_i = low + (span * i) // SAMPLE_WINDOWS
        s_next = low + (span * (i + 1)) // SAMPLE_WINDOWS
        if s_next > s_i:
            out.append((s_i, s_next - 1))
    return out


def _segment_count(c, q, seg_rows, hi):
    """Estimated row count inside one `[s_i, hi]` segment: exact when `< SAMPLE_ROWS`, else scaled by local density."""
    n = len(seg_rows)
    if n == 0:
        return 0
    if n < SAMPLE_ROWS:
        return n
    first = seg_rows[0][0]
    sample_end = seg_rows[-1][0]
    last_row = c.execute(f"SELECT rowid FROM {q} WHERE rowid <= ? ORDER BY rowid DESC LIMIT 1", (hi,)).fetchone()
    last = max(sample_end, last_row[0]) if last_row is not None else sample_end
    return min(last - first + 1, max(SAMPLE_ROWS, round(SAMPLE_ROWS * (last - first + 1) / (sample_end - first + 1))))


def _stat1_rows(c, table):
    """`table`'s row count when ANALYZE last read it, or None. A partial index's statistic counts only its own rows, so
    it is passed over; a WITHOUT ROWID table's primary key is kept under the table's own name."""
    try:
        row = c.execute(
            "SELECT stat FROM sqlite_stat1 WHERE tbl=? "
            "AND (idx IS NULL OR idx NOT IN (SELECT name FROM pragma_index_list(?) WHERE partial)) LIMIT 1",
            (table, table),
        ).fetchone()
        return int(str(row[0]).split()[0]) if row else None
    except (sqlite3.OperationalError, ValueError, IndexError):  # never analysed, or not a count
        return None


def _exact_or_stat1_rows(c, table, q):
    """Rows of a table whose rowids cannot be sampled: 0 when it is empty now, else its statistics' count, and only
    without one `count(*)`, which reads every page (28 s on a large read_deps)."""
    if c.execute(f"SELECT 1 FROM {q} LIMIT 1").fetchone() is None:
        return 0
    return _stat1_rows(c, table) or c.execute(f"SELECT count(*) FROM {q}").fetchone()[0]


def _rows(c, table):
    """Estimated row count of `table` from per-segment density over SAMPLE_WINDOWS rowid slices: exact when a segment
    holds fewer than SAMPLE_ROWS rows, and bounded on large tables without scanning every page (which held a read
    snapshot that kept the WAL from resetting). A table without rowids: `_exact_or_stat1_rows`."""
    q = _quote(table)
    try:
        # One aggregate per SELECT: SQLite answers min() or max() from the b-tree's end only when it is alone.
        low, high = c.execute(f"SELECT (SELECT min(rowid) FROM {q}), (SELECT max(rowid) FROM {q})").fetchone()
    except sqlite3.OperationalError:
        return _exact_or_stat1_rows(c, table, q)
    if high is None:
        return 0
    total = 0
    for s_i, hi in _segments(low, high):
        seg_rows = c.execute(
            f"SELECT rowid FROM {q} WHERE rowid >= ? AND rowid <= ? ORDER BY rowid LIMIT ?",
            (s_i, hi, SAMPLE_ROWS),
        ).fetchall()
        total += _segment_count(c, q, seg_rows, hi)
    return total


def db_stats(store, sizes=True):
    """The database's size and the detail `size_db` keeps. Every read is its own short snapshot, so none holds a read
    open for minutes, which stopped WAL checkpoints. Object sizes are estimated from sampled rows (`_object_sizes`); no
    page is walked, where dbstat walked every page of the file once a day."""
    path = str(store.settings.db_path)
    size = os.path.getsize(path) if os.path.exists(path) else 0
    wal = os.path.getsize(path + "-wal") if os.path.exists(path + "-wal") else 0
    detail = {"objects": None, "rows": {}, "oldest": {}}
    with store.read() as c:
        page_size = c.execute("PRAGMA page_size").fetchone()[0]
        free = c.execute("PRAGMA freelist_count").fetchone()[0] * page_size
        objects = c.execute(
            "SELECT name, type, tbl_name, sql FROM sqlite_master WHERE type IN ('table','index')"
        ).fetchall()
    present = {name for name, kind, _, _ in objects if kind == "table"}
    if sizes:
        detail["objects"] = _object_sizes(store, page_size, objects)
    for table, column in BIG.items():
        if table not in present:
            continue
        with store.read() as c:
            detail["rows"][table] = _rows(c, table)
            if column:
                row = c.execute(f"SELECT {column} FROM {table} ORDER BY rowid LIMIT 1").fetchone()
                detail["oldest"][table] = row[0] if row else None
    return size, wal, free, detail


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _sample(c, table, *, exact=False, where=()):
    """`(rows, {column: average bytes}, shares)` for `table`: `rows` from per-segment density over SAMPLE_WINDOWS runs
    of SAMPLE_ROWS rows spread over its rowid range (or `_exact_or_stat1_rows` for WITHOUT ROWID and virtual-table
    `_data` shadow tables, whose rowids are sparse 64-bit block IDs). `shares`: for each SQL condition in `where` (a
    partial index's WHERE), the share of the sampled rows that meet it, 1.0 for one SQLite cannot evaluate. Only the
    values' lengths are read, never sent anywhere."""
    try:
        return _sample_once(c, table, exact, where)
    except sqlite3.OperationalError:
        if not where:
            raise
        rows, averages, _ = _sample_once(c, table, exact, ())
        return rows, averages, [1.0] * len(where)


def _sample_once(c, table, exact, where):
    q = _quote(table)
    cols = [r[1] for r in c.execute(f"PRAGMA table_info({q})")]
    exprs = ", ".join(
        [f"coalesce(length(CAST({_quote(col)} AS BLOB)), 0)" for col in cols]
        + [f"CASE WHEN ({cond}) THEN 1 ELSE 0 END" for cond in where]
    )
    sample = []
    if exact:
        rows = _exact_or_stat1_rows(c, table, q)
        if rows and exprs:
            sample = c.execute(f"SELECT {exprs} FROM {q} LIMIT ?", (SAMPLE_ROWS * SAMPLE_WINDOWS,)).fetchall()
    else:
        try:
            low, high = c.execute(f"SELECT (SELECT min(rowid) FROM {q}), (SELECT max(rowid) FROM {q})").fetchone()
        except sqlite3.OperationalError:  # a table without rowids: sample its first rows
            rows = _exact_or_stat1_rows(c, table, q)
            if rows and exprs:
                sample = c.execute(f"SELECT {exprs} FROM {q} LIMIT ?", (SAMPLE_ROWS * SAMPLE_WINDOWS,)).fetchall()
        else:
            if high is None:
                rows = 0
            else:
                rows = 0
                select = f"rowid, {exprs}" if exprs else "rowid"
                for s_i, hi in _segments(low, high):
                    seg_rows = c.execute(
                        f"SELECT {select} FROM {q} WHERE rowid >= ? AND rowid <= ? ORDER BY rowid LIMIT ?",
                        (s_i, hi, SAMPLE_ROWS),
                    ).fetchall()
                    rows += _segment_count(c, q, seg_rows, hi)
                    if exprs and seg_rows:
                        sample.extend(r[1:] for r in seg_rows)
    averages = {col: sum(r[i] for r in sample) / len(sample) if sample else 0.0 for i, col in enumerate(cols)}
    shares = [sum(r[len(cols) + i] for r in sample) / len(sample) if sample else 0.0 for i in range(len(where))]
    return rows, averages, shares


# The WHERE of a partial index's CREATE INDEX: what follows the column list.
_PARTIAL = re.compile(r"\)\s*WHERE\b(.+)\Z", re.IGNORECASE | re.DOTALL)


def _object_sizes(store, page_size, objects):
    """Estimated bytes of the 40 largest tables and indexes, `{name: bytes}`. A table is its rows times its record size
    (the column averages from `_sample`, plus a few header bytes per row). An index is its table's rows times its
    columns' averages and a rowid, 8 bytes for an expression; a partial index counts only the share of the sampled rows
    its WHERE keeps (none sampled: one page), where counting every row put a 16 KB index at 1.7 GB.
    Virtual tables are skipped (their shadow tables hold the bytes), and `<vt>_data` shadow tables use
    `_exact_or_stat1_rows` so 64-bit FTS block IDs never inflate row counts. Every object is at least one page, as a
    b-tree always is. Each table and its indexes are one short read."""
    sizes = {}
    virtual_tables = {obj[0] for obj in objects if obj[1] == "table" and _is_virtual(obj[3] if len(obj) > 3 else "")}
    exact_tables = {f"{vt}_data" for vt in virtual_tables}
    tables = [("sqlite_schema", "table", "sqlite_schema", "")] + [
        obj for obj in objects if obj[1] == "table" and obj[0] not in virtual_tables
    ]
    for obj in tables:
        name = obj[0]
        indexes = [idx for idx in objects if idx[1] == "index" and idx[2] == name]
        partial = {idx[0]: m.group(1).strip() for idx in indexes if (m := _PARTIAL.search(str(idx[3] or "")))}
        with store.read() as c:
            rows, averages, shares = _sample(c, name, exact=name in exact_tables, where=tuple(partial.values()))
            share = dict(zip(partial, shares, strict=True))
            sizes[name] = rows * (len(averages) + 3 + sum(averages.values()))
            for idx in indexes:
                index = idx[0]
                columns = [r[2] for r in c.execute(f"PRAGMA index_info({_quote(index)})")]
                sizes[index] = rows * share.get(index, 1.0) * (5 + sum(averages.get(col, 8) for col in columns))
    sizes = {name: max(page_size, round(size)) for name, size in sizes.items()}
    return dict(sorted(sizes.items(), key=lambda kv: -kv[1])[:40])


# ---------------------------------------------------------------------------- retention


def sweep(store, now=None):
    """Request minutes older than two days become hours; old rows go. Each step is its own short transaction on the
    flight database, and its WAL is checkpointed and cut back after (no Litestream reads this file's WAL)."""
    now = int(now or time.time())
    cutoff = now - MINUTE_DAYS * 86400
    while True:
        with tables(store, write=True) as c:
            row = c.execute(
                "SELECT min(created_at) FROM flight_requests WHERE span=60 AND created_at<?", (cutoff,)
            ).fetchone()
            if row[0] is None:
                break
            hour = row[0] // 3600 * 3600
            end = min(hour + 3600, cutoff)
            merged = {}
            for r in c.execute(
                "SELECT route,caller,n,errors,bytes,total_ms,max_ms,hist FROM flight_requests "
                "WHERE span=60 AND created_at>=? AND created_at<?",
                (hour, end),
            ):
                m = merged.setdefault((r[0], r[1]), [0, 0, 0, 0.0, 0.0, {}])
                m[0] += r[2]
                m[1] += r[3]
                m[2] += r[4]
                m[3] += r[5]
                m[4] = max(m[4], r[6] or 0)
                _merge(m[5], _loads(r[7]))
            for (route, caller), m in merged.items():
                old = c.execute(
                    "SELECT n,errors,bytes,total_ms,max_ms,hist FROM flight_requests WHERE created_at=? AND span=3600 "
                    "AND route=? AND caller=?",
                    (hour, route, caller),
                ).fetchone()
                if old:  # the hour's earlier part, rolled up by an earlier sweep
                    m[0] += old[0]
                    m[1] += old[1]
                    m[2] += old[2]
                    m[3] += old[3]
                    m[4] = max(m[4], old[4] or 0)
                    _merge(m[5], _loads(old[5]))
                c.execute(
                    "INSERT OR REPLACE INTO flight_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        hour,
                        3600,
                        route,
                        caller,
                        m[0],
                        m[1],
                        m[2],
                        round(m[3], 1),
                        quantile(m[5], 0.5),
                        quantile(m[5], 0.95),
                        m[4],
                        json.dumps(m[5], separators=(",", ":")),
                    ),
                )
            c.execute("DELETE FROM flight_requests WHERE span=60 AND created_at>=? AND created_at<?", (hour, end))
    _sweep_web(store, cutoff)
    short, long = now - SHORT_DAYS * 86400, now - LONG_DAYS * 86400
    with tables(store, write=True) as c:
        c.execute("DELETE FROM flight_requests WHERE created_at<?", (short,))
        c.execute("DELETE FROM flight_web WHERE created_at<?", (short,))
        c.execute(
            "DELETE FROM flight_slow WHERE created_at<? OR id<=(SELECT max(id) FROM flight_slow)-?", (short, SLOW_KEEP)
        )
        c.execute("DELETE FROM flight_process WHERE created_at<?", (short,))
        c.execute("DELETE FROM flight_sql WHERE created_at<?", (long,))
        c.execute("DELETE FROM flight_db WHERE created_at<?", (long,))
        c.execute("DELETE FROM flight_events WHERE created_at<? AND kind<>'start'", (long,))
        c.execute(
            "DELETE FROM flight_events WHERE created_at<? AND kind IN ('needs_request','needs_dropped','error_answers')",
            (short,),
        )
        c.execute(
            "DELETE FROM flight_events WHERE kind='start' AND id NOT IN "
            "(SELECT id FROM flight_events WHERE kind='start' ORDER BY id DESC LIMIT 500)"
        )
    with tables(store) as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _sweep_web(store, cutoff):
    """Browser timing minutes older than `cutoff` become hours, an hour per transaction, as request minutes do."""
    while True:
        with tables(store, write=True) as c:
            row = c.execute(
                "SELECT min(created_at) FROM flight_web WHERE span=60 AND created_at<?", (cutoff,)
            ).fetchone()
            if row[0] is None:
                return
            hour = row[0] // 3600 * 3600
            end = min(hour + 3600, cutoff)
            merged = {}
            for r in c.execute(
                "SELECT metric,route,n,hist FROM flight_web WHERE (span=60 AND created_at>=? AND created_at<?) "
                "OR (span=3600 AND created_at=?)",
                (hour, end, hour),
            ):
                m = merged.setdefault((r[0], r[1]), [0, {}])
                m[0] += r[2]
                _merge(m[1], _loads(r[3]))
            c.executemany(
                "INSERT OR REPLACE INTO flight_web VALUES(?,?,?,?,?,?)",
                [
                    (hour, 3600, metric, route, n, json.dumps(hist, separators=(",", ":")))
                    for (metric, route), (n, hist) in merged.items()
                ],
            )
            c.execute("DELETE FROM flight_web WHERE span=60 AND created_at>=? AND created_at<?", (hour, end))


# ---------------------------------------------------------------------------- the background thread


PROVENANCE_DELAY_S = 60  # defer cold-disk code hashing and GitHub provenance check past minute 0


class Flight(threading.Thread):
    """Drains the samples, watches for stalls, writes once a minute and sizes the database each hour. Everything goes to
    the flight file first (backend/flight_file.py, its own thread, never waiting); the tables after, each write waiting
    at most DB_WAIT for the write lock, so a held lock costs the Health page a minute, not the recorder its watch."""

    def __init__(
        self, recorder, store, settings, folder=None, stall_s=STALL_S, stack_gap=STACK_GAP, tick=TICK, db_wait=DB_WAIT
    ):
        super().__init__(name="tico-flight", daemon=True)
        from . import flight_file

        self.recorder, self.store, self.settings = recorder, store, settings
        self.halt = threading.Event()
        self.db_every = 3600
        self.db_next = time.time() + 120  # not on the busy first minutes after a start
        self.provenance_next: float | None = None
        self._start_at: int | None = None
        self._start_event: dict | None = None
        self.folder = folder if folder is not None else flight_file.directory(settings.db_path)
        self.file = flight_file.Writer(self.folder)
        self.usage = flight_file.Usage()
        self.stall_s, self.stack_gap, self.tick_s, self.db_wait = stall_s, stack_gap, tick, db_wait
        self.open_stall = None
        self.last_stacks = float("-inf")
        self._last_usage = float("-inf")
        self.stalls = 0
        self.db_failed = 0
        self.pending = []  # table writes the lock kept out, oldest first: (minute or None, work)
        self.lost = []  # minutes whose rows went before a write got through, for the next `recorder_gap`

    def run(self):
        from . import releases

        self.file.start()
        self.recorder.start_drain(DRAIN_TICK if self.tick_s >= TICK else self.tick_s)
        self.file.put(
            {
                "kind": "start",
                "pid": os.getpid(),
                "version": releases.version(),
                "commit": self.settings.release_commit,
                "python": sys.version.split()[0],
                "sqlite": sqlite3.sqlite_version,
                "platform": sys.platform,
            }
        )
        self.record_start()
        minute = int(time.time() // 60 * 60)
        while not self.halt.wait(self.tick_s):
            try:
                self.step()
                now = time.time()
                if now >= minute + 60:
                    self.flush(minute)
                    minute = int(now // 60 * 60)
                if self.provenance_next is not None and now >= self.provenance_next:
                    self.record_provenance()
                if now >= self.db_next:
                    self.size_db(now)
            except Exception as exc:
                LOG.warning("Flight recorder pass failed: %s", type(exc).__name__)
        self.recorder.stop_drain()
        with contextlib.suppress(Exception):
            self.recorder.drain()
            self.flush(minute)
        self.file.close()

    def record_start(self, *, check: bool = False):
        try:
            # Capture the start timestamp before start_event() so cold-disk hashing never skews `start.at`.
            at = _now()
            event = start_event(self.settings, check=check)
            self.write_db(lambda c: _event(c, "start", event, at))
            if not check:
                self._start_at = int(at)
                self._start_event = dict(event)
                self.provenance_next = _now() + PROVENANCE_DELAY_S
        except Exception as exc:
            LOG.warning("Flight recorder start event failed: %s", type(exc).__name__)

    def record_provenance(self):
        self.provenance_next = None
        if self._start_at is None or self._start_event is None:
            return
        try:
            version = self._start_event.get("version")
            if not version:
                return
            state = provenance(self.settings, version)
            if state == self._start_event.get("provenance"):
                return
            updated = {**self._start_event, "provenance": state}
            self._start_event = updated
            at = self._start_at
            self.write_db(lambda c: _update_start_event(c, at, updated))
        except Exception as exc:  # noqa: BLE001 - a provenance check failure must not stop the flight recorder
            LOG.warning("Flight recorder provenance check failed: %s", type(exc).__name__)

    def step(self):
        now = _monotonic()
        beat = self.recorder.beat
        stalling = self.open_stall is not None or (beat is not None and now - beat >= self.stall_s + 0.5)
        if not self.usage.ring or stalling or now - self._last_usage >= USAGE_TICK:
            self.usage.sample(self.recorder.wait_total)
            self._last_usage = now
        for record in self.recorder.pop_slow():
            self.file.put(record)
        return self.watch(now=now)

    def watch(self, now=None):
        """A stall is the event loop not waking for `stall_s` past its half-second sleep. Each one is a `stall` record
        (with every thread's stack at most every `stack_gap` seconds) and, once the loop wakes, a `stall_end` with the
        whole window's class. Returns the `stall` record when one starts."""
        from .flight_file import classify

        rec = self.recorder
        beat = rec.beat
        now = time.monotonic() if now is None else now
        if self.open_stall is not None and beat != self.open_stall["beat"]:
            opened, self.open_stall = self.open_stall, None
            if beat is not None:
                usage = self.usage.window(opened["beat"], list(rec.waiting.values()), now=beat)
                if usage:
                    self.file.put(
                        {
                            "kind": "stall_end",
                            "id": opened["id"],
                            "seconds": round(beat - opened["beat"], 1),
                            "class": classify(usage),
                            "usage": usage,
                        }
                    )
        if beat is None or self.open_stall is not None or now - beat < self.stall_s + 0.5:
            return None
        self.stalls += 1
        usage = self.usage.window(beat, list(rec.waiting.values()), now) or {}
        record = {
            "kind": "stall",
            "id": f"{os.getpid()}-{self.stalls}",
            "seconds": round(now - beat, 1),
            "class": classify(usage) if usage else "unknown",
            "usage": usage,
        }
        if now - self.last_stacks >= self.stack_gap:
            self.last_stacks = now
            record["threads"] = stacks(rec.loop_thread)
        self.file.put(record)
        self.open_stall = {"beat": beat, "id": record["id"]}
        loop = next((t for t in (record.get("threads") or {}).get("busy", []) if t["loop"]), None)
        LOG.warning(
            "Event loop stalled %.1fs (%s); loop thread at: %s",
            record["seconds"],
            record["class"],
            " < ".join(reversed(loop["stack"][-6:])) if loop else "unknown",
        )
        if "threads" in record:
            detail = {
                "stalled_s": record["seconds"],
                "class": record["class"],
                "usage": usage,
                "threads": record["threads"],
            }
            at = _now()
            self.write_db(lambda c: _event(c, "stall", detail, at))
        return record

    def write_db(self, work, minute=None):
        """One short write transaction on a connection of the recorder's own to the flight database (`connect`),
        waiting at most `db_wait` for its lock, that also writes whatever an earlier busy lock kept out, oldest first.
        False (and counted in the next minute's `db_failed`) when it could not: the work waits for the next try, up to
        PENDING_MAX of them, and a minute that goes unwritten is named in a `recorder_gap` event, so the tables never
        lose a minute silently. A file that is not a database is replaced, and the work waits for the new one."""
        self.pending.append((minute, work))
        try:
            c = connect(self.settings.db_path, timeout=self.db_wait)
        except (sqlite3.Error, OSError) as exc:  # a folder that cannot take the file counts as a failed write too
            self.db_failed += 1
            self._trim()
            LOG.warning("Flight database not opened (%d waiting): %s", len(self.pending), type(exc).__name__)
            return False
        failing, damaged = None, False
        try:
            c.execute("BEGIN IMMEDIATE")
            try:
                for index, (_, queued) in enumerate(self.pending):
                    failing = index
                    queued(c)
                failing = None
                if self.lost:
                    _event(c, "recorder_gap", {"minutes": self.lost[-PENDING_MAX:], "count": len(self.lost)})
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
            self.pending, self.lost = [], []
            return True
        except Exception as exc:
            self.db_failed += 1
            busy = isinstance(exc, sqlite3.OperationalError) and any(w in str(exc) for w in ("locked", "busy"))
            if _damaged(exc):  # the file, not the work: a new one takes the same work at the next try
                damaged, failing = True, None
            elif isinstance(exc, sqlite3.OperationalError) and "no such table: flight_" in str(exc):
                # A table gone from a file this process had checked: the next connect checks it again and remakes
                # the tables, and the work waits for that.
                _READY.discard(str(path(self.settings.db_path)))
                failing = None
            if not busy and failing is not None:
                # Not the lock: that work would fail every time, so it goes now (named) rather than block the rest.
                gone, _ = self.pending.pop(failing)
                if gone is not None:
                    self.lost.append(gone)
            self._trim()
            LOG.warning("Flight recorder table write deferred (%d waiting): %s", len(self.pending), type(exc).__name__)
            return False
        finally:
            c.close()
            if damaged:  # replaced only once this connection to it is closed, and only if it is still that file
                _replace(path(self.settings.db_path), c.file)

    def _trim(self):
        while len(self.pending) > PENDING_MAX:
            gone, _ = self.pending.pop(0)
            if gone is not None:
                self.lost.append(gone)

    def flush(self, minute):
        taken = self.recorder.take(minute)
        for record in taken["file"]:
            if record["kind"] == "minute":
                record.update(file_dropped=self.file.dropped, db_failed=self.db_failed, db_pending=len(self.pending))
            self.file.put(record)
        for hold in taken["long_holds"]:
            LOG.warning(
                "Write lock held %.1fs%s by %s at %s",
                hold["hold_s"],
                " (still held)" if hold.get("open") else "",
                hold["route"] or "a background job",
                hold["site"] or "an unknown site",
            )
        self.write_db(lambda c: write(c, taken), minute)

    def size_db(self, now):
        started = time.monotonic()
        self.db_next = now + self.db_every
        with tables(self.store) as c:
            latest = latest_db_sample(c)
        previous = _loads(latest["detail"]) if latest else {}
        # The original scan timestamp travels with each hourly sample, including across recorder restarts.
        objects_at = previous.get("objects_at", latest["created_at"] if latest else None)
        scan = objects_at is None or now - objects_at >= SIZES_EVERY
        size, wal, free, detail = db_stats(self.store, sizes=scan)
        detail["objects_at"] = int(now) if scan else objects_at
        if not scan:
            detail["objects"] = previous.get("objects")
        took = time.monotonic() - started
        detail["seconds"] = round(took, 2)
        row = (int(now // 3600 * 3600), size, wal, free, json.dumps(detail, separators=(",", ":")))
        self.write_db(lambda c: c.execute("INSERT OR REPLACE INTO flight_db VALUES(?,?,?,?,?)", row))

    def stop(self):
        self.halt.set()
        self.join(timeout=5)


# ---------------------------------------------------------------------------- reading it back

SECTIONS = ("requests", "slow", "process", "sql", "db", "events", "web", "needs")
# `all` leaves out `needs`: it adds up a week of request rows, so it is read only when asked for by name.
ALL_SECTIONS = tuple(s for s in SECTIONS if s != "needs")
CALLERS = ("human", "bot", "runner", "service", "anonymous")


def _requests(c, since, until=None, top=25, caller=None):
    """Per route: n, errors, bytes, total time and p50/p95/p99 over the window. With `caller` (a CALLERS kind), only
    that kind's calls count, and the routes are ranked by its requests rather than by total time, with the browsers' timing sends apart (`web_timings`)."""
    merged = {}
    for r in c.execute(
        "SELECT route,caller,n,errors,bytes,total_ms,max_ms,hist FROM flight_requests WHERE created_at>=? AND created_at<?"
        + (" AND caller=?" if caller else ""),
        (since, until if until is not None else 2**62, *((caller,) if caller else ())),
    ):
        m = merged.setdefault(
            r[0],
            {"route": r[0], "n": 0, "errors": 0, "bytes": 0, "total_ms": 0.0, "max_ms": 0.0, "callers": {}, "_h": {}},
        )
        m["n"] += r[2]
        m["errors"] += r[3]
        m["bytes"] += r[4]
        m["total_ms"] += r[5]
        m["max_ms"] = max(m["max_ms"], r[6] or 0)
        m["callers"][r[1]] = m["callers"].get(r[1], 0) + r[2]
        _merge(m["_h"], _loads(r[7]))
    every, rows = {}, []
    for m in merged.values():
        hist = m.pop("_h")
        _merge(every, hist)
        rows.append(
            {
                **m,
                "total_ms": round(m["total_ms"], 1),
                "p50": quantile(hist, 0.5),
                "p95": quantile(hist, 0.95),
                "p99": quantile(hist, 0.99),
            }
        )
    rows.sort(key=(lambda r: (-r["n"], -r["total_ms"])) if caller else (lambda r: -r["total_ms"]))
    # Ranked by one kind of caller, the browsers' own timing sends (one per screen visit) would take a place among the
    # routes people wait on; they are counted in the totals and listed apart.
    beacon = [r for r in rows if r["route"] == WEB_TIMINGS_ROUTE] if caller else []
    ranked = [r for r in rows if r["route"] != WEB_TIMINGS_ROUTE] if caller else rows
    return {
        **({"caller": caller} if caller else {}),
        "n": sum(r["n"] for r in rows),
        "errors": sum(r["errors"] for r in rows),
        "p50": quantile(every, 0.5),
        "p95": quantile(every, 0.95),
        "p99": quantile(every, 0.99),
        "routes": ranked[:top],
        "error_answers": _error_answers(c, since, until, top, caller),
        **({"web_timings": beacon[0]} if caller and beacon else {}),
    }


def _error_answers(c, since, until=None, top=25, caller=None):
    """Answers of 400 and over per route, caller kind, client (`client_of`) and status, most first."""
    counts = collections.Counter()
    for (detail,) in c.execute(
        "SELECT detail FROM flight_events WHERE kind='error_answers' AND created_at>=? AND created_at<?",
        (since, until if until is not None else 2**62),
    ):
        for *key, n in _loads(detail).get("rows") or []:
            if caller is None or key[1] == caller:
                counts[tuple(key)] += n
    names = ("route", "caller", "client", "status")
    return [{**dict(zip(names, key, strict=True)), "n": n} for key, n in counts.most_common(top)]


def _web(c, since, until=None):
    """People's browser timings over the window: per metric and screen n, p50, p75, p95, p99 and max (each a bucket's
    upper edge, as for requests), busiest first; and the readings dropped over a person's per-minute allowance."""
    merged, dropped = {}, 0
    for metric, route, n, hist in c.execute(
        "SELECT metric,route,n,hist FROM flight_web WHERE created_at>=? AND created_at<?",
        (since, until if until is not None else 2**62),
    ):
        if metric == "dropped":
            dropped += n
            continue
        m = merged.setdefault((metric, route), [0, {}])
        m[0] += n
        _merge(m[1], _loads(hist))
    rows = [
        {
            "metric": metric,
            "route": route,
            "n": n,
            **{f"p{int(q * 100)}": quantile(hist, q) for q in (0.5, 0.75, 0.95, 0.99)},
            "max_ms": round(EDGES[min(max(hist), len(EDGES) - 1)], 2) if hist else 0,
        }
        for (metric, route), (n, hist) in merged.items()
    ]
    rows.sort(key=lambda r: (WEB_METRICS.index(r["metric"]) if r["metric"] in WEB_METRICS else 9, -r["n"], r["route"]))
    return {"timings": rows, "dropped": dropped}


def _sql(c, since):
    merged = {}
    for r in c.execute(
        "SELECT fingerprint,n,total_ms,max_ms,hist FROM flight_sql WHERE created_at>=?", (since // 3600 * 3600,)
    ):
        m = merged.setdefault(r[0], {"sql": r[0], "n": 0, "total_ms": 0.0, "max_ms": 0.0, "_h": {}})
        m["n"] += r[1]
        m["total_ms"] += r[2]
        m["max_ms"] = max(m["max_ms"], r[3] or 0)
        _merge(m["_h"], _loads(r[4]))
    rows = [
        {
            **{k: v for k, v in m.items() if k != "_h"},
            "total_ms": round(m["total_ms"], 1),
            "p95": quantile(m["_h"], 0.95),
        }
        for m in merged.values()
    ]
    rows.sort(key=lambda r: -r["total_ms"])
    return {"queries": rows[:25]}


def _process(c, since, until=None):
    rows = [
        dict(r)
        for r in c.execute(
            "SELECT * FROM flight_process WHERE created_at>=? AND created_at<? ORDER BY created_at",
            (since, until if until is not None else 2**62),
        )
    ]

    def peak(key):
        values = [r[key] for r in rows if r[key] is not None]
        return max(values) if values else None

    cpu = [r["cpu"] for r in rows if r["cpu"] is not None]
    return {
        "cpu_avg": round(sum(cpu) / len(cpu), 1) if cpu else None,
        "cpu_max": peak("cpu"),
        "rss": rows[-1]["rss"] if rows else None,
        "threads": rows[-1]["threads"] if rows else None,
        "sockets": rows[-1]["sockets"] if rows else None,
        "lag_max": peak("lag_max"),
        "lag_p95": peak("lag_p95"),
        "wait_max": peak("wait_max"),
        "hold_max": peak("hold_max"),
        "hold_p95": peak("hold_p95"),
        "locked": sum(r["locked"] or 0 for r in rows),
        "dropped": sum(r["dropped"] or 0 for r in rows),
        "minutes": rows[-180:],
    }


def latest_db_sample(c):
    """The newest hourly database sample (a flight_db row), or None before the first."""
    return _read(c, None, lambda f: f.execute("SELECT * FROM flight_db ORDER BY created_at DESC LIMIT 1").fetchone())


def _db(c, now):
    latest = latest_db_sample(c)
    if not latest:
        return {}
    day = c.execute(
        "SELECT * FROM flight_db WHERE created_at<=? ORDER BY created_at DESC LIMIT 1",
        (latest["created_at"] - 86400 + 1800,),
    ).fetchone()
    detail = _loads(latest["detail"])
    before = _loads(day["detail"]) if day else {}
    return {
        "at": latest["created_at"],
        "bytes": latest["bytes"],
        "wal_bytes": latest["wal_bytes"],
        "free_bytes": latest["free_bytes"],
        "growth_24h": latest["bytes"] - day["bytes"] if day else None,
        "objects": detail.get("objects"),
        "objects_at": detail.get("objects_at", latest["created_at"]),
        "rows": detail.get("rows"),
        "oldest": detail.get("oldest"),
        "rows_24h": {k: v - (before.get("rows") or {}).get(k, v) for k, v in (detail.get("rows") or {}).items()}
        if day
        else None,
    }


# GET /api/v2/system/update/speed: each route's requests, p50 and p95 since this server took its release, its first
# SPEED_WARMUP seconds (cold caches, every open page reloading) left out, against the day up to when it last ran the
# `base` release (default the one before). A day, not an hour: a quiet hour has too few requests to compare most routes,
# and makes a busy one after it read as a slowdown. Route templates and timings only, never who made a request. The
# release train compares the two (scripts/release_train.py `speed_check`).
SPEED_PATH = "/api/v2/system/update/speed"
SPEED_BEFORE = 24 * 3600
SPEED_WARMUP = 120
SPEED_ROUTES = 10_000  # every route: a cut per window would drop a route from one side of the comparison


def speed(c, since, end, now, warmup=SPEED_WARMUP):
    """[{route, before: {n, p50, p95}, after: {n, p50, p95}}]: the day before `end` (only minutes wholly before it)
    against `since` + `warmup` to `now` (epoch seconds), busiest after first. Empty when the flight database cannot be
    read."""
    windows = _read(
        c,
        {"before": [], "after": []},
        lambda f: {
            "before": _requests(f, end - SPEED_BEFORE, end - 59, SPEED_ROUTES)["routes"],
            "after": _requests(f, since + warmup, now + 60, SPEED_ROUTES)["routes"],
        },
    )
    out = {}
    for name, rows in windows.items():
        for r in rows:
            none = {"n": 0, "p50": 0, "p95": 0}
            out.setdefault(r["route"], {"route": r["route"], "before": none, "after": none})
            out[r["route"]][name] = {k: r[k] for k in none}
    return sorted(out.values(), key=lambda r: (-r["after"]["n"], r["route"]))


def speed_windows(history, base=None):
    """(since, end, base) from the release history ({version, since} each, oldest first): when the current release
    started, and when the server last stopped running `base` (default the release before), or None when it never ran
    it here."""
    stamps = [hubdb.parse_ts(h.get("since")) for h in history]
    if not history or stamps[-1] is None:
        return None
    since = int(stamps[-1].timestamp())
    for i in range(len(history) - 2, -1, -1):
        ended = stamps[i + 1]
        if (base is None or history[i].get("version") == base) and ended is not None:
            return since, int(ended.timestamp()), history[i].get("version")
    return None


def view(c, minutes=60, sections=ALL_SECTIONS, now=None, since=None, until=None, routes=25, caller=None):
    """The last `minutes`, or with `since` the minutes from `since` up to `until` (epoch seconds, `until` excluded): a
    load run reads exactly its steady window this way. Requests and process minutes keep to the window; slow requests,
    SQL hours and events start at `since`. `c` is the server database's connection (or a FlightConnection). With the
    flight database missing or unreadable, every section is empty and `flight_db` says which."""
    with _reading(c) as (f, found):
        if f is not None:
            try:
                return _view(f, minutes, sections, now, since, until, routes, caller)
            except (sqlite3.DatabaseError, ValueError) as exc:  # ValueError: a histogram that is not JSON
                LOG.warning("Flight database read failed: %s", type(exc).__name__)
                found = "unreadable"
    with contextlib.closing(_blank()) as blank:
        return {**_view(blank, minutes, sections, now, since, until, routes, caller), "flight_db": found}


def _view(c, minutes, sections, now, since, until, routes, caller):
    now = int(now or time.time())
    if since is not None:  # the window's own length, in whole minutes
        minutes = max(0, -(-(int(until if until is not None else now) - int(since)) // 60))
    since = int(since) if since is not None else now - minutes * 60
    out: dict = {"since": since, "now": now, "minutes": minutes}
    if until is not None:
        out["until"] = int(until)
    if "requests" in sections:
        out["requests"] = _requests(c, since, until, routes, caller)
    if "web" in sections:
        out["web"] = _web(c, since, until)
    if "slow" in sections:
        out["slow"] = [
            {
                **{k: r[k] for k in r.keys() if k not in ("top", "parts")},
                **({"top": _loads(r["top"], [])} if r["top"] else {}),
                **({"parts": _loads(r["parts"])} if r["parts"] else {}),
            }
            for r in c.execute(
                "SELECT created_at,route,caller,actor,ms,bytes,status,sql_ms,wait_ms,queries,top,parts FROM flight_slow "
                "WHERE created_at>=? ORDER BY id DESC LIMIT 50",
                (since,),
            )
        ]
    if "process" in sections:
        out["process"] = _process(c, since, until)
    if "sql" in sections:
        out["sql"] = _sql(c, since)
    if "db" in sections:
        out["db"] = _db(c, now)
    if "needs" in sections:
        out["needs"] = _needs(c, since, until, now)
    if "events" in sections:
        out["events"] = {
            "start": _last_start(c),
            "recent": [
                {"id": r[0], "at": r[1], "kind": r[2], **_loads(r[3])}
                for r in c.execute(
                    "SELECT id,created_at,kind,detail FROM flight_events WHERE created_at>=? "
                    "AND kind NOT IN ('needs_request','needs_dropped','error_answers') ORDER BY id DESC LIMIT 20",
                    (since,),
                )
            ],
        }
    return out


# A person's requests that read Needs you (NEEDS_ROUTES, `needs_request` events). An app open is one person's requests
# that arrive within OPEN_SECONDS of the first; the spec's bar ("Build Needs you once per change", done-when 6) is at
# most one request over HEAVY statements an open and none over HEAVIEST. Each request counts whole, whether it built the
# list (`build_ms`) or was served a kept one.
OPEN_SECONDS = 10
HEAVY, HEAVIEST = 200, 650


def _needs(c, since, until=None, now=None):
    """The window's requests that read Needs you: in all and for each person (most requests first, at most 50), their
    app opens, the requests over HEAVY and HEAVIEST statements, the opens over the bar, and the needs-you route's own
    p50 and p95. `complete` is False when the recorder dropped anything in the window (its per-minute allowance, or
    samples the server dropped, a minute it could not write, a restart that may have lost the minute before it, or
    minutes not written yet), with those minutes in `unverified_minutes`: a clean count there proves nothing. Losses
    are kept a minute at a time, so a minute that overlaps the window counts whole."""
    now = int(now or time.time())
    window = "created_at>=?" + (" AND created_at<?" if until is not None else "")
    args = (since, until) if until is not None else (since,)
    rows = [
        _loads(r[0])
        for r in c.execute(
            f"SELECT detail FROM flight_events WHERE kind='needs_request' AND {window} ORDER BY created_at, id LIMIT ?",
            (*args, NEEDS_READ_MAX + 1),
        )
    ]
    cut = len(rows) > NEEDS_READ_MAX
    rows = rows[:NEEDS_READ_MAX]
    rows.sort(key=lambda d: float(d.get("arrived") or 0))
    gaps: dict = {}
    first = int(since) // 60 * 60  # the minute `since` falls in: its losses are kept at its start
    minutes = (first, until) if until is not None else (first,)

    def gap(at, n=1):
        gaps[int(at) // 60 * 60] = gaps.get(int(at) // 60 * 60, 0) + int(n)

    for at, detail in c.execute(
        f"SELECT created_at, detail FROM flight_events WHERE kind='needs_dropped' AND {window}", minutes
    ):
        gap(at, _loads(detail).get("n") or 0)
    for at, n in c.execute(f"SELECT created_at, dropped FROM flight_process WHERE dropped>0 AND {window}", minutes):
        gap(at, n)
    # Losses of unknown size: no count goes in `dropped`, but the minute is unverified.
    unknown: set = set()
    # A restart: the process before it may have ended with the minute before it unwritten. So a start in the window,
    # or in the minute after its end, leaves the minute before it unverified.
    for (at,) in c.execute(
        f"SELECT created_at FROM flight_events WHERE kind='start' AND {window}",
        (since, int(until) + 60) if until is not None else args,
    ):
        lost = max(first, (int(at) - 60) // 60 * 60)
        if until is None or lost < until:
            unknown.add(lost)
    # The minute in progress and the one before it: the recorder writes a minute after it ends. Read later to count them.
    stop = min(int(until), now + 1) if until is not None else now + 1
    unknown.update(range(max(first, now // 60 * 60 - 60), stop, 60))
    # Minutes whose rows the recorder could not write (`recorder_gap`, Flusher): nothing of them reached the file.
    end = until if until is not None else float("inf")
    unlisted = 0
    for (detail,) in c.execute(
        "SELECT detail FROM flight_events WHERE kind='recorder_gap' AND created_at>=?", (since,)
    ):
        lost = _loads(detail)
        listed = [at for at in lost.get("minutes") or [] if isinstance(at, (int, float))]
        for at in listed:
            if first <= at < end:
                gap(at)
        # Only the newest PENDING_MAX lost minutes are named: the rest could be any minute before the event.
        if int(lost.get("count") or 0) > len(listed):
            unlisted += int(lost.get("count") or 0) - len(listed)
    people: dict = {}
    for d in rows:
        p = people.setdefault(
            str(d.get("person") or ""),
            {"requests": 0, "builds": 0, "over_200": 0, "over_650": 0, "max_statements": 0, "opens": []},
        )
        n = int(d.get("statements") or 0)
        arrived = float(d.get("arrived") or 0)
        p["requests"] += 1
        p["builds"] += d.get("build_ms") is not None
        p["over_200"] += n > HEAVY
        p["over_650"] += n > HEAVIEST
        p["max_statements"] = max(p["max_statements"], n)
        if not p["opens"] or arrived - p["opens"][-1][0] > OPEN_SECONDS:
            p["opens"].append([arrived, 0, 0])
        p["opens"][-1][1] += n > HEAVY
        p["opens"][-1][2] += n > HEAVIEST
    listed = []
    for person, p in people.items():
        opens = p.pop("opens")
        listed.append(
            {
                "person": person,
                **p,
                "opens": len(opens),
                "most_over_200_in_one_open": max((o[1] for o in opens), default=0),
                "opens_over_the_bar": sum(1 for o in opens if o[1] > 1 or o[2] > 0),
            }
        )
    listed.sort(key=lambda p: (-p["requests"], p["person"]))
    own = [float(d.get("ms") or 0.0) for d in rows if d.get("route") == "GET /api/v2/needs-you"]
    dropped = sum(gaps.values())
    return {
        "requests": len(rows),
        "builds": sum(p["builds"] for p in listed),
        "opens": sum(p["opens"] for p in listed),
        "over_200": sum(p["over_200"] for p in listed),
        "over_650": sum(p["over_650"] for p in listed),
        "opens_over_the_bar": sum(p["opens_over_the_bar"] for p in listed),
        "max_statements": max((p["max_statements"] for p in listed), default=0),
        "needs_you_p50_ms": _pct(own, 0.5),
        "needs_you_p95_ms": _pct(own, 0.95),
        "complete": dropped == 0 and not unknown and not cut and not unlisted,
        "unlisted_losses": unlisted,
        "cut": cut,
        "dropped": dropped,
        "unverified_minutes": sorted(set(gaps) | unknown)[:100],
        "people": listed[:50],
    }


def wire(app):
    """The browser timings' allowance, one per app (`WebAllowance`)."""
    # On app.state so a test can hold the minute still (backend/tests/test_web_timings.py).
    app.state.web_allowance = WebAllowance()


router = api_routing.router()
PERSON_KEYS = ("actor", "person", "reader", "by", "who", "human")


@router.get("/api/v2/system/metrics")
def system_metrics(
    request: Request,
    deps: Injected,
    minutes: int = 60,
    section: str = "all",
    since: int | None = None,
    until: int | None = None,
    routes: int = 25,
    caller: str | None = None,
):
    """The flight recorder (backend/flight.py): owners, admins and the team's bots. `since` and `until` (epoch
    seconds) read one window instead of the last `minutes`, and `routes` how many routes to list (1 to 500): the
    load gate (bench/load_gate) reads its steady window this way. `caller` (human, bot, runner, service or
    anonymous) keeps the requests to that kind of caller, ranked by its requests."""
    who = request.state.identity
    deps.auth.domain(who)
    if not deps.auth.bot_admin(who) and who.role != "bot":
        raise Problem("forbidden", "Only an owner, an admin or a bot reads the server's metrics", 403)
    wanted = ALL_SECTIONS if section == "all" else tuple(s for s in section.split(",") if s in SECTIONS)
    if not wanted:
        raise Problem("section", "section is all or a list of: " + ", ".join(SECTIONS), 422)
    if since is not None and until is not None and until <= since:
        raise Problem("window", "until must be after since", 422)
    if caller is not None and caller not in CALLERS:
        raise Problem("caller", "caller is one of: " + ", ".join(CALLERS), 422)
    with deps.store.read() as c:
        out = view(
            c,
            max(1, min(int(minutes), SHORT_DAYS * 1440)),
            wanted,
            since=since,
            until=until,
            routes=max(1, min(int(routes), 500)),
            caller=caller or None,
        )
    if who.role == "bot":
        # A slow request's actor names the person or bot who made it; a bot doing performance work needs the
        # route and timing, not who was waiting.
        for row in out.get("slow") or []:
            row.pop("actor", None)
        for n, row in enumerate((out.get("needs") or {}).get("people") or [], 1):
            row["person"] = f"person {n}"
        # An event's detail may name who it was about (a reader, a person, an actor): a bot reads what happened.
        for row in (out.get("events") or {}).get("recent") or []:
            for key in PERSON_KEYS:
                row.pop(key, None)
    return out


@router.get(SPEED_PATH)
def update_speed(request: Request, deps: Injected, base: str | None = None):
    """How this server's routes answer since it took its release, against the day before it left `base` (`speed`):
    an `update` service key (the release train, docs/service-keys.md), the owner and the admins."""
    from . import releases

    who = request.state.identity
    if not (who.role == "service" and who.scope == "update"):
        deps.auth.domain(who)
        if not deps.auth.bot_admin(who) or who.role not in ("owner", "human"):
            raise Problem("forbidden", "Only an owner, an admin or an update key reads the release's speed", 403)
    now = int(time.time())
    with deps.store.read() as c:
        found = speed_windows(releases.history(c), base.strip().removeprefix("v") if base else None)
        if found is None:  # no release ran before this one here (or not `base`): nothing to compare against
            out = {"release": releases.version(), "since": None, "now": now, "base": None, "routes": []}
            return {**out, "baseline": "empty"}
        since, end, ran = found
        routes = speed(c, since, end, now)
        out = {"release": releases.version(), "since": since, "now": now, "base": ran, "routes": routes}
        # Nothing recorded for the day before: say so, rather than let every route read as new.
        if not any(r["before"]["n"] for r in routes):
            out["baseline"] = "empty"
        if (found_state := state(c)) != "ok":
            out["flight_db"] = found_state
        return out


@router.post("/api/v2/web-timings", status_code=202)
async def web_timings(request: Request, deps: Injected):
    """People's browsers send their own speed here (web/src/data/vitals.ts): {"timings": [{metric, route,
    ms}]}, at most WEB_BATCH. Only people: a bot's or runner's token is refused. A metric other than WEB_METRICS, a
    screen outside WEB_ROUTES or a value outside 0 to WEB_MAX_MS refuses the whole request, and nothing is kept.
    Each reading goes to the recorder's memory (no write on this path) as its bucket; nothing else of the request
    is kept. Over WEB_PER_MINUTE readings a minute from one person, the rest are dropped and counted."""
    who = request.state.identity
    deps.auth.domain(who)
    if caller_kind(who) != "human":
        raise Problem("forbidden", "Only a person's browser sends its speed", 403)
    try:
        body = await request.json()
    except ValueError:
        raise Problem("timings", "The body is JSON: {\"timings\": [{metric, route, ms}]}", 422) from None
    readings = body.get("timings") if isinstance(body, dict) else None
    if not isinstance(readings, list) or not readings or len(readings) > WEB_BATCH:
        raise Problem("timings", f"timings is a list of 1 to {WEB_BATCH} readings", 422)
    clean = []
    for item in readings:
        ms = item.get("ms") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or item.get("metric") not in WEB_METRICS
            or item.get("route") not in WEB_ROUTES
            or isinstance(ms, bool)
            or not isinstance(ms, (int, float))
            or not 0 <= ms <= WEB_MAX_MS
        ):
            raise Problem(
                "timing",
                "Each reading is {metric: lcp or inp, route: a screen template, ms: 0 to 60000}",
                422,
            )
        clean.append((item["metric"], item["route"], float(ms)))
    kept = request.app.state.web_allowance.take(getattr(who, "actor", "") or "", len(clean))
    recorder = getattr(deps.store, "recorder", None)
    if recorder is not None:
        for metric, route, ms in clean[:kept]:
            recorder.web_timing(metric, route, ms)
        if kept < len(clean):
            recorder.web_drop(len(clean) - kept)
    return {"kept": kept if recorder is not None else 0, "dropped": len(clean) - kept}


class WebAllowance:
    """How many browser timings each person may still send this minute (WEB_PER_MINUTE), in memory only."""

    def __init__(self, per_minute=WEB_PER_MINUTE, clock=time.time):
        self.per_minute, self.clock = per_minute, clock
        self.lock = threading.Lock()
        self.minute, self.used = None, {}

    def take(self, who, n):
        """How many of `n` readings `who` may send now; those are counted against this minute."""
        with self.lock:
            minute = int(self.clock() // 60)
            if minute != self.minute:
                self.minute, self.used = minute, {}
            used = self.used.get(who, 0)
            kept = max(0, min(n, self.per_minute - used))
            self.used[who] = used + kept
            return kept


# ---------------------------------------------------------------------------- reading the file, server or no server


def _since(text):
    """`30m`, `2h`, `1d`, `90s`, or a number of minutes, in seconds."""
    text = str(text).strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if text and text[-1] in units:
        return float(text[:-1]) * units[text[-1]]
    return float(text) * 60


def _folder(given):
    from pathlib import Path

    from .flight_file import directory

    if given:
        return Path(given)
    if os.environ.get("TICO_DB"):
        return directory(os.environ["TICO_DB"])
    # `docker compose exec` does not see the entrypoint's TICO_DB; the data volume is /data there.
    data = Path(os.environ.get("TICO_DATA_DIR") or "/data")
    return data / "flight"


def _signal(folder, signum):
    """Send `signum` to the server whose pid the recorder wrote, after checking the pid is a Tico server."""
    import subprocess

    try:
        pid = int((folder / "server.pid").read_text().strip())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"no server.pid in {folder}: is the server running with the flight recorder on?") from exc
    try:
        command = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        command = ""
    if "backend" not in command and "uvicorn" not in command:
        raise SystemExit(f"pid {pid} from {folder}/server.pid is not a running Tico server")
    os.kill(pid, signum)
    return pid


def main(argv=None):
    import argparse
    import signal

    from . import flight_file

    parser = argparse.ArgumentParser(
        prog="python -m backend.flight",
        description="Read the flight recorder's local file (works with the server stopped "
        "or stuck), or ask the server for its stacks or memory.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    summary = sub.add_parser("summary", help="slow routes, stalls with their class and stacks, per-minute numbers")
    summary.add_argument("--since", default="30m", help="how far back: 30m, 2h, 1d (default 30m)")
    summary.add_argument("--json", action="store_true", help="the summary as JSON")
    stacks_cmd = sub.add_parser("stacks", help="send SIGUSR1: the server writes every thread's stack, printed here")
    memory = sub.add_parser("memory", help="send SIGUSR2: start tracemalloc, or (when on) write the top 50 sites")
    for p in (summary, stacks_cmd, memory):
        p.add_argument("--dir", help="the flight folder (default: beside $TICO_DB, else /data/flight)")
    args = parser.parse_args(argv)
    folder = _folder(args.dir)
    if args.command == "summary":
        if not folder.exists():
            print(f"no flight folder at {folder} (pass --dir)", file=sys.stderr)
            return 1
        out = flight_file.summary(folder, _since(args.since))
        print(json.dumps(out, indent=1) if args.json else flight_file.render(out))
        return 0
    if args.command == "stacks":
        path = folder / flight_file.STACKS
        with open(path, "a") as f:
            f.write(time.strftime("--- %Y-%m-%dT%H:%M:%SZ, python -m backend.flight stacks\n", time.gmtime()))
        before = path.stat().st_size
        _signal(folder, signal.SIGUSR1)
        for _ in range(30):
            time.sleep(0.1)
            if path.exists() and path.stat().st_size > before:
                break
        time.sleep(0.2)
        with open(path, "rb") as f:
            f.seek(before)
            print(f.read().decode("utf-8", "replace"))
        return 0
    pid = _signal(folder, signal.SIGUSR2)
    print(
        f"sent SIGUSR2 to {pid}: the first starts tracemalloc, the next writes {folder}/memory-<time>.txt and stops it"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
