# pyright: strict
"""Contacts HTTP routes (`tico contacts`; it was the Directory, track 4). Each route is a call on backend/entities/store.py, which holds the
read rule (visible.py) and the writer gate, so a route holds no SQL (the lint test keeps the entity tables to the store).
A read answers with what the caller may see; a write names the caller as its actor, and runs through `mutate` so a retry
with the same Idempotency-Key lands once.

Every path is under /api/v2/entities, not /api/v2/directory, which is the people directory's (SSO and SCIM)."""

import json
import sqlite3
from typing import TYPE_CHECKING, Annotated, Any, cast

from fastapi import Request
from pydantic import Field

from backend import api_routing, threads
from backend.api_answers.contacts import ContactsActivityHistory, ContactsNamesResult, ContactsRecordResult
from backend.api_contract import api_v2
from backend.deps import Deps, Injected
from backend.entities import store as ES
from backend.entities import visible as V
from backend.models import Contract
from backend.store import Problem

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from backend.auth import Auth
    from backend.store import Store

SOURCE = "hub"  # what an entity value's source says when the Contacts tools wrote it; the source_id is the actor


class ContactsNames(Contract):
    ids: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1, max_length=100)


class ContactsUpsert(Contract):
    type: str
    match: dict[str, str] = Field(default_factory=dict)  # one of: id, email, domain, name
    values: dict[str, Any] = Field(default_factory=dict)
    name: str | None = None
    confidence: float = Field(0.6, ge=0, le=1)


class ContactsLinkCreate(Contract):
    from_ref: str
    link_key: str
    to_ref: str
    valid_from_on: str | None = None
    valid_until_on: str | None = None
    confidence: float = Field(0.6, ge=0, le=1)


class ContactsUnlink(Contract):
    link_id: str


class ContactsMerge(Contract):
    keep: str
    drop: str


class ContactsUnmerge(Contract):
    drop: str


class ContactsStatus(Contract):
    ref: str  # the entity's id, as its card gave it with the status_version
    version: int = Field(
        ge=0, le=2**53
    )  # the status_version read with it (tico contacts get); a stale one is refused, 409
    status: str = Field("", max_length=100)
    next_step: str = Field("", max_length=500)
    next_step_due: str = Field("", max_length=10)  # YYYY-MM-DD
    flags: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=20)


class ContactsOwner(Contract):
    ref: str
    owner: str = Field("", max_length=200)  # human:<id> or bot:<id or slug>; "" for none


class ContactsNoteCreate(Contract):
    ref: str
    body: str
    audience: str = "company"


class ContactsExternalRef(Contract):
    ref: str
    system: str = Field(max_length=100)
    external_type: str = Field(max_length=100)
    external_id: str = Field(max_length=500)
    connection_id: str = Field("", max_length=200)
    url: str = Field("", max_length=2000)
    revision: str = Field("", max_length=200)
    status: str = "active"


class ContactsOption(Contract):
    key: str
    label: str


class ContactsTypeCreate(Contract):
    key: str
    name: str
    description: str
    plural_name: str = ""
    icon: str = ""


class ContactsAttributeCreate(Contract):
    key: str
    name: str
    description: str
    value_type: str
    options: list[ContactsOption] = Field(default_factory=list)
    multiple: bool = False
    unique_value: bool = False
    required: bool = False
    sensitive: bool = False
    owner: str | None = None


class ContactsLinkTypeCreate(Contract):
    key: str
    name: str
    inverse_name: str
    description: str
    from_type: str | None = None
    to_type: str | None = None
    inherits_rules: bool = False
    symmetric: bool = False


router = api_routing.router()


def _mutate(deps: Deps) -> "Callable[[Request, Contract, Callable[[sqlite3.Connection], Any]], Any]":
    """The app's write path (Deps.mutate), typed as these routes call it, as the old install took it."""
    return deps.mutate


def _read(store: "Store") -> "AbstractContextManager[sqlite3.Connection]":
    # One snapshot for the request, typed for the Directory's functions (as heartbeat.py types its transaction): the
    # caller's grants, the page and its counts agree, and what the reads share is read once (read_cache.py).
    return cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction())


