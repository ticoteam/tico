# pyright: strict
"""Website tools' browser commands: an in-memory mailbox between whoever drives a website (a bot's turn, a person's live
view) and the computer that runs its Chrome.

A bot never gets the browser itself: it sends one verb (`POST /api/v2/browser/commands`), the server picks the account
(backend/website_tools.py `pick`), decides where it runs and holds the request open until that computer reports, at most
REPLY_WAIT seconds. Where it runs: the company's browser host (one computer an admin picks, `registry_metadata`
`browser-host`) when it is online and has Chrome; else, unless the tool is central only, the caller's own computer;
else 409. A computer collects its commands with a long poll (`GET /api/v2/runner-browser-commands?wait=20`) and reports
each one (`POST .../{id}/report`, a download's bytes first through `POST .../{id}/file`).

One caller at a time per account: a bot's commands hold it HOLD_SECONDS after its last one (409 `busy` for anyone
else), and a person who takes control in the live view holds it until they give it back or PERSON_IDLE seconds pass
(409 `person_in_control` for bots). A person's view is a picture refreshed at most once a second however many people
watch (one screenshot command per FRAME_EVERY seconds), and their clicks and keys are commands too.

Nothing here is persisted: the server is one process. A restart drops
in-flight commands and holds; a caller retries. A login's value reaches only the payload a computer collects for a
`fill` or `copy`: never a reply, an event, an Activity row or an idempotency row. The 2FA key never leaves the server:
`code` is answered here and a `fill`/`copy` of the code carries only the current code.
"""

import asyncio
import base64
import binascii
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast
from urllib.parse import quote, quote_plus, urlsplit

from fastapi import Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from . import api_routing, runner_online
from . import hubdb
from . import auth as auth_module
from .models import Contract
from .store import Problem
from .api_contract import api_v2, error
from .deps import Injected

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .auth import Auth
    from .credentials import Vault
    from .store import Store

H: Any = hubdb
AUTH: Any = auth_module

KEY = "browser-host"  # registry_metadata: the company's browser host, a runner id
CAPABILITY = "browser_v1"
TOOLS_MANAGER = "tools-manager"  # the one bot a browser host also takes
# Cover a lost 30-second read and its replacement even if the first response never reaches the runner.
POLL_FRESH = 65.0
RECONNECT_WAIT = 5.0
HOLD_SECONDS = 120.0
PERSON_IDLE = 300.0
REPLY_WAIT = 120.0
POLL_WAIT = 20.0
FRAME_EVERY = 1.0
FRAME_WAIT = 10.0
FRAME_KEEP = 600.0
RECENT_KEEP = 120.0
RECENT_MAX = 256  # Idempotency-Keys remembered at once
# Verbs whose answer is too big to keep for a retry: a retry of one that ran is refused (409 `already_ran`).
UNKEPT = ("read", "screenshot", "download")
SENT_KEEP = 600.0  # a login value sent for a fill or copy is scrubbed from every answer on its account this long
SENT_MIN = {"username": 4, "password": 4, "code": 4}  # shorter values are too common to scrub
MASK = "•••"
GONE_CHECK = 2.0  # how often a waiting command checks that its caller is still there
QUEUE_MAX = 64
MAX_FILE = 50_000_000
MAX_UPLOAD = 25_000_000
MAX_IMAGE_B64 = 5_000_000
MAX_TEXT = 50_000
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

Verb = Literal[
    "open",
    "reset",
    "read",
    "click",
    "type",
    "press",
    "scroll",
    "back",
    "screenshot",
    "fill",
    "copy",
    "code",
    "download",
    "upload",
    "close",
]
# Typing is logged too (E-607): its row holds the verb and the page path, never the text typed.
LOGGED = ("open", "reset", "type", "fill", "copy", "code", "download", "upload")
FIELDS = ("username", "password", "code")
REF = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
REQUEST_ERRORS = ("not_on_site", "not_a_password_field")


# ----------------------------------------------------------------------------------------------------- request bodies
class BrowserCommand(Contract):
    site: str = Field(min_length=1, max_length=2000)
    verb: Verb
    args: dict[str, Any] = Field(default_factory=dict)


class BrowserNeedsYou(Contract):
    site: str = Field(min_length=1, max_length=2000)
    line: str = Field(min_length=1, max_length=300)
    task: str | None = Field(default=None, max_length=200)


class BrowserOpen(Contract):
    pass


class BrowserControl(Contract):
    take: bool


class BrowserInput(Contract):
    kind: Literal["click", "type", "key", "scroll"]
    x: float | None = Field(default=None, ge=0, le=100_000)
    y: float | None = Field(default=None, ge=0, le=100_000)
    text: str | None = Field(default=None, max_length=MAX_TEXT)
    key: str | None = Field(default=None, max_length=40)
    dy: int | None = Field(default=None, ge=-100_000, le=100_000)


class BrowserHostSet(Contract):
    on: bool


class BrowserReport(BaseModel):
    """A computer's answer to one command. Read leniently: a newer runner may add facts."""

    model_config = ConfigDict(extra="ignore")
    ok: bool
    text: str | None = Field(default=None, max_length=200_000)
    image: str | None = Field(default=None, max_length=MAX_IMAGE_B64)
    url: str | None = Field(default=None, max_length=4000)
    title: str | None = Field(default=None, max_length=1000)
    error: str | None = Field(default=None, max_length=1000)
    signed_in: bool | None = None
    width: int | None = Field(default=None, ge=1, le=20_000)
    height: int | None = Field(default=None, ge=1, le=20_000)


# ----------------------------------------------------------------------------------------------------- shapes
class Who(TypedDict):
    subject: str
    kind: str
    id: str
    name: str
    initials: str


class Session(TypedDict):
    state: str
    where: str | None
    computer: str | None
    by: Who | None


class Host(TypedDict):
    runner_id: str
    label: str
    online: bool


Outcome = BrowserReport | Problem


@dataclass(eq=False)
class Command:
    id: str
    runner_id: str
    label: str
    central: bool
    attempt_id: str
    account_id: str
    tool_id: str
    verb: str
    args: dict[str, Any]
    sites: list[str]
    value: str | None
    reply: "asyncio.Future[Outcome]"
    by: Who | None = None
    identity: Any = None
    cleanup: bool = False
    file: tuple[str, bytes] | None = None
    delivered: bool = False
    at: float = field(default_factory=time.monotonic)
    deadline_at: float = field(default_factory=lambda: time.monotonic() + REPLY_WAIT)
    spent_at: float | None = None

    def payload(self, now: float | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "account": self.account_id,
            "tool": self.tool_id,
            "verb": self.verb,
            "args": self.args,
            "sites": self.sites,
            "profile": self.account_id,
            "expires_in": max(0.0, self.deadline_at - (time.monotonic() if now is None else now)),
        }
        if not self.central:
            # On the caller's own computer the browser goes out the way that bot's browsing does (its exit).
            out["where"] = "own"
            if self.by is not None and self.by["kind"] == "bot":
                out["bot"] = self.by["id"]
            elif (bot := MAILBOX.facts(self.account_id).bot) is not None:
                out["bot"] = bot
        else:
            out["where"] = "central"
        if self.value is not None:
            out["value"] = self.value
        return out


@dataclass
class Hold:
    actor: str
    who: Who
    person: bool
    until: float


@dataclass
class SessionFacts:
    state: str = "unknown"  # needs_you or unknown; a browser cannot reliably infer sign-in
    ask: str | None = None  # the open "needs you" ask's requirement id, while state is needs_you
    where: str | None = None
    runner_id: str | None = None
    computer: str | None = None
    by: Who | None = None
    url: str = ""
    title: str = ""
    sites: list[str] = field(default_factory=list)
    tool_id: str = ""
    bot: str | None = None
    reset_at: float = 0.0


@dataclass
class Frame:
    data: bytes = b""
    url: str = ""
    width: int = 0
    height: int = 0
    issued: float = 0.0
    at: float = 0.0
    pending: Command | None = None


