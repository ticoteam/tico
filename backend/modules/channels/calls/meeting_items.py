"""What a meeting turns into: action items a person pushes to Tico as tasks.

A meeting holds three lists: **Doc updates**, **Tasks** and **Feature requests**, an outbox a
person empties. They live in `meeting_items` beside the meeting rather than inside its notes, so
they can be edited and pushed for as long as the meeting exists. A person adds an item, with or
without the quote it came from; a push creates an ordinary hub task, never a card in another tool.

Only a person changes status: `proposed → pushed` happens through Push and nowhere else. Push is
also the approval: a person pressed it.
"""

import difflib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import Request
from pydantic import Field

from backend import api_routing, media, task_references
from . import meeting_audience
from backend import models as M
from backend import people as P
from backend.store import H, Problem
from backend.views import human_only, roster
from backend.api_contract import api_v2
from backend.deps import Injected
from ....api_answers.meetings import MeetingItemResult, MeetingItemSent, MeetingItems, MeetingTaskProposalAccepted

SECTIONS = ("doc", "task", "feature")
PUSHABLE = SECTIONS
# A feature request is a task in Tico, at the bottom of the product team's queue;
# a person on the product or engineering team ranks and reassigns it. Its owner is the person
# who is primary for the product team in registry/people.yaml, else the environment owner.
FEATURE_TEAM = "product"
# Labels that describe a process, never a request; a push carrying one is refused.
PROCESS_LABELS = {
    "blocked",
    "blocked by specs",
    "needs architecture review",
    "needs peer review",
    "spec reviewed",
    "in review",
    "ready for qa",
}
DUPLICATE_RATIO = 0.8
DOC_BOT = "doc-updater"
# A doc update goes to the owner it names, else to DOC_BOT when the person can send it work.
DOC_OWNER_NAMED = "Pick someone on this team to own this doc update, then push again."
DOC_OWNER_DEFAULT = "Pick who this doc update is for, then push again."
# Only these keys mean anything per section, so anything else is a mistake worth naming.
DETAIL_KEYS = {
    "doc": ("document", "change", "why", "owner"),
    "task": ("owner", "due", "priority", "body"),
    "feature": ("side", "app", "area", "bug", "current", "expected", "labels"),
}
PRIORITIES = ("p0", "p1", "p2", "p3")
SIDES = {"B": ("back-end",), "F": ("front-end",), "B/F": ("back-end", "front-end")}


class ItemCreate(M.Contract):
    section: Literal["doc", "task", "feature"]
    text: str = Field(min_length=1, max_length=2_000)
    detail: dict = Field(default_factory=dict)
    quote: str = Field(default="", max_length=4_000)
    at_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    proposed_task_id: str | None = Field(default=None, min_length=1, max_length=200)
    status: Literal["proposed", "pushed"] = "proposed"
    result_ref: str | None = Field(default=None, max_length=240)


class ItemEdit(M.Contract):
    version: int = Field(default=1, ge=1)
    text: str | None = Field(default=None, min_length=1, max_length=2_000)
    detail: dict | None = None
    status: Literal["dismissed"] | None = None


class ItemPush(M.Contract):
    version: int = Field(default=1, ge=1)
    force: bool = False
    text: str | None = Field(default=None, min_length=1, max_length=2_000)
    detail: dict | None = None
    result_ref: str | None = Field(default=None, min_length=1, max_length=240)
    private: bool = False


