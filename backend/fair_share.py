# pyright: strict
"""Each API client's fair share of the server (docs/api.md#rate-limits): one script must not slow the whole company.

One person's API token reading a task 600 times a minute, each read about a second of SQL, left runners' heartbeats
waiting 6.5 s and people's Needs you 14 s behind it, and writes failing `busy`. A client here is one API token or
service key, one bot or one person's Assistant; each has a budget of requests running at once and requests in any
60 seconds. Past either one the request is refused at once with 429 `rate_limited`, a `Retry-After` header and the
same seconds in `retry_after`, before it reads anything, so the burst costs the company almost nothing. Clients
retry 429 with backoff (clients/tico.py, web/src/api/client.ts).

A person's own sign-in (the app, a frontend's bearer session) has a ceiling far above what the app sends, across all
their tabs: it stops a page that polls in a loop, not a person. The event stream, `/api/v2/me` and the small pictures a
page draws (an `<img>` cannot send a refused read again) do not count toward it. Reading a whole task (GET
/api/v2/tasks/{tid} without `?view=detail`) has a budget of its own, for every client, on top of the client's. So do
the social routes: each request is a call to HQ on the company's one key, which HQ allows 300 calls a minute for
everything. One agent reading posts one at a time used them all, so rule checks were refused and other agents' writes
were held.

A computer that runs agents (a runner) has a ceiling too, far above what a whole company's computers send together: it
stops one stuck in a loop. Its heartbeat, its event stream and everything about a turn it runs (LIFELINES) are never
refused and do not count. Tico support and a bot's read-only view of the app have no budget. A wait on another
system that holds no database time (a browser command, a Gateway image or video) takes no concurrency slot; each has
its own cap, and a browser command is sent once, so a refusal would lose it. It still counts toward the minute. An MCP
call counts as the API requests it makes.

Counted in this process's memory, like a push address's minute (backend/listening.py): a restart starts every
window again. The numbers are settings (`TICO_FAIR_SHARE_*`, backend/config.py); 0 turns that limit off."""

import collections
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import NoReturn, Self
from urllib.parse import parse_qs

from .auth import Identity
from .config import Settings
from .store import Problem

WINDOW = 60.0
# Requests that wait on another system, not on the database (clients/tico.py LONG_POSTS, VIDEO_CONTENT).
WAITS = re.compile(r"/api/v2/(?:browser/commands|gateway/images|gateway/videos/[^/]+/content)")
# Full task detail read (without ?view=detail): loads all comments, messages, and runs.
# `latest` and `labels` are routes of their own (task_latest_routes, task_list_routes), not task ids.
FULL_TASK = re.compile(r"/api/v2/tasks/(?!(?:latest|labels)$)[^/]+")
SOCIAL = "/api/v2/social/"  # each request is a call to HQ on the company's key (backend/modules/channels/social)
# What each budget's refusal calls the requests it counts, and what to do instead.
COUNTED = {"social": "social requests"}
HINTS = {
    "full_task": "Pass ?view=detail and follow /api/v2/events instead of polling full task reads.",
    "runner": "Something on it is asking in a loop; its running turns go on.",
    "social": "Read a page of posts (?limit=50) instead of one post at a time.",
}
# The MCP server's own request (backend/mcp.py): each tool call comes back through the same middleware as ordinary
# requests with the caller's credential, and those are what count. Counting both would spend two slots per call.
RELAYS = ("/api/v2/mcp",)
# Interactive session paths excluded from the session safety ceiling (SSE stream, lightweight auth check, health).
SESSION_EXEMPT = ("/api/v2/events", "/api/v2/me", "/api/v2/mcp", "/healthz")
# Pictures an `<img>` loads, dozens at once on a page of files: a refused one shows broken, as nothing sends it again.
SESSION_PICTURES = re.compile(r"/api/v2/(?:files/[^/]+/(?:thumb|poster)|team/icon)")
# What a runner sends for the turns it runs. A turn hands in its events before its result, so refusing either loses
# work; without the event stream each turn asks for its input every second instead.
LIFELINES = re.compile(r"/api/v2/(?:runners/heartbeat|runners/me/events|attempts/.+)")
SWEEP_EVERY = 1000  # admissions between sweeps of clients that went quiet

Ticket = str | tuple[str, ...]


@dataclass(frozen=True)
class Budget:
    concurrent: int  # requests running at once; 0 is no limit
    per_minute: int  # requests started in any 60 seconds; 0 is no limit


def client(who: Identity) -> tuple[str, str] | None:
    """(budget kind, client key) for a caller with a budget, or None. The key is the credential where there is one,
    so two tokens of one person are two clients, and the Assistant acting for a person is not that person's token."""
    if who.role == "runner" or who.view:
        return None
    if who.via == "assistant":
        return "bot", "assistant:" + who.actor
    if who.via_token:
        return "token", "token:" + (who.token_id or who.actor + "/" + who.token_label)
    if who.role == "service":
        return "token", who.actor
    if who.role == "bot":
        return "bot", who.actor
    return None


def _named(who: Identity) -> str:
    if who.via == "assistant":
        return "The Assistant"
    if who.via_token:
        return f"The API token “{who.token_label}”" if who.token_label else "This API token"
    if who.role == "service":
        return "This service key"
    if who.role in ("owner", "human"):
        return "This client"
    if who.role == "runner":
        return "This computer"
    return "This bot"


def _is_full_task_read(path: str, query: str, method: str) -> bool:
    if method != "GET" or not FULL_TASK.fullmatch(path):
        return False
    return parse_qs(query, keep_blank_values=False).get("view") != ["detail"]


