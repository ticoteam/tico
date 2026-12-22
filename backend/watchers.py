"""What watchers do on the server: open a task for a bot, or wake it, when a program in its repository saw something
(docs/watchers.md, clients/watchers.py).

The runner runs the program on the bot's computer and posts its events here (`POST /api/v2/runners/watchers`). The
program holds no hub credential, so a program that is fed hostile text (a ticket, an issue) can do nothing but say
these three things about a key it names:

    task     a task for the bot, once per key
    comment  a note on that task, which wakes the bot
    done     a note that it ended elsewhere

Every event's text is data from outside: it is stored as the task's text and never interpreted here. The runner also
reports each run (exit status, timeout, a short redacted log) so Health shows a watcher that fails or has stopped.
"""

import re
import sqlite3
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Literal, cast

import anyio.to_thread
from fastapi import Request
from pydantic import Field

from clients.watchers import LIMITS, MAX_EVENTS
from . import api_routing, rooms, screening
from .models import Contract, Slug
from .store import H, Problem
from .deps import Injected
from .fast_json import answering_json

if TYPE_CHECKING:
    from .execution import Execution


class HelpDesk:
    """What a watcher's events ask of the Support module: the customer's HQ tickets that the Support Agent's watcher
    opens (backend/modules/support/support_hq.py) and their triage before the bot sees one
    (backend/modules/support/support_triage.py). Support registers its own (backend/modules/support/registration.py);
    this one is a server without Support: no event is a help ticket, nothing is held and every event applies at once."""

    def pipeline_for(self, c, bot, key) -> str | None:
        """The pipeline a new task for this help ticket goes in, or None for the bot's own."""
        return None

    def watched(self, c, bot, key) -> bool:
        """This watcher first opened the ticket on the server's HQ."""
        return False

    def can_verify(self, c, settings, bot, key) -> bool:
        """Whether the ticket's task is checked at HQ once it is done."""
        return False

    def foreign_ref(self, ref) -> bool:
        """A ref only HQ's own ticket events may carry (an origin mark): dropped from any other event."""
        return False

    def help_event(self, name, key) -> bool:
        """Whether an event of watcher `name` is about an HQ ticket."""
        return False

    def applies(self, name, event) -> bool:
        """Whether this event is a new HQ ticket, the one thing triaged."""
        return False

    def engine_for(self, store, c, judge):
        """The decision model that triages, or None: then the ticket goes on as before."""
        return None

    def hold(self, c, bot, event) -> bool:
        """Keep a new ticket's event until it is triaged. True when it waits."""
        return False

    def pending(self, c, bot, key) -> bool:
        """Whether this key's ticket waits for triage."""
        return False

    def later(self, c, bot, event) -> None:
        """Keep an event that arrives while its ticket waits for triage."""

    def held(self, c, bot, key, task) -> bool:
        """Whether this key's task is a held ticket not handed to the bot."""
        return False

    def kick(self, app, store, auth) -> None:
        """Start triage on what waits."""


desk = HelpDesk()


def register_help_desk(found):
    global desk
    desk = found


STALE_AFTER = 3  # runs missed before Health says a watcher has stopped
# A path into a secrets folder or another bot's repository is refused in a task or a message (hubdb rule 8), so text
# from outside is written with the slash set apart rather than losing the whole event. `emp-<anything>/` always counts;
# `bot-<name>/` only when it is a real bot's folder, the same test the hub applies (H.known_repos).
PROTECTED = re.compile(r"\b(secrets|emp-[A-Za-z0-9-]+)/")
BOT_REPO = re.compile(r"\b(bot-[A-Za-z0-9-]+)/")


class WatcherEvent(Contract):
    op: Literal["task", "comment", "done"]
    incident: bool = False
    key: str = Field(min_length=1, max_length=LIMITS["key"])
    ref: str = Field(default="", max_length=LIMITS["ref"])
    title: str = Field(default="", max_length=LIMITS["title"])
    body: str = Field(default="", max_length=LIMITS["body"])
    text: str = Field(default="", max_length=LIMITS["text"])
    note: str = Field(default="", max_length=LIMITS["note"])


class WatcherReport(Contract):
    bot: Slug
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    started: str = Field(max_length=40)
    finished: str = Field(max_length=40)
    exit: int = Field(ge=-255, le=255)
    timed_out: bool = False
    every: int = Field(ge=60, le=86400)
    output: str = Field(default="", max_length=4000)
    events: list[WatcherEvent] = Field(default_factory=list, max_length=MAX_EVENTS)