def detail_of(section, value):
    """The detail a section understands. An unknown key is a mistake, not something to drop."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise Problem("detail", "detail must be an object", 422)
    allowed = DETAIL_KEYS[section]
    extra = sorted(set(value) - set(allowed))
    if extra:
        raise Problem(
            "detail", f"A {section} item has no {', '.join(extra)}; it takes {', '.join(allowed) or 'no detail'}", 422
        )
    out = {}
    for key, raw in value.items():
        if raw is None or raw == "":
            continue
        if key == "bug":
            out[key] = bool(raw)
        elif key == "labels":
            if not isinstance(raw, list) or any(not isinstance(v, str) for v in raw):
                raise Problem("detail", "labels must be a list of strings", 422)
            out[key] = [v.strip()[:100] for v in raw[:10] if v.strip()]
        else:
            out[key] = str(raw).strip()[:4_000]
    if out.get("priority") and out["priority"] not in PRIORITIES:
        raise Problem("detail", "priority is one of " + ", ".join(PRIORITIES), 422)
    return {k: v for k, v in out.items() if v not in ("", [])}


# ----------------------------------------------------------------------------- reading
def view(row, c=None, who=None, auth=None):
    item = dict(row)
    item["detail"] = json.loads(item.pop("detail") or "{}")
    return redact(c, who, auth, item) if c is not None else item


def redact(c, who, auth, value):
    """Apply current task access even to an idempotency receipt."""
    if isinstance(value, dict):
        value = {key: redact(c, who, auth, part) for key, part in value.items()}
        return task_references.redact(c, auth, who, value)
    if isinstance(value, list):
        return [redact(c, who, auth, part) for part in value]
    return value


def one(c, rid, iid):
    row = c.execute("SELECT * FROM meeting_items WHERE id=? AND meeting_id=?", (iid, rid)).fetchone()
    if not row:
        raise Problem("not_found", "Item not found on this meeting", 404)
    return row


def listing(c, who, rid, auth):
    """Every item on this meeting, grouped by section, plus whether this person may push."""
    record = media.authorized(c, who, rid)
    rows = [
        view(r, c, who, auth)
        for r in c.execute("SELECT * FROM meeting_items WHERE meeting_id=? ORDER BY created_at, id", (rid,))
    ]
    private = media.effective_audience(record['metadata']) != 'team'
    allowed = meeting_audience.audience(c, auth, record=record) if private and auth else None
    return {
        "id": rid,
        "can_send": record.get("review_state", "live") == "live",
        "can_push": record.get("review_state", "live") == "live",
        "audience": sorted(allowed) if allowed is not None else None,
        "sections": {section: [r for r in rows if r["section"] == section] for section in SECTIONS},
        "counts": {"proposed": sum(1 for r in rows if r["status"] == "proposed" and r["section"] in PUSHABLE)},
    }


# ----------------------------------------------------------------------------- writing
def add(c, record, author, body):
    """One proposed item."""
    section = body.section
    detail = detail_of(section, body.detail)
    ts, iid = H.now(), H.new_id()
    c.execute(
        "INSERT INTO meeting_items(id,meeting_id,section,text,detail,quote,at_ms,status,"
        "created_by,updated_by,pushed_at,result_ref,created_at,updated_at,proposed_task_id) "
        "VALUES(?,?,?,?,?,?,?,'proposed',?,NULL,NULL,NULL,?,?,?)",
        (
            iid,
            record["id"],
            section,
            body.text.strip(),
            json.dumps(detail, sort_keys=True),
            body.quote.strip(),
            body.at_ms,
            author,
            ts,
            ts,
            body.proposed_task_id,
        ),
    )
    H.event(c, author, "meeting.item_added", record["id"], {"item": iid, "section": section})
    return view(one(c, record["id"], iid))


def require_version(row, version):
    if row["version"] != version:
        raise Problem("version_conflict", "This item changed", 409, extra={"item": view(row)})


def edit(c, rid, author, iid, body, *, bump_version=True):
    row = one(c, rid, iid)
    require_version(row, body.version)
    if body.text is None and body.detail is None and body.status is None:
        raise Problem("validation", "Change the text, the detail, or delete the item", 422)
    if (body.text is not None or body.detail is not None) and row["status"] != "proposed":
        raise Problem("status", "Already sent", 409)
    if body.status == "dismissed" and row["status"] != "proposed":
        raise Problem("status", "Only a proposed item can be deleted", 409)
    sets, args = ["updated_by=?", "updated_at=?"], [author, H.now()]
    if bump_version:
        sets.append("version=version+1")
    if body.text is not None:
        sets.append("text=?")
        args.append(body.text.strip())
    if body.detail is not None:
        merged = json.loads(row["detail"] or "{}")
        for key in body.detail:
            merged.pop(key, None)
        merged.update(detail_of(row["section"], body.detail))
        sets.append("detail=?")
        args.append(json.dumps(merged, sort_keys=True))
    if body.status is not None:
        sets.append("status=?")
        args.append(body.status)
    c.execute(f"UPDATE meeting_items SET {','.join(sets)} WHERE id=? AND meeting_id=?", (*args, iid, rid))
    if body.status == "dismissed":
        H.event(c, author, "meeting.item_dismissed", rid, {"item": iid, "section": row["section"]})
    return view(one(c, rid, iid))


# ----------------------------------------------------------------------------- what Push makes
def source(settings, record, row, name):
    """The footer every pushed item carries: which meeting it came from, and the words it quotes."""
    started = str(record["metadata"].get("started") or record["created_at"])[:10]
    lines = [f"From meeting: {record['title']}, {started} — {name}"]
    if row["quote"]:
        lines.append("> " + row["quote"].replace("\n", " "))
    lines.append(f"Meeting: {settings.public_url}/#/meetings?meeting={record['id']}")
    return "\n".join(lines)


def person_name(c, who):
    return (P.person(H.actor_id(who.actor), roster(c)) or {}).get("name") or who.email or who.actor


def owner_of(c, detail):
    """`human:<id>` or `bot:<slug>`, checked against the roster and the bots table."""
    owner = str(detail.get("owner") or "").strip()
    if owner.startswith("human:") and c.execute("SELECT 1 FROM humans WHERE id=?", (owner[6:],)).fetchone():
        return owner
    named = H.resolve_bot(c, owner[4:]) if owner.startswith("bot:") else None
    if named:
        return "bot:" + named["id"]
    raise Problem("owner", "Choose an owner for this task: human:<id> or bot:<slug>", 422)


def push_task(c, settings, task_create, who, record, row, detail, private=False):
    owner = owner_of(c, detail)
    priority = detail.get("priority") or "p2"
    body = "\n\n".join(
        [detail.get("body") or "", f"Priority: {priority}", source(settings, record, row, person_name(c, who))]
    )
    created = task_create(
        c,
        who,
        M.TaskCreate(
            title=row["text"][:300],
            body=body,
            owner=owner,
            due=detail.get("due") or None,
            private=bool(
                private or record['metadata'].get('private') or media.effective_audience(record['metadata']) != 'team'
            ),
        ),
    )
    return created["task"]["id"]


def doc_owner(c, auth, who, detail):
    """Who a doc update is for: the owner the person named, else the documentation bot when this team has it and
    the person may send it work. Anything else is refused as a choice to make, never as "Unknown recipient"."""
    named = str(detail.get("owner") or "").strip()
    if not named:
        bot = H.resolve_actor(c, DOC_BOT)
        if not bot or not auth.bot_access(c, who, H.actor_id(bot))["write"]:
            raise Problem("owner", DOC_OWNER_DEFAULT, 422)
        return bot
    actor = H.resolve_actor(c, named)
    if not actor or actor == H.TICO_ACTOR:
        raise Problem("owner", DOC_OWNER_NAMED, 422)
    if actor.startswith("bot:"):
        auth.require_write(c, who, H.actor_id(actor), missing=DOC_OWNER_NAMED)
    return actor


def push_doc(c, settings, task_create, who, record, row, detail, auth):
    owner = doc_owner(c, auth, who, detail)
    body = "\n\n".join(
        part
        for part in [
            "Document: " + (detail.get("document") or "(the meeting did not name one)"),
            "Change: " + (detail.get("change") or row["text"]),
            ("Why: " + detail["why"]) if detail.get("why") else "",
            source(settings, record, row, person_name(c, who)),
        ]
        if part
    )
    created = task_create(c, who, M.TaskCreate(title=("Doc update: " + row["text"])[:300], body=body, owner=owner))
    return created["task"]["id"]


def feature_fields(settings, record, row, detail, name):
    """The task this feature request becomes: a plain title, labels and a body, per the plan."""
    side = detail.get("side") or ""
    area = (detail.get("area") or "").strip()
    sentence = " ".join(row["text"].split())
    title = f"{area + ' - ' if area else ''}{sentence}"[:300]
    labels = list(SIDES.get(side, (side,) if side else ()))
    if detail.get("app"):
        labels.append(str(detail["app"]).lower())
    if area:
        labels.append(area)
    if detail.get("bug"):
        labels.append("bug")
    for extra in detail.get("labels") or []:
        if extra not in labels:
            labels.append(extra)
    for label in labels:
        if str(label).strip().lower() in PROCESS_LABELS:
            raise Problem("label", f'"{label}" is a process label, not a request; leave it off', 403)
    if detail.get("bug"):
        what = (
            f"**Current behavior**\n{detail.get('current') or sentence}\n\n"
            f"**Expected behavior**\n{detail.get('expected') or ''}"
        ).strip()
    else:
        what = sentence
    return {"title": title, "labels": labels, "body": what + "\n\n" + source(settings, record, row, name)}


def _normalise(title):
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(title or "").lower()).split())


def feature_duplicate(c, title, who=None, auth=None):
    """An open task whose title means the same thing, or None."""
    wanted = _normalise(title)
    if not wanted:
        return None
    marks = ",".join("?" * len(H.ACTIVE_STATUSES))
    for row in c.execute(f"SELECT id,title,status FROM tasks WHERE status IN ({marks})", H.ACTIVE_STATUSES):
        try:
            if auth is None:
                continue
            auth.task(c, who, row['id'])
        except Problem:
            continue
        if difflib.SequenceMatcher(None, wanted, _normalise(row["title"])).ratio() >= DUPLICATE_RATIO:
            return {"id": row["id"], "name": row["title"], "list": row["status"]}
    return None


def feature_owner(c):
    """The person primary for the product team, else the environment owner."""
    r = roster(c)
    for person in r.get("people") or []:
        if FEATURE_TEAM in (person.get("primary_for") or []):
            return H.human_actor(person["id"])
    return H.human_actor(r.get("default_user") or H.default_human(c))


def push_feature(c, settings, task_create, who, record, row, detail, force, auth=None):
    """The feature-request task, or a 409 naming the task that already says this."""
    fields = feature_fields(settings, record, row, detail, person_name(c, who))
    if not force:
        found = feature_duplicate(c, fields["title"], who, auth)
        if found:
            found["url"] = f"{settings.public_url}/#/task/{found['id']}"
            raise Problem(
                "duplicate",
                f"An open task already says this: {found['name']} ({found['list']})",
                409,
                extra={"duplicate": found},
            )
    # A feature request is a backlog item (a bug, a feature), not an ask, so rule 7 does not shape it.
    created = task_create(
        c,
        who,
        M.TaskCreate(title=fields["title"], body=fields["body"], owner=feature_owner(c), labels=fields["labels"]),
        lint=False,
    )
    return created["task"]["id"]


def pushable(c, who, rid, iid):
    record = media.authorized(c, who, rid)
    media.require_live(record)
    row = one(c, rid, iid)
    if row["section"] not in PUSHABLE:
        raise Problem("section", "This section is not pushed", 422)
    if row["status"] == "dismissed":
        raise Problem("status", "This item was deleted; it is not pushed", 409)
    return record, row


def record_push(c, who, rid, iid, ref):
    row = one(c, rid, iid)
    if row["status"] == "pushed":  # a second click, or a concurrent one: one result
        return view(row)
    ts = H.now()
    c.execute(
        "UPDATE meeting_items SET version=version+1,status='pushed',result_ref=?,pushed_at=?,updated_by=?,updated_at=? "
        "WHERE id=? AND meeting_id=?",
        (ref, ts, who.actor, ts, iid, rid),
    )
    H.event(c, who.actor, "meeting.item_pushed", rid, {"item": iid, "section": row["section"], "result": ref})
    return view(one(c, rid, iid))


# ----------------------------------------------------------------------------- routes
@dataclass(frozen=True)
class Services:
    task_create: Any  # the app's task_create (backend/task_actions_routes.py), a push's new task


def wire(app, task_create):
    """The app's task_create, kept where the routes are added."""
    app.state.meeting_items = Services(task_create=task_create)