def _caller(request: Request, auth: "Auth") -> str:
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    return who.actor


def _trace(request: Request, store: "Store", entity_id: str) -> None:
    """A bot run's lookup (`get` or `rules`): the run trace the linker links that run's text to."""
    attempt_id = getattr(request.state.identity, "attempt_id", "") or ""
    if attempt_id:
        with store.transaction() as c:
            ES.record_lookup(cast("sqlite3.Connection", c), attempt_id, entity_id)


def _resolve(c: sqlite3.Connection, actor: str, ref: str) -> dict[str, Any] | None:
    """The one visible entity a read's reference names: None when none shows, and the matches when several do."""
    found = ES.get(c, actor, ref)
    if not found:
        raise Problem("not_found", f"No entity {ref} that you can see", 404)
    return found[0] if len(found) == 1 else None


def _ambiguous(ref: str, c: sqlite3.Connection, actor: str) -> dict[str, Any]:
    return {"ambiguous": True, "ref": ref, "matches": [ES.brief(row) for row in ES.get(c, actor, ref)]}


def _where_we_operate(request: Request, auth: "Auth", link_key: str | None, touches_self: bool) -> None:
    """Where we operate switches laws on for the whole company, so a person changes it only as an owner or an admin.
    Bots keep the writer gate every Directory write has."""
    who = request.state.identity
    if link_key != "operates_in" or not touches_self or who.role not in ("owner", "human"):
        return
    if auth.company_role(who) not in ("owner", "admin"):  # pyright: ignore[reportUnknownMemberType]
        raise Problem("forbidden", "Only an owner or an admin changes where we operate", 403)


def _with_document_files(c: sqlite3.Connection, request: Request, auth: "Auth", body: dict[str, Any]) -> None:
    """A document is a file, not a contact: each linked document gets `file` ({id, title, page}) when it has a file
    the caller may open, and None when it has none (or one the caller may not see)."""
    from backend import files as F

    links = cast("list[dict[str, Any]]", body.get("links") or [])
    documents = [str(link["other_id"]) for link in links if link.get("other_type") in ES.NOT_CONTACTS]
    found = ES.document_files(c, documents)
    rows: dict[str, sqlite3.Row] = {}
    if found:
        for row in c.execute(
            "SELECT f.*, p.file_id AS page_id FROM bot_files f LEFT JOIN pages p ON p.file_id = f.id "
            "WHERE f.id IN (SELECT value FROM json_each(?)) AND f.state <> 'deleted'",
            (json.dumps(list(found.values())),),
        ):
            rows[row["id"]] = row
        F.prime_visible(c, list(rows.values()))  # pyright: ignore[reportUnknownMemberType]
    cache: dict[Any, Any] = {}
    shown: dict[str, dict[str, Any] | None] = {}
    for entity_id, file_id in found.items():
        row = rows.get(file_id)
        visible = bool(row) and F.file_visible(c, auth, request.state.identity, row, cache)  # pyright: ignore[reportUnknownMemberType]
        shown[entity_id] = (
            {"id": row["id"], "title": row["title"], "page": row["page_id"] is not None} if row and visible else None
        )
    for link in links:
        if link.get("other_type") in ES.NOT_CONTACTS:
            link["file"] = shown.get(str(link["other_id"]))


def _teammate(c: sqlite3.Connection, request: Request, auth: "Auth", owner: str) -> str | None:
    """An owner as stored: `me`, human:<id>, or bot:<id or slug> resolved to its id when the caller may see that bot.
    None for no such teammate, and for a bot the caller may not see, alike."""
    from backend import hubdb as H

    who = _viewer(c, request, auth)
    if who is None:
        return None
    if owner == "me":
        return str(who.actor)
    kind, _, ident = owner.partition(":")
    if kind == "human" and ident:
        return owner if H.human(c, ident) and _person_seen(c, auth, who, owner) else None  # pyright: ignore[reportUnknownMemberType]
    if kind == "bot" and ident:
        bot = cast("dict[str, Any] | None", H.resolve_bot(c, ident))  # pyright: ignore[reportUnknownMemberType]
        if bot is None:
            return None
        access = cast("dict[str, Any]", auth.bot_access(c, who, bot["id"]))  # pyright: ignore[reportUnknownMemberType]
        return f"bot:{bot['id']}" if access["see"] else None
    return None