def defang(text, c=None):
    text = PROTECTED.sub("\\1\u200b/", str(text or ""))
    if c is None:
        return text
    if not BOT_REPO.search(text):
        return text  # nothing to look the bots up for: a report holds the write lock, and calls this for every event
    known = H.known_repos(c)
    return BOT_REPO.sub(lambda m: m.group(1) + "\u200b/" if m.group(1).lower() in known else m.group(0), text)


def live(task):
    """A task a watcher's event wakes the bot on: open. A Done one is reopened by a comment, a Closed one replaced."""
    return bool(task) and task["status"] == "open"


def _open(c, auth, bot, title, body, owner=None, *, incident=False, help_key=""):
    owner = owner or "bot:" + bot
    conversation = rooms.task_conversation_id(c, auth, owner, H.TICO_ACTOR)
    return H.task_create(
        c,
        H.TICO_ACTOR,
        defang(title, c).strip()[:300] or "From a watcher",
        defang(body, c),
        owner,
        deduplicate=False,
        conversation_id=conversation,
        lint=not owner.startswith("human:"),
        labels=["incident"] if incident else None,
        pipeline=desk.pipeline_for(c, bot, help_key),
    )


def remember(c, bot, key, task_id, *, help_event=False):
    now = H.now()
    if help_event and desk.watched(c, bot, key):
        c.execute("INSERT OR IGNORE INTO hq_help_tasks(task_id) VALUES(?)", (task_id,))
    due = now if help_event and desk.can_verify(c, getattr(c, "settings", None), bot, key) else None
    c.execute(
        "INSERT INTO watcher_items(bot,key,task_id,created_at,verify_after) VALUES(?,?,?,?,?) "
        "ON CONFLICT(bot,key) DO UPDATE SET task_id=excluded.task_id,verify_after=excluded.verify_after",
        (bot, key, task_id, now, due),
    )


def _note(c, task, text):
    """A note on the task that wakes nobody: for the person holding a support ticket, or a task a person snoozed."""
    H.task_comment(c, H.TICO_ACTOR, task["id"], defang(text, c) or "Something changed.", wake=False)
    return task["id"]


def _resume(c, bot, task):
    """End the snooze the watcher's own bot put the task under, so the wake that follows can start its run: "resumed".
    Anyone else's snooze (a person's, another bot's), a filed snooze and a customer wait stay: "kept", and the event is a note on the task. "awake" when it was not snoozed."""
    from . import task_engine as E

    snooze = (E.task(c, task["id"]) or {}).get("snooze")
    if not snooze:
        return "awake"
    if snooze.get("by_id") != "bot:" + bot or snooze.get("filed") or snooze.get("wait_thread_id"):
        return "kept"
    E.unsnooze(c, task["id"], E.SYSTEM, "Something changed where it was watched", consequence="watcher")
    return "resumed"


def _turn_wake(c, bot, task_id, text, why):
    """One wake about the task to the bot whose turn it is (the watcher's own bot first), written as the engine's own
    (task_wakes.add): it folds a wake still queued for that bot (a reopen's), and the never-stuck check counts it as
    queued, so a reopen or a snooze's end starts one run, with the watcher's text. With no bot to wake (a person has
    the turn) the text is a note on the task."""
    from . import task_engine as E
    from . import task_wakes
    from . import waiting_on as W

    row = E.task(c, task_id)
    if row and row["status"] == "open" and not row.get("snooze") and row.get("visit"):
        waits = W.of(c, row)
        mine = "bot:" + bot
        target = mine if mine in W.turns(c, row, waits) else W.turn(c, row, waits)
        if target and H.is_bot(target):
            said = defang(text, c) or "Something changed."
            words = said if task_wakes.queued(c, task_id, target) else task_wakes.body(c, row, said, to=target)
            if task_wakes.add(
                c,
                row,
                target,
                row["visit"],
                words,
                wake_key=f"{task_id}:{row['visit']['id']}:{why}:{H.new_id()}",
                trigger="comment" if why == "watcher" else "status_or_relation",
            ):
                return task_id
    return _note(c, H.task(c, task_id), text)


