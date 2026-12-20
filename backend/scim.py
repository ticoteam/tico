"""SCIM 2.0 server (RFC 7643/7644) so an identity provider can push people: Okta, Microsoft Entra
provisioning, JumpCloud and the like.

The subset those clients use: /Users (POST, GET by id, GET list with `filter=<attr> eq "<value>"`
and startIndex/count, PUT, PATCH, DELETE), /ServiceProviderConfig, /ResourceTypes, /Schemas, and a
/Groups that is always empty (turn group provisioning off in the IdP; people are what Tico needs).

Auth is one bearer token the owner creates in Settings > Humans (only its hash is kept). The route
is exempt from the app's sign-in (backend/app.py) and carries no browser identity, so the audit
actor is `scim`. Every write goes through the sync engine in backend/directory.py, so the same
rules hold: the owner and people added by hand are never deactivated, and a burst of
deactivations stops at the owner's mass-leave limit.

A user's SCIM `id` is the roster person id; `userName` is the email.
"""

import asyncio
import hmac
import inspect
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from . import access as Access
from . import api_routing
from . import directory as D
from . import hubdb as H
from .deps import Injected, of as deps_of
from .store import Problem, digest

if TYPE_CHECKING:
    from .deps import Deps

USER = "urn:ietf:params:scim:schemas:core:2.0:User"
ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
MEDIA = "application/scim+json"
MAX_COUNT = 200
MAX_BODY = 1_000_000
# A write's body, read by the request guard before the bearer token is checked (request_guard.public_answer).
WRITE_BODY = api_routing.BodyLimit(MAX_BODY)


class ScimError(Exception):
    def __init__(self, status, detail, scim_type=""):
        self.status, self.detail, self.scim_type = status, detail, scim_type


def _reply(body, status=200, headers=None):
    return JSONResponse(body, status_code=status, media_type=MEDIA, headers=headers)


def _error(status, detail, scim_type="", headers=None):
    body = {"schemas": [ERROR], "status": str(status), "detail": detail}
    if scim_type:
        body["scimType"] = scim_type
    return _reply(body, status, headers)


def resource(p, base):
    first, _, last = p["name"].partition(" ")
    out = {
        "schemas": [USER],
        "id": p["id"],
        "userName": p["email"],
        "displayName": p["name"],
        "name": {"formatted": p["name"], "givenName": first, "familyName": last},
        "title": p["title"],
        "active": not p["hidden"],
        "emails": [{"value": p["email"], "type": "work", "primary": True}],
        "meta": {"resourceType": "User", "location": f"{base}/Users/{p['id']}"},
    }
    if p["external_id"]:
        out["externalId"] = p["external_id"]
    if p["reports_to"]:
        out["schemas"].append(ENTERPRISE)
        out[ENTERPRISE] = {"manager": {"value": p["reports_to"]}}
    return out


# ----------------------------------------------------------------------------------- parsing
_TERM = re.compile(r'^\s*([A-Za-z0-9_.:\[\]"\- ]+?)\s+eq\s+("(?:[^"\\]|\\.)*"|[^\s"]+)\s*$', re.I)
_ATTRS = {
    "username": "email",
    "emails.value": "email",
    "externalid": "external_id",
    "id": "id",
    "emails[type eq \"work\"].value": "email",
}


def parse_filter(text):
    """`userName eq "a@b.c"` (and `and`-joined equalities, which Entra sends) -> [(field, value)]."""
    terms = []
    if not (text or "").strip():
        return terms
    for part in re.split(r'\s+and\s+(?=(?:[^"]*"[^"]*")*[^"]*$)', text or "", flags=re.I):
        m = _TERM.match(part)
        field = _ATTRS.get(m.group(1).strip().lower()) if m else None
        if not field:
            raise ScimError(
                400, "Only eq filters on userName, externalId, emails.value and id are supported", "invalidFilter"
            )
        value = m.group(2)
        value = json.loads(value) if value.startswith('"') else value  # Entra may send it unquoted
        terms.append((field, str(value)))
    return terms


def _bool(value):
    if isinstance(value, str):
        return value.strip().lower() == "true"  # Entra sends "True"/"False" as text
    return bool(value)


