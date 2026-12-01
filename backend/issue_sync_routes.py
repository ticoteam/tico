# pyright: strict
"""The routes of two-way issue sync (backend/issue_sync.py): a person's consent to pair a task with the issue one of
its links names, its end, and the status maps between a pipeline's stages and a provider's statuses.

    POST   /api/v2/tasks/{tid}/links/{lid}/sync   {dry_run, consent_hash?, title_only?}  preview, or consent
    DELETE /api/v2/tasks/{tid}/links/{lid}/sync                                          stop syncing
    GET    /api/v2/issue-sync/maps?pipeline_id=                                          a pipeline's status maps
    POST   /api/v2/issue-sync/maps                {pipeline_id, provider, connection_id, scope, rows}
    PUT    /api/v2/issue-sync/maps/{mid}          {rows}
    DELETE /api/v2/issue-sync/maps/{mid}
"""

from typing import Any

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import issue_sync as S
from . import models as M
from .api_contract import api_v2
from .deps import Injected
from .models import Contract
from .store import H as _H
from .store import Problem

H: Any = _H
Row = dict[str, Any]


class SyncConsent(Contract):
    # True: what pairing would do, and the consent_hash that names it. False: consent to that preview.
    dry_run: bool = False
    consent_hash: str = Field(default="", max_length=64)
    # Sync the title alone even where the status could sync too.
    title_only: bool = False


class MapRow(Contract):
    stage_id: str = Field(min_length=1, max_length=200)
    status_id: str = Field(min_length=1, max_length=200)
    status_name: str = Field(default="", max_length=200)
    category: str = Field(default="", max_length=40)
    inbound: bool = False  # this status moves a task into this stage
    outbound: bool = False  # this stage moves the issue to this status


class StatusMap(Contract):
    pipeline_id: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=40)  # a registered tracker (backend/issue_sync_providers.py)
    connection_id: str = Field(min_length=1, max_length=200)
    scope: str = Field(default="", max_length=200)  # the tracker's scope (a Jira project key), or '' for all of it
    rows: list[MapRow] = Field(max_length=500)


class StatusMapRows(Contract):
    rows: list[MapRow] = Field(max_length=500)


def _task_link(c: Any, auth: Any, who: Any, tid: str, lid: str) -> tuple[Row, Row]:
    task_id = auth.resolve_task(c, who, tid)
    task: Row = dict(auth.task(c, who, task_id))
    link = c.execute("SELECT * FROM task_links WHERE id=? AND task_id=?", (lid, task_id)).fetchone()
    if not link:
        raise Problem("not_found", "No such link on this task", 404)
    return task, dict(link)


router = api_routing.router()


@router.post(
    "/api/v2/tasks/{tid}/links/{lid}/sync",
    **api_v2(
        "Tasks",
        "syncTaskLink",
        "Sync this task with the outside issue its link names. dry_run: who reads each side, what each side starts with, whether the status can sync, and the consent_hash; without it, consent to that preview (send its consent_hash back). People only",
    ),
)
def sync_link(request: Request, tid: str, lid: str, body: SyncConsent, deps: Injected) -> Any:
    """Preview, or consent to, syncing this task with its link's issue."""
    auth: Any = deps.auth
    store: Any = deps.store
    who = request.state.identity
    S.person(who)

    def work(c: Any) -> Any:
        task, link = _task_link(c, auth, who, tid, lid)
        return S.sync(
            c, who, task, link, dry_run=body.dry_run, consent_hash=body.consent_hash, title_only=body.title_only
        )

    if body.dry_run:
        with store.read() as c:
            return work(c)
    return deps.mutate(request, body, work)


@router.delete(
    "/api/v2/tasks/{tid}/links/{lid}/sync",
    **api_v2(
        "Tasks",
        "stopTaskLinkSync",
        "Stop syncing this task with its link's issue: the pair's owner, or anyone who may edit and move the task",
    ),
)
def stop_link_sync(request: Request, tid: str, lid: str, deps: Injected) -> Any:
    """Stop syncing this task with its link's issue."""
    auth: Any = deps.auth
    who = request.state.identity

    def work(c: Any) -> Any:
        task, link = _task_link(c, auth, who, tid, lid)
        return S.stop(c, who, task, link)

    return deps.mutate(request, M.Empty(), work)


@router.get(
    "/api/v2/issue-sync/maps",
    **api_v2(
        "Tasks", "listIssueSyncMaps", "A pipeline's status maps between its stages and an outside provider's statuses"
    ),
)
def list_maps(request: Request, pipeline_id: str, deps: Injected) -> Any:
    """A pipeline's status maps."""
    auth: Any = deps.auth
    store: Any = deps.store
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return {"maps": S.maps(c, pipeline_id)}


@router.post(
    "/api/v2/issue-sync/maps",
    **api_v2(
        "Tasks",
        "createIssueSyncMap",
        "Map a pipeline's stages to an outside tracker connection's statuses: someone who may change the pipeline",
    ),
)
def create_map(request: Request, body: StatusMap, deps: Injected) -> Any:
    """Create a status map."""
    who = request.state.identity

    def work(c: Any) -> Any:
        return {"map": S.save_map(c, who, body.model_dump())}

    return deps.mutate(request, body, work)


@router.put(
    "/api/v2/issue-sync/maps/{mid}",
    **api_v2("Tasks", "replaceIssueSyncMap", "Replace a status map's rows"),
)
def replace_map(request: Request, mid: str, body: StatusMapRows, deps: Injected) -> Any:
    """Replace a status map's rows."""
    who = request.state.identity

    def work(c: Any) -> Any:
        return {"map": S.save_map(c, who, body.model_dump(), map_id=mid)}

    return deps.mutate(request, body, work)


@router.delete(
    "/api/v2/issue-sync/maps/{mid}",
    **api_v2("Tasks", "deleteIssueSyncMap", "Remove a status map no task syncs its status through"),
)
def delete_map(request: Request, mid: str, deps: Injected) -> Any:
    """Remove a status map."""
    who = request.state.identity

    def work(c: Any) -> Any:
        return S.delete_map(c, who, mid)

    return deps.mutate(request, M.Empty(), work)
