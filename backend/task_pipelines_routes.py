# pyright: strict
"""The pipelines' settings records (docs/dev/pipelines-v3-cutover.md, "HTTP"): read them, save one, add one from a
preset, retire one.

The record is `pipeline_settings`'s: these routes read and write it whole, and every check is there. Everyone on the
team reads every pipeline record, a private one too: its tasks are private (backend/private_pipelines.py), not it.
"""

import re
from typing import Any, cast

from fastapi import Request, Response

from . import api_routing
from . import models as M
from . import pipeline_settings, task_engine, task_reads
from .store import Problem
from .api_contract import api_v2, ref
from .deps import Injected


# A pipeline made by its save names its own id: lowercase words joined by dashes. Not one of the paths 0.5 had under
# /api/v2/pipelines/, so an old client's call there is a 404, never a new pipeline.
NEW_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
RESERVED = frozenset({"overview", "setup", "decisions", "review", "tasks", "new", "log", "retire"})


def record(c: Any, who: Any, pipeline_id: str, admin: bool | None = None) -> dict[str, Any]:
    """The pipeline's settings record and what the caller may do with it. `admin` is
    `pipeline_settings.company_admin` of the caller, when a list has it already."""
    found = pipeline_settings.read(c, pipeline_id)
    if not found:
        raise Problem("not_found", "No such pipeline", 404)
    if admin is None:
        admin = pipeline_settings.company_admin(c, who.actor)
    row = task_engine.pipeline(c, pipeline_id)
    return {
        **found,
        "may_change": pipeline_settings.may_change(c, who.actor, row, admin),
        # Who owns a board is the company's owner's and Admins' to choose (pipeline_settings.OWNER_ADMINS_ONLY).
        "may_choose_owner": admin,
    }


router = api_routing.router()


@router.get(
    "/api/v2/pipelines",
    **api_v2("Pipelines", "listPipelines", "Every pipeline, each as its settings record", "PipelineSettingsList"),
)
def pipelines(request: Request, response: Response, deps: Injected):
    """Every pipeline, in the order they were made, each as its settings record."""
    auth: Any = deps.auth
    store: Any = deps.store
    who: Any = request.state.identity
    auth.domain(who)
    # One snapshot: every pipeline's rows, stages and requirements read together (pipeline_settings.prime), and the
    # caller's Admin standing once for the list.
    with store.read_transaction() as c:
        ids = [str(r[0]) for r in c.execute("SELECT id FROM pipelines ORDER BY created_at, id")]
        pipeline_settings.prime(c, ids)
        admin = pipeline_settings.company_admin(c, who.actor)
        answer = {"pipelines": [record(c, who, pid, admin) for pid in ids]}
    tag = task_reads.etag("pipelines", who.actor, answer)
    if task_reads.fresh(request, tag):
        return task_reads.not_modified(tag)
    response.headers["ETag"] = tag
    return answer


@router.get(
    "/api/v2/pipelines/{pipeline_id}",
    **api_v2("Pipelines", "getPipeline", "One pipeline's settings record", "PipelineSettingsResult"),
)
def pipeline(request: Request, pipeline_id: str, deps: Injected):
    auth: Any = deps.auth
    store: Any = deps.store
    who: Any = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return {"pipeline": record(c, who, pipeline_id)}


@router.get(
    "/api/v2/pipelines/{pipeline_id}/private-readers",
    **api_v2(
        "Pipelines",
        "getPipelinePrivateReaders",
        "Who else reads a private task as it moves through the pipeline, said before it is filed",
    ),
)
def pipeline_private_readers(
    request: Request, pipeline_id: str, deps: Injected, owner: str = "", parent: str = "", task: str = ""
) -> dict[str, Any]:
    """Who else reads a private task as it moves through this pipeline, said before it is filed (Product #449):
    for a new task for `owner` (under `parent`), when it would be private; for an existing `task`, as if it were
    made private. `{"private", "line"}`, `line` None when nobody else reads it. It never refuses a filing."""
    from . import hubdb, private_readers as PR

    H: Any = hubdb  # untyped module
    auth: Any = deps.auth
    store: Any = deps.store

    who: Any = request.state.identity
    auth.domain(who)
    with store.read() as c:
        if not pipeline_settings.read(c, pipeline_id):
            raise Problem("not_found", "No such pipeline", 404)
        if task:
            row: Any = H.task(c, auth.task(c, who, auth.resolve_task(c, who, task))["id"])
            found = PR.readers(c, pipeline_id, [row.get("requester_id"), *H.task_readers(row)])
            return {"private": True, "line": found["line"] if found else None}
        above: Any = H.task(c, auth.task(c, who, auth.resolve_task(c, who, parent))["id"]) if parent else None
        target = (H.resolve_actor(c, owner) or None) if owner else None
        if not PR.will_be_private(c, who.actor, target, None, above, pipeline_id):
            return {"private": False, "line": None}
        found = PR.readers(c, pipeline_id, [who.actor])
        return {"private": True, "line": found["line"] if found else None}