class Mailbox:
    """Every command, hold, session fact and frame. Mutated on the event loop; read from worker threads under `lock`."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        pending = list(getattr(self, "inflight", {}).values())
        pending += [cmd for queue in getattr(self, "queues", {}).values() for cmd in queue]
        for cmd in pending:
            self.soon(
                lambda cmd=cmd: self.settle(
                    cmd, Problem("browser_host_offline", "The browser server restarted; open the website again.", 409)
                )
            )
        self.loop: asyncio.AbstractEventLoop | None = None
        self.queues: dict[str, list[Command]] = {}
        self.inflight: dict[str, Command] = {}
        self.wakers: dict[str, asyncio.Event] = {}
        self.arrivals: dict[str, asyncio.Event] = {}
        self.polls: dict[str, int] = {}
        self.polled_at: dict[str, float] = {}
        self.holds: dict[str, Hold] = {}
        self.sessions: dict[str, SessionFacts] = {}
        self.frames: dict[str, Frame] = {}
        self.watchers: dict[str, int] = {}  # per account, the people waiting on its next picture now
        self.recent: dict[tuple[str, str], tuple[float, "asyncio.Future[Outcome | dict[str, Any]]"]] = {}
        self.sent: dict[str, list[tuple[float, str]]] = {}

    # -------------------------------------------------------------------- values sent, scrubbed from every answer
    def remember(self, account_id: str, field: str, value: str) -> None:
        """A login value went to a computer: for SENT_KEEP seconds every answer on this account has it scrubbed, so a
        page that shows it later (a "show password" click, a form sent by GET) does not hand it back."""
        if len(value) < SENT_MIN.get(field, 4):
            return
        now = time.monotonic()
        with self.lock:
            kept = [(at, v) for at, v in self.sent.get(account_id, ()) if now - at < SENT_KEEP and v != value]
            self.sent[account_id] = [*kept, (now, value)]

    def scrub(self, account_id: str, text: str | None) -> str | None:
        """`text` with every value recently sent on the account (and its URL-encoded forms) replaced by MASK."""
        if not text:
            return text
        now = time.monotonic()
        with self.lock:
            kept = [(at, v) for at, v in self.sent.get(account_id, ()) if now - at < SENT_KEEP]
            if kept:
                self.sent[account_id] = kept
            else:
                self.sent.pop(account_id, None)
        forms = {f for _, v in kept for f in (v, quote(v, safe=""), quote_plus(v), quote(v)) if f}
        for form in sorted(forms, key=len, reverse=True):
            text = text.replace(form, MASK)
        return text

    def scrub_report(self, account_id: str, report: "BrowserReport", value: str | None = None) -> "BrowserReport":
        changes = {name: self.scrub(account_id, getattr(report, name)) for name in ("text", "title", "url", "error")}
        if value:
            changes = {name: text.replace(value, MASK) if text else text for name, text in changes.items()}
        return report.model_copy(update=changes)

    # -------------------------------------------------------------------- the loop
    def bind(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        self.loop = loop
        return loop

    def soon(self, fn: Callable[[], None]) -> None:
        """Run `fn` on the event loop: at once when called there, else scheduled (a worker thread's disconnect)."""
        loop = self.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or running is loop or loop.is_closed():
            fn()
        else:
            loop.call_soon_threadsafe(fn)

    def waker(self, runner_id: str) -> asyncio.Event:
        found = self.wakers.get(runner_id)
        if found is None:
            found = self.wakers[runner_id] = asyncio.Event()
        return found

    def poll(self, runner_id: str) -> int:
        """A computer's newest poll supersedes its older ones: a poll left open by a stopped runner must not take
        a command the restarted runner is waiting for. Wakes the older polls so they return at once."""
        with self.lock:
            mine = self.polls[runner_id] = self.polls.get(runner_id, 0) + 1
            self.polled_at[runner_id] = time.monotonic()
        if arrived := self.arrivals.pop(runner_id, None):
            arrived.set()
        self.waker(runner_id).set()
        return mine

    def current(self, runner_id: str, mine: int) -> bool:
        with self.lock:
            return self.polls.get(runner_id) == mine

    # -------------------------------------------------------------------- holds
    def take(self, account_id: str, actor: str, who: Who, person: bool = False) -> None:
        """Hold the account for `actor`, or refuse: `person_in_control` for a bot's command while a person holds it
        (the Assistant's too, though it acts under its person's id), `busy` while another caller does. A person taking
        control takes it from a bot."""
        now = time.monotonic()
        with self.lock:
            held = self.holds.get(account_id)
            if held and held.until > now:
                if held.person and not person:
                    raise Problem(
                        "person_in_control",
                        f"{held.who['name']} has control of this browser; wait until they give it back.",
                        409,
                        extra={"by": held.who},
                    )
                if held.actor != actor and held.person:
                    raise Problem(
                        "busy",
                        f"{held.who['name']} has control of this browser; wait until they give it back.",
                        409,
                        extra={"by": held.who},
                    )
                if held.actor != actor and not person:
                    raise Problem(
                        "busy",
                        f"{held.who['name']} is using this account; try again in a minute.",
                        409,
                        extra={"by": held.who},
                    )
            self.holds[account_id] = Hold(actor, who, person, now + (PERSON_IDLE if person else HOLD_SECONDS))
        if person:
            refused = Problem(
                "person_in_control",
                f"{who['name']} has control of this browser; wait until they give it back.",
                409,
                extra={"by": who},
            )
            self.soon(lambda: self.cancel_queued(account_id, lambda cmd: bool(cmd.attempt_id), refused))

    def release(self, account_id: str, actor: str, person: bool = False) -> bool:
        """End `actor`'s hold of the kind asked: a bot's close never ends its person's control, nor the reverse."""
        with self.lock:
            held = self.holds.get(account_id)
            if held and held.actor == actor and held.person == person:
                del self.holds[account_id]
            else:
                return False
        if person:
            refused = Problem("no_control", "Control was returned; take control again before sending input.", 409)
            self.soon(
                lambda: self.cancel_queued(
                    account_id,
                    lambda cmd: cmd.verb.startswith("input_") and cmd.by is not None and cmd.by["subject"] == actor,
                    refused,
                )
            )
        return True

    def cancel_queued(self, account_id: str, matches: Callable[[Command], bool], refused: Problem) -> None:
        with self.lock:
            pending = [
                cmd for queue in self.queues.values() for cmd in queue if cmd.account_id == account_id and matches(cmd)
            ]
        for cmd in pending:
            self.settle(cmd, refused)

    def control_problem(self, cmd: Command) -> Problem | None:
        if cmd.cleanup or cmd.identity is None or (cmd.verb == "close" and cmd.reply.done()):
            return None
        held = self.holder(cmd.account_id)
        if cmd.attempt_id and cmd.verb != "copy":
            if held is not None and held.person:
                return Problem(
                    "person_in_control",
                    f"{held.who['name']} has control of this browser; wait until they give it back.",
                    409,
                    extra={"by": held.who},
                )
            if held is None or held.actor != cmd.identity.actor:
                return Problem("busy", "This account's control changed; open the website again.", 409)
        elif (cmd.verb.startswith("input_") or cmd.verb == "reset") and (
            held is None or not held.person or held.actor != cmd.identity.actor
        ):
            return Problem("no_control", "Take control of the browser in Tico before sending input.", 409)
        return None

    def holder(self, account_id: str) -> Hold | None:
        with self.lock:
            held = self.holds.get(account_id)
            if held and held.until <= time.monotonic():
                del self.holds[account_id]
                return None
            return held

    # -------------------------------------------------------------------- commands
    def forget_page(self, reset: Command) -> None:
        """A reset invalidates the old page, including delayed screenshots, but keeps placement and any open ask."""
        with self.lock:
            account_id = reset.account_id
            facts = self.facts(account_id)
            facts.reset_at = reset.at
            facts.url = facts.title = ""
            self.frames.pop(account_id, None)
            stale = Problem("browser_reset", "This browser is resetting. Open it again before continuing.", 409)
            self.cancel_queued(account_id, lambda cmd: not cmd.cleanup, stale)
            for cmd in list(self.inflight.values()):
                if cmd.account_id == account_id and not cmd.cleanup:
                    self.settle(cmd, stale)

    def enqueue(self, cmd: Command) -> None:
        with self.lock:
            if cmd.verb == "reset":
                if refused := self.control_problem(cmd):
                    raise refused
                self.forget_page(cmd)
            queue = self.queues.setdefault(cmd.runner_id, [])
            if len(queue) >= QUEUE_MAX:
                refused = Problem(
                    "slow_down", "That computer has too many browser commands waiting; try again soon.", 429
                )
                if not cmd.cleanup:
                    raise refused
                # Revocation cleanup takes a bounded slot even when ordinary commands fill the mailbox.
                self.settle(queue[-1], refused)
            queue.append(cmd)
        self.waker(cmd.runner_id).set()

    def queued(self, runner_id: str) -> list[Command]:
        with self.lock:
            return list(self.queues.get(runner_id, ()))

    def watch(self, account_id: str, delta: int) -> None:
        """Counts the people waiting on the account's next picture: one more when one starts to wait, one less after."""
        with self.lock:
            left = self.watchers.get(account_id, 0) + delta
            if left:
                self.watchers[account_id] = left
            else:
                self.watchers.pop(account_id, None)

    def hand_out(self, runner_id: str, ids: set[str]) -> list[Command]:
        with self.lock:
            queue = self.queues.get(runner_id, [])
            taken: list[Command] = []
            for cmd in list(queue):
                if cmd.id in ids and not cmd.reply.done():
                    refused = self.control_problem(cmd)
                    if refused is not None:
                        self.settle(cmd, refused)
                    else:
                        taken.append(cmd)
            self.queues[runner_id] = [c for c in queue if c.id not in ids and not c.reply.done()]
            for cmd in taken:
                cmd.delivered = True
                self.inflight[cmd.id] = cmd
            return taken

    def drop(self, cmd: Command) -> None:
        with self.lock:
            self.inflight.pop(cmd.id, None)
            queue = self.queues.get(cmd.runner_id)
            if queue and cmd in queue:
                queue.remove(cmd)
            for frame in self.frames.values():
                if frame.pending is cmd:
                    frame.pending = None

    def settle(self, cmd: Command, outcome: Outcome) -> None:
        self.drop(cmd)
        if not cmd.reply.done():
            if cmd.spent_at is not None:
                _wt().finish_spend(cmd.account_id, cmd.spent_at, isinstance(outcome, BrowserReport) and outcome.ok)
                cmd.spent_at = None
            cmd.reply.set_result(outcome)

    def refuse(self, cmd: Command, refused: Problem) -> None:
        """A person's refused view never disrupts the bot's session or another viewer."""
        if cmd.attempt_id and not cmd.cleanup and refused.code in ("no_account", "stale_lease"):
            self.close_account(cmd.account_id, refused)
        else:
            self.settle(cmd, refused)

    def disconnect(self, runner_id: str) -> None:
        """A computer removed: its commands fail, its sessions and the frames they made are gone."""

        def run() -> None:
            with self.lock:
                cmds = [c for c in self.inflight.values() if c.runner_id == runner_id]
                cmds += self.queues.pop(runner_id, [])
                for account_id, facts in list(self.sessions.items()):
                    if facts.runner_id == runner_id:
                        facts.where = facts.runner_id = facts.computer = None
                        self.frames.pop(account_id, None)
            for cmd in cmds:
                self.settle(
                    cmd,
                    Problem(
                        "browser_host_offline",
                        "That computer was removed; open the website again on an available computer.",
                        409,
                    ),
                )

        self.soon(run)

    def close_account(self, account_id: str, refused: Problem | None = None) -> None:
        """Forget an invalidated account and close its browsers without sending another login value."""

        def run() -> None:
            with self.lock:
                pending = [cmd for cmd in self.inflight.values() if cmd.account_id == account_id]
                pending += [cmd for queue in self.queues.values() for cmd in queue if cmd.account_id == account_id]
                facts = self.sessions.pop(account_id, None)
                self.holds.pop(account_id, None)
                self.frames.pop(account_id, None)
                spots = {cmd.runner_id: (cmd.label, cmd.central, cmd.tool_id, cmd.sites) for cmd in pending}
                if facts is not None and facts.runner_id:
                    spots[facts.runner_id] = (
                        facts.computer or facts.runner_id,
                        facts.where == "central",
                        facts.tool_id,
                        facts.sites,
                    )
            for cmd in pending:
                self.settle(
                    cmd,
                    refused
                    or Problem(
                        "no_account", "This account changed; open the website again or ask an admin for access.", 403
                    ),
                )
            loop = self.loop
            if loop is None or loop.is_closed():
                return
            for rid, (label, central, tool_id, sites) in spots.items():
                close = Command(
                    uuid.uuid4().hex,
                    rid,
                    label,
                    central,
                    "",
                    account_id,
                    tool_id,
                    "close",
                    {},
                    sites,
                    None,
                    loop.create_future(),
                    cleanup=True,
                )
                # Cleanup never carries a secret and never restores session facts or a hold.
                self.enqueue(close)
                loop.call_later(
                    REPLY_WAIT,
                    self.settle,
                    close,
                    Problem(
                        "browser_timeout",
                        "The browser did not close in time; ask a person to reconnect the computer.",
                        504,
                    ),
                )

        self.soon(run)

    # -------------------------------------------------------------------- facts
    def note(self, cmd: Command, report: BrowserReport) -> None:
        """What a report says about the session (and, from the browser host, its newest picture)."""
        with self.lock:
            facts = self.sessions.setdefault(cmd.account_id, SessionFacts())
            # A report may already have settled, with its frame callback still on the event loop.
            if cmd.at < facts.reset_at:
                return
            facts.tool_id, facts.sites = cmd.tool_id, cmd.sites
            facts.where = "central" if cmd.central else "own"
            facts.runner_id, facts.computer = cmd.runner_id, cmd.label
            if cmd.by is not None:
                facts.by = cmd.by
                if cmd.by["kind"] == "bot":
                    facts.bot = cmd.by["id"]
            if report.url:
                facts.url = report.url
            if report.title is not None:
                facts.title = report.title
            if cmd.verb == "close" and report.ok:
                facts.where = facts.runner_id = facts.computer = None
            if cmd.verb == "screenshot" and report.ok and report.image:
                data = _b64(report.image)
                if data and data.startswith(b"\xff\xd8"):
                    frame = self.frames.setdefault(cmd.account_id, Frame())
                    width, height = jpeg_size(data)
                    frame.data, frame.at = data, time.monotonic()
                    frame.url = report.url or facts.url
                    frame.width, frame.height = report.width or width, report.height or height

    def facts(self, account_id: str) -> SessionFacts:
        with self.lock:
            return self.sessions.setdefault(account_id, SessionFacts())

    def needs_you(self, account_id: str, ask: str | None, by: Who) -> None:
        with self.lock:
            facts = self.sessions.setdefault(account_id, SessionFacts())
            facts.state, facts.ask, facts.by = "needs_you", ask, by

    def clear_needs_you(self, account_id: str, ask: str | None = None) -> None:
        """Needs you is over (its ask answered, control given back, the bot's next command worked): the state it
        replaced comes back. With `ask`, only when that is still the ask the state is for."""
        with self.lock:
            facts = self.sessions.get(account_id)
            if facts is None or facts.state != "needs_you" or (ask is not None and facts.ask != ask):
                return
            facts.state, facts.ask = "unknown", None

    def view(self, account_id: str, c: sqlite3.Connection | None = None) -> Session:
        with self.lock:
            facts = self.sessions.get(account_id)
            ask = facts.ask if facts is not None and facts.state == "needs_you" else None
        if c is not None and ask and not open_ask(c, ask):
            self.clear_needs_you(account_id, ask)  # answered (Done), withdrawn, or its task moved on
        held = self.holder(account_id)
        with self.lock:
            facts = self.sessions.get(account_id) or SessionFacts()
            state = facts.state
            by = facts.by
            if state == "needs_you" and not (held and held.person):
                pass
            elif held:
                state, by = "in_use", held.who
            else:
                state = "unknown"
            return {
                "state": state,
                "where": facts.where if facts.where in ("central", "own") else None,
                "computer": facts.computer,
                "by": by,
            }

    # -------------------------------------------------------------------- retries
    def recent_outcome(self, actor: str, key: str) -> "tuple[asyncio.Future[Outcome | dict[str, Any]], bool]":
        """The answer a retry of the same Idempotency-Key gets: the first call's (awaited if still running), and whether
        this call is that first one."""
        now = time.monotonic()
        with self.lock:
            self.recent = {k: v for k, v in self.recent.items() if now - v[0] < RECENT_KEEP}
            found = self.recent.get((actor, key))
            if found is not None:
                return found[1], False
            for old in list(self.recent)[: max(0, len(self.recent) - RECENT_MAX + 1)]:
                del self.recent[old]  # oldest first: a retry that late runs again
            fut: asyncio.Future[Outcome | dict[str, Any]] = asyncio.get_running_loop().create_future()
            self.recent[(actor, key)] = (now, fut)
            return fut, True


MAILBOX = Mailbox()


# ----------------------------------------------------------------------------------------------------- small helpers
def _b64(text: str) -> bytes | None:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None


def jpeg_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a JPEG's frame header, without decoding pixels; (0, 0) when none is found."""
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            break
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0xDA):
            break
        if 0xD0 <= marker <= 0xD7 or marker == 1:
            continue
        length = int.from_bytes(data[pos : pos + 2], "big")
        if length < 2 or pos + length > len(data):
            break
        if marker in (0xC0, 0xC1, 0xC2) and length >= 8:
            return int.from_bytes(data[pos + 5 : pos + 7], "big"), int.from_bytes(data[pos + 3 : pos + 5], "big")
        pos += length
    return 0, 0