def _reply(request, deps, body, work, rid):
    store: Any = deps.store
    auth: Any = deps.auth
    mutate = deps.mutate
    try:

        def receipt(c):
            result = work(c)
            if 'item' in result:
                result = {**result, 'item_id': result['item']['id']}
                result.pop('item')
            return result

        result = mutate(request, body, receipt, check=lambda c: media.authorized(c, request.state.identity, rid))
    except Problem as exc:
        if exc.code == "version_conflict":
            with store.read() as c:
                exc.extra = redact(c, request.state.identity, auth, exc.extra)
        raise
    with store.read_transaction() as c:
        media.authorized(c, request.state.identity, rid)
        result = dict(result)
        iid = result.pop('item_id', None) or (result.get('item') or {}).get('id')
        if iid:
            result['item'] = view(one(c, rid, iid))
        return redact(c, request.state.identity, auth, result)


router = api_routing.router()


@router.get(
    "/api/v2/meetings/{rid}/items",
    **api_v2(
        "Meetings",
        "listMeetingItems",
        "Pending and sent items grouped by section; can_send for every reader of a live meeting, audience for a private meeting. Task references are redacted per viewer",
        MeetingItems,
    ),
)
@router.get("/api/meetings/{rid}/items")
def items(request: Request, rid: str, deps: Injected):
    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    human_only(who)
    with store.read() as c:
        return listing(c, who, rid, auth)