def _viewer(c: sqlite3.Connection, request: Request, auth: "Auth") -> Any:
    """The request's effective reader (auth.run_viewer: the person a shared Assistant run acts for); None for
    nobody. Bot visibility for owners is checked as them."""
    found = auth.run_viewer(c, request.state.identity)  # pyright: ignore[reportUnknownMemberType]
    return None if found.role == "none" else found  # pyright: ignore[reportUnknownMemberType]


def _person_seen(c: sqlite3.Connection, auth: "Auth", who: Any, person: str) -> bool:
    """Whether the effective reader may see this person (teammate access, as the people directory checks)."""
    from backend import teammate_access as TA

    return cast("bool", TA.can(c, who, "see", person, auth)) is True  # pyright: ignore[reportUnknownMemberType]


def _reader(c: sqlite3.Connection, request: Request, auth: "Auth") -> str:
    """Whose Contacts grants a status or owner write is checked by: the request's effective reader
    (auth.run_viewer, as page and task paths use). Nobody finds no entity."""
    from backend import page_links

    found = page_links.entity_reader(c, auth, request.state.identity)
    if found is None:
        raise Problem("not_found", "No entity that you can see", 404)
    return found


def _unmerged(c: sqlite3.Connection, actor: str, ref: str) -> str:
    """The entity a status or owner write names. A merged-away id is refused (409), never carried to the entity it
    went into, so a write meant for one entity never lands on another."""
    kept = ES.unmerged(c, actor, ref)
    if kept:
        raise Problem("merged", f"{ref} is merged into {kept}; read that one", 409, extra={"merged_into": kept})
    return ES.target(c, actor, ref)


def _still_seen(request: Request, store: "Store", auth: "Auth", result: dict[str, Any]) -> dict[str, Any]:
    """A write's answer (a retry's too) is shown only while its entity is one the caller still sees, and is not
    merged away since: a replay never answers through the merge. An owner answer is the owner now, as the caller
    may see it now."""
    with _read(store) as c:
        actor = _reader(c, request, auth)
        _unmerged(c, actor, str(result["entity"]))
        if not ES.visible_entity(c, actor, str(result["entity"])):
            raise Problem("not_found", "No entity that you can see", 404)
        if "owner" in result:
            result = {"entity": result["entity"], "owner": ES.owner_of(c, str(result["entity"]))}
            _seen_owners(c, request, auth, [result])
        elif "status_version" in result:
            result = {"entity": result["entity"], **ES.relationship(c, str(result["entity"]))}
    return result


def _seen_owners(c: sqlite3.Connection, request: Request, auth: "Auth", items: list[dict[str, Any]]) -> None:
    """A bot or person owner shows only to a reader who may see them; to anyone else the owner is hidden (None)."""
    from backend import teammate_access as TA

    who = _viewer(c, request, auth)
    owners = {o for item in items if (o := str(item.get("owner") or "")).startswith(("bot:", "human:"))}
    hidden = owners
    if who is not None:
        # Every owner at once: the page's bots in one access check, and the people hidden from this reader.
        bots = sorted(owner[4:] for owner in owners if owner.startswith("bot:"))
        levels = cast("dict[str, dict[str, Any]]", auth.bot_accesses(c, who, bots) if bots else {})  # pyright: ignore[reportUnknownMemberType]
        people = cast("set[str]", TA.hidden(c, who, "see", ("human",), auth))  # pyright: ignore[reportUnknownMemberType]
        hidden = {f"bot:{slug}" for slug, level in levels.items() if not level["see"]} | people - {str(who.actor)}
    for item in items:
        if item.get("owner") in hidden:
            item["owner"] = None


def _page_error(error: ValueError) -> Problem:
    return Problem("validation", str(error), 422)