@router.post(
    "/api/v2/pipelines/{pipeline_id}",
    **api_v2(
        "Pipelines",
        "savePipeline",
        "Make or change a pipeline: the whole record, with the settings_version it was read at. Removing a stage that holds open tasks answers 409 stage_has_tasks (stages, and a move_to hint) until the record carries move_tasks_to {pipeline, stage}: its tasks move there first, in any pipeline",
        "PipelineSettingsResult",
        description="Set side: true on a work stage after the first to make it hand-moved. Side stages have no requirements, limit, expected time or on-enter action.",
        request_body={
            "required": True,
            "content": {"application/json": {"schema": ref("PipelineSettingsInput")}},
        },
    ),
)
def pipeline_save(request: Request, pipeline_id: str, body: M.PipelineRecord, deps: Injected):
    """Make the pipeline or change it: the whole record, with the `settings_version` it was read at (a bot must
    give it; a person may leave it out). A new pipeline's id is lowercase words joined by dashes, and none of the
    0.5 paths (RESERVED): those answer 404."""
    auth: Any = deps.auth
    who: Any = request.state.identity
    auth.domain(who)

    def write(c: Any) -> dict[str, Any]:
        made = c.execute("SELECT 1 FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
        if not made and (pipeline_id in RESERVED or not NEW_ID.match(pipeline_id)):
            raise Problem("not_found", "No such pipeline", 404)
        given = body.model_dump()
        seen = given.pop("settings_version", None)
        given.pop("may_change", None)
        given.pop("may_choose_owner", None)
        raw: Any = given.pop("move_tasks_to", None)
        given = {**given, "id": pipeline_id}
        move_to = cast("dict[str, Any] | None", raw) if raw is None or isinstance(raw, dict) else None
        if raw is not None and not (move_to and move_to.get("pipeline")):
            raise Problem("move_tasks_to", "move_tasks_to names a pipeline and a stage", 422)
        gone = pipeline_settings.holding(c, given)
        if gone and not move_to:
            # A stage that holds tasks goes once they have somewhere to go: the editor asks, then sends move_tasks_to.
            names = ", ".join(f"{g['name']} ({g['tasks']})" for g in gone)
            raise Problem(
                "stage_has_tasks",
                f"Say where the tasks of {names} go",
                409,
                extra={"stages": gone, "move_to": pipeline_settings.move_to_hint(c, given)},
            )
        saved = pipeline_settings.save(c, who.actor, given, seen, move_to)
        # A page bar close to one of Tico's but not the same is saved as it is, and the reply says so.
        notes = pipeline_settings.near_bar_notes(saved)
        return {"pipeline": record(c, who, pipeline_id), **({"notes": notes} if notes else {})}

    return deps.mutate(request, body, write)


@router.post(
    "/api/v2/pipelines/{pipeline_id}/from-preset",
    **api_v2(
        "Pipelines",
        "addPipelineFromPreset",
        "Make a pipeline from a preset the company does not have (Product beside the pair it replaced)",
        "PipelineSettingsResult",
    ),
)
def pipeline_from_preset(request: Request, pipeline_id: str, body: M.PipelineFromPreset, deps: Injected):
    """Make a pipeline from a preset the company does not have, under this new id: Product (`features`) beside the
    Product and Engineering pair it replaced, whose open tasks finish there. The company's owner and Admins."""
    auth: Any = deps.auth
    who: Any = request.state.identity
    auth.domain(who)

    def write(c: Any) -> dict[str, Any]:
        if pipeline_id in RESERVED or not NEW_ID.match(pipeline_id):
            raise Problem("not_found", "No such pipeline", 404)
        pipeline_settings.add_preset(c, who.actor, body.preset, pipeline_id, body.name, body.prefix)
        return {"pipeline": record(c, who, pipeline_id)}

    return deps.mutate(request, body, write)


@router.post(
    "/api/v2/pipelines/{pipeline_id}/retire",
    **api_v2(
        "Pipelines",
        "retirePipeline",
        "Take a pipeline out of use once it holds no open task; move_tasks_to {pipeline, stage} (another pipeline) moves its open tasks there first",
    ),
)
def pipeline_retire(request: Request, pipeline_id: str, body: M.PipelineRetire, deps: Injected):
    """Take a pipeline out of use once it holds no open task."""
    auth: Any = deps.auth
    who: Any = request.state.identity
    auth.domain(who)

    def write(c: Any) -> dict[str, Any]:
        place = body.move_tasks_to
        to = {"pipeline": place.pipeline, "stage": place.stage} if place else None
        pipeline_settings.retire(c, who.actor, pipeline_id, body.settings_version, to)
        return {"pipeline": record(c, who, pipeline_id)}

    return deps.mutate(request, body, write)
