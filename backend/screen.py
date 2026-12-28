"""Screen permission policy and durable audit records.

Rust owns every ticket, session and WebSocket. The backend authorizes people and runners,
publishes grants only after their opening audit transaction commits, and records close reports.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio.to_thread
from fastapi import Request

from . import api_routing
from . import models as M
from .api_contract import api_v2, error
from .deps import Injected
from .fast_json import answering_json
from .store import H, Problem
from .views import human_only

if TYPE_CHECKING:
    from .deps import Deps
    from .execution import Execution
    from .screen_relay import RemoteRegistry

MODES = ("off", "view", "control")
CAPABILITY = "screen_v1"
WIDTH, HEIGHT = 1440, 900  # the runner's default display, when its report names none

UNAVAILABLE = "This computer has no screen. Turn it on on the computer first."


def available(row):
    """Whether the computer's last heartbeat offered a screen."""
    return CAPABILITY in set(H._json(row["capabilities"], []) or []) if row else False


def size(row):
    screen = (H._json(row["readiness"], {}) or {}).get("screen") or {}
    return int(screen.get("width") or WIDTH), int(screen.get("height") or HEIGHT)


def first_offer(c, rid):
    """A new computer's first screen offer sets its Screen to Control, unless a person already chose one. Control
    widens no one's access: only the computer's operator and admins open a screen (may_change)."""
    if c.execute(
        "UPDATE runners SET screen='control',screen_default_pending=0 WHERE id=? AND screen_default_pending=1", (rid,)
    ).rowcount:
        H.event(c, "system", "runner.screen", rid, {"mode": "control", "reason": "first offer"})


def displays(row):
    """Active per-turn virtual displays reported by the computer's last heartbeat (empty on older runners)."""
    screen = (H._json(row["readiness"], {}) or {}).get("screen") or {}
    raw = screen.get("displays")
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("display"), str) and isinstance(item.get("bot"), str):
            out.append({"display": item["display"], "bot": item["bot"]})
    return out


def listing(row):
    """The fields a computer's row carries in the Operations and Computers listings."""
    out = {"screen": row["screen"] if row["screen"] in MODES else "off", "screen_available": available(row)}
    active = displays(row)
    if active:
        out["screen_displays"] = active
    return out


def may_change(auth, who, runner):
    """The same rule as restart and inbox sharing: an admin, or the person whose computer it is."""
    return bool(runner) and (auth.bot_admin(who) or who.role == "human" and who.actor == "human:" + runner["owner_id"])


def _allows(mode, control):
    return mode == "control" or mode == "view" and not control


def registry(store):
    if getattr(store, "screen_sessions", None) is None:
        from .screen_relay import RemoteRegistry

        store.screen_sessions = RemoteRegistry(store)
    return store.screen_sessions


@dataclass(frozen=True)
class Services:
    """What the routes below take besides Deps, set by `wire` where the old install call stood."""

    sessions: RemoteRegistry  # the store's relay registry (registry), made at wiring


def wire(app: Any) -> None:
    """The store's relay registry, made where the old install stood. Its routes come after the relay's private policy
    route: include screen_relay.router, then this module's router."""
    deps: Deps = app.state.deps
    app.state.screen_services = Services(sessions=registry(deps.store))


def _services(request: Request) -> Services:
    return request.app.state.screen_services