def _tell(c, bot, task, text, why):
    """Tell whoever has the turn on the open task, after ending its bot's own snooze; a note while anyone else's
    snooze holds it."""
    if _resume(c, bot, task) == "kept":
        return _note(c, task, text)
    return _turn_wake(c, bot, task["id"], text, why)


def _reopened(c, bot, task, text, help_key):
    """Reopen a Done task in the same session for a new comment, with one wake that carries it. None when the engine
    refuses the reopen: a new task is opened then, as for a Closed one, so the watcher is not stuck on it."""
    why = (
        "The customer wrote again at HQ"
        if help_key and desk.watched(c, bot, help_key)
        else "Something new where it was watched"
    )
    c.execute("SAVEPOINT watcher_reopen")
    try:
        H.task_move(c, H.TICO_ACTOR, task["id"], "reopen", why)
    except H.Refused:
        c.execute("ROLLBACK TO watcher_reopen")
        c.execute("RELEASE watcher_reopen")
        return None
    c.execute("RELEASE watcher_reopen")
    return _turn_wake(c, bot, task["id"], text, "watcher")


def _screened(c, auth, bot, event, triage, help_key):
    """A new task for the event, once screening or support triage lets it through; None while it waits for them."""
    waits = triage(c, event) if triage else False
    if waits is True:
        return None
    event = waits or event
    return _open(c, auth, bot, event.title or event.key, event.body, incident=event.incident, help_key=help_key)


def _apply(c, auth, bot, event, item, task, pending, triage, *, help_event, help_key):
    if pending:
        desk.later(c, bot, event)  # a note on its task once triage opens it
        return None
    if screening.waiting(c, "watcher", bot, event.key):
        screening.later(c, "watcher", bot, event)  # a note on its task once screening opens it
        return None
    if task and not H.task_private_readable(c, "bot:" + bot, task):
        return None  # given away as a private task its bot may not read: the watcher neither changes nor names it
    if event.op == "done" and not live(task):
        return None  # it ended here too, or was replaced: nothing to tell
    if event.op != "task" and desk.held(c, bot, event.key, task):
        return _note(c, task, event.text or event.note) if task and task["status"] != "closed" else None
    if event.op == "task":
        if item:
            return None
        task = _screened(c, auth, bot, event, triage, help_key)
    elif event.op == "comment":
        if live(task):
            return _tell(c, bot, task, event.text, "watcher")
        if task and task["status"] == "done":
            reopened = _reopened(c, bot, task, event.text, help_key)
            if reopened:
                return reopened
        task = _screened(c, auth, bot, event.model_copy(update={"body": event.body or event.text}), triage, help_key)
    else:
        return _tell(c, bot, task, event.note or "This ended where it was watched.", "watcher-done")
    if task is None:
        return None
    remember(c, bot, event.key, task["id"], help_event=help_event)
    return task["id"]


def deliver(c, auth, bot, event, triage=None, *, help_event=False):
    """Apply one event. Returns the id of the task it touched, or None when it changed nothing.

    `triage(c, event)` is True when the event waits for support triage or screening instead (backend/modules/support/support_triage.py,
    backend/screening.py); screening may instead give back the event to apply, with a warning line on its body. It is
    asked only when the event opens a new task. An event applies whole or not at all: its `ref` with it."""
    item = c.execute("SELECT task_id FROM watcher_items WHERE bot=? AND key=?", (bot, event.key)).fetchone()
    task = H.task(c, item["task_id"]) if item else None
    pending = desk.pending(c, bot, event.key)
    if desk.foreign_ref(event.ref) and (not help_event or event.op != "task" or item or pending):
        event = event.model_copy(update={"ref": ""})
    help_key = event.key if help_event else ""
    if (
        event.ref
        and c.execute(
            "SELECT 1 FROM watcher_refs WHERE bot=? AND key=? AND ref=?", (bot, event.key, event.ref)
        ).fetchone()
    ):
        return None
    # The ref is kept first (an HQ ticket's origin mark is read while its task opens: support_hq.watched), and taken
    # back with everything else when the event fails, so a failed event is never taken as seen.
    c.execute("SAVEPOINT watcher_event")
    try:
        if event.ref:
            c.execute("INSERT INTO watcher_refs VALUES(?,?,?)", (bot, event.key, event.ref))
        out = _apply(c, auth, bot, event, item, task, pending, triage, help_event=help_event, help_key=help_key)
    except BaseException:
        c.execute("ROLLBACK TO watcher_event")
        c.execute("RELEASE watcher_event")
        raise
    c.execute("RELEASE watcher_event")
    return out