def _session_client(who: Identity, path: str) -> tuple[str, str] | None:
    if who.support or who.view:
        return None
    if who.role in ("owner", "human") and not who.via_token and who.via != "assistant":
        if path.startswith("/api/") and path not in SESSION_EXEMPT and not SESSION_PICTURES.fullmatch(path):
            return "session", "session:" + who.actor
    return None


class FairShare:
    def __init__(self, budgets: dict[str, Budget], clock: Callable[[], float] = time.monotonic) -> None:
        self.budgets = budgets  # {kind: Budget}
        self.clock = clock
        self.lock = threading.Lock()
        self.running: collections.Counter[str] = collections.Counter()  # key -> requests running now that hold a slot
        self.started: dict[str, collections.deque[float]] = {}  # key -> deque of monotonic start times within WINDOW
        self.admitted = 0

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            {
                "token": Budget(settings.fair_share_token_concurrent, settings.fair_share_token_per_minute),
                "bot": Budget(settings.fair_share_bot_concurrent, settings.fair_share_bot_per_minute),
                "session": Budget(settings.fair_share_session_concurrent, settings.fair_share_session_per_minute),
                "full_task": Budget(settings.fair_share_full_task_concurrent, settings.fair_share_full_task_per_minute),
                "runner": Budget(0, settings.fair_share_runner_per_minute),  # its claims wait, so no count at once
                "social": Budget(0, settings.fair_share_social_per_minute),  # its lane bounds how many run at once
            }
        )

    def _applicable(self, who: Identity, path: str, query: str, method: str) -> list[tuple[str, str, Budget, bool]]:
        """Every active (kind, key, budget, holds_slot) that applies to this caller and request."""
        if who.view or who.support:
            return []
        if who.role == "runner":
            budget = self.budgets.get("runner")
            if budget is None or not budget.per_minute or LIFELINES.fullmatch(path):
                return []
            return [("runner", who.actor, budget, False)]
        checks: list[tuple[str, str, Budget, bool]] = []
        primary = client(who) or _session_client(who, path)
        if primary is not None:
            kind, key = primary
            budget = self.budgets.get(kind)
            if budget is not None and (budget.concurrent or budget.per_minute):
                holds = bool(budget.concurrent) and not WAITS.fullmatch(path)
                checks.append((kind, key, budget, holds))
        kind = "full_task" if _is_full_task_read(path, query, method) else "social" if path.startswith(SOCIAL) else ""
        budget = self.budgets.get(kind)
        if budget is not None and (budget.concurrent or budget.per_minute):
            base_key = primary[1] if primary is not None else "session:" + who.actor
            checks.append((kind, kind + ":" + base_key, budget, bool(budget.concurrent)))
        return checks

    def admit(self, who: Identity | None, path: str, *, query: str = "", method: str = "GET") -> Ticket | None:
        """A ticket for `done` when the request may run (None when it has no budget or takes no slot); else raises
        429 `rate_limited`, which counts toward nothing."""
        if who is None or path in RELAYS:
            return None
        checks = self._applicable(who, path, query, method)
        if not checks:
            return None
        now = self.clock()
        held_keys: list[str] = []
        with self.lock:
            windows: list[collections.deque[float]] = []
            # Validate every applicable budget before mutating any window or slot count so a refusal leaks nothing.
            for kind, key, budget, holds in checks:
                window = self.started.setdefault(key, collections.deque[float]())
                while window and window[0] <= now - WINDOW:
                    window.popleft()
                windows.append(window)
                if holds and self.running[key] >= budget.concurrent:
                    self._refuse(
                        who,
                        1,
                        f"already has {budget.concurrent} requests running, its limit at once",
                        {"limit": budget.concurrent, "window": "concurrent"},
                        kind,
                    )
                if budget.per_minute and len(window) >= budget.per_minute:
                    wait = max(1, math.ceil(window[0] + WINDOW - now))
                    self._refuse(
                        who,
                        wait,
                        f"made {budget.per_minute} {COUNTED.get(kind, 'requests')} in the last minute, its limit",
                        {"limit": budget.per_minute, "window": "minute"},
                        kind,
                    )
            for (_kind, key, budget, holds), window in zip(checks, windows, strict=True):
                if budget.per_minute:
                    window.append(now)
                if holds:
                    self.running[key] += 1
                    held_keys.append(key)
            self.admitted += 1
            if self.admitted % SWEEP_EVERY == 0:
                self._sweep(now)
        if not held_keys:
            return None
        return held_keys[0] if len(held_keys) == 1 else tuple(held_keys)

    def done(self, ticket: Ticket | None) -> None:
        if ticket is None:
            return
        keys = (ticket,) if isinstance(ticket, str) else ticket
        with self.lock:
            for key in keys:
                self.running[key] -= 1
                if self.running[key] <= 0:
                    del self.running[key]

    def _refuse(self, who: Identity, wait: int, what: str, extra: dict[str, int | str], kind: str) -> NoReturn:
        hint = HINTS.get(kind, "Follow /api/v2/events instead of reading the same thing again.")
        raise Problem(
            "rate_limited",
            f"{_named(who)} {what}, so other work in the company is not held up. Retry in {wait} s. {hint}",
            429,
            retryable=True,
            extra={**extra, "retry_after": wait},
        )

    def _sweep(self, now: float) -> None:
        for key in [k for k, w in self.started.items() if not w or w[-1] <= now - WINDOW]:
            if not self.running.get(key):
                del self.started[key]
