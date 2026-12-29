"""Tags and template instances. Task visibility still governs every task on a tag page."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request, Response
from pydantic import Field

from .models import Contract, ID
from .store import H, Problem
from . import api_routing
from . import task_privacy as privacy
from .api_contract import api_v2
from .api_answers.tags import TagDetail, TagList, TagResult
from .deps import Injected


class TagCreate(Contract):
    key: ID
    label: str | None = None
    metadata: dict | None = None
    markdown: str | None = None
    is_template: bool = False
    template_id: ID | None = None
    owner: str | None = None


class TagUpdate(Contract):
    version: int
    label: str | None = None
    metadata: dict | None = None
    markdown: str | None = None
    owner: str | None = None
    # Bots allowed to attach and remove this tag on any task they can read; a task mover sets it, [] revokes.
    bot_writers: list[str] | None = Field(default=None, max_length=50)


@dataclass(frozen=True)
class Services:
    """What the tag routes take that Deps (backend/deps.py) does not carry: the task list's row reader."""

    task_views: Callable[..., Any]


def wire(app: Any, *, task_views: Callable[..., Any]) -> None:
    """The tag routes' services on `app`, where their old install call stood."""
    app.state.tags_services = Services(task_views=task_views)


def _services(request: Request) -> Services:
    return request.app.state.tags_services


def _mover(c, who):
    return who.role == "owner" or who.role == "human" and H.can_move(c, who.actor)


def _require_tag(c, who, ident):
    row = H.tag(c, ident)
    # The list's check, not the one-tag `tag_readable`: that looks up every task the tag was ever put on, one by one.
    if not row or not privacy.tags_readable(c, who, [row]):
        raise Problem("not_found", "Tag not found", 404)
    return row


router = api_routing.router()


@router.get("/api/v2/tags", **api_v2("Tags", "listTags", "Tags and templates", TagList))
def list_tags(request: Request, response: Response, deps: Injected, is_template: bool | None = None):
    from . import task_reads

    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    # One snapshot, so the read checks share its read cache (a plain read keeps none).
    with store.read_transaction() as c:
        answer = {"tags": privacy.tags_readable(c, who, H.tags(c, is_template))}
    # The validator is the answer itself and who asked: a list read again unchanged sends no body.
    tag = task_reads.etag("tags", who.actor, answer)
    if task_reads.fresh(request, tag):
        return task_reads.not_modified(tag)
    response.headers["ETag"] = tag
    return answer


@router.get("/api/v2/tags/{tag_id}", **api_v2("Tags", "getTag", "A tag and its visible tasks", TagDetail))
def show_tag(request: Request, tag_id: str, deps: Injected, limit: int = 500, offset: int = 0):
    store = deps.store
    auth = deps.auth
    task_views = _services(request).task_views
    who = request.state.identity
    auth.domain(who)
    # One snapshot, so the read checks share its read cache (a plain read keeps none).
    with store.read_transaction() as c:
        row = _require_tag(c, who, tag_id)
        limit, offset = max(1, min(limit, 500)), max(0, offset)
        tasks = H.tasks(c, label=row["key"], visible=auth.task_sql(c, who), limit=limit + 1, offset=offset)
        return {
            "tag": row,
            "editable": H.tag_can_edit(c, who.actor, row, _mover(c, who)),
            "tasks": task_views(tasks[:limit], c, who, auth.task_sql(c, who)),
            "next_offset": offset + limit if len(tasks) > limit else None,
        }


def _create(c, auth, who, body, template_id=None):
    auth.domain(who)
    owner = auth.target(c, who, body.owner) if body.owner else who.actor
    fields = body.model_dump(exclude={"owner", "template_id"})
    return {
        "tag": H.tag_create(
            c, who.actor, **fields, owner=owner, template_id=template_id or body.template_id, mover=_mover(c, who)
        )
    }


@router.post("/api/v2/tags", **api_v2("Tags", "createTag", "Create a tag or template", TagResult))
def create_tag(request: Request, body: TagCreate, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(request, body, lambda c: _create(c, auth, request.state.identity, body))


@router.post(
    "/api/v2/tags/{tag_id}/instances",
    **api_v2("Tags", "createTagInstance", "Copy a template into a task tag", TagResult),
)
def create_instance(request: Request, tag_id: str, body: TagCreate, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate

    def work(c):
        template = _require_tag(c, request.state.identity, tag_id)
        if body.template_id and H.tag(c, body.template_id) != template:
            raise Problem("kind", "Use the template named in the path", 422)
        return _create(c, auth, request.state.identity, body, template["id"])

    return mutate(request, body, work)


@router.post("/api/v2/tags/{tag_id}", **api_v2("Tags", "updateTag", "Edit a tag using its current version", TagResult))
def update_tag(request: Request, tag_id: str, body: TagUpdate, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate

    def work(c):
        who = request.state.identity
        auth.domain(who)
        row = _require_tag(c, who, tag_id)
        if not H.tag_can_edit(c, who.actor, row, _mover(c, who)):
            raise Problem("forbidden", "This tag is edited by its owner or a task mover", 403)
        if row["version"] != body.version:
            raise Problem("version_conflict", "Tag changed; fetch it and retry your update", 409)
        fields = body.model_dump(exclude={"version"}, exclude_none=True)
        if fields.get("owner"):
            fields["owner"] = auth.target(c, who, fields["owner"])
        return {"tag": H.tag_update(c, who.actor, row["id"], body.version, **fields, mover=_mover(c, who))}

    return mutate(request, body, work)