@router.post(
    "/api/v2/meetings/{rid}/items",
    **api_v2(
        "Meetings",
        "addMeetingItem",
        "Add a pending item, or upload an already sent item with status=pushed and a result_ref for a task you requested",
    ),
)
@router.post("/api/meetings/{rid}/items")
def create(request: Request, rid: str, body: ItemCreate, deps: Injected):
    auth: Any = deps.auth
    who = request.state.identity
    human_only(who)

    def work(c):
        record = media.authorized(c, who, rid)
        if body.proposed_task_id:
            if body.section != 'task' or body.status != 'proposed':
                raise Problem('section', 'Only a proposed task item can propose a link', 422)
            if not task_references.readable(c, auth, who, body.proposed_task_id):
                body_local = body.model_copy(update={'proposed_task_id': None})
            else:
                body_local = body
        else:
            body_local = body
        if body.status == "pushed":
            if not body.result_ref:
                raise Problem("result_ref", "A sent item needs a task", 422)
            task = auth.task(c, who, body.result_ref)
            if task['requester_id'] != who.actor:
                raise Problem('forbidden', 'Only the requester may link a sent task', 403)
        elif body.result_ref:
            raise Problem("result_ref", "Only a sent item has a task", 422)
        item = add(c, record, who.actor, body_local)
        if body.status == "pushed":
            item = record_push(c, who, rid, item["id"], body.result_ref)
            meeting_audience.record_sent_link(c, rid, body.result_ref, who.actor)
        return {"item": item}

    return _reply(request, deps, body, work, rid)