def _initials(name: str) -> str:
    words = [w for w in re.split(r"[\s._@-]+", name) if w]
    return "".join(w[0] for w in words[:2]).upper() or "?"


def who_of(c: sqlite3.Connection, actor: str) -> Who:
    from . import names

    lookup: Any = cast(Any, names).lookup
    name = str(lookup(c, {actor}).get(actor) or H.actor_id(actor))
    kind = "bot" if actor.startswith("bot:") else "person"
    return {"subject": actor, "kind": kind, "id": H.actor_id(actor), "name": name, "initials": _initials(name)}


def page_of(url: str) -> str:
    """Host and path, never the query string: what Activity records of a page."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    return ((parts.hostname or "") + (parts.path or ""))[:400]


def first_url(sites: list[str]) -> str:
    site = sites[0] if sites else ""
    if site.startswith(("http://", "https://")):
        return site.rstrip("/") + "/"
    return "https://" + site.strip("/") + "/"


def _idle(request: Request, began: float) -> None:
    # A deliberate wait is not server processing (backend/app.py timing).
    request.state.idle_wait_ms = getattr(request.state, "idle_wait_ms", 0) + (time.perf_counter() - began) * 1000


def _wt() -> Any:
    from . import website_tools

    return website_tools


# ----------------------------------------------------------------------------------------------------- the browser host
def host_id(c: sqlite3.Connection) -> str | None:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    return str(row[0]) if row and row[0] else None


def _computer(c: sqlite3.Connection, runner_id: str | None) -> dict[str, Any] | None:
    if not runner_id:
        return None
    row = c.execute(
        "SELECT id,label,last_seen_at,capabilities FROM runners_with_state WHERE id=? AND revoked_at IS NULL",
        (runner_id,),
    ).fetchone()
    return dict(row) if row else None


def _online(row: dict[str, Any] | None) -> bool:
    return row is not None and _poll_fresh(str(row["id"]))


def _poll_fresh(runner_id: str) -> bool:
    with MAILBOX.lock:
        at = MAILBOX.polled_at.get(runner_id)
    return at is not None and time.monotonic() - at < POLL_FRESH


def _has_browser(row: dict[str, Any] | None) -> bool:
    return row is not None and CAPABILITY in (H._json(row.get("capabilities"), []) or [])


def host_view(c: sqlite3.Connection) -> Host | None:
    """The browser host for the tool page: `{runner_id, label, online}`, or None when no computer is picked."""
    rid = host_id(c)
    row = _computer(c, rid)
    if rid is None or row is None:
        return None
    return {"runner_id": rid, "label": str(row["label"] or rid), "online": _online(row)}


def session_view(account_id: str, c: sqlite3.Connection | None = None) -> Session:
    """What is known of an account's browser session, from memory: `unknown` when nothing is. With a connection, a
    `needs_you` whose ask is no longer open clears first."""
    return MAILBOX.view(account_id, c)


# An ask made before browser asks were @mentions, still waiting: not withdrawn, on its task's current visit, with no
# standing answer (backend/task_privacy.py _ASKERS reads the same).
_OPEN_ASK = (
    "SELECT 1 FROM requirements r JOIN visits v ON v.id=r.visit_id "
    "WHERE r.withdrawn_at IS NULL AND v.left_at IS NULL AND NOT EXISTS (SELECT 1 FROM answers a "
    "WHERE a.requirement_id=r.id AND a.visit_id=v.id AND a.undone_at IS NULL AND a.answer NOT IN ('give','again'))"
)
# What a browser ask says after the bot's own line.
BROWSER_HELP = "Open the browser below, finish there, then reply Done."


def open_ask(c: sqlite3.Connection, ask: str) -> bool:
    """Whether a "needs you" ask is still open: the bot's comment that @mentions the person (person_asks.open_mention:
    until they post in its chat), or an older ask's requirement."""
    from . import person_asks

    if person_asks.open_mention(c, ask):
        return True
    return c.execute(_OPEN_ASK + " AND r.id=? LIMIT 1", (ask,)).fetchone() is not None