@router.get("/api/v2/entities/self")
def contacts_self(request: Request, deps: Injected):
    """Who we are: our company, where we operate, and the obligations that bind us (none until rules arrive). Every
    bot's base context reads it."""
    store = deps.store
    auth = deps.auth
    actor = _caller(request, auth)
    with _read(store) as c:
        body = ES.self_summary(c, actor)
    if body is None:
        raise Problem("not_found", "Our company is not in Contacts yet", 404)
    return body


@router.get("/api/v2/entities/types")
def contacts_types(request: Request, deps: Injected):
    """The contact types: built-in and added, each with its description and who added it. Documents are not contacts."""
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    with _read(store) as c:
        return {"types": ES.types(c)}


@router.get("/api/v2/entities/counts")
def contacts_counts(request: Request, deps: Injected):
    """How many entities of each type you can see, each stopping at 1,000 and saying so (`approximate`)."""
    store = deps.store
    auth = deps.auth
    actor = _caller(request, auth)
    with _read(store) as c:
        return {"counts": ES.type_counts(c, actor)}


@router.get("/api/v2/entities/types/{type_key}")
def contacts_describe(request: Request, type_key: str, deps: Injected):
    """One type: its attributes (each with its owner and options) and the link types that may touch it."""
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    with _read(store) as c:
        body = ES.describe_type(c, type_key)
    if body is None:
        raise Problem("not_found", f"No entity type {type_key}; see tico contacts types", 404)
    return body


@router.get("/api/v2/entities/find/{type_key}")
def contacts_find(
    request: Request,
    deps: Injected,
    type_key: str,
    name: str | None = None,
    status: str | None = None,
    link: str | None = None,
    after: str | None = None,
    limit: int | None = None,
    detail: bool = False,
    owner: str | None = None,
    sort: str = "name",
):
    """A page of one type's entities you can see, by name, status, owner (`me`, human:<id> or bot:<id>) or a link to
    us (customer_of). Page with `next`. `sort=next` orders by the next step's due date, soonest first and none last,
    each row with its relationship status: what's next across your accounts is `owner=me&sort=next`. `detail` adds
    each row's organization, owner and the sources you can see it is known from (the Contacts list). Read as the
    request's effective reader (a shared Assistant run: the person it acts for; `me` is them too)."""
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    with _read(store) as c:
        actor = _reader(c, request, auth)
        if not ES.type_exists(c, type_key) or type_key in ES.NOT_CONTACTS:
            raise Problem("not_found", f"No contact type {type_key}; see tico contacts types", 404)
        if owner is not None:
            owner = _teammate(c, request, auth, owner)
            if owner is None:  # no teammate you can see: nobody's rows
                empty: dict[str, Any] = {"rows": [], "next": None, "count": 0, "approximate": False}
                return empty
        try:
            page = ES.find(
                c,
                actor,
                type_key,
                name=name,
                status=status,
                link=link,
                after=after,
                limit=limit or 50,
                detail=detail,
                owner=owner,
                sort=sort,
            )
        except ValueError as error:
            raise _page_error(error) from None
        if detail:
            _seen_owners(c, request, auth, cast("list[dict[str, Any]]", page["rows"]))
        return page


@router.post(
    "/api/v2/entities/names",
    **api_v2(
        "Contacts",
        "getContactsNames",
        "Current names for up to 100 entity IDs the caller can see",
        ContactsNamesResult,
        idempotency="This read needs no key. It checks current access on every call.",
    ),
)
def contacts_names(request: Request, body: ContactsNames, deps: Injected) -> ContactsNamesResult:
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    ids = list(dict.fromkeys(body.ids))
    with _read(store) as c:
        actor = _reader(c, request, auth)
        return {"names": ES.seen_entities(c, V.reader(c, actor, entity_ids=ids), ids)}


