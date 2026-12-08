"""Make task from a thread message (POST /api/v2/threads/messages/{message_id}/task).

The server builds the task from the message it reads, never from text the client sends, so the task can't claim words
the viewer may not read, and it keeps the message's privacy: a message outside a company-wide thread, or one tied to a
private task, makes a private task. The body ends with where it came from (author, thread, a link back). The write
itself is `POST /api/v2/tasks` (its rule check, privacy refusals, audit and events), handed in as `create_task`.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import FastAPI, Request
from pydantic import BaseModel, StringConstraints

from . import api_routing
from . import hubdb as H
from . import models as M
from . import task_text_keys
from . import threads
from .names import lookup
from .store import Problem
from .api_contract import api_v2
from .api_answers.tasks import TaskResult
from .deps import Injected

BODY_MAX = 60_000


class MessageTask(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    owner: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


def source(c, v, message_id):
    """The message and its root thread, when the viewer reads the message; the same 404 otherwise."""
    message = H.message(c, message_id)
    if not message or not threads.message_readable(c, v, message):
        raise Problem("not_found", "Message not found", 404)
    row = threads.thread_row(c, message["conversation_id"])
    if not row:
        raise Problem("not_found", "Message not found", 404)
    root = threads.thread_row(c, row.get("root_id") or row["id"]) or row
    return message, row, root


def private(message, root):
    """Company-wide threads hold company-visible words; anything narrower stays private, as does a message that belongs
    to a private task (`restricted`)."""
    return threads.audience_of(root) != "company" or bool(message.get("restricted"))


def task_body(c, message, row, base_url=""):
    author = message.get("sender_id") or ""
    name = lookup(c, {author}).get(author) or author.split(":", 1)[-1]
    href = f"{base_url}/#/thread/{quote(row['id'], safe='')}?m={quote(message['id'], safe='')}"
    text = str(message.get("body") or "")[:BODY_MAX]
    return f"{text}\n\nFrom {name} in [{row.get('subject') or 'a thread'}]({href})", href


@dataclass(frozen=True)
class Services:
    create_task: Callable[..., Any]
    public_url: str


def wire(app: FastAPI, *, create_task: Callable[..., Any], public_url: str = "") -> None:
    """POST /api/v2/tasks' write and the address a message's link back starts with, kept on the app where the old
    install call stood."""
    app.state.thread_tasks_services = Services(create_task=create_task, public_url=public_url)


def _services(request: Request) -> Services:
    return request.app.state.thread_tasks_services


router = api_routing.router()


@router.post(
    "/api/v2/threads/messages/{message_id}/task",
    **api_v2(
        "Threads",
        "makeTaskFromMessage",
        "A task from a message I read: the server copies its text and a link back, and the task is private unless the thread is company-wide",
        TaskResult,
    ),
)
def message_task(request: Request, message_id: str, body: MessageTask, deps: Injected):
    """A task from a message the viewer reads: its text and a link back to the message, private unless the thread is company-wide."""
    store = deps.store
    auth = deps.auth
    services = _services(request)
    create_task = services.create_task
    public_url = services.public_url
    with store.read() as c:
        v = threads.viewer(auth, request.state.identity)
        message, row, root = source(c, v, message_id)
        text, href = task_body(c, message, row, public_url)
        keep_private = private(message, root)
    # The copied text is task text typed in Tico: a key in it is refused as the request guard refuses one in a
    # task's body (backend/task_text_keys.py), before the task is made.
    task_text_keys.refuse_text(store, str(request.state.identity.actor), "", {"body": text})
    links = [href] if public_url else []
    # POST /api/v2/tasks takes a TaskFile; a message's task names no outside item.
    create = M.TaskFile(
        title=body.title.strip(), body=text, owner=body.owner, private=True if keep_private else None, links=links
    )
    try:
        return create_task(request, create)
    except Problem as refused:
        # The refusal's words name the task it repeats, when the viewer may know it: Make task links to it.
        twin = re.match(r"(\S+) already asks ", refused.detail) if refused.code == "duplicate" else None
        if twin:
            refused.extra = {**refused.extra, "task_id": twin.group(1)}
        raise