def _set(state, path, value, op):
    """Apply one PATCH path to the desired state. Unknown paths are ignored, as Entra sends many."""
    p = re.sub(r"\s+", " ", str(path or "")).strip()
    low = p.lower()
    if low.startswith(ENTERPRISE.lower() + ":"):
        low = low[len(ENTERPRISE) + 1 :]
    remove = op == "remove"
    if low == "active":
        state["active"] = False if remove else _bool(value)
    elif low == "username":
        if not remove and value:
            state["email"] = str(value).strip().lower()
    elif low == "emails" or low.startswith("emails") and low.endswith("value"):
        # Only a fallback: Entra may map userName and the work email to different attributes.
        if isinstance(value, list):
            value = next((e.get("value") for e in value if isinstance(e, dict) and e.get("primary")), None) or next(
                (e.get("value") for e in value if isinstance(e, dict)), ""
            )
        if not remove and value:
            state["alt"] = str(value).strip().lower()
    elif low in ("displayname", "name.formatted"):
        state["name"] = "" if remove else str(value or "").strip()
    elif low in ("name.givenname", "name.familyname"):
        state["parts"][low.split(".")[1]] = "" if remove else str(value or "").strip()
    elif low == "name" and isinstance(value, dict):
        for k in ("givenName", "familyName", "formatted"):
            if k in value:
                _set(state, "name." + k, value[k], op)
    elif low == "title":
        state["title"] = "" if remove else str(value or "").strip()
    elif low == "externalid":
        state["external_id"] = "" if remove else str(value or "").strip()
    elif low in ("manager", "manager.value"):
        state["manager"] = (
            "" if remove else str((value or {}).get("value") if isinstance(value, dict) else value or "").strip()
        )
    elif not p and isinstance(value, dict):
        for k, v in value.items():
            _set(state, k, v, op)
    elif low == "" or low == ENTERPRISE.lower():
        if isinstance(value, dict):
            for k, v in value.items():
                _set(state, k, v, op)


def desired(body, current=None, ops=None):
    """The record a create/replace/patch asks for. `current` is the person being changed."""
    state = {
        "email": current["email"] if current else "",
        "name": current["name"] if current else "",
        "title": current["title"] if current else "",
        "active": not current["hidden"] if current else True,
        "external_id": current["external_id"] if current else "",
        "manager": current["reports_to"] if current else "",
        "parts": {},
        "alt": "",
    }
    if ops is None:  # POST / PUT: the whole resource
        state["name"] = state["title"] = ""
        for key, value in body.items():
            if key not in ("schemas", "id", "meta", "groups"):
                _set(state, key if key != ENTERPRISE else "", value, "add")
    else:
        for o in ops:
            if not isinstance(o, dict):
                continue
            _set(state, o.get("path"), o.get("value"), str(o.get("op") or "").lower())
    state["email"] = state["email"] or state["alt"]
    if state["parts"] and not state["name"]:
        state["name"] = " ".join(x for x in (state["parts"].get("givenname"), state["parts"].get("familyname")) if x)
    elif state["parts"] and ops is not None:
        first, _, last = state["name"].partition(" ")
        state["name"] = " ".join(
            x for x in (state["parts"].get("givenname", first), state["parts"].get("familyname", last)) if x
        )
    return state


# ------------------------------------------------------------------------------------- routes
# The audit actor of every SCIM write.
LOCK_ACTOR = "scim"


@dataclass(frozen=True)
class Services:
    """What the routes below take besides Deps, set by `wire` where the old install call stood."""

    base: str  # the SCIM address, read from the app's public URL once, at wiring


def wire(app):
    deps: Deps = app.state.deps
    app.state.scim_services = Services(base=deps.settings.public_url + "/scim/v2")


def _services(request) -> Services:
    return request.app.state.scim_services


router = api_routing.router()


def _guard(request):
    store = deps_of(request).store
    header = request.headers.get("authorization") or ""
    # Some Okta templates send the header field verbatim, without the "Bearer " prefix.
    token = (header[7:] if header.lower().startswith("bearer ") else header).strip()
    with store.read() as c:
        cfg = D.load(c)
    stored = (cfg["scim"] or {}).get("token_hash") or ""
    if cfg["source"] != "scim" or not stored or not token or not hmac.compare_digest(digest(token), stored):
        raise ScimError(401, "Invalid or missing bearer token")
    return cfg


async def _body_of(request):
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        raise ScimError(400, "The body is not valid JSON", "invalidSyntax") from None
    if not isinstance(body, dict):
        raise ScimError(400, "The body must be a JSON object", "invalidSyntax")
    return body