def asks_person(c: sqlite3.Connection, show: str, person: str) -> bool:
    """Whether an open "needs you" ask that shows `show` (`browser:<tool>/<account>`) waits on `person`: the bot's
    comment that @mentions them (`open_ask`), or an older ask's requirement."""
    from . import person_asks

    asked = c.execute(
        "SELECT id FROM messages WHERE json_extract(refs, '$.asks')=? AND deleted_at IS NULL "
        "AND EXISTS (SELECT 1 FROM json_each(refs, '$.shows') s WHERE s.value=?)",
        (person, show),
    )
    if any(person_asks.open_mention(c, str(r[0])) for r in asked):
        return True
    return (
        c.execute(
            _OPEN_ASK + " AND r.person_id=? AND r.shows IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM json_each(r.shows) s WHERE s.value=?) LIMIT 1",
            (person, show),
        ).fetchone()
        is not None
    )


def health_problem(c: sqlite3.Connection) -> str | None:
    """Health's line about the browser host, or None when there is none to say (no host, or a host that is fine)."""
    row = c.execute(
        "SELECT m.value AS picked,r.id,r.label,r.last_seen_at,r.capabilities,r.revoked_at FROM registry_metadata m "
        "LEFT JOIN runners_with_state r ON r.id=m.value WHERE m.key=?",
        (KEY,),
    ).fetchone()
    if not row:
        return None
    found = cast(dict[str, Any], dict(row))
    if not found.get("id") or found.get("revoked_at"):
        return "The browser host was removed: pick another computer in Settings > Computers."
    label = str(found["label"] or found["id"])
    if not _online(found):
        return f"Browser host offline: {label} is not polling for browser commands, so website tools that run centrally wait."
    if not _has_browser(found):
        return f"Chrome missing on {label}: install Google Chrome (Chromium on Linux) there so website tools can run."
    return None


def check_placement(c: sqlite3.Connection, bot: str, runner_id: str) -> None:
    """Refuse putting a bot on the browser host: its Chrome profiles hold signed-in sessions every bot there could
    reach. The Tools Manager is the one bot it takes."""
    if host_id(c) != runner_id:
        return
    found: dict[str, Any] = dict(H.bot(c, bot) or {})
    slug = str(found.get("slug") or bot)
    if TOOLS_MANAGER in (bot, slug):
        return
    raise Problem(
        "browser_host",
        f"This computer is the browser host, whose signed-in browsers every bot on it could reach, so {slug} cannot "
        "go there; pick another computer, or stop using this one as the browser host (Settings > Computers).",
        409,
    )


def set_host(c: sqlite3.Connection, actor: str, runner_id: str, on: bool) -> dict[str, Any]:
    before = host_id(c)
    if on:
        from .compute_pool import homed_on

        # A guest on a pool computer that comes back here counts as this computer's.
        guests = homed_on(c, runner_id)
        others = [
            str(r[0])
            for r in c.execute(
                "SELECT b.slug FROM bots b WHERE b.state<>'archived' AND (b.id IN "
                f"(SELECT bot FROM assignments WHERE runner_id=?) OR b.id IN ({','.join('?' * len(guests))})) "
                "ORDER BY b.slug",
                (runner_id, *guests),
            )
            if r[0] != TOOLS_MANAGER
        ]
        if others:
            raise Problem("browser_host", "Move these bots to another computer first: " + ", ".join(others) + ".", 409)
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (KEY, runner_id),
        )
    else:
        c.execute("DELETE FROM registry_metadata WHERE key=? AND value=?", (KEY, runner_id))
    if before != host_id(c):
        with MAILBOX.lock:
            accounts = [aid for aid, facts in MAILBOX.sessions.items() if facts.where == "central"]
        for account_id in accounts:
            MAILBOX.close_account(
                account_id,
                Problem("browser_host_offline", "The browser moved to another computer; open the website again.", 409),
            )
    H.event(c, actor, "runner.browser_host", runner_id, {"on": on})
    return {"on": on}


def disconnect(runner_id: str) -> None:
    """A removed computer's commands, sessions and frames go (backend/computers.py disconnect)."""
    MAILBOX.disconnect(runner_id)


def close_account(account_id: str) -> None:
    MAILBOX.close_account(account_id)


# ----------------------------------------------------------------------------------------------------- placement
@dataclass
class Place:
    runner_id: str
    label: str
    central: bool


class _Reconnecting(Problem):
    def __init__(self, runner_id: str, label: str):
        self.runner_id = runner_id
        super().__init__(
            "browser_host_offline",
            f"{label} is offline for browser commands. When it reconnects, open the website again or retry a read.",
            409,
            retryable=True,
            extra={"computer": label},
        )


async def _when_polling[T](request: Request, prepare: Callable[[], T]) -> T:
    """Wait only before enqueue, outside the database transaction. Never repeat a delivered command."""
    try:
        return await asyncio.to_thread(prepare)
    except _Reconnecting as gap:
        rid = gap.runner_id
        # A poll may have arrived while the worker thread was returning the refusal.
        if not _poll_fresh(rid):
            arrived = MAILBOX.arrivals.setdefault(rid, asyncio.Event())
            began = time.perf_counter()
            try:
                await asyncio.wait_for(arrived.wait(), RECONNECT_WAIT)
            except TimeoutError:
                raise gap from None
            finally:
                _idle(request, began)
    return await asyncio.to_thread(prepare)


def _offline(row: dict[str, Any] | None) -> Problem:
    if row is None:
        return Problem(
            "browser_host_offline",
            "No computer is the browser host; ask an admin to pick one in Settings > Computers.",
            409,
        )
    label = str(row["label"] or row["id"])
    if _has_browser(row) and runner_online.is_online(row["last_seen_at"]):
        return _Reconnecting(str(row["id"]), label)
    why = f"Chrome is missing on {label}" if not _has_browser(row) else f"{label} is offline"
    return Problem(
        "browser_host_offline",
        why + "; ask an admin to check it in Settings > Computers.",
        409,
        extra={"computer": label},
    )


def central(c: sqlite3.Connection) -> Place:
    row = _computer(c, host_id(c))
    if row is None or not _online(row) or not _has_browser(row):
        raise _offline(row)
    return Place(str(row["id"]), str(row["label"] or row["id"]), True)


def session_place(c: sqlite3.Connection, picked: Any, who: Any = None) -> Place:
    """A browser stays on its computer until open chooses again; person viewers follow that same session."""
    facts = MAILBOX.facts(str(picked["account_id"]))
    row = _computer(c, facts.runner_id)
    if row is not None and _has_browser(row):
        central = facts.where == "central"
        allowed = host_id(c) == facts.runner_id if central else not picked["central_only"]
        if allowed and (who is None or central or who.runner_id == facts.runner_id):
            if not _online(row):
                raise _offline(row)
            return Place(str(row["id"]), str(row["label"] or row["id"]), central)
    raise Problem("browser_host_offline", "This browser session is unavailable; open the website again.", 409)