@router.post(
    "/api/v2/meetings/{rid}/items/{iid}/link",
    **api_v2(
        "Meetings",
        "acceptMeetingTaskProposal",
        "Accept a readable task proposal without creating a task; the meeting must be shared",
        MeetingTaskProposalAccepted,
    ),
)
@router.post("/api/meetings/{rid}/items/{iid}/link")
def accept_link(request: Request, rid: str, iid: str, body: M.Empty, deps: Injected):
    auth: Any = deps.auth
    who = request.state.identity
    human_only(who)

    def work(c):
        media.require_live(media.authorized(c, who, rid))
        row = one(c, rid, iid)
        if row['status'] == 'pushed':
            return {'item': view(row), 'pushed': False}
        if row['status'] != 'proposed':
            raise Problem('status', 'This item was dismissed', 409)
        if row['section'] != 'task' or not row['proposed_task_id']:
            raise Problem('proposal', 'This item has no task to link', 409)
        task = auth.task(c, who, row['proposed_task_id'])
        c.execute(
            'INSERT OR IGNORE INTO meeting_task_links(id,meeting_id,task_id,kind,created_by,created_at) '
            "VALUES(?,?,?,'proposal',?,?)",
            (H.new_id(), rid, task['id'], who.actor, H.now()),
        )
        return {'item': record_push(c, who, rid, iid, task['id']), 'pushed': True}

    return _reply(request, deps, body, work, rid)


