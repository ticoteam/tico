"""Service keys: what another system holds to reach a few routes of this install, and nothing else.

A key has one scope. A `tasks` key (the default) lets a product backend put work in front of a person
when something happens there (a weekly report is ready for its account manager to review) and take it
away when the work is done there: one route, POST /api/v2/inbound/tasks. An `update` key lets a release
bot on another install update this one: check for updates, start an update to a named release and read
how it stands (the owner's "Update now", UPDATE_ROUTES). An `availability` key lets a site's booking page
read the open slots of the availability endpoints that list it, and book, move and cancel on them
(backend/modules/channels/calendar/availability.py); the endpoint's own `callers` decide which. A `bookings` key
only lists the bookings of the endpoints that list it: they hold guests' details, so a site's key never reads
them. A person's own token would carry everything that person may do; `Auth.authenticate` refuses a key on every
route outside its scope. It is stored as a
hash, shown once, and lasts until it is revoked; the owner and the bot administrators make, list and
revoke keys, and only the owner makes an `update` key, since only the owner updates the install. A key made with
a personal token ends when that token is revoked or expires (`made_with_token`), so a leaked token leaves no key behind.

The route is an upsert of the work as the other system sees it now. The pair (service key, that
system's own `key` for the work) names one task, so a call never depends on an earlier one: the
first call for a pair files the task, a later call changes what differs, `close` closes it, a call
without `close` reopens a closed one, and a close for work that never had a task files nothing.
A `create_only` call is for a caller that only reports the work once, however often it retries: it
files the task or leaves the one there is as people have it.
Tasks are filed by Tico itself, as routines file theirs, with every rule a create
has, and their description ends with a line naming the key's label, which is what a person sees.
"""

import re
import secrets

from fastapi import Request

from . import api_routing
from . import models as M
from . import rooms
from .store import H, Problem, digest
from .api_contract import api_v2
from .api_answers.tasks import InboundTaskResult
from .deps import Injected

PREFIX = "tico_sk_"
INBOUND_PATH = "/api/v2/inbound/tasks"
UPDATE_PATH = "/api/v2/system/update"
# The (method, path) pairs each scope reaches. /healthz needs no key at all.
ROUTES = {
    "tasks": {("POST", INBOUND_PATH)},
    "update": {
        ("GET", UPDATE_PATH),
        ("POST", UPDATE_PATH),
        ("POST", UPDATE_PATH + "/check"),
        ("GET", UPDATE_PATH + "/speed"),  # backend/flight.py `update_speed`
    },
}
# An availability key's routes name an endpoint and a booking, so they are a pattern; listing or changing endpoints,
# and approving a held booking, are people's.
AVAILABILITY_PATH = "/api/v2/availability"
AVAILABILITY_ROUTE = re.compile(
    AVAILABILITY_PATH + r"/[a-z0-9-]{2,60}/(slots|book|bookings/bk_[A-Za-z0-9_-]{8,48})", re.ASCII
)
# A booking is also read by the request_id its caller made it with.
BOOKING_READ_ROUTE = re.compile(AVAILABILITY_PATH + r"/[a-z0-9-]{2,60}/bookings/[^/]{8,200}", re.ASCII)
BOOKINGS_ROUTE = re.compile(AVAILABILITY_PATH + r"/[a-z0-9-]{2,60}/bookings", re.ASCII)
AVAILABILITY_METHODS = frozenset({"GET", "POST", "PATCH", "DELETE"})
FIELDS = (
    "id",
    "label",
    "scope",
    "created_at",
    "created_by",
    "last_used_at",
    "revoked_at",
    "revoked_by",
    "made_with_token",
)


def allowed(scope, method, path):
    if scope == "availability":
        if method == "GET" and BOOKING_READ_ROUTE.fullmatch(path):
            return True
        return method in AVAILABILITY_METHODS and AVAILABILITY_ROUTE.fullmatch(path) is not None
    if scope == "bookings":
        return method == "GET" and BOOKINGS_ROUTE.fullmatch(path) is not None
    return (method, path) in ROUTES.get(scope or "tasks", set())


def token_ended(c, token_id):
    """Whether the personal token a key was made with is revoked, expired or gone; False for a key made signed in."""
    if not token_id:
        return False
    row = c.execute("SELECT revoked_at,expires_at FROM human_tokens WHERE id=?", (token_id,)).fetchone()
    return not row or bool(row["revoked_at"]) or bool(row["expires_at"] and row["expires_at"] <= H.now())


def refusal(scope):
    if scope == "update":
        return "An update key only checks for updates, starts one and reads its status and speed (" + UPDATE_PATH + ")"
    if scope == "availability":
        return (
            "An availability key only reads open slots and books, reads, moves or cancels a booking ("
            + AVAILABILITY_PATH
            + "/<endpoint>/slots, /book and /bookings/<id>)"
        )
    if scope == "bookings":
        return "A bookings key only lists bookings, with GET " + AVAILABILITY_PATH + "/<endpoint>/bookings"
    return "A service key only files tasks, with POST " + INBOUND_PATH