@router.get("/api/v2/entities/card")
def contacts_card(request: Request, ref: str, deps: Injected):
    """One entity as you see it: its values with source and age, its links, external records, and your notes. A
    reference two entities match returns both, and says so. Read as the request's effective reader."""
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    with _read(store) as c:
        actor = _reader(c, request, auth)
        found = ES.get(c, actor, ref)
        if not found:
            raise Problem("not_found", f"No entity {ref} that you can see", 404)
        if len(found) > 1:
            return _ambiguous(ref, c, actor)
        body = ES.card(c, actor, found[0]["id"])
        if body is not None:
            _with_document_files(c, request, auth, body)
            _seen_owners(c, request, auth, [body])
    if body is None:
        raise Problem("not_found", f"No entity {ref} that you can see", 404)
    _trace(request, store, found[0]["id"])
    return {"ambiguous": False, **body}


@router.get("/api/v2/entities/rules")
def contacts_rules(request: Request, deps: Injected, ref: str, action: str | None = None, as_bot: str | None = None):
    """The rules that apply to an entity, with their paths. Rules arrive in track 5, so none apply yet."""
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    with _read(store) as c:
        actor = _reader(c, request, auth)
        found = ES.get(c, actor, ref)
        if not found:
            raise Problem("not_found", f"No entity {ref} that you can see", 404)
        if len(found) > 1:
            return _ambiguous(ref, c, actor)
        applies = ES.rules(c, actor, found[0]["id"])
    _trace(request, store, found[0]["id"])
    return {"entity": found[0]["id"], "action": action, "as_bot": as_bot, "rules": applies or []}


@router.get("/api/v2/entities/history")
def contacts_history(
    request: Request,
    deps: Injected,
    ref: str,
    attribute: str | None = None,
    after: str | None = None,
    limit: int | None = None,
):
    """Past values of an entity's fields, newest first (one field with `attribute`). Page with `next`."""
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    with _read(store) as c:
        actor = _reader(c, request, auth)
        found = _resolve(c, actor, ref)
        if found is None:
            raise Problem("ambiguous", f"More than one entity matches {ref}; name one by id", 409)
        try:
            body = ES.history(c, actor, found["id"], attribute, after=after, limit=limit or 50)
        except ValueError as error:
            raise _page_error(error) from None
    if body is None:
        raise Problem("not_found", f"No history you can see for {ref}", 404)
    return body


@router.get(
    "/api/v2/entities/activity",
    **api_v2(
        "Contacts",
        "getEntityActivity",
        "List an entity's outside conversations and activities whose sources you can read, newest first. Pass next as after",
        ContactsActivityHistory,
    ),
)
def contacts_activity(request: Request, deps: Injected, ref: str, after: str | None = None, limit: int = 50):
    store = deps.store
    auth = deps.auth
    _caller(request, auth)
    with _read(store) as c:
        who = request.state.identity
        principals = cast("tuple[str, ...]", threads.entity_readers(c, who, auth))  # pyright: ignore[reportUnknownMemberType]
        if not principals:
            raise Problem("not_found", "Entity not found", 404)
        found = _resolve(c, principals[0], ref)
        if found is None:
            raise Problem("ambiguous", f"More than one entity matches {ref}; name one by id", 409)
        entity_id = str(found["id"])
        if not all(ES.visible_entity(c, actor, entity_id) for actor in principals[1:]):
            raise Problem("not_found", "Entity not found", 404)
        viewer = threads.viewer(auth, who)  # pyright: ignore[reportUnknownMemberType]
        task_scope = auth.task_sql(c, who)  # pyright: ignore[reportUnknownMemberType]
        thread_scope = threads.entity_scope(c, viewer, "th")  # pyright: ignore[reportUnknownMemberType]
        try:
            return ES.activity_history(
                c,
                entity_id,
                readers=principals,
                thread_scope=thread_scope,
                task_scope=task_scope,
                after=after,
                limit=limit,
            )
        except ValueError as error:
            raise _page_error(error) from None


