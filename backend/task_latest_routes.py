"""GET /api/v2/tasks/latest: the newest comments of many tasks, one line each, as each task's comments view shows them
(hubdb.task_comments with comments=True). The status dots' list reads it only while it is open."""

from typing import Annotated

from fastapi import Query, Request

from . import api_routing
from . import task_privacy as privacy
from . import teammate_access
from .api_answers.tasks import TaskLatest
from .api_contract import api_v2
from .deps import Injected
from .store import H, Problem

MAX_IDS = 100
LINE_CHARS = 120

router = api_routing.router()


def first_line(body):
    """The comment's first non-empty line, cut to LINE_CHARS with an ellipsis."""
    line = next((part.strip() for part in str(body or "").splitlines() if part.strip()), "")
    return line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1].rstrip() + "…"


def latest(c, auth, who, ids, n):
    """{task id: its newest n comments as lines, newest first}, for the tasks among `ids` the viewer may read."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    readable = [
        r[0] for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) AND ({auth.task_sql(c, who)})", ids)
    ]
    known = teammate_access.Known(c, auth.run_viewer(c, who), auth)
    out = {}
    for task_id in readable:
        rows = H.task_comments(c, task_id, actor=privacy.actor(who), comments=True, limit=n)
        lines = []
        for m in rows:
            # As the comments view shows it: a comment naming a page the viewer can't open, or a deleted one, comes
            # back as only its label, and a hidden teammate's name is blank.
            shown = known.message(m)
            if not isinstance(shown, dict):  # a message row is always a dict; this narrows the type
                continue
            text = shown.get("label") if shown.get("removed") else shown.get("body")
            lines.append({"line": first_line(text), "by": shown.get("sender_id") or None, "at": m["created_at"]})
        if lines:
            out[task_id] = lines
    return out


@router.get(
    "/api/v2/tasks/latest",
    **api_v2(
        "Tasks",
        "listTaskLatest",
        "The newest comments of up to 100 tasks, one line each, as each task's comments view shows them",
        TaskLatest,
        parameters={"ids": "Task ids, comma-separated, at most 100", "n": "Comments per task, newest first (1 to 3)"},
    ),
)
def task_latest(request: Request, deps: Injected, ids: str, n: Annotated[int, Query(ge=1, le=3)] = 1):
    who = request.state.identity
    deps.auth.domain(who)
    wanted = list(dict.fromkeys(part.strip() for part in ids.split(",") if part.strip()))
    if len(wanted) > MAX_IDS:
        raise Problem("validation", f"At most {MAX_IDS} task ids", 422)
    with deps.store.read() as c:
        return {"latest": latest(c, deps.auth, who, wanted, n)}