def place(c: sqlite3.Connection, who: Any, picked: Any, verb: str) -> Place:
    """Where this caller's command runs: the browser host, else (unless central only) the caller's own computer."""
    central_only = bool(picked["central_only"])
    own = _computer(c, who.runner_id)
    own_ok = own is not None and _online(own) and _has_browser(own)
    if verb == "copy":
        if central_only:
            raise Problem(
                "central_only", "This login stays on the browser host; use tico login fill instead of copy.", 403
            )
        if not own_ok or own is None:
            raise Problem(
                "no_browser",
                "This computer cannot run Chrome; ask a person to install Chrome here before copying a login.",
                409,
            )
        return Place(str(own["id"]), str(own["label"] or own["id"]), False)
    if verb != "open" and (verb != "reset" or MAILBOX.facts(str(picked["account_id"])).runner_id):
        return session_place(c, picked, who)
    host = _computer(c, host_id(c))
    if host is not None and _online(host) and _has_browser(host):
        return Place(str(host["id"]), str(host["label"] or host["id"]), True)
    if central_only or (host is not None and not own_ok):
        raise _offline(host)
    if own_ok and own is not None:
        return Place(str(own["id"]), str(own["label"] or own["id"]), False)
    raise Problem(
        "no_browser",
        "No computer can run this browser; ask an admin to pick a browser host in Settings > Computers.",
        409,
    )


# ----------------------------------------------------------------------------------------------------- verbs
def _text(args: dict[str, Any], name: str, limit: int, required: bool = True) -> str | None:
    value = args.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > limit:
        raise Problem("invalid_request", f"Provide {name} as text with 1 to {limit} characters.", 422)
    return value


def _ref(args: dict[str, Any], required: bool = True) -> str | None:
    ref = _text(args, "ref", 40, required)
    if ref is not None and not REF.fullmatch(ref):
        raise Problem("invalid_request", "Use an element reference from tico browser read, such as e12.", 422)
    return ref