def _computer(c, rid):
    return c.execute("SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone()


router = api_routing.router()


@router.post(
    "/api/v2/computers/{rid}/screen",
    **api_v2(
        "Computers",
        "setComputerScreen",
        "Set who may open a computer's screen from the app: off, view or control; its operator or an admin",
        "ComputerScreen",
        description="A mode other than off needs the screen turned on on the computer itself (`screen_available`). "
        "Off closes the screen's open sessions; view closes the ones in control. Audited as `runner.screen`.",
        parameters={"rid": "The computer's id"},
        responses={
            "403": error("forbidden: only the computer's operator or an admin changes it"),
            "409": error("screen_unavailable: the computer offers no screen; turn it on on the computer first"),
        },
    ),
)
def screen_mode(request: Request, rid: str, body: M.ScreenMode, deps: Injected):
    """Who may open this computer's screen from the app: off, view, or control. The computer's operator or an
    admin; a mode other than off needs the screen turned on on the computer. Off closes open sessions, view
    closes the ones in control."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    sessions = _services(request).sessions
    who = request.state.identity

    def work(c):
        runner = _computer(c, rid)
        if not may_change(auth, who, runner):
            raise Problem("forbidden", "You cannot change this computer", 403)
        if body.mode != "off" and not available(runner):
            raise Problem("screen_unavailable", UNAVAILABLE, 409)
        c.execute("UPDATE runners SET screen=?,screen_default_pending=0 WHERE id=?", (body.mode, rid))
        H.event(c, who.actor, "runner.screen", rid, {"mode": body.mode})
        return {"screen": body.mode, "screen_available": available(runner)}

    result = mutate(request, body, work)
    # The mode now stored, not this request's (a replayed older request must not reopen anything).
    with store.read() as c:
        row = c.execute("SELECT screen,revoked_at FROM runners WHERE id=?", (rid,)).fetchone()
    mode = row["screen"] if row and not row["revoked_at"] and row["screen"] in MODES else "off"
    sessions.set_mode(rid, mode, "screen turned off" if mode == "off" else "view only now")
    return result


@router.post(
    "/api/v2/computers/{rid}/screen/sessions",
    **api_v2(
        "Computers",
        "openComputerScreen",
        "Open a computer's screen: a single-use WebSocket path, good for a minute; its operator or an admin, in person",
        "ScreenSession",
        description="Only the computer's operator or an admin, signed in to the app themselves: the Assistant, "
        "Agent Ops, bots and personal API tokens are refused. `control` asks to drive the computer, which its "
        "Screen setting must allow. Connect a WebSocket (subprotocol `binary`, RFB bytes both ways) to `ws_path` on "
        "this server's own origin at once: its ticket opens one connection, within a minute, from this "
        "app's origin, and is never logged or kept; a used, late or unknown ticket, or another site's page, is "
        "refused 403 before the upgrade. Once open, the socket closes with 4403 when the permission changes "
        "(the screen turned off, view only now, or the computer removed), 4404 when the computer does not answer "
        "within the minute, 4408 at the hour's limit and 1012 when the relay or server restarts. To reconnect, "
        "open a new session. Each opening and closing is audited (`runner.screen_open`, `runner.screen_close`).",
        parameters={"rid": "The computer's id"},
        responses={
            "403": error(
                "forbidden: not the computer's operator or an admin, or not in person; screen_off: the screen is "
                "off; screen_view_only: control was asked of a view-only screen"
            ),
            "409": error("screen_unavailable: the computer offers no screen"),
            "429": error("screen_busy: the computer's screen is open too many times; close one first"),
            "503": error("screen_relay_unavailable: the screen relay is not answering; try again shortly"),
        },
        idempotency="Optional: each call opens a new session, and no answer is replayed (it would repeat the ticket).",
    ),
)
def open_screen(request: Request, rid: str, body: M.ScreenSessionStart, deps: Injected):
    """Open the computer's screen: a single-use ticket for the browser's websocket at `ws_path`, good for a
    minute. The computer's operator or an admin, in person: not the Assistant, Agent Ops or a personal token."""
    store = deps.store
    auth = deps.auth
    sessions = _services(request).sessions
    who = request.state.identity
    human_only(who)
    if who.via or who.via_token:
        raise Problem("forbidden", "Open the screen yourself in the app", 403)
    admitted = []

    def work(c):
        # Inside the write lock a mode change and a revocation take, so neither can pass this check unseen.
        runner = _computer(c, rid)
        if not may_change(auth, who, runner):
            raise Problem("forbidden", "You cannot open this computer's screen", 403)
        mode = runner["screen"] if runner["screen"] in MODES else "off"
        if mode == "off":
            raise Problem("screen_off", "This computer's screen is off. Turn it on in Settings > Computers.", 403)
        if not available(runner):
            raise Problem("screen_unavailable", UNAVAILABLE, 409)
        if body.control and mode != "control":
            raise Problem("screen_view_only", "This computer's screen is view only", 403)
        width, height = size(runner)
        extra = {"display": body.display} if body.display is not None else {}
        session, ticket = sessions.admit(rid, who.actor, body.control, width, height, mode, **extra)
        admitted.append(session)
        detail = {"session_id": session.id, "control": body.control, "relay_lease": session.relay_lease}
        if body.display is not None:
            detail["display"] = body.display
        H.event(c, who.actor, "runner.screen_open", rid, detail)
        # A `runner` change row is the runner's `screen_open` event (backend/events.py runner_read).
        c.execute(
            "INSERT INTO changes(topic,kind,subject_id,ref,created_at) VALUES('runner','screen_open',?,?,?)",
            (rid, session.id, H.now()),
        )
        answer = {
            "session_id": session.id,
            "ticket": ticket,
            "control": body.control,
            "ws_path": f"/api/v2/runners/{rid}/screen/ws?ticket={ticket}",
            "width": width,
            "height": height,
        }
        if body.display is not None:
            answer["display"] = body.display
        return answer

    try:
        result = store.write(who, work)  # never `mutate`: its replay record would keep the ticket
        sessions.publish(admitted[0])  # prepared grants become visible only after the audit commit
        return result
    except Exception:
        for session in admitted:  # the write failed after admission: close it, waking any socket
            sessions.end(session, 1011, "could not open the screen")
        raise


@router.get("/api/v2/runners/me/screen/sessions")
async def pending_screens(request: Request, deps: Injected):
    """The screen sessions waiting for this computer to answer: the backup for a missed `screen_open` event."""
    lanes = request.app.state
    runner_id = await anyio.to_thread.run_sync(_registered, request, deps, limiter=lanes.runner_threads)
    # The relay answers over HTTP, so no thread of the computers' other calls waits for it.
    return await anyio.to_thread.run_sync(
        answering_json(_pending_screens), request, runner_id, limiter=lanes.screen_threads
    )


def _registered(request: Request, deps: Injected):
    store = deps.store
    execution: Execution = request.app.state.execution
    who = request.state.identity
    with store.read() as c:
        runner = execution.runner(c, who)
        if not runner:
            raise Problem("forbidden", "This computer is no longer registered", 403)
    return who.runner_id


def _pending_screens(request: Request, runner_id: str):
    return {"sessions": _services(request).sessions.pending(runner_id)}