def _wrap(fn):
    def _handle_error(exc):
        if isinstance(exc, ScimError):
            return _error(
                exc.status, exc.detail, exc.scim_type, {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
            )
        return _error(exc.status, exc.detail, headers={"Retry-After": "3600"} if exc.status == 429 else None)

    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_handler(*args, **kw):
            try:
                await asyncio.to_thread(_guard, kw["request"])
                return await fn(*args, **kw)
            except (ScimError, Problem) as exc:
                return _handle_error(exc)

        return async_handler

    @wraps(fn)
    def sync_handler(*args, **kw):
        try:
            _guard(kw["request"])
            return fn(*args, **kw)
        except (ScimError, Problem) as exc:
            return _handle_error(exc)

    return sync_handler


def _roster_of(c):
    from .views import roster

    return roster(c)


def _person_in(live, pid):
    p = next((x for x in live["people"] if x["id"] == pid), None)
    if not p:
        raise ScimError(404, "User not found")
    return p


def _apply_one(store, settings, prepare):
    """Run one desired record through the engine inside a single write transaction; returns (person, current)."""
    blocked, person, current, email = False, None, None, ""
    with store.transaction() as c:
        live = _roster_of(c)
        state, current = prepare(c, live)
        email = state["email"]
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise ScimError(400, "userName must be an email address", "invalidValue")
        record = {
            "email": email,
            "name": state["name"],
            "title": state["title"],
            "active": state["active"],
            "external_id": state["external_id"],
            "manager": state["manager"],
        }
        owner = Access.load_owner(c, settings)["email"]
        found = D.plan(live, [record], "scim", owner, False, Access.retired_emails(c))
        blocked = bool(found["leaves"]) and _recent_leaves(c) + len(found["leaves"]) > D.load(c)["mass_leave_limit"]
        if not blocked:
            for key in ("protected", "skipped"):
                for x in found[key]:
                    H.event(
                        c,
                        LOCK_ACTOR,
                        "directory.person_protected",
                        "",
                        {"email": x["email"], "reason": x.get("reason")},
                    )
            D.apply(c, LOCK_ACTOR, "scim", found, live, settings=settings)
            person = next((p for p in _roster_of(c)["people"] if p["email"] == email), None)
            cfg = D.load(c)
            cfg["last"] = {"at": H.now(), "ok": True, "auto": True, "source": "scim", "held": False}
            D.save(c, cfg)
    if blocked:
        # Its own transaction: a refusal rolls back the one it is raised in.
        with store.transaction() as c:
            H.event(c, LOCK_ACTOR, "directory.scim_guard", "", {"email": email})
        raise Problem(
            "too_many",
            "Too many deactivations in the last hour; the owner's mass-leave limit stopped this one",
            429,
        )
    return person, current


def _recent_leaves(c):
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    return c.execute(
        "SELECT COUNT(*) FROM events INDEXED BY events_task_origin "
        "WHERE action='directory.person_left' AND actor=? AND created_at>=?",
        (LOCK_ACTOR, since),
    ).fetchone()[0]


def _refresh(app, store):
    with store.read() as c:
        app.state.auth.sync_access(c)


def _person_by(c, pid):
    return _person_in(_roster_of(c), pid)


@router.get("/scim/v2/ServiceProviderConfig")
@_wrap
def config(request: Request):
    return _reply(
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
            "patch": {"supported": True},
            "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": MAX_COUNT},
            "changePassword": {"supported": False},
            "sort": {"supported": False},
            "etag": {"supported": False},
            "authenticationSchemes": [
                {
                    "type": "oauthbearertoken",
                    "name": "Bearer token",
                    "description": "A token created in Settings > Humans",
                }
            ],
        }
    )


@router.get("/scim/v2/ResourceTypes")
@_wrap
def resource_types(request: Request):
    return _reply(
        {
            "schemas": [LIST],
            "totalResults": 1,
            "startIndex": 1,
            "itemsPerPage": 1,
            "Resources": [
                {
                    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"],
                    "id": "User",
                    "name": "User",
                    "endpoint": "/Users",
                    "schema": USER,
                    "schemaExtensions": [{"schema": ENTERPRISE, "required": False}],
                }
            ],
        }
    )


@router.get("/scim/v2/Schemas")
@_wrap
def schemas(request: Request):
    return _reply(
        {
            "schemas": [LIST],
            "totalResults": 2,
            "startIndex": 1,
            "itemsPerPage": 2,
            "Resources": [
                {
                    "id": USER,
                    "name": "User",
                    "description": "User account",
                    "attributes": [
                        {"name": n, "type": "string", "multiValued": False, "required": n == "userName"}
                        for n in ("userName", "displayName", "title", "externalId")
                    ],
                },
                {
                    "id": ENTERPRISE,
                    "name": "EnterpriseUser",
                    "description": "Enterprise user",
                    "attributes": [{"name": "manager", "type": "complex", "multiValued": False, "required": False}],
                },
            ],
        }
    )