def _admin(auth, who):
    """The owner and the admins, as themselves: never a bot, never the Assistant."""
    if who.role not in ("owner", "human") or who.via or not auth.bot_admin(who):
        raise Problem("forbidden", "Service keys are made and revoked by the owner and the admins", 403)


def listing(c, auth, who):
    """Every service key, newest first, with the label of the token it ends with; never the secret or its hash."""
    _admin(auth, who)
    return [
        dict(row)
        for row in c.execute(
            "SELECT " + ",".join("k." + f for f in FIELDS) + ",t.label AS token_label "
            "FROM service_keys k LEFT JOIN human_tokens t ON t.id=k.made_with_token "
            "ORDER BY k.created_at DESC"
        )
    ]


def create(c, auth, who, body):
    """Mint a key and return its plaintext, the one time it is shown."""
    _admin(auth, who)
    if body.scope == "update" and who.role != "owner":
        raise Problem("forbidden", "Only the owner makes an update key: only the owner updates this install", 403)
    key, key_id, now = PREFIX + secrets.token_urlsafe(30), H.new_id(), H.now()
    made_with = who.token_id or None
    c.execute(
        "INSERT INTO service_keys(id,label,key_hash,created_at,created_by,scope,made_with_token) VALUES(?,?,?,?,?,?,?)",
        (key_id, body.label, digest(key), now, who.actor, body.scope, made_with),
    )
    H.event(
        c,
        who.actor,
        "service_key.create",
        key_id,
        {"label": body.label, "scope": body.scope, "made_with_token": made_with},
    )
    return {
        "id": key_id,
        "key": key,
        "label": body.label,
        "scope": body.scope,
        "created_at": now,
        "made_with_token": made_with,
    }


def revoke(c, auth, who, key_id):
    """Stop a key at once. Its tasks stay as they are."""
    _admin(auth, who)
    row = c.execute("SELECT id,label,revoked_at FROM service_keys WHERE id=?", (key_id,)).fetchone()
    if not row:
        raise Problem("not_found", "Service key not found", 404)
    if row["revoked_at"]:
        raise Problem("revoked", "This service key is already revoked", 409)
    c.execute("UPDATE service_keys SET revoked_at=?,revoked_by=? WHERE id=?", (H.now(), who.actor, key_id))
    H.event(c, who.actor, "service_key.revoke", key_id, {"label": row["label"]})
    return {"id": key_id, "revoked": True}


def _owner(c, value):
    """`human:<id>`, `bot:<slug>`, or the email of a person on the roster."""
    value = str(value).strip()
    if value.startswith(("human:", "bot:")):
        actor = H.resolve_actor(c, value)
    else:
        row = (
            c.execute("SELECT id FROM humans WHERE lower(email)=?", (value.lower(),)).fetchone()
            if "@" in value
            else None
        )
        actor = H.human_actor(row["id"]) if row else None
    if not actor:
        raise Problem(
            "owner",
            value + " is not a person or a bot on the roster: send human:<id>, bot:<slug> or a person's email",
            422,
        )
    return actor


def upsert(c, auth, who, body):
    """Make the task for (this key, `body.key`) look the way the other system says it is now."""
    key_id, footer = H.actor_id(who.actor), "\n\n_Filed by " + who.token_label + " (service key)._"
    if body.due and (not H.parse_ts(body.due) or H.parse_ts(body.due).tzinfo is None):
        raise Problem("date", "due must be an ISO-8601 date/time with a timezone", 422)
    if body.create_only and body.close:
        raise Problem("validation", "create_only files a task and close ends one: send one of them", 422)
    pair = c.execute(
        "SELECT task_id FROM service_key_tasks WHERE key_id=? AND external_key=?", (key_id, body.key)
    ).fetchone()
    row = H.task(c, pair["task_id"]) if pair else None
    # A `create_only` call changes nothing and is told only the id it was given when it filed the task.
    if row and not body.create_only and H.task_private(c, row):
        raise Problem("forbidden", "This work is unavailable to a service key", 403)
    created = changed = False
    if not row and not body.close:
        missing = [name for name in ("owner", "title", "body") if not getattr(body, name)]
        if missing:
            raise Problem("validation", "A new task needs " + ", ".join(missing), 422)
        owner = _owner(c, body.owner)
        # The pair is what makes it one task, so two pieces of work may share a title and an owner.
        row = H.task_create(
            c,
            H.TICO_ACTOR,
            body.title,
            body.body + footer,  # the other system's words, and the line that names it: Tico's
            owner,
            body.due,
            deduplicate=False,
            conversation_id=rooms.task_conversation_id(c, auth, owner, H.TICO_ACTOR),
            labels=body.labels or [],
        )
        c.execute(
            "INSERT INTO service_key_tasks(key_id,external_key,task_id,created_at) VALUES(?,?,?,?)",
            (key_id, body.key, row["id"], H.now()),
        )
        for url in dict.fromkeys(body.links):
            H.task_link(c, H.TICO_ACTOR, row["id"], url)
        created = changed = True
    # `create_only` leaves the task as it is, and so does a close of a closed one.
    elif row and not body.create_only and not (body.close and row["status"] == "closed"):
        changed = _apply(c, body, row, footer, who.token_label)
    H.event(
        c,
        who.actor,
        "service_key.use",
        key_id,
        {"key": body.key, "task": row["id"] if row else None, "created": created, "changed": changed},
    )
    # A caller may write its own work, but cannot retrieve changes or attachments from teammates.
    return {"task": {"id": row["id"]} if row else None, "created": created, "changed": changed}


