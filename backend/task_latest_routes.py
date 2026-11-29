# pyright: strict
"""GET /api/v2/tasks/latest: the newest comments of many tasks, one line each, as each task's comments view shows them
(hubdb.task_comments with comments=True). The status dots' list reads it only while it is open."""

from typing import Annotated, Any

from fastapi import Query, Request

from . import api_routing
from . import task_privacy as task_privacy_module
from . import teammate_access as teammate_access_module
from .api_answers.tasks import TaskLatest
from .api_contract import api_v2
from .deps import Injected
from .store import H as hubdb, Problem

H: Any = hubdb
privacy: Any = task_privacy_module
teammate_access: Any = teammate_access_module

MAX_IDS = 100
LINE_CHARS = 120

router = api_routing.router()


def first_line(body: Any) -> str:
    """The comment's first non-empty line, cut to LINE_CHARS with an ellipsis."""
    line = next((part.strip() for part in str(body or "").splitlines() if part.strip()), "")
    return line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1].rstrip() + "…"


def latest(c: Any, auth: Any, who: Any, ids: list[str], n: int) -> dict[str, list[dict[str, Any]]]:
    """{task id: its newest n comments as lines, newest first}, for the tasks among `ids` the viewer may read."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    readable: list[str] = [
        r[0] for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) AND ({auth.task_sql(c, who)})", ids)
    ]
    known = teammate_access.Known(c, auth.run_viewer(c, who), auth)
    out: dict[str, list[dict[str, Any]]] = {}
    for task_id in readable:
        rows: list[dict[str, Any]] = H.task_comments(c, task_id, actor=privacy.actor(who), comments=True, limit=n)
        lines: list[dict[str, Any]] = []
        for m in rows:
            # As the comments view shows it: a comment naming a page the viewer can't open, or a deleted one, comes
            # back as only its label, and a hidden teammate's name is blank.
            shown: dict[str, Any] = known.message(m)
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
def task_latest(request: Request, deps: Injected, ids: str, n: Annotated[int, Query(ge=1, le=3)] = 1) -> dict[str, Any]:
    who = request.state.identity
    auth: Any = deps.auth
    store: Any = deps.store
    auth.domain(who)
    wanted = list(dict.fromkeys(part.strip() for part in ids.split(",") if part.strip()))
    if len(wanted) > MAX_IDS:
        raise Problem("validation", f"At most {MAX_IDS} task ids", 422)
    with store.read() as c:
        return {"latest": latest(c, auth, who, wanted, n)}