@router.post("/api/v2/entities/types")
def contacts_type_add(request: Request, body: ContactsTypeCreate, deps: Injected):
    """Add an entity type. Its description is required; a near-duplicate of a type that exists is refused with that one."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)
    return mutate(
        request,
        body,
        lambda c: {
            "key": ES.add_type(
                c, actor, body.key, body.name, body.description, plural_name=body.plural_name, icon=body.icon
            )
        },
    )


@router.post("/api/v2/entities/types/{type_key}/attributes")
def contacts_attribute_add(request: Request, type_key: str, body: ContactsAttributeCreate, deps: Injected):
    """Add an attribute to a type. A select or status needs its options; an owner of connection:<id> makes it that
    connection's field."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)
    options = [{"key": option.key, "label": option.label} for option in body.options]
    return mutate(
        request,
        body,
        lambda c: {
            "key": ES.add_attribute(
                c,
                actor,
                type_key,
                body.key,
                body.name,
                body.value_type,
                body.description,
                options=options,
                multiple=body.multiple,
                unique_value=body.unique_value,
                required=body.required,
                sensitive=body.sensitive,
                owner=body.owner,
            ),
            "type": type_key,
        },
    )


@router.post("/api/v2/entities/link-types")
def contacts_link_type_add(request: Request, body: ContactsLinkTypeCreate, deps: Injected):
    """Add a link type. Its description is required; `inherits_rules` says whether a rule toward one end reaches the other."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)
    return mutate(
        request,
        body,
        lambda c: {
            "key": ES.add_link_type(
                c,
                actor,
                body.key,
                body.name,
                body.inverse_name,
                body.description,
                from_type=body.from_type,
                to_type=body.to_type,
                inherits_rules=body.inherits_rules,
                symmetric=body.symmetric,
            )
        },
    )


@router.post("/api/v2/entities")
def contacts_upsert(request: Request, body: ContactsUpsert, deps: Injected):
    """Create or update one entity of a type. `match` names it by id, email, domain or name; several matches are refused."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)
    return mutate(
        request,
        body,
        lambda c: ES.upsert(
            c,
            actor,
            body.type,
            match=body.match,
            values=body.values,
            name=body.name,
            source_type=SOURCE,
            source_id=actor,
            confidence=body.confidence,
        ),
    )


@router.post("/api/v2/entities/links")
def contacts_link(request: Request, body: ContactsLinkCreate, deps: Injected):
    """A typed, dated link between two entities you can see. The link type says which ends it may join. Where we
    operate (our company operates_in a place) is an owner's or an admin's."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)

    def work(c: sqlite3.Connection):
        from_id = ES.target(c, actor, body.from_ref)
        to_id = ES.target(c, actor, body.to_ref)
        _where_we_operate(request, auth, body.link_key, ES.touches_self(c, entity_ids=[from_id, to_id]))
        link_id = ES.link(
            c,
            actor,
            from_id,
            body.link_key,
            to_id,
            valid_from_on=body.valid_from_on,
            valid_until_on=body.valid_until_on,
            confidence=body.confidence,
            source_type=SOURCE,
            source_id=actor,
        )
        return {"id": link_id, "from": from_id, "link_key": body.link_key, "to": to_id}

    return mutate(request, body, work)


@router.post("/api/v2/entities/unlink")
def contacts_unlink(request: Request, body: ContactsUnlink, deps: Injected):
    """End a link: it stops being current today. Its history stays. Where we operate is an owner's or an admin's."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)

    def work(c: sqlite3.Connection):
        _where_we_operate(request, auth, ES.link_key_of(c, body.link_id), ES.touches_self(c, link_id=body.link_id))
        return {"id": ES.unlink(c, actor, body.link_id)}

    return mutate(request, body, work)


@router.post("/api/v2/entities/merge")
def contacts_merge(request: Request, body: ContactsMerge, deps: Injected):
    """Merge one entity into another: the dropped one's rows move to the kept one, and `unmerge` reverses it exactly."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)

    def work(c: sqlite3.Connection):
        keep = ES.target(c, actor, body.keep)
        drop = ES.target(c, actor, body.drop)
        return {"kept": ES.merge(c, actor, keep, drop), "merged": drop}

    return mutate(request, body, work)


@router.post("/api/v2/entities/unmerge")
def contacts_unmerge(request: Request, body: ContactsUnmerge, deps: Injected):
    """Reverse the last merge of a dropped entity, named by its own id (a merged reference resolves to the kept one)."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)
    return mutate(request, body, lambda c: {"unmerged": ES.unmerge(c, actor, body.drop)})