def clean_args(verb: str, args: dict[str, Any], sites: list[str], site_matches: Callable[..., bool]) -> dict[str, Any]:
    """The arguments the computer gets, checked; an open's address must be one of the tool's sites."""
    if verb == "reset":
        return {"url": first_url(sites)}
    if verb == "open":
        url = _text(args, "url", 4000, required=False) or first_url(sites)
        if not url.startswith(("https://", "http://")) or not site_matches(sites, url):
            raise Problem(
                "not_on_site",
                "That address is outside this website tool's sites; open one of its listed sites from Tools.",
                422,
            )
        return {"url": url}
    if verb == "click":
        return {"ref": _ref(args)}
    if verb == "type":
        out: dict[str, Any] = {"ref": _ref(args), "text": _text(args, "text", MAX_TEXT)}
        if args.get("submit"):
            out["submit"] = True
        return out
    if verb == "press":
        return {"key": _text(args, "key", 40)}
    if verb == "scroll":
        dy = args.get("dy", 600)
        if not isinstance(dy, int) or isinstance(dy, bool) or not -100_000 <= dy <= 100_000:
            raise Problem("invalid_request", "Provide dy as a whole number of pixels between -100000 and 100000.", 422)
        return {"dy": dy}
    if verb in ("fill", "copy"):
        what = args.get("field")
        if what not in FIELDS:
            raise Problem("invalid_request", "Choose username, password or code for field.", 422)
        out = {"field": what}
        if verb == "fill" and (ref := _ref(args, required=False)):
            out["ref"] = ref
        return out
    if verb == "upload":
        data = _text(args, "data", MAX_UPLOAD * 4 // 3 + 4)
        if data is None or _b64(data) is None:
            raise Problem("invalid_request", "Send the file's bytes as base64 in data.", 422)
        return {"ref": _ref(args), "name": _text(args, "name", 255), "data": data}
    return {}


# ----------------------------------------------------------------------------------------------------- waiting
async def wait_reply(request: Request, cmd: Command, within: float) -> BrowserReport:
    """The computer's report, or a Problem: 504 `browser_timeout` once `within` seconds pass. However the wait ends (a
    timeout, the caller gone or cancelled) the command is settled and leaves the queue: nothing piles up for a computer
    that is offline."""
    began = time.perf_counter()
    deadline = cmd.deadline_at = min(cmd.deadline_at, time.monotonic() + within)
    next_step = (
        "open the website again" if cmd.verb in ("open", "reset") else "read the page before repeating any action"
    )
    if cmd.attempt_id:
        next_step += (
            ". If Chrome stays stuck, run tico browser reset <site>. For a sign-in challenge use tico browser needs-you"
        )
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Problem(
                    "browser_timeout",
                    f"{cmd.label} did not answer within {int(within)} seconds; {next_step}.",
                    504,
                )
            try:
                outcome = await asyncio.wait_for(asyncio.shield(cmd.reply), min(left, GONE_CHECK))
                break
            except TimeoutError:
                if time.monotonic() >= deadline:
                    continue
                check = getattr(request.app.state, "browser_check", None) if hasattr(request, "app") else None
                if check is not None:
                    refused = await asyncio.to_thread(check, cmd)
                    if refused is not None:
                        MAILBOX.refuse(cmd, refused)
                        raise refused from None
                if await request.is_disconnected():
                    raise Problem(
                        "gone",
                        "The caller disconnected before the browser answered; reconnect and open the website again.",
                        499,
                    ) from None
    finally:
        _idle(request, began)
        if not cmd.reply.done():
            MAILBOX.settle(
                cmd,
                Problem(
                    "browser_timeout",
                    f"The browser did not answer in time; {next_step}.",
                    504,
                ),
            )
    if isinstance(outcome, Problem):
        raise outcome
    return _checked_report(cmd, outcome, next_step)


def _checked_report(cmd: Command, outcome: BrowserReport, next_step: str) -> BrowserReport:
    if not outcome.ok:
        # The computer supplies a code, never the refusal sentence: page text and login values cannot become errors.
        details = {
            "stale_ref": "That element is gone; run tico browser read and use a current reference.",
            "not_on_site": "This page is outside the website tool's sites; open a listed site before filling a login.",
            "not_a_password_field": "That field is not a password box; run tico browser read and choose the password box.",
            "no_field": "No matching sign-in field was found; run tico browser read and choose a field reference.",
            "focus_changed": "The page moved focus before filling; run tico browser read and choose the field again.",
            "no_value": "No login value was supplied; ask a person to replace this account's login in Tools.",
            "no_history": "This tab has no previous page; open the page you want with tico browser open.",
            "no_download": "This browser has no finished download; start the download on the page, wait for it to finish and try again.",
            "too_large": "This file exceeds the size limit; ask a person to transfer it directly on the website.",
            "upload_failed": "The browser could not attach that file; read the page, choose the file field and try again.",
            "no_clipboard": "This computer has no available clipboard; use tico login fill instead of copy.",
            "no_chrome": "Chrome is unavailable on this computer; ask a person to install Chrome or pick another browser host.",
            "navigation_failed": "The browser could not open that page; check the address and try tico browser open again.",
            "browser_timeout": f"The browser did not finish in time; {next_step}.",
            "browser_failed": "The browser could not start. Run tico browser reset <site> or ask a person to check Chrome on this computer.",
            "page_error": "The browser could not read this page; reopen the website and try again.",
            "bad_request": "The computer could not understand that command; check the browser command's arguments and try again.",
            "screenshot_failed": "The browser could not capture this page; read or reopen the page and try again.",
            "session_lost": "This browser restarted; open the website again.",
        }
        code = str(outcome.error) if outcome.error in details else "browser_error"
        detail = details.get(
            code, "The browser could not do that; run tico browser read to check the page before trying again."
        )
        raise Problem(
            code,
            detail,
            422 if code in REQUEST_ERRORS else 409,
            retryable=code == "browser_timeout" and cmd.verb == "open",
        )
    return outcome


def _new(
    loop: asyncio.AbstractEventLoop,
    spot: Place,
    picked: Any,
    verb: str,
    args: dict[str, Any],
    value: str | None = None,
    attempt_id: str = "",
    by: Who | None = None,
    identity: Any = None,
) -> Command:
    return Command(
        id=uuid.uuid4().hex,
        runner_id=spot.runner_id,
        label=spot.label,
        central=spot.central,
        attempt_id=attempt_id,
        account_id=str(picked["account_id"]),
        tool_id=str(picked["tool_id"]),
        verb=verb,
        args=args,
        sites=list(picked["sites"]),
        value=value,
        reply=loop.create_future(),
        by=by,
        identity=identity,
    )


# ----------------------------------------------------------------------------------------------------- routes
def _read(store: "Store") -> AbstractContextManager[sqlite3.Connection]:
    return cast(AbstractContextManager[sqlite3.Connection], store.read())


def _write(store: "Store") -> AbstractContextManager[sqlite3.Connection]:
    return cast(AbstractContextManager[sqlite3.Connection], store.transaction())


def _vault(request: Request) -> "Vault":
    vault: Vault = request.app.state.vault
    return vault


def _driver(who: Any) -> None:
    """A run's own call: a bot's turn, or the Assistant's turn acting for its person. Never a person's agent token,
    an external agent's credential or a computer."""
    if (
        who.role not in ("bot", "owner", "human")
        or not who.attempt_id
        or not who.runner_id
        or who.agent
        or (who.via and who.via != "assistant")
    ):
        raise Problem(
            "forbidden", "Run browser commands from a bot's live turn, or open the browser yourself in Tico.", 403
        )


def _person(who: Any) -> None:
    if who.role not in ("owner", "human") or who.via or who.via_token or who.attempt_id:
        raise Problem("forbidden", "Open the browser yourself while signed in to Tico.", 403)


def _log(store: "Store", picked: Any, who: Any, verb: str, page: str, where: str, result: str = "use") -> None:
    with _write(store) as c:
        _wt().log(c, picked, who, verb, page, where, result)


async def _once(request: Request, actor: str, run: "Callable[[], Any]", keep: bool = True) -> Any:
    """Run `run` once per Idempotency-Key: a retry gets the first call's answer, awaited if it is still running.
    Without `keep` (a page's text, a picture, a file) the answer is not kept: a retry of one that ran is refused."""
    key = request.headers.get("idempotency-key") or ""
    if not 1 <= len(key) <= 200:
        return await run()
    fut, first = MAILBOX.recent_outcome(actor, key)
    if not first:
        outcome = await asyncio.shield(fut)
        if isinstance(outcome, Problem):
            raise outcome
        return outcome
    try:
        answer = await run()
    except Problem as refused:
        fut.set_result(refused)
        raise
    except BaseException:
        fut.cancel()
        with MAILBOX.lock:
            MAILBOX.recent.pop((actor, key), None)
        raise
    fut.set_result(
        answer
        if keep
        else Problem(
            "already_ran",
            "That command already ran; send a new command with a new Idempotency-Key to repeat it.",
            409,
        )
    )
    return answer


router = api_routing.router()


# ------------------------------------------------------------------------------------------------ a bot's verbs
@router.post("/api/v2/browser/commands")
# A website tool's upload, 10 MB in base64.
@api_routing.guarded(body_limit=api_routing.BodyLimit(14_200_000))
async def browser_command(request: Request, body: BrowserCommand, deps: Injected) -> Any:
    """One verb on a website tool's browser for the bot in this turn (integrations/website.md)."""
    store = deps.store
    who = request.state.identity
    _driver(who)
    loop = MAILBOX.bind()

    def allowed() -> None:
        with _read(store) as c:
            AUTH.validate_identity(c, who)
            _wt().pick(c, who, body.site)

    # A retry receipt never overrides a grant revoked since the original command.
    await asyncio.to_thread(allowed)
    return await _once(
        request, who.actor, lambda: _run_command(store, request, who, body, loop), keep=body.verb not in UNKEPT
    )


async def _run_command(
    store: "Store", request: Request, who: Any, body: BrowserCommand, loop: asyncio.AbstractEventLoop
) -> Any:
    wt = _wt()

    def prepare() -> tuple[Any, Command | None, dict[str, Any] | None]:
        with _write(store) as c:
            AUTH.validate_identity(c, who)
            picked = wt.pick(c, who, body.site)
            verb = body.verb
            if verb == "code":
                if picked["central_only"]:
                    raise Problem(
                        "central_only",
                        "This website's codes stay on the browser host; use tico login fill instead of showing the code.",
                        403,
                    )
                code = str(wt.secret(c, _vault(request), picked["account_id"], "code"))
                wt.log(c, picked, who, "code", page_of(first_url(list(picked["sites"]))), "own")
                left = int(wt.expires_in(c, _vault(request), picked["account_id"]))
                return picked, None, {"ok": True, "where": "own", "text": code, "expires_in": left}
            args = clean_args(verb, body.args, list(picked["sites"]), wt.site_matches)
            if verb in ("fill", "copy"):
                wt.require_value(picked, str(args["field"]))  # before the browser is held or placed
            spot = place(c, who, picked, verb)
            by = who_of(c, who.actor)
            if verb != "copy":
                MAILBOX.take(str(picked["account_id"]), who.actor, by)
            value = (
                str(wt.secret(c, _vault(request), picked["account_id"], args["field"], charge=verb != "fill"))
                if verb in ("fill", "copy")
                else None
            )
            if value is not None:
                MAILBOX.remember(str(picked["account_id"]), str(args["field"]), value)
            cmd = _new(loop, spot, picked, verb, args, value, who.attempt_id, by, who)
            if verb == "fill" and args["field"] in ("password", "code"):
                cmd.spent_at = wt.spend(str(picked["account_id"]))
            return picked, cmd, None

    picked, cmd, answered = await _when_polling(request, prepare)
    if answered is not None:
        MAILBOX.clear_needs_you(str(picked["account_id"]))
        return answered
    assert cmd is not None
    try:
        MAILBOX.enqueue(cmd)
    except Problem as refused:
        MAILBOX.settle(cmd, refused)
        raise
    where = "central" if cmd.central else "own"
    try:
        report = await wait_reply(request, cmd, REPLY_WAIT)
    except Problem as refused:
        if cmd.verb == "fill" and refused.code in REQUEST_ERRORS:
            await asyncio.to_thread(
                _log, store, picked, who, "fill", page_of(MAILBOX.facts(cmd.account_id).url), where, "refused"
            )
        raise
    finally:
        if cmd.verb == "close":
            MAILBOX.release(cmd.account_id, who.actor)
    # Scrubbed again here as well as on arrival: a value sent after the report came in is still kept out.
    report = MAILBOX.scrub_report(cmd.account_id, report, cmd.value)
    await _still_allowed(store, cmd)
    if cmd.verb != "copy":
        MAILBOX.note(cmd, report)
    MAILBOX.clear_needs_you(cmd.account_id)  # the bot is past what it needed a person for
    if cmd.verb in LOGGED:
        page = page_of(
            report.url
            or (cmd.args.get("url") if cmd.verb in ("open", "reset") else "")
            or MAILBOX.facts(cmd.account_id).url
        )
        await asyncio.to_thread(_log, store, picked, who, cmd.verb, page, where)
    out: dict[str, Any] = {"ok": True, "where": where}
    if cmd.verb in ("read",) and report.text is not None:
        out["text"] = report.text
    if cmd.verb == "screenshot" and report.image:
        out["image"] = report.image
    if cmd.verb == "download":
        if cmd.file is None:
            raise Problem(
                "no_download",
                "This browser has no finished download; start the download on the page, wait for it to finish and try again.",
                409,
            )
        name = MAILBOX.scrub(cmd.account_id, cmd.file[0]) or "download"
        out["file"] = {"name": name, "data": base64.b64encode(cmd.file[1]).decode()}
    if report.url is not None:
        out["url"] = report.url
    if report.title is not None:
        out["title"] = report.title
    return out


@router.post("/api/v2/browser/needs-you")
def browser_needs_you(request: Request, body: BrowserNeedsYou, deps: Injected) -> Any:
    """A bot stuck on a website's text code, captcha or new-device check asks a person, on its task, to take over the
    browser: its comment that @mentions them (person_asks.mention) and shows the live view (`browser:<tool>/<account>`,
    the comment's refs.shows); their reply ("Done") ends it. `requirement_id` is the comment's id."""
    store, auth, mutate = deps.store, deps.auth, deps.mutate
    who = request.state.identity
    if who.role != "bot" or not who.attempt_id or who.agent:
        raise Problem("forbidden", "Ask for browser help from a bot's live turn on a task.", 403)
    wt = _wt()

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        from . import reconnects

        picked = wt.pick(c, who, body.site)
        task = _turn_task(auth, c, who, body.task)
        if task is None:
            raise Problem(
                "needs_a_task",
                "Asking a person needs a task: name one of your open tasks (--task), or create one and ask from it.",
                409,
            )
        holder = str(picked.get("holder") or "")
        person = (
            holder
            if holder.startswith("human:")
            else cast(Any, reconnects).person_for(c, store.settings, H.actor_id(who.actor), task)
        )
        if not person:
            raise Problem(
                "no_person",
                "Nobody who can read this task can take over the browser; ask an admin to assign a person to help.",
                409,
            )
        from . import person_asks

        # The bot's own line, checked as any question's words are; the rest of the comment is Tico's.
        plain = H.plain_ask_refusal(body.line)
        if plain:
            H.refuse(c, who.actor, "lint", plain)
        said = person_asks.mention(
            c,
            who.actor,
            task["id"],
            person,
            f"{body.line.strip()}\n\n{BROWSER_HELP}",
            let_in=False,  # who holds the browser is not let into a private task they may not read
            refs={"shows": [f"browser:{picked['tool_id']}/{picked['account_id']}"]},
        )
        wait = str(said["id"])
        facts = MAILBOX.facts(str(picked["account_id"]))
        MAILBOX.needs_you(str(picked["account_id"]), wait, who_of(c, who.actor))
        wt.log(c, picked, who, "needs_you", page_of(facts.url), facts.where or "central")
        return {"requirement_id": wait}

    return mutate(request, body, work)


def _turn_task(auth: "Auth", c: sqlite3.Connection, who: Any, named: str | None) -> dict[str, Any] | None:
    """The live task the bot in this turn owns: the one it names, else the task its turn's message is on."""
    # A named task may be a short id or `#number`, as everywhere a bot names a task.
    task_id = cast(str | None, auth.resolve_task(c, who, named)) if named else None  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
    if not task_id:
        row = c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (who.attempt_id,)
        ).fetchone()
        msg = cast(dict[str, Any] | None, H.message(c, row[0]) if row else None)
        if msg:
            conversation = cast(dict[str, Any], H.conversation(c, msg["conversation_id"]) or {})
            refs = cast(dict[str, Any], msg.get("refs") or {})
            task_id = conversation.get("task_id") or H._task_ref(refs.get("task"))
    task = cast(dict[str, Any] | None, H.task(c, task_id) if task_id else None)
    if task and task["owner_id"] == who.actor and task["status"] in H.ACTIVE_STATUSES:
        return task
    return None