def _apply(c, body, row, footer, label):
    """Write what differs between the task and the call, reopening or closing it; whether anything did.
    The title is the create's: a later call leaves it as it is. Each change is the task call that makes it: a closed
    task opens again, then goes to its new owner, then takes the new fields."""
    task_id, changed = row["id"], False
    if row["status"] == "closed" and not body.close:  # no `close`: the work is open again over there
        H.task_move(c, H.TICO_ACTOR, task_id, H.TASK_REOPEN, f"Open again in {label}.")
        changed = True
    owner = _owner(c, body.owner) if body.owner else None
    if owner and owner != (H.task(c, task_id) or {}).get("owner_id"):
        H.task_reassign(c, H.TICO_ACTOR, task_id, owner, f"Given to them in {label}.")
        changed = True
    row = H.task(c, task_id)
    if not row:
        raise Problem("not_found", "No such task", 404)
    current = {"labels": H.task_labels(row), "due": row["due_at"]}
    wanted = {
        "labels": H._labels(body.labels) if body.labels is not None else None,
        "due": body.due,
    }
    fields = {name: value for name, value in wanted.items() if value is not None and value != current[name]}
    if fields:
        H.task_update(c, H.TICO_ACTOR, task_id, **fields)
    # New words from the other system: said on the task (a task has no description to rewrite), once each.
    said = body.body + footer if body.body is not None else None
    if said is not None and said.strip() not in H.task_words(c, task_id):
        from . import task_engine, task_wakes

        task_wakes.tell(c, task_engine.task(c, task_id) or row, said)
        fields["body"] = said
    have = {link["url"] for link in H.task_links(c, task_id)}
    links = [url for url in dict.fromkeys(body.links) if url not in have]
    for url in links:
        H.task_link(c, H.TICO_ACTOR, task_id, url)
    closing = body.close and (H.task(c, task_id) or {}).get("status") != "closed"
    if closing:
        H.task_close(c, H.TICO_ACTOR, task_id, body.note or "")
    return bool(changed or fields or links or closing)


router = api_routing.router()


@router.get(
    "/api/v2/service-keys",
    **api_v2("Session", "listServiceKeys", "Service keys, never the secret (owner and admins)"),
)
def list_service_keys(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    with store.read() as c:
        return {"keys": listing(c, auth, request.state.identity)}


@router.post(
    "/api/v2/service-keys",
    **api_v2(
        "Session",
        "createServiceKey",
        "Make a key another system uses to file, update and close tasks (scope tasks), to update this install (scope update, owner only), to read slots and book on the availability endpoints that list it (scope availability) or to list their bookings (scope bookings), and nothing else; shown once (owner and admins; a key made with a personal token ends with it)",
    ),
)
def create_service_key(request: Request, deps: Injected, body: M.ServiceKeyCreate):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    _admin(auth, who)
    secret = []

    def work(c):
        made = create(c, auth, who, body)
        # Idempotency stores only the acknowledgment; the one-time secret stays in this response.
        secret.append(made.pop("key"))
        return made

    made = mutate(request, body, work)
    return {**made, "key": secret[0]} if secret else made


@router.post("/api/v2/service-keys/{key_id}/revoke", **api_v2("Session", "revokeServiceKey", "Revoke a service key"))
def revoke_service_key(request: Request, deps: Injected, key_id: str, body: M.Empty):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(request, body, lambda c: revoke(c, auth, request.state.identity, key_id))


@router.post(
    INBOUND_PATH,
    **api_v2(
        "Tasks",
        "upsertInboundTask",
        "Another system's work as it is now, by its own key: files, updates, closes or reopens one task (service key only; docs/service-keys.md)",
        InboundTaskResult,
        security=[{"serviceKey": []}],
        idempotency="Not needed: the pair (service key, `key`) makes a repeated call harmless, and the header is ignored.",
    ),
)
def inbound_task(request: Request, deps: Injected, body: M.InboundTask):
    """No Idempotency-Key: the pair is the idempotency, and a stored answer replayed after a
    later call for the same work would undo that call."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    if who.role != "service" or who.scope != "tasks":
        raise Problem("forbidden", "This route takes a service key: Authorization: Bearer " + PREFIX + "...", 403)
    return store.write(who, lambda c: upsert(c, auth, who, body))