@router.get("/scim/v2/Groups")
@_wrap
def groups(request: Request):
    return _reply({"schemas": [LIST], "totalResults": 0, "startIndex": 1, "itemsPerPage": 0, "Resources": []})


@router.get("/scim/v2/Groups/{gid}")
@_wrap
def group(request: Request, gid: str):
    raise ScimError(404, "Group not found")


@router.post("/scim/v2/Groups")
@api_routing.guarded(body_limit=WRITE_BODY)
@_wrap
def group_create(request: Request):
    raise ScimError(501, "Groups are not supported; turn off group provisioning and provision users only")


@router.get("/scim/v2/Users")
@_wrap
def users(request: Request, deps: Injected):
    store = deps.store
    base = _services(request).base
    terms = parse_filter(request.query_params.get("filter", ""))
    try:
        start = max(1, int(request.query_params.get("startIndex", 1)))
        count = min(MAX_COUNT, max(0, int(request.query_params.get("count", 100))))
    except ValueError:
        raise ScimError(400, "startIndex and count must be integers", "invalidValue") from None
    with store.read() as c:
        people = _roster_of(c)["people"]
    for field, value in terms:
        people = [p for p in people if str(p[field]).lower() == value.lower()]
    page = people[start - 1 : start - 1 + count]
    return _reply(
        {
            "schemas": [LIST],
            "totalResults": len(people),
            "startIndex": start,
            "itemsPerPage": len(page),
            "Resources": [resource(p, base) for p in page],
        }
    )


@router.post("/scim/v2/Users")
@api_routing.guarded(body_limit=WRITE_BODY)
@_wrap
async def create(request: Request, deps: Injected):
    store = deps.store
    settings = deps.settings
    base = _services(request).base
    state = desired(await _body_of(request))

    def prepare(_c, live):
        if any(p["email"] == state["email"] for p in live["people"]):
            raise ScimError(409, "A user with that userName already exists", "uniqueness")
        return state, None

    def work():
        person, _ = _apply_one(store, settings, prepare)
        _refresh(request.app, store)
        return person

    person = await asyncio.to_thread(work)
    if not person:
        raise ScimError(400, "Nothing was created; an inactive user is not added", "invalidValue")
    return _reply(resource(person, base), 201, {"Location": f"{base}/Users/{person['id']}"})


@router.get("/scim/v2/Users/{pid}")
@_wrap
def get_user(request: Request, pid: str, deps: Injected):
    store = deps.store
    base = _services(request).base
    with store.read() as c:
        return _reply(resource(_person_by(c, pid), base))


@router.put("/scim/v2/Users/{pid}")
@api_routing.guarded(body_limit=WRITE_BODY)
@_wrap
async def replace(request: Request, pid: str, deps: Injected):
    store = deps.store
    settings = deps.settings
    base = _services(request).base
    body = await _body_of(request)

    def prepare(_c, live):
        current = _person_in(live, pid)
        state = desired(body)
        state["email"] = state["email"] or current["email"]
        if state["email"] != current["email"]:
            raise ScimError(400, "Changing userName is not supported", "mutability")
        return state, current

    def work():
        person, current = _apply_one(store, settings, prepare)
        _refresh(request.app, store)
        return person or current

    return _reply(resource(await asyncio.to_thread(work), base))


@router.patch("/scim/v2/Users/{pid}")
@api_routing.guarded(body_limit=WRITE_BODY)
@_wrap
async def patch(request: Request, pid: str, deps: Injected):
    store = deps.store
    settings = deps.settings
    base = _services(request).base
    body = await _body_of(request)
    ops = body.get("Operations") or body.get("operations")
    if not isinstance(ops, list):
        raise ScimError(400, "Operations is required", "invalidSyntax")

    def prepare(_c, live):
        current = _person_in(live, pid)
        state = desired(body, current, ops)
        if state["email"] != current["email"]:
            raise ScimError(400, "Changing userName is not supported", "mutability")
        return state, current

    def work():
        person, current = _apply_one(store, settings, prepare)
        _refresh(request.app, store)
        return person or current

    return _reply(resource(await asyncio.to_thread(work), base))


@router.delete("/scim/v2/Users/{pid}")
@_wrap
def delete(request: Request, pid: str, deps: Injected):
    store = deps.store
    settings = deps.settings

    def prepare(_c, live):
        current = _person_in(live, pid)
        return (
            {
                "email": current["email"],
                "name": current["name"],
                "title": current["title"],
                "active": False,
                "external_id": current["external_id"],
                "manager": "",
            },
            current,
        )

    _apply_one(store, settings, prepare)
    _refresh(request.app, store)
    return Response(status_code=204)