# ------------------------------------------------------------------------------------------------ a computer's side
@router.get("/api/v2/runner-browser-commands")
async def runner_browser_commands(request: Request, deps: Injected, wait: float = POLL_WAIT) -> Any:
    """The browser commands queued for this computer: at once when there are some, else [] after `wait` seconds.
    Only the browser host's own, and an own session's while its run is live, are handed out."""
    who = request.state.identity
    if who.role != "runner":
        raise Problem(
            "identity", "Use this computer's current runner token, or ask a person to reconnect the computer.", 403
        )
    runner_id = str(who.runner_id)
    MAILBOX.bind()
    deadline = time.monotonic() + max(0.0, min(wait, POLL_WAIT))
    waker = MAILBOX.waker(runner_id)
    mine = MAILBOX.poll(runner_id)
    try:
        return await _collect(request, deps.store, runner_id, mine, waker, deadline)
    finally:
        with MAILBOX.lock:
            if MAILBOX.current(runner_id, mine):
                MAILBOX.polled_at[runner_id] = time.monotonic()


async def _collect(
    request: Request, store: "Store", runner_id: str, mine: int, waker: asyncio.Event, deadline: float
) -> dict[str, Any]:
    while True:
        waker.clear()
        if not MAILBOX.current(runner_id, mine):
            return {"commands": []}
        queued = MAILBOX.queued(runner_id)
        if queued:
            refused = await asyncio.to_thread(_check_commands, store, queued)
            if not MAILBOX.current(runner_id, mine):
                return {"commands": []}
            for cmd in queued:
                if cmd.id in refused:
                    MAILBOX.refuse(cmd, refused[cmd.id])
            taken = MAILBOX.hand_out(runner_id, {cmd.id for cmd in queued if cmd.id not in refused})
            if taken:
                return {"commands": [cmd.payload() for cmd in taken]}
        left = deadline - time.monotonic()
        if left <= 0 or await request.is_disconnected():
            return {"commands": []}
        began = time.perf_counter()
        try:
            await asyncio.wait_for(waker.wait(), min(left, 5.0))
        except TimeoutError:
            pass
        finally:
            _idle(request, began)


def _check_commands(store: "Store", cmds: list[Command]) -> dict[str, Problem]:
    refused: dict[str, Problem] = {}
    with _read(store) as c:
        for cmd in cmds:
            try:
                _check(c, cmd)
            except Problem as problem:
                refused[cmd.id] = problem
    return refused


def _check(c: sqlite3.Connection, cmd: Command) -> None:
    if time.monotonic() >= cmd.deadline_at:
        raise Problem("browser_timeout", "This browser command expired; open the website again.", 504)
    computer = _computer(c, cmd.runner_id)
    if computer is not None and not _online(computer):
        raise _offline(computer)
    if computer is None or not _has_browser(computer):
        raise Problem("browser_host_offline", "This browser session is unavailable; open the website again.", 409)
    if cmd.cleanup:
        return
    refused = MAILBOX.control_problem(cmd)
    if refused is not None:
        raise refused
    if cmd.central and host_id(c) != cmd.runner_id:
        raise Problem("browser_host_offline", "The browser moved to another computer; open the website again.", 409)
    if cmd.identity is not None:
        AUTH.validate_identity(c, cmd.identity)
        if cmd.attempt_id:
            picked = _wt().authorize(c, cmd.identity, cmd.tool_id, cmd.account_id)
        else:
            picked = _wt().picked_account(c, cmd.identity, cmd.tool_id, cmd.account_id)
            if not cmd.central and session_place(c, picked).runner_id != cmd.runner_id:
                raise Problem("browser_host_offline", "This browser session moved; open the website again.", 409)
        if list(picked["sites"]) != cmd.sites or (picked["central_only"] and not cmd.central):
            raise Problem("no_account", "This website changed; open it again before continuing.", 403)
    if (
        not cmd.central
        and cmd.attempt_id
        and not c.execute(
            "SELECT 1 FROM attempts WHERE id=? AND runner_id=? AND state IN ('leased','running') AND lease_until>?",
            (cmd.attempt_id, cmd.runner_id, H.now()),
        ).fetchone()
    ):
        raise Problem("stale_lease", "Execution ownership expired; stop work and reconnect.", 409)


def _check_one(store: "Store", cmd: Command) -> Problem | None:
    return _check_commands(store, [cmd]).get(cmd.id)


async def _still_allowed(store: "Store", cmd: Command) -> None:
    refused = await asyncio.to_thread(_check_one, store, cmd)
    if refused is not None:
        MAILBOX.refuse(cmd, refused)
        raise refused


def _delivered(request: Request, cid: str) -> Command:
    who = request.state.identity
    if who.role != "runner":
        raise Problem(
            "identity", "Use this computer's current runner token, or ask a person to reconnect the computer.", 403
        )
    with MAILBOX.lock:
        cmd = MAILBOX.inflight.get(cid)
    if cmd is None or cmd.runner_id != who.runner_id:
        raise Problem(
            "not_found",
            "This browser command no longer waits for this computer; collect a new command instead of reporting it again.",
            404,
        )
    return cmd


@router.post("/api/v2/runner-browser-commands/{cid}/report")
async def runner_browser_report(request: Request, cid: str, body: BrowserReport, deps: Injected) -> Any:
    """A computer's answer to one command it collected."""
    cmd = _delivered(request, cid)
    await _still_allowed(deps.store, cmd)
    if body.image is not None and (_b64(body.image) or b"")[:2] != b"\xff\xd8":
        body = body.model_copy(update={"image": None, "ok": False, "error": "screenshot_failed"})
    MAILBOX.settle(cmd, MAILBOX.scrub_report(cmd.account_id, body, cmd.value))
    return {"ok": True}


@router.post("/api/v2/runner-browser-commands/{cid}/file")
# A website tool's download, from the computer.
@api_routing.guarded(body_limit=api_routing.BodyLimit(20_100_000))
async def runner_browser_file(request: Request, cid: str, deps: Injected, name: str = "download") -> Any:
    """A download's bytes, sent before its report (at most MAX_FILE bytes)."""
    cmd = _delivered(request, cid)
    await _still_allowed(deps.store, cmd)
    if cmd.verb != "download":
        raise Problem("not_found", "This command is not a download; send file bytes only for a download command.", 404)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_FILE:
            raise Problem(
                "too_large", "This download exceeds 50 MB; ask a person to get it directly from the website.", 413
            )
        data.extend(chunk)
    clean = re.sub(r"[^\w .()-]+", "_", name).strip()[:200] or "download"
    cmd.file = (clean, bytes(data))
    return {"ok": True}


# ------------------------------------------------------------------------------------------------ a person's view
_BASE = "/api/v2/website-tools/{tool_id}/accounts/{account_id}/browser"
_VIEW_ERRORS = {
    "403": error("Only a signed-in person can use the live view"),
    "404": error("The website account is unavailable to this person"),
    "409": error("The browser is unavailable or in use. A reconnecting host sets retryable"),
    "504": error("The browser did not answer in time"),
}


def _viewer(store: "Store", request: Request, tool_id: str, account_id: str) -> Any:
    who = request.state.identity
    _person(who)
    with _read(store) as c:
        return _wt().picked_account(c, who, tool_id, account_id)


def _view_place(store: "Store", picked: Any, *, reset: bool = False) -> Place:
    with _read(store) as c:
        if reset and MAILBOX.facts(str(picked["account_id"])).runner_id:
            return session_place(c, picked)
        try:
            return session_place(c, picked)
        except _Reconnecting:
            raise
        except Problem:
            pass
        return central(c)


@router.post(
    _BASE,
    **api_v2(
        "Tools",
        "openWebsiteBrowser",
        "Open, or wake, the account's browser for your live view: on the computer its session runs on, else the browser host. A live session is woken without changing its page",
        "BrowserOpened",
        responses=_VIEW_ERRORS,
    ),
)
async def browser_open(request: Request, tool_id: str, account_id: str, body: BrowserOpen, deps: Injected) -> Any:
    """Wake an existing session for the person's live view, or open one on the browser host."""
    picked = await asyncio.to_thread(_viewer, deps.store, request, tool_id, account_id)
    return await _open_view(request, deps.store, picked, reset=False)


@router.post(
    _BASE + "/reset",
    **api_v2(
        "Tools",
        "resetWebsiteBrowser",
        "Restart the account's browser and open the first site, keeping the saved sign-in",
        "BrowserOpened",
        responses=_VIEW_ERRORS,
    ),
)
async def browser_reset(request: Request, tool_id: str, account_id: str, body: BrowserOpen, deps: Injected) -> Any:
    """Only a person with access to this live view can restart its browser."""
    picked = await asyncio.to_thread(_viewer, deps.store, request, tool_id, account_id)
    return await _once(
        request, request.state.identity.actor, lambda: _open_view(request, deps.store, picked, reset=True)
    )