def report(c, auth, runner, body, triage=None):
    """A run of a watcher: its events, then the run itself. `triage(c, event)` holds a new HQ ticket for support
    triage (backend/modules/support/support_triage.py); every other new task is screened for prompt injection (backend/screening.py).
    Without `triage` every event applies at once."""
    bot = (H.resolve_bot(c, body.bot) or {}).get("id", body.bot)
    hosted = c.execute(
        "SELECT 1 FROM assignments a JOIN bots b ON b.id=a.bot WHERE a.bot=? AND a.runner_id=? AND b.state='active'",
        (bot, runner["id"]),
    ).fetchone()
    if not hosted:
        raise Problem("forbidden", "That bot is not active on this computer", 403)
    touched = {}
    for event in body.events:
        help_event = desk.help_event(body.name, event.key)
        # A new task is screened whether a `task` or a `comment` opens it; a new HQ ticket goes to support triage, and
        # a comment that replaces an HQ ticket's task to screening, which reads only new tickets' text.
        waits = None
        if triage and event.op == "task" and desk.applies(body.name, event):
            waits = triage
        elif triage and event.op in ("task", "comment"):
            waits = lambda c, e: screening.watcher_check(c, bot, e)
        touched[event.key] = deliver(c, auth, bot, event, waits, help_event=help_event) or touched.get(event.key)
    c.execute(
        "INSERT INTO watcher_runs(bot,name,runner_id,started_at,finished_at,exit_code,timed_out,every,output,events) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(bot,name) DO UPDATE SET runner_id=excluded.runner_id,"
        "started_at=excluded.started_at,finished_at=excluded.finished_at,exit_code=excluded.exit_code,"
        "timed_out=excluded.timed_out,every=excluded.every,output=excluded.output,events=excluded.events",
        (
            bot,
            body.name,
            runner["id"],
            body.started,
            H.now(),
            body.exit,
            int(body.timed_out),
            body.every,
            body.output,
            len(body.events),
        ),
    )
    return {"tasks": {k: v for k, v in touched.items() if v}}


def problems(c, online_ids):
    """Watchers that failed their last run or have stopped running, for Health: [(bot, name, why)]."""
    out = []
    late = H.shift(H.now(), minutes=-10)
    for r in c.execute(
        "SELECT w.*,a.runner_id AS host FROM watcher_runs w JOIN bots b ON b.id=w.bot AND b.state='active' "
        "LEFT JOIN assignments a ON a.bot=w.bot ORDER BY w.bot,w.name"
    ):
        if r["host"] != r["runner_id"]:
            continue  # the bot moved to another computer; its new runs replace this
        if r["timed_out"]:
            out.append((r["bot"], r["name"], "timed out"))
        elif r["exit_code"]:
            out.append(
                (
                    r["bot"],
                    r["name"],
                    f"exited {r['exit_code']}" + (": " + r["output"].strip()[-160:] if r["output"].strip() else ""),
                )
            )
        elif r["host"] in online_ids and r["finished_at"] < min(
            late, H.shift(H.now(), seconds=-r["every"] * STALE_AFTER)
        ):
            out.append((r["bot"], r["name"], "has not run lately"))
    return out


router = api_routing.router()


@router.post("/api/v2/runners/watchers")
async def watcher_report(request: Request, body: WatcherReport, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_watcher_report), request, body, deps, limiter=request.app.state.runner_threads
    )


def _watcher_report(request: Request, body: WatcherReport, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    app = request.app
    execution: Execution = app.state.execution
    who = request.state.identity

    waited = []

    def triage(c, event):
        bot = (H.resolve_bot(c, body.bot) or {}).get("id", body.bot)
        if desk.engine_for(store, c, getattr(app.state, "judge", None)) is None:
            return False
        waited.append(event.key)
        return desk.hold(c, bot, event)

    def work(c):
        runner = execution.runner(c, who)
        return report(c, auth, runner, body, triage)

    result = mutate(request, body, work)
    if not waited:  # tickets that waited when the server last stopped
        with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
            waited = (
                c.execute("SELECT 1 FROM watcher_pending LIMIT 1").fetchone()
                or c.execute("SELECT 1 FROM watcher_items WHERE verify_after<=? LIMIT 1", (H.now(),)).fetchone()
            )
    if waited:
        desk.kick(app, store, auth)
    return result
