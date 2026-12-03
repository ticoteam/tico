# pyright: strict
"""The routes of two-way issue sync (backend/issue_sync.py): a person's consent to pair a task with the issue one of
its links names, its end, and the status maps between a pipeline's stages and a provider's statuses.

    POST   /api/v2/tasks/{tid}/links/{lid}/sync   {dry_run, consent_hash?, title_only?}  preview, or consent
    DELETE /api/v2/tasks/{tid}/links/{lid}/sync                                          stop syncing
    GET    /api/v2/issue-sync/maps?pipeline_id=                                          a pipeline's status maps
    GET    /api/v2/issue-sync/connections                                                what a map can be saved for
    GET    /api/v2/issue-sync/statuses?pipeline_id=&provider=&connection_id=&scope=      a tracker's statuses, read now
    POST   /api/v2/issue-sync/maps                {pipeline_id, provider, connection_id, scope, rows}
    PUT    /api/v2/issue-sync/maps/{mid}          {rows}
    DELETE /api/v2/issue-sync/maps/{mid}
    GET    /api/v2/tasks/{tid}/sync                                              the task's pair and each field
    POST   /api/v2/tasks/{tid}/sync/resolve       {field, choice, why?, seen?}   the owner's answer to a field
    POST   /api/v2/issue-sync/doorbells           {provider, connection_id, secret?, name?}  a tracker's webhook doorbell
"""

from typing import Any, Literal

from fastapi import Request
from pydantic import ConfigDict, Field

from . import api_routing
from . import issue_sync as S
from . import issue_sync_doorbell as D
from . import models as M
from .api_contract import api_v2, error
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


class SyncResolve(Contract):
    field: Literal["title", "status"]
    # move_as_me: the held move, as you, under every gate you meet. keep_tico / keep_external: that side wins.
    # wait: stop asking; the field stays as it is. retry: decide again now.
    choice: Literal["move_as_me", "keep_tico", "keep_external", "wait", "retry"]
    why: str = Field(default="", max_length=2000)  # a reason, where the move needs one (a reopen, a push past)
    # The hold's `seen` as the answer's sender read it: refused (hold_changed) when the hold shows something else now.
    seen: str = Field(default="", max_length=64)


class Doorbell(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)  # the tracker signs with it exactly as typed
    provider: str = Field(min_length=1, max_length=40)  # jira or linear
    connection_id: str = Field(min_length=1, max_length=200)  # the record integration sync goes through
    # The shared secret typed into the tracker's webhook (Linear shows its own once; give that). Empty makes one.
    secret: str = Field(default="", max_length=200)
    name: str = Field(default="", max_length=100)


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


@router.get(
    "/api/v2/issue-sync/connections",
    **api_v2("Tasks", "listIssueSyncConnections", "The connections each outside tracker syncs through. People only"),
)
def list_connections(request: Request, deps: Injected) -> Any:
    """Every connection a status map can be saved for."""
    store: Any = deps.store
    S.person(request.state.identity)
    with store.read() as c:
        return {"connections": S.connections(c)}


@router.get(
    "/api/v2/issue-sync/statuses",
    **api_v2(
        "Tasks",
        "listIssueSyncStatuses",
        "The statuses an outside tracker offers in one scope (a Jira project's key, a Linear team's key, or '' for "
        "all of it), read from the tracker now: for someone who may change the pipeline the status map is for",
        responses={"502": error("statuses_unreadable: the tracker did not answer with its statuses")},
    ),
)
def list_statuses(
    request: Request, pipeline_id: str, provider: str, connection_id: str, deps: Injected, scope: str = ""
) -> Any:
    """The statuses a status map may name."""
    store: Any = deps.store
    return {"statuses": S.statuses(store, request.state.identity, pipeline_id, provider, connection_id, scope)}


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


@router.get(
    "/api/v2/tasks/{tid}/sync",
    **api_v2(
        "Tasks",
        "getTaskSync",
        "The task's sync with an outside issue: each field matching, sending, needs_you or off, the words a person reads, and why it is paused",
    ),
)
def task_sync(request: Request, tid: str, deps: Injected) -> Any:
    """The task's live pair, or none."""
    auth: Any = deps.auth
    store: Any = deps.store
    who = request.state.identity
    with store.read() as c:
        task_id = auth.resolve_task(c, who, tid)
        auth.task(c, who, task_id)
        pair = S.live_pair(c, task_id)
        return {"pair": S.pair_view(c, str(pair["id"])) if pair else None}


@router.post(
    "/api/v2/tasks/{tid}/sync/resolve",
    **api_v2(
        "Tasks",
        "resolveTaskSync",
        "Answer a synced field that waits on you: move_as_me (the held move, as you, under every gate), keep_tico, keep_external, wait or retry. The sync's owner, or anyone who may edit and move the task; people only",
    ),
)
def resolve_sync(request: Request, tid: str, body: SyncResolve, deps: Injected) -> Any:
    """The owner's answer to a field that waits on them."""
    auth: Any = deps.auth
    who = request.state.identity
    S.person(who)

    def work(c: Any) -> Any:
        task_id = auth.resolve_task(c, who, tid)
        task: Row = dict(auth.task(c, who, task_id))
        return S.resolve(c, who, auth.settings, task, body.field, body.choice, body.why, body.seen)

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/issue-sync/doorbells",
    **api_v2(
        "Tasks",
        "createIssueSyncDoorbell",
        "Set up a Jira or Linear webhook that tells sync at once when a synced issue changes: a webhook address bound to the record integration, and the shared secret the tracker signs with, both shown once. Its calls are checked, never kept, and only mark the synced issues they name to be read again; someone who holds Read and write on the connection's key, people only",
    ),
)
def create_doorbell(request: Request, body: Doorbell, deps: Injected) -> Any:
    """A webhook doorbell for a sync connection."""
    from . import triggers

    settings: Any = deps.settings
    who = request.state.identity
    vault = getattr(request.app.state, "vault", None)
    T: Any = triggers  # its vault receipt keeps neither secret in the idempotency row

    def work(c: Any) -> Any:
        return D.make(c, who, settings, vault, body.model_dump())

    return T.shown_once(request, body, work, settings)