async def _open_view(request: Request, store: "Store", picked: Any, *, reset: bool) -> Any:
    who = request.state.identity
    loop = MAILBOX.bind()
    account_id = str(picked["account_id"])
    spot = await _when_polling(request, partial(_view_place, store, picked, reset=reset))
    facts = MAILBOX.facts(account_id)
    sites = list(picked["sites"])
    url = facts.url if not reset and facts.url and _wt().site_matches(sites, facts.url) else first_url(sites)
    verb = "reset" if reset else "open"
    args = {"url": url} if reset else {"url": url, "keep": True}
    by = await asyncio.to_thread(lambda: _with_read(store, lambda c: who_of(c, who.actor)))
    cmd = _new(loop, spot, picked, verb, args, by=by, identity=who)
    held = MAILBOX.holder(account_id)
    if reset:
        MAILBOX.take(account_id, who.actor, by, person=True)
    try:
        MAILBOX.enqueue(cmd)
        report = await wait_reply(request, cmd, REPLY_WAIT)
    finally:
        if reset and not (held and held.person):
            MAILBOX.release(account_id, who.actor, person=True)
    MAILBOX.note(cmd, report)
    where = "central" if spot.central else "own"
    await asyncio.to_thread(_log, store, picked, who, verb, page_of(report.url or facts.url or url), where)
    with MAILBOX.lock:
        frame = MAILBOX.frames.get(account_id)
        if frame:
            frame.issued = 0.0
    return {"ok": True, "where": where}


def _with_read(store: "Store", fn: Callable[[sqlite3.Connection], Any]) -> Any:
    with _read(store) as c:
        return fn(c)


@router.get(
    _BASE + "/frame",
    response_class=Response,
    responses={
        200: {"description": "The newest picture of the page", "content": {"image/jpeg": {}}},
        204: {"description": "No picture yet"},
    },
    **api_v2(
        "Tools",
        "getWebsiteBrowserFrame",
        "The newest picture of the account's browser (JPEG; 204 before the first), with X-Page-Url, X-Page-Width and X-Page-Height. From the computer the session runs on, at most one a second however many people watch",
        responses=_VIEW_ERRORS,
    ),
)
async def browser_frame(request: Request, tool_id: str, account_id: str, deps: Injected) -> Response:
    """The newest picture of the account's browser (JPEG), with X-Page-Url, X-Page-Width and
    X-Page-Height. However many people watch, the host takes at most one screenshot a second."""
    store = deps.store
    loop = MAILBOX.bind()
    picked = await asyncio.to_thread(_viewer, store, request, tool_id, account_id)
    spot = await _when_polling(request, partial(_view_place, store, picked))
    now = time.monotonic()
    with MAILBOX.lock:
        MAILBOX.frames = {
            k: f for k, f in MAILBOX.frames.items() if f.pending or now - max(f.at, f.issued) < FRAME_KEEP
        }
        frame = MAILBOX.frames.setdefault(account_id, Frame())
        pending = frame.pending
        if pending is not None and now - pending.at > REPLY_WAIT:
            MAILBOX.settle(
                pending,
                Problem(
                    "browser_timeout",
                    "The browser did not answer in time; read the page to check its state before trying again.",
                    504,
                ),
            )
            pending = frame.pending = None
        issue = pending is None and now - frame.issued >= FRAME_EVERY
        if issue:
            # The slot and the command in one step: a watcher who comes in now waits for this picture.
            frame.issued = now
            frame.data = b""  # a failed capture must never leave an actionable old picture
            frame.pending = pending = cmd = _new(loop, spot, picked, "screenshot", {}, identity=request.state.identity)
            cmd.reply.add_done_callback(lambda fut, c=cmd: _noted(c, fut))
    if issue and pending is not None:
        try:
            MAILBOX.enqueue(pending)
        except Problem as refused:
            MAILBOX.settle(pending, refused)
            raise
    if pending is not None:
        began = time.perf_counter()
        MAILBOX.watch(account_id, 1)
        try:
            outcome = await asyncio.wait_for(asyncio.shield(pending.reply), FRAME_WAIT)
            if isinstance(outcome, Problem):
                raise outcome
            _checked_report(pending, outcome, "retry or reset the browser")
        except TimeoutError:
            raise Problem(
                "browser_timeout", "The browser did not send a picture in time. Retry or reset it.", 504
            ) from None
        finally:
            MAILBOX.watch(account_id, -1)
            _idle(request, began)
    with MAILBOX.lock:
        data, url, width, height = frame.data, frame.url, frame.width, frame.height
    url = MAILBOX.scrub(account_id, url) or ""
    if not data:
        return Response(status_code=204, headers=HEADERS)
    return Response(
        data,
        media_type="image/jpeg",
        headers={
            **HEADERS,
            "X-Page-Url": url.encode("ascii", "ignore").decode()[:2000],
            "X-Page-Width": str(width),
            "X-Page-Height": str(height),
        },
    )


def _noted(cmd: Command, fut: "asyncio.Future[Outcome]") -> None:
    if fut.cancelled():
        return
    outcome = fut.result()
    if isinstance(outcome, BrowserReport):
        MAILBOX.note(cmd, outcome)


@router.post(
    _BASE + "/control",
    **api_v2(
        "Tools",
        "setWebsiteBrowserControl",
        "Take control (bots wait until you give it back, or 5 minutes idle), or give it back",
        "BrowserControlState",
    ),
)
async def browser_control(request: Request, tool_id: str, account_id: str, body: BrowserControl, deps: Injected) -> Any:
    """Take control of the account's browser (bots wait until it is given back, or 5 minutes idle), or give it back."""
    store = deps.store
    who = request.state.identity
    _person(who)
    held = MAILBOX.holder(account_id)
    # Done may end the ask's viewing permission before the person gives their control back.
    if body.take or held is None or held.actor != who.actor or not held.person:
        await asyncio.to_thread(_viewer, store, request, tool_id, account_id)
    if body.take:
        by = await asyncio.to_thread(lambda: _with_read(store, lambda c: who_of(c, who.actor)))
        MAILBOX.take(account_id, who.actor, by, person=True)
        return {"ok": True, "control": True}
    MAILBOX.release(account_id, who.actor, person=True)
    MAILBOX.clear_needs_you(account_id)  # the person did what the bot asked for
    return {"ok": True, "control": False}


@router.post(
    _BASE + "/input",
    **api_v2(
        "Tools",
        "sendWebsiteBrowserInput",
        "A click (x, y in frame pixels), typed text, a key or a scroll from the person in control",
        "BrowserInputDone",
    ),
)
async def browser_input(request: Request, tool_id: str, account_id: str, body: BrowserInput, deps: Injected) -> Any:
    """A click, typed text, a key or a scroll from the person in control; x and y are pixels of the frame."""
    store = deps.store
    who = request.state.identity
    loop = MAILBOX.bind()
    picked = await asyncio.to_thread(_viewer, store, request, tool_id, account_id)
    held = MAILBOX.holder(account_id)
    if held is None or held.actor != who.actor or not held.person:
        raise Problem("no_control", "Take control of the browser in Tico before sending input.", 409)
    held.until = time.monotonic() + PERSON_IDLE
    if body.kind == "click":
        if body.x is None or body.y is None:
            raise Problem("invalid_request", "Provide x and y coordinates from the browser frame for this click.", 422)
        verb, args = "input_click", {"x": body.x, "y": body.y}
    elif body.kind == "type":
        if not body.text:
            raise Problem("invalid_request", "Provide text to type into the browser.", 422)
        verb, args = "input_type", {"text": body.text}
    elif body.kind == "key":
        if not body.key:
            raise Problem("invalid_request", "Provide the name of the key to press.", 422)
        verb, args = "input_key", {"key": body.key}
    else:
        verb, args = "input_scroll", {"dy": body.dy if body.dy is not None else 600}

    async def run() -> Any:
        spot = await _when_polling(request, partial(_view_place, store, picked))
        cmd = _new(loop, spot, picked, verb, args, by=held.who, identity=who)
        MAILBOX.enqueue(cmd)
        report = await wait_reply(request, cmd, REPLY_WAIT)
        MAILBOX.note(cmd, report)
        with MAILBOX.lock:
            frame = MAILBOX.frames.get(account_id)
            if frame:
                frame.issued = 0.0  # the next picture shows what the input did
        return {"ok": True}

    return await _once(request, who.actor, run)


# ------------------------------------------------------------------------------------------------ the pick
@router.post("/api/v2/computers/{rid}/browser-host")
def browser_host(request: Request, rid: str, body: BrowserHostSet, deps: Injected) -> Any:
    """Make this computer the company's browser host (one per company), or stop. It then takes no other bots."""
    auth, mutate = deps.auth, deps.mutate
    who = request.state.identity

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        if who.role not in ("owner", "human") or not auth.bot_admin(who):  # pyright: ignore[reportUnknownMemberType] - untyped Auth.bot_admin
            raise Problem("forbidden", "Ask an admin to pick the browser host in Settings > Computers.", 403)
        if not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone():
            raise Problem(
                "not_found",
                "This computer is unavailable; choose a registered computer in Settings > Computers.",
                404,
            )
        return set_host(c, who.actor, rid, body.on)

    return mutate(request, body, work)


def wire(app: "FastAPI", store: "Store") -> None:
    """The browser routes' set-up, where their old install call stood: the mailbox starts empty for this app (one app
    at a time: a test's second app starts empty), and a waiting command checks itself against this app's store."""
    MAILBOX.reset()
    app.state.browser_mailbox = MAILBOX
    app.state.browser_check = partial(_check_one, store)