@router.post(
    "/api/v2/meetings/{rid}/items/{iid}",
    **api_v2(
        "Meetings",
        "editMeetingItem",
        "Edit at the expected version; stale writes return 409 with the current item. Detail merges keys, null or empty clears a key. Sent items refuse text and detail edits",
        MeetingItemResult,
    ),
)
@router.post("/api/meetings/{rid}/items/{iid}")
def change(request: Request, rid: str, iid: str, body: ItemEdit, deps: Injected):
    who = request.state.identity
    human_only(who)

    def work(c):
        media.authorized(c, who, rid)
        return {"item": edit(c, rid, who.actor, iid, body)}

    return _reply(request, deps, body, work, rid)


@router.post(
    "/api/v2/meetings/{rid}/items/{iid}/push",
    **api_v2(
        "Meetings",
        "sendMeetingItem",
        "Apply final fields at the expected version and send in one transaction, or reconcile an already created task you requested with result_ref. An already sent item returns its existing task with pushed=false even at a stale version; other stale sends return 409 with the current item. Private meetings require every new task reader inside the meeting audience",
        MeetingItemSent,
    ),
)
@router.post("/api/meetings/{rid}/items/{iid}/push")
def push(request: Request, rid: str, iid: str, body: ItemPush, deps: Injected):
    auth: Any = deps.auth
    settings = deps.store.settings
    task_create = request.app.state.meeting_items.task_create
    who = request.state.identity
    human_only(who)

    def work(c):
        record, row = pushable(c, who, rid, iid)
        if body.result_ref is not None:
            task = auth.task(c, who, body.result_ref)
            if body.text is not None or body.detail is not None:
                raise Problem("validation", "Save edits before linking a sent task", 422)
            if row["status"] == "pushed" and row["result_ref"] != body.result_ref:
                raise Problem("status", "Already sent to another task", 409)
            if row["status"] == "pushed":
                return {"item": view(row), "pushed": False}
            if task['requester_id'] != who.actor:
                raise Problem('forbidden', 'Only the requester may link a sent task', 403)
            require_version(row, body.version)
            item = record_push(c, who, rid, iid, body.result_ref)
            meeting_audience.record_sent_link(c, rid, body.result_ref, who.actor)
            return {"item": item, "pushed": row["status"] != "pushed"}
        if row["status"] == "pushed":
            return {"item": view(row), "pushed": False}
        require_version(row, body.version)
        if body.text is not None or body.detail is not None:
            # The final edits and task creation are one atomic version change.
            edit(
                c,
                rid,
                who.actor,
                iid,
                ItemEdit(version=body.version, text=body.text, detail=body.detail),
                bump_version=False,
            )
            row = one(c, rid, iid)
        detail = json.loads(row["detail"] or "{}")
        owner = (
            owner_of(c, detail)
            if row["section"] == "task"
            else doc_owner(c, auth, who, detail)
            if row["section"] == "doc"
            else feature_owner(c)
        )
        participants = meeting_audience.check(c, auth, who, owner, record=record)

        def create_task(c, who, body, **kwargs):
            if participants is not None:
                body = body.model_copy(update={"private": True})
            created = task_create(c, who, body, **kwargs)
            actual = H.task(c, created['task']['id'])
            meeting_audience.check(
                c,
                auth,
                who,
                actual['owner_id'],
                record=record,
                readers=H.task_readers(actual),
                requester=actual['requester_id'],
            )
            meeting_audience.grant(c, actual['id'], participants, who.actor)
            meeting_audience.record_sent_link(c, rid, actual['id'], who.actor)
            return created

        if row["section"] == "task":
            result = push_task(c, settings, create_task, who, record, row, detail, body.private)
        elif row["section"] == "doc":
            result = push_doc(c, settings, create_task, who, record, row, detail, auth)
        else:
            # a close match among open tasks is refused; `force` is the person saying they meant it
            result = push_feature(c, settings, create_task, who, record, row, detail, body.force, auth)
        return {"item": record_push(c, who, rid, iid, result), "pushed": True}

    return _reply(request, deps, body, work, rid)
