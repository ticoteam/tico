# pyright: strict
"""Inert answers for the routes a 0.6 computer's retired `connectors` job still polls (v0.6.0-rc.1 through v0.6.19).

These routes exist only until the floor moves past those releases. Then this module and its include line in
backend/app.py go.

Mail and calendar run on the server now (docs/mail.md), but a computer still on one of those releases keeps polling
every 45 seconds (runner_support/connectors.py at the tag). A computer that holds a Google key starts that job without
asking `runners/connectors` first. Each route answers the shape that client reads as "nothing to do": no
connectors, no targets, no action, no send, and an accepted report. The job then idles until the computer updates, and
the update removes the job (runner_support/release_update.py).

A result or report is accepted and dropped. The migration that retired the computer side
(20261117062123_drop_mail_copies) already settled every lease a computer held. The routes a computer reaches only
after claiming work (send preflight and dispatch, the Google sign-in exchange) stay gone: a claim here hands out
nothing.

A bot that still runs that release's local mail CLI asks for a Google token (connectors/mail/oauth.py
`server_token` and `server_workspace_token`). No computer gets one any more, so those routes refuse with what to use
instead. That release's `_broker_call` shows a person only the refusal's code ("Tico's server would not give access
to <mailbox>: <code>"), so the code carries the sentence too.
"""

import sqlite3
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any, cast

from fastapi import Request

from . import api_routing
from .deps import Injected
from .store import Problem

if TYPE_CHECKING:
    from .execution import Execution
    from .store import Store

Json = dict[str, Any]

GETS: dict[str, Json] = {
    "/api/v2/runners/connectors": {"connectors": []},
    # `hours` is what an rc.1 client reads for each listed person; none are listed.
    "/api/v2/connectors/calendar/targets": {"people": [], "hours": 24},
    # rc.1 reads `mailboxes`, later 0.6 releases `acts_for`.
    "/api/v2/connectors/mail/targets": {"mailboxes": [], "acts_for": []},
}
CLAIMS: dict[str, Json] = {
    "/api/v2/connectors/calendar/actions/claim": {"action": None},
    "/api/v2/connectors/email/sends/claim": {"send": None},
    "/api/v2/automations/mail-actions/claim": {"actions": []},
    "/api/v2/connectors/mail/google/claim": {"connect": None},  # rc.1 only
}
REPORTS = (
    "/api/v2/connectors/calendar/actions/{item_id}/result",
    "/api/v2/connectors/email/sends/{item_id}/result",
    "/api/v2/automations/mail-actions/{item_id}/result",
    "/api/v2/connectors/mail/google/{item_id}/result",
    "/api/v2/connectors/calendar/snapshots",
    "/api/v2/connectors/mail/messages",
    "/api/v2/connectors/health",
)
TOKENS = ("/api/v2/connectors/mail/workspace/token", "/api/v2/connectors/mail/google/token")
MOVED = "Mail and calendar moved to the server: use `tico email …` / `tico calendar …`."


def _computer(request: Request, store: Store) -> None:
    """Only a registered computer polls these; anyone else is refused as the old routes refused them."""
    execution: Execution = request.app.state.execution
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:  # its read() is typed loosely
        if not execution.runner(c, request.state.identity):  # pyright: ignore[reportUnknownMemberType]
            raise Problem("identity", "A registered runner is required", 403)


# No docstring: it would become these routes' description. Answers the inert shape of the GET or claim route this
# request came to (GETS, CLAIMS).
def route(request: Request, deps: Injected) -> Json:
    _computer(request, deps.store)
    path: str = request.scope["route"].path
    return dict(GETS.get(path) or CLAIMS[path])


def accepted(request: Request, deps: Injected) -> Json:
    _computer(request, deps.store)
    return {"ok": True}


def accepted_item(item_id: str, request: Request, deps: Injected) -> Json:
    return accepted(request, deps)


def moved(request: Request) -> Json:
    """Whoever asks (the CLI uses the runner's registration) is told where mail went; there is nothing to hide."""
    raise Problem(MOVED, MOVED, 403)


router = api_routing.router()
for _path in GETS:
    router.get(_path, include_in_schema=False)(route)
for _path in CLAIMS:
    router.post(_path, include_in_schema=False)(route)
for _path in REPORTS:
    router.post(_path, include_in_schema=False)(accepted_item if "{item_id}" in _path else accepted)
for _path in TOKENS:
    router.post(_path, include_in_schema=False)(moved)