@router.post("/api/v2/entities/status")
def contacts_status(request: Request, body: ContactsStatus, deps: Injected):
    """A relationship's status, next step, its due date and flags, written together; each is replaced and an empty
    one cleared. `version` is the status_version you read: when someone wrote it since, nothing changes and the
    answer is 409 with the version it has now, to read and write again."""
    store = deps.store
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)

    def work(c: sqlite3.Connection):
        entity_id = _unmerged(c, _reader(c, request, auth), body.ref)
        if entity_id != body.ref:
            raise Problem("validation", "Name the entity by its id, the one you read its status_version with", 422)
        written = ES.set_status(
            c,
            actor,
            entity_id,
            body.version,
            status=body.status,
            next_step=body.next_step,
            next_step_due=body.next_step_due,
            flags=body.flags,
            reader=_reader(c, request, auth),
        )
        if written is None:
            now = ES.relationship(c, entity_id)["status_version"]
            raise Problem(
                "status_changed",
                f"The status changed since you read it (version {now} now); read it again",
                409,
                extra={"status_version": now},
            )
        return {"entity": entity_id, **written}

    return _still_seen(request, store, auth, mutate(request, body, work))


@router.post("/api/v2/entities/owner")
def contacts_owner(request: Request, body: ContactsOwner, deps: Injected):
    """Name the teammate who owns an entity: a person (human:<id>) or a bot (bot:<id>), or "" for none."""
    store = deps.store
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)

    def work(c: sqlite3.Connection):
        entity_id = _unmerged(c, _reader(c, request, auth), body.ref)
        owner = _teammate(c, request, auth, body.owner) if body.owner else ""
        if owner is None:
            raise Problem("not_found", f"No teammate {body.owner} that you can see", 404)
        return {"entity": entity_id, "owner": ES.set_owner(c, actor, entity_id, owner, _reader(c, request, auth))}

    return _still_seen(request, store, auth, mutate(request, body, work))


@router.post("/api/v2/entities/notes")
def contacts_note(request: Request, body: ContactsNoteCreate, deps: Injected):
    """A note on an entity. `audience` me keeps it to you; company shows it to everyone who sees the entity."""
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)

    def work(c: sqlite3.Connection):
        entity_id = ES.target(c, actor, body.ref)
        note_id = ES.note(c, actor, entity_id, body.body, audience=body.audience)
        return {"id": note_id, "entity": entity_id}

    return mutate(request, body, work)


@router.post(
    "/api/v2/entities/external-refs",
    **api_v2(
        "Contacts",
        "recordEntityExternalRef",
        "Record that an entity is a record in another system (a CRM account, a Jira customer): system, record type "
        "and id, through a connection (a tool's id; empty for none). Saving the same record again "
        "updates its url, revision and status; one already on another entity, or erased at its owner's request, is "
        "refused. status gone keeps the pointer off the card. The answer names the record and its entity by id only",
        ContactsRecordResult,
    ),
)
def contacts_external_ref(request: Request, body: ContactsExternalRef, deps: Injected):
    """Record that an entity is a record in another system, through a connection. The answer, which is also what a
    retry is answered with, holds only the record's and the entity's ids, and a retry checks the entity is still
    one the caller sees."""
    store = deps.store
    auth = deps.auth
    mutate = _mutate(deps)
    actor = _caller(request, auth)

    def work(c: sqlite3.Connection):
        entity_id = ES.target(c, actor, body.ref)
        row = ES.external_ref(
            c,
            actor,
            entity_id,
            body.system,
            body.external_type,
            body.external_id,
            connection_id=body.connection_id,
            url=body.url,
            revision=body.revision,
            status=body.status,
        )
        return {"id": row["id"], "entity": entity_id}

    result = mutate(request, body, work)
    # A retry answers the saved receipt: it is shown only while its entity, by the id it holds, is one the caller
    # still sees.
    with _read(store) as c:
        if not ES.visible_entity(c, actor, str(result["entity"])):
            raise Problem("not_found", f"No entity {body.ref} that you can see", 404)
    return result


__all__ = ["router"]
