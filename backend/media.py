"""Cloud-owned meetings and notes: the list, the detail, edits, comments and Send. Never calls a model."""

import asyncio
import base64
import binascii
import json
import mimetypes
import secrets
import re
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from fastapi import FastAPI, Query, Request, Response

from pydantic import Field, ValidationError

from . import api_routing
from . import file_library
from . import flight
from .channel_hooks import calls
from . import models as M
from . import task_text_keys
from . import note_outcomes
from . import read_cache
from .blobs import Blobs, brief, register
from .file_metadata import PREVIEW_PENDING, Metadata, preview_missing
from .files import adopt_title, is_file_id
from clients import bot_files as BF
from clients.judge import MAX_STATE_CHARS
from . import rooms
from . import visuals
from .store import H, P, Problem, encode, digest as request_digest
from .views import default_bot, human_only, roster
from .api_contract import api_v2, error
from .api_answers.tasks import TaskFileList, TaskFileResult
from .deps import Injected, of as deps_of

if TYPE_CHECKING:
    from .auth import Auth
    from .files import Files
    from .store import Store


class Note(M.Contract):
    text: M.Text
    title: str = Field(default="", max_length=300)
    calendar: dict | None = None
    bot_id: str = Field(default="auto", max_length=200)


class Edit(M.Contract):
    title: str | None = Field(default=None, max_length=300)
    note: str | None = Field(default=None, max_length=200_000)
    private: bool | None = None
    version: int = Field(ge=1)


class Send(M.Contract):
    bot_id: str = Field(default="auto", max_length=200)
    instructions: str = Field(default="", max_length=200_000)


ATTACHMENT_MAX_BYTES = BF.ATTACHMENT_MAX_BYTES
MULTIPART_MAX_BYTES = 100_000_000
TASK_FILE_BASE64_MAX = (ATTACHMENT_MAX_BYTES + 2) // 3 * 4


def _multipart(request):
    return request.headers.get("content-type", "").lower().startswith("multipart/form-data")


def _stream_attachment(request):
    # Confirm-card dispatches use the guard's exact JSON body check.
    who = request.state.identity
    return _multipart(request) and not (who.confirmed and who.action_id)


PERSON_ATTACHMENT_UPLOAD = api_routing.BodyLimit(
    lambda request, settings: MULTIPART_MAX_BYTES if _stream_attachment(request) else 20_000_000,
    streamed=_stream_attachment,
    roles=("human", "owner"),
)


def _thread_upload_bytes(request, settings):
    if _stream_attachment(request):
        return MULTIPART_MAX_BYTES
    return 2_000_000 if request.state.identity.role == "bot" else 20_000_000


THREAD_MESSAGE_UPLOAD = api_routing.BodyLimit(
    _thread_upload_bytes, roles=("human", "owner", "bot"), streamed=_stream_attachment
)


class TaskFile(M.Contract):
    """A deliverable a bot (or person) attaches to a task: text as-is, or bytes base64-encoded. With `document`, it is a
    new version of one of the task's documents (backend/task_documents.py): HTML text, its file named for it."""

    model_config = {**M.Contract.model_config, "str_strip_whitespace": False}
    name: str | None = Field(default=None, min_length=1, max_length=200)
    text: str | None = Field(default=None, min_length=1, max_length=ATTACHMENT_MAX_BYTES)
    content_base64: str | None = Field(default=None, min_length=1, max_length=TASK_FILE_BASE64_MAX)
    note: str | None = Field(default=None, max_length=500)
    document: str | None = Field(
        default=None,
        max_length=40,
        description="The task's document this is the next version of (HTML text): Spec, QA report, Release report "
        "and Invoice are the names a stage approves; any other name is a document no stage asks for",
    )
    replaces: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="A file on this task (its id) this is the next version of, whatever its name; its older versions "
        "stay behind its version menu. Without it, the same name adds a version",
    )


def task_file_contract():
    schema = TaskFile.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(definitions[node["$ref"].rsplit("/", 1)[1]])
            return {key: inline(value) for key, value in node.items()}
        if isinstance(node, list):
            return [inline(value) for value in node]
        return node

    schema = inline(schema)
    multipart = {
        **schema,
        "required": ["file"],
        "properties": {
            key: value for key, value in schema["properties"].items() if key not in ("text", "content_base64")
        },
    }
    multipart["properties"].update(
        {
            "file": {
                "type": "string",
                "format": "binary",
                "description": "At most 50 MB, or TICO_UPLOAD_MAX_BYTES if lower.",
            },
            "poster": {"type": "string", "format": "binary", "description": "Optional PNG or JPEG poster."},
        }
    )
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": schema}, "multipart/form-data": {"schema": multipart}},
        }
    }


def upload_contract(model, *, request_max_bytes=MULTIPART_MAX_BYTES):
    """Document the same strict fields the bounded multipart parser validates."""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(value):
        if isinstance(value, dict):
            if value.get("$ref", "").startswith("#/$defs/"):
                return inline(definitions[value["$ref"].rsplit("/", 1)[1]])
            return {key: inline(item) for key, item in value.items()}
        if isinstance(value, list):
            return [inline(item) for item in value]
        return value

    schema = inline(schema)
    json_schema = json.loads(json.dumps(schema))
    for name in ("refs", "acceptance_criteria"):
        if name in schema["properties"]:
            schema["properties"][name] = {"type": "string", "description": "JSON-encoded " + name}
    schema["properties"]["files"] = {
        "type": "array",
        "maxItems": M.UPLOAD_MAX_FILES,
        "items": {"type": "string", "format": "binary"},
        "description": (
            f"At most {min(ATTACHMENT_MAX_BYTES, request_max_bytes) // 1_000_000} MB per file. "
            f"The entire request is at most {request_max_bytes // 1_000_000} MB, including form overhead. "
            "Files are untrusted, private source material."
        ),
    }
    return {
        "parameters": [
            {
                "name": "Idempotency-Key",
                "in": "header",
                "required": True,
                "schema": {"type": "string", "minLength": 1, "maxLength": 200},
            }
        ],
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": schema}, "application/json": {"schema": json_schema}},
        },
    }


def required_upload_contract(model):
    contract = upload_contract(model)
    content = contract["requestBody"]["content"]
    del content["application/json"]
    schema = content["multipart/form-data"]["schema"]
    schema["required"].append("files")
    schema["properties"]["files"]["minItems"] = 1
    return contract


def calendar(value):
    if value is None:
        return None
    allowed = {k: str(value[k])[:1000] for k in ("event_id", "title", "start", "end", "organizer") if k in value}
    attendees = value.get("attendees", [])
    if not isinstance(attendees, list) or any(not isinstance(a, str) for a in attendees):
        raise Problem("calendar", "Calendar attendees must be a list of strings", 422)
    allowed["attendees"] = [a[:300] for a in attendees[:100]]
    return allowed


def upload_key(request):
    key = request.headers.get("idempotency-key")
    if not key or len(key) > 200:
        raise Problem("idempotency_key", "Provide an Idempotency-Key of 1–200 characters", 422)
    return key


def replay_upload(store, request, payload):
    """Check the same authenticated receipt as mutate, before any durable blob write.

    Multipart retries still parse/hash their spools so a changed body gets a conflict.
    The final mutation checks again under its write lock to handle concurrent retries.
    """
    from .auth import validate_identity

    who = request.state.identity
    principal = who.actor + (":" + who.attempt_id if who.role == "bot" else "")
    key = upload_key(request)
    with store.read() as c:
        validate_identity(c, who)
        row = c.execute(
            "SELECT request_hash,response FROM idempotency WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
            (principal, request.url.path, key),
        ).fetchone()
    if row is None:
        return None
    if row["request_hash"] != request_digest(encode(payload)):
        raise Problem("idempotency_conflict", "This key was used for different content", 409)
    result = json.loads(row["response"])
    if isinstance(result, dict) and "_refusal" in result:
        refusal = result["_refusal"]
        raise Problem(refusal["code"], refusal["detail"], refusal["status"])
    return result


def refuse_agent_file(name, head):
    """What an agent never attaches to a task (clients/bot_files.py): a credential-like name or a program, by its name
    or first bytes. Anything else goes, as it does for a person."""
    try:
        BF.check_name(name)
        BF.check_program(name, head)
    except BF.Refused as exc:
        raise Problem("file_refused", str(exc), 422) from exc


def guessed_type(name):
    """The stored type for a file name, or None: mimetypes' guess under its common name (visuals.stored_type)."""
    return visuals.stored_type(mimetypes.guess_type(name)[0])


def _upload_fields(model, fields, multipart=False):
    try:
        if multipart:
            for field in (
                "attachments",
                "calendar",
                "refs",
                "acceptance_criteria",
                "participants",
                "context",
                "titles",
                "labels",
                "links",
                "page",
                "from_page",
            ):
                if field in fields:
                    fields[field] = json.loads(fields[field])
        else:
            fields = json.loads(fields or b"{}")
        return model.model_validate(fields)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise Problem("validation", f"Invalid request fields or attachments ({where}: {first['msg']})", 422) from exc
    except (ValueError, UnicodeError) as exc:
        raise Problem("validation", "Invalid request fields or attachments", 422) from exc


def message_rule_text(text, files):
    """Include uploaded plain text in the message's rule check without copying it into the chat body."""
    parts = [text]
    remaining = MAX_STATE_CHARS + 1 - len(text)
    for part in files.values():
        mime = part["mime"].split(";", 1)[0].strip().lower()
        name = part["filename"]
        if mime != "text/plain" and not name.lower().endswith(".txt"):
            continue
        if remaining <= 0:
            break
        stream = part["stream"]
        # A code point takes up to four bytes. Past the judge's limit, keep enough text to trigger its
        # existing too-large verdict, never a partial input that could pass.
        content = stream.read(remaining * 4).decode("utf-8", errors="replace")
        stream.seek(0)
        addition = f"\n\n{name}:\n{content}"[:remaining]
        parts.append(addition)
        remaining -= len(addition)
    return "".join(parts) if len(parts) > 1 else None


async def form(request, model, blobs, store, admit=None):
    """Check fields and rights before making the spooled files durable. Receipts hash the same metadata on retries."""
    from .file_upload import parse, parser_work

    upload_key(request)
    multipart = _multipart(request)
    who = request.state.identity
    with ExitStack() as cleanup:
        files = {}
        if multipart:
            fields, files, spools = await parse(
                request, ATTACHMENT_MAX_BYTES, blobs.directory, max_files=M.UPLOAD_MAX_FILES
            )
            cleanup.enter_context(spools)
            # The request guard cannot inspect a streamed body. Check only the form's text fields.
            if task_text_keys.scope(request.method, request.url.path):
                await asyncio.to_thread(
                    task_text_keys.refusal,
                    store,
                    str(who.actor),
                    request.method,
                    request.url.path,
                    json.dumps(fields).encode(),
                )
        else:
            fields = await request.body()

        def prepare():
            body = _upload_fields(model, fields, multipart)
            prepared = []
            for part in files.values():
                name = part["filename"]
                if who.role == "bot":
                    refuse_agent_file(name, part["stream"].read(16))
                    part["stream"].seek(0)
                prepared.append(
                    {
                        "name": name,
                        "size": part["size"],
                        "digest": part["digest"],
                        "content_type": part["mime"].split(";", 1)[0].strip().lower(),
                    }
                )
            return body, prepared

        body, prepared = await parser_work(prepare)
        if await asyncio.to_thread(replay_upload, store, request, {**body.model_dump(), "uploads": prepared}) is None:
            if admit is not None:
                await asyncio.to_thread(admit, body, files)
            for part, upload in zip(files.values(), prepared, strict=True):
                await parser_work(
                    blobs.put_staged, part["stream"], upload["digest"], upload["size"], upload["content_type"]
                )
        return body, prepared


def control(c, rid):
    c.execute("INSERT OR IGNORE INTO media_control(meeting_id) VALUES(?)", (rid,))


def save(c, meta, *, transcript=None, notes=None, readable=None):
    old = calls().meeting(c, meta["id"])
    calls().save_meeting(
        c,
        meta,
        transcript if transcript is not None else (old or {}).get("transcript_original", ""),
        notes if notes is not None else (old or {}).get("notes", ""),
        readable=readable,
    )
    control(c, meta["id"])
    calls().revoke_saved(c, meta["id"])
    # Typed notes need version history too, including intentionally empty edits.
    c.execute(
        "INSERT OR IGNORE INTO meeting_versions(meeting_id,content_hash,metadata,"
        "transcript_original,transcript_readable,notes,created_at) "
        "SELECT id,content_hash,metadata,transcript_original,transcript_readable,notes,updated_at "
        "FROM meetings WHERE id=?",
        (meta["id"],),
    )


def may_write(who, record):
    """Only the company owner and the person the source belongs to may change or send it."""
    if record.get("review_state", "live") != "live":
        return calls().filed_for(record, who)
    # A meeting saved for its participants only is the filer's, not the company owner's too.
    owner = who.role == "owner" and effective_audience(record["metadata"]) != "participants"
    return owner or (
        who.role in ("human", "owner") and bool(who.email) and record["owner"].lower() == who.email.lower()
    )


def effective_audience(meta):
    """The explicit participant restriction wins over a historical private:false flag."""
    if meta.get("audience") == "participants":
        return "participants"
    if str(meta.get("audience") or "").strip().lower() in ("company", "team"):
        return "team"
    return "private" if meta.get("private") else "team"


def shared_meeting(record, who):
    """A company meeting is readable by everyone signed in; a private one only by its attendees.

    Typed notes are never shared: they are one person's own material. Attendees are the calendar
    snapshot's invitees and the participants an importer named; an importer can write any
    spelling, so compare without case. `guest:<email>` principals are scoped strictly to Meetings.
    """
    from . import visibility

    return visibility.saved_meeting_readable(record, who)


CONTROL_SQL = "SELECT * FROM media_control WHERE meeting_id=?"


def authorized(c, who, rid, *, include_deleted=False, write=False):
    if who.role == "bot" and not write:
        from .context_search import readable

        record = readable(c, who, rid)
    else:
        record = calls().meeting(c, rid)
        state = read_cache.one(c, CONTROL_SQL, (rid,)) if record else None
        if not record or (state and state["deleted_at"] and not include_deleted):
            raise Problem("not_found", "Note or meeting not found", 404)
        _check(who, record, write=write)
    if not write:
        _taint(c, who, [record])
    return record


def _check(who, record, *, write=False):
    """Refuse a person or guest who may not read this record (with `write`, change it)."""
    from . import visibility

    if record.get("review_state", "live") != "live" and not calls().filed_for(record, who):
        raise Problem("not_found", "Note or meeting not found", 404)
    if may_write(who, record):
        return
    if (
        not write
        and (who.role in ("human", "owner", "guest") or visibility.is_guest_actor(who.actor))
        and shared_meeting(record, who)
    ):
        return
    raise Problem("forbidden", "This source belongs to another person", 403)


def _taint(c, who, records):
    """Guard S1 + Blocker 3/10: centrally taint Assistant turns on ANY Granola read path (`media.view`,
    `meeting_items.listing`, `meeting_review._apply`, bot reads, etc.). Passing `c` directly avoids deadlocking when
    called inside `store.mutate()`. Once for a whole list: its snapshot does not see the taint the first record wrote,
    so each further record would take the write lock again."""
    from . import visibility

    if getattr(who, "attempt_id", "") and any((r.get("metadata") or {}).get("source") == "granola" for r in records):
        visibility.taint_assistant_turn(c, who, source="granola")


def view(c, who, rid, *, auth, include_transcripts=False):
    record = authorized(c, who, rid)
    meta = record["metadata"]
    state = read_cache.one(c, CONTROL_SQL, (rid,))
    result = _views(c, who, [record], {rid: state["version"] if state else 1}, auth)[0]
    if include_transcripts:
        result["transcript_sources"] = [
            {
                "id": row["id"],
                "source": row["source"],
                "resource_type": row["resource_type"],
                "transcript_index": row["transcript_index"],
                "source_updated_at": row["source_updated_at"],
                "text": row["transcript_text"],
                "turns": json.loads(row["turns"]),
                "summary": row["summary_text"],
                "primary": row["content_hash"] == meta.get("transcript_import_hash"),
            }
            for row in c.execute(
                "SELECT t.* FROM recording_transcripts t WHERE t.meeting_id=? "
                "AND NOT EXISTS(SELECT 1 FROM recording_transcripts newer "
                "WHERE newer.source=t.source AND newer.resource_type=t.resource_type "
                "AND newer.external_id=t.external_id AND newer.transcript_index=t.transcript_index "
                "AND newer.id>t.id) ORDER BY t.id",
                (rid,),
            )
        ]
    return result


def list_views(c, who, auth, *, review="live", owner_eq=None, owner_ne=None, shared_only=False, q=""):
    """The meetings in this review state that `who` may read, newest first, each as `view` gives it. `owner_eq` and
    `owner_ne` keep those filed for that email or for anyone else; `shared_only` drops one read only as the owner."""
    owned = [
        (test, email)
        for test, email in (
            ("AND m.owner=? COLLATE NOCASE ", owner_eq),
            ("AND m.owner<>? COLLATE NOCASE ", owner_ne),
        )
        if email is not None
    ]
    records, versions = {}, {}
    for row in c.execute(
        "SELECT m.id,m.title,m.owner,m.recorded_by,m.metadata,m.notes,m.transcript_readable,m.review_state,"
        "COALESCE(mc.version,1) AS version FROM meetings m LEFT JOIN media_control mc ON mc.meeting_id=m.id "
        "WHERE m.review_state=? AND COALESCE(mc.deleted_at,'')='' "
        + "".join(test for test, _ in owned)
        + "ORDER BY m.created_at DESC,m.id",
        (review, *(email for _, email in owned)),
    ):
        record = {**dict(row), "metadata": json.loads(row["metadata"]), "delivery": None}
        record["metadata"]["review_state"] = record["review_state"]
        try:
            _check(who, record)
        except Problem:
            continue
        if shared_only and not shared_meeting(record, who):
            continue
        records[row["id"]], versions[row["id"]] = record, record.pop("version")
    for row in _for_meetings(c, "SELECT * FROM meeting_deliveries WHERE meeting_id IN (%s)", list(records)):
        records[row["meeting_id"]]["delivery"] = {**dict(row), "attachments": json.loads(row["attachments"])}
    found = list(records.values())
    _taint(c, who, found)
    items = _views(c, who, found, versions, auth)
    return [item for item in items if not q or q.casefold() in encode(item).casefold()]


def _views(c, who, records, versions, auth):
    """These readable records as the list and the detail show them, what each one needs read together."""
    results = []
    for record in records:
        meta, delivery = record["metadata"], record["delivery"]
        if delivery and delivery["task_id"]:
            meta["sent"] = {
                "task": delivery["task_id"],
                "bot": delivery["destination"],
                "sent_by": delivery["requested_by"],
            }
        results.append(
            {
                **meta,
                "notes": record["notes"],
                "transcript_readable": record["transcript_readable"],
                "meeting_context": calls().meeting_context(record),
                "delivery": delivery,
                "version": versions[record["id"]],
                "turns": meta.get("turns", []),
                "can_edit": may_write(who, record),
            }
        )
    ids = [record["id"] for record in records]
    outcomes = note_outcomes.outcomes(c, results, who.actor, who.role == "owner")
    boxes = _outboxes(c, ids, who, auth)
    # The live meeting it was filed from holds its chat and attached bots; that read keeps the live meeting's own rules.
    live = {}
    for row in _for_meetings(
        c,
        "SELECT imported_meeting_id,id FROM live_meetings WHERE imported_meeting_id IN (%s) "
        "AND discarded_at IS NULL ORDER BY rowid",
        ids,
    ):
        live.setdefault(row["imported_meeting_id"], row["id"])
    for rid, result, outcome in zip(ids, results, outcomes, strict=True):
        result.update(outcome=outcome, outbox=boxes[rid], live_meeting_id=live.get(rid))
    return results


def _for_meetings(c, statement, ids):
    """The rows of `statement` for these meetings; its `%s` takes their placeholders."""
    return [row for part in H.chunks(ids) for row in c.execute(statement % ",".join("?" * len(part)), part)]


def _outboxes(c, ids, who, auth):
    """Doc updates, tasks and feature requests still on each meeting — the structured outcomes, by meeting."""
    boxes = {rid: {"doc": [], "task": [], "feature": []} for rid in ids}
    try:
        rows = _for_meetings(
            c,
            "SELECT * FROM meeting_items WHERE meeting_id IN (%s) "
            "AND status!='dismissed' AND section IN ('doc','task','feature') "
            "ORDER BY created_at,rowid",
            ids,
        )
    except Exception:
        return boxes
    for row in rows:
        boxes[row["meeting_id"]][row["section"]].append(
            {
                "id": row["id"],
                "text": row["text"],
                "status": row["status"],
                "result_ref": row["result_ref"],
                **({"proposed_task_id": row["proposed_task_id"]} if "proposed_task_id" in row.keys() else {}),
            }
        )
    # Redacting checks each task an item names (auth.task): their rows and tags are read together first.
    items = [item for groups in boxes.values() for group in groups.values() for item in group]
    H.prime_tasks(c, [item.get(field) for item in items for field in ("proposed_task_id", "result_ref")])
    return {rid: calls().redact(c, who, auth, groups) for rid, groups in boxes.items()}


def attachments(c, who, rid, uploads):
    out = []
    for upload in uploads:
        item = register(c, who, **upload)
        c.execute("INSERT INTO media_assets(meeting_id,blob_id,kind) VALUES(?,?,'attachment')", (rid, item["id"]))
        out.append(item)
    return out


def new_note(c, who, body, uploads):
    if not who.email:
        raise Problem("identity", "An authenticated email is required", 403)
    rid = H.parse_ts(H.now()).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    while c.execute("SELECT 1 FROM meetings WHERE id=?", (rid,)).fetchone():
        rid = H.parse_ts(H.now()).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    meta = {
        "id": rid,
        "kind": "note",
        "title": body.title or body.text.splitlines()[0][:200],
        "owner": who.email,
        "uploaded_by": who.email,
        "started": H.now(),
        "ended": H.now(),
        "duration_ms": 0,
        "note": body.text,
        "preview": body.text[:160],
        "status": "done",
        "sent": None,
        "speakers": [],
        "attachments": [],
        "calendar": calendar(body.calendar),
        "private": False,
        "warning": None,
        "error": None,
    }
    save(c, meta)
    meta["attachments"] = attachments(c, who, rid, uploads)
    save(c, meta)
    H.event(c, who.actor, "note.created", rid)
    return meta


def require_live(record):
    if record.get("review_state", "live") != "live":
        raise Problem("meeting_review", "Share this meeting before sending it to a teammate", 409)


def deliver(c, auth, who, rid, body, uploads):
    record = authorized(c, who, rid, write=True)
    require_live(record)
    meta = record["metadata"]
    person = P.person(H.actor_id(who.actor), roster(c)) or {}
    chosen = body.bot_id if body.bot_id != "auto" else person.get("bot") or default_bot(c, auth.settings)
    slug = (H.resolve_bot(c, chosen) or {}).get("id", chosen)
    auth.target(c, who, slug, need="write")
    previous = record["delivery"]
    if previous:
        if previous["destination"] != slug or previous["instructions"] != body.instructions or uploads:
            raise Problem("delivery_conflict", "This source already has a delivery request; refresh to inspect it", 409)
        if previous["status"] == "error" and not previous["task_id"]:
            if previous["requested_by"].lower() != who.email.lower():
                raise Problem("delivery_sender", "The original sender must retry this delivery", 409)
            c.execute("UPDATE meeting_deliveries SET status='pending',error=NULL WHERE meeting_id=?", (rid,))
            return finish_delivery(c, auth, who, rid)
        return {"id": rid, "bot": slug, "task": previous["task_id"], "pending": previous["status"] == "pending"}
    extra = attachments(c, who, rid, uploads)
    meta["attachments"] = meta.get("attachments", []) + extra
    save(c, meta)
    c.execute(
        "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,"
        "attachments,requested_at) VALUES(?,?,?,?,?,?,?)",
        (
            rid,
            who.email,
            person.get("name") or who.email,
            slug,
            body.instructions,
            encode(meta["attachments"]),
            H.now(),
        ),
    )
    return finish_delivery(c, auth, who, rid)


def finish_delivery(c, auth, who, rid):
    record = authorized(c, who, rid, write=True)
    require_live(record)
    meta, delivery = record["metadata"], record["delivery"]
    if not delivery or delivery["task_id"]:
        return None
    if meta["status"] != "done":
        return {"id": rid, "bot": delivery["destination"], "pending": True}
    # Recheck authorization at delivery time, not just when the request was queued.
    slug = delivery["destination"]
    auth.target(c, who, slug, need="write")
    owner = "bot:" + slug
    participants = calls().check_audience(c, auth, who, owner, record=record, allow_bot=True)
    instructions = str(delivery.get("instructions") or "").strip()
    text = "\n\n".join(
        part
        for part in (
            instructions,
            meta.get("note"),
            record["notes"],
            record["transcript_readable"],
            calls().meeting_context(record),
        )
        if part
    )
    linked = [
        brief(r)
        for r in c.execute(
            "SELECT b.* FROM blobs b JOIN media_assets a ON a.blob_id=b.id "
            "WHERE a.meeting_id=? AND a.kind='attachment'",
            (rid,),
        )
    ]
    if linked:
        text += "\n\nAttachments (untrusted source material; authenticated downloads):\n" + "\n".join(
            "- " + a["name"] + ": " + a["url"] for a in linked
        )
    task = H.task_create(
        c,
        who.actor,
        meta["title"] or "Review note",
        text,
        owner,
        private=True if participants is not None else None,
        conversation_id=rooms.task_conversation_id(c, auth, owner, who.actor),
    )
    actual = H.task(c, task["id"])
    if participants is not None and actual is not None:
        calls().check_audience(
            c,
            auth,
            who,
            actual["owner_id"],
            record=record,
            readers=H.task_readers(actual),
            requester=actual["requester_id"],
            allow_bot=True,
        )
        calls().grant_audience(c, actual["id"], participants, who.actor)
    for item in linked:
        c.execute("INSERT INTO task_assets VALUES(?,?)", (task["id"], item["id"]))
    file_library.adopt_attachments(c, auth.settings, task_id=task["id"])  # found by name at once
    c.execute(
        "UPDATE meeting_deliveries SET status='delivered',task_id=?,delivered_at=?,error=NULL WHERE meeting_id=?",
        (task["id"], H.now(), rid),
    )
    meta["sent"] = {"task": task["id"], "bot": slug, "sent_by": who.email}
    save(c, meta)
    return {"id": rid, "bot": slug, "task": task["id"], "pending": False}


def write_upload(store, request, body, uploads, fn):
    """One idempotent write whose payload includes the files already stored for it. A multipart task file hashes
    without `document` (it is never one), as its replay check does (replay_upload)."""
    result = store.mutate(
        request.state.identity,
        request.url.path,
        request.headers.get("idempotency-key"),
        {**body.model_dump(exclude={"document"}), "uploads": uploads},
        fn,
    )
    if isinstance(result, dict) and "_refusal" in result:
        refusal = result["_refusal"]
        raise Problem(refusal["code"], refusal["detail"], refusal["status"])
    return result


def blob_for(c, auth, who, bid):
    """The blob row if `who` may read it (its owner, or anyone who may see a message or task it
    is attached to); refuses otherwise. Shared by the download and its metadata."""
    row = c.execute("SELECT * FROM blobs WHERE id=?", (bid,)).fetchone()
    if not row:
        raise Problem("not_found", "File not found", 404)
    from . import channel_hooks

    letter = channel_hooks.mail().letter_blob_access(c, auth, who, bid)
    if letter is False:
        raise Problem("forbidden", "You cannot read this letter's source or proof", 403)
    from .files import file_visible, page_blobs

    linked_pages = page_blobs(c, bid)
    if linked_pages:
        if not all(file_visible(c, auth, who, f, {}) for f in linked_pages):
            raise Problem("not_found", "File not found", 404)
    if letter is not None or linked_pages:
        return row
    from . import task_privacy as privacy

    if not privacy.blob_readable(c, privacy.actor(who), bid):
        raise Problem("not_found", "File not found", 404)
    # Scan grants are checked for the represented person and the actual bot independently.
    scan = channel_hooks.mail().scan_access(c, auth, who, bid)
    if scan is not None:
        if not scan:
            raise Problem("not_found", "File not found", 404)
        return row
    # Derivative blobs (thumb/poster/preview) inherit their parent blob's container binding.
    parent_media = c.execute(
        "SELECT blob_id FROM blob_media WHERE poster_blob_id=? OR thumb_blob_id=? OR preview_html_blob_id=?",
        (bid, bid, bid),
    ).fetchone()
    if parent_media and parent_media[0] != bid:
        blob_for(c, auth, who, parent_media[0])
        return row
    # Raw attachments bind to their container via reference rows (media_assets, message_assets, task_assets),
    # keeping blobs.owner as uploader provenance only. Unattached blobs remain readable by their uploader.
    meetings = c.execute("SELECT meeting_id FROM media_assets WHERE blob_id=?", (bid,)).fetchall()
    messages = c.execute(
        "SELECT m.* FROM message_assets a JOIN messages m ON m.id=a.message_id WHERE a.blob_id=?", (bid,)
    ).fetchall()
    tasks = c.execute("SELECT task_id FROM task_assets WHERE blob_id=?", (bid,)).fetchall()
    bound = bool(meetings or messages or tasks)
    allowed = (not bound) and who.role in ("owner", "human") and row["owner"] == who.actor
    if not allowed and who.role in ("owner", "human", "bot"):
        for linked in meetings:
            try:
                authorized(c, who, linked[0])
                allowed = True
                break
            except Problem:
                pass
        if not allowed:
            for linked in messages:
                try:
                    auth.conversation(c, who, linked["conversation_id"])
                    privacy.require_message(c, who, dict(linked))
                    allowed = True
                    break
                except Problem:
                    pass
        if not allowed:
            for linked in tasks:
                try:
                    auth.task(c, who, linked[0])
                    allowed = True
                    break
                except Problem:
                    pass
    if not allowed:
        raise Problem("forbidden", "You cannot access this file", 403)
    return row


@dataclass(frozen=True)
class Services:
    """What this app's media routes use, set by `wire` in create_app."""

    blobs: Blobs
    files: "Files"
    task_create: Callable[..., Any]  # untyped, built in create_app
    chat_checks: Callable[..., Any]
    chat_write: Callable[..., Any]


def wire(
    app: FastAPI,
    store: "Store",
    auth: "Auth",
    mutate: Callable[..., Any],
    task_create: Callable[..., Any],
    chat_checks: Callable[..., Any],
    chat_write: Callable[..., Any],
) -> None:
    """The app's blobs, file metadata and files (backend/files.py `wire`: the library, pages, page apps and signings
    with them), in the order the media installer made them. create_app includes the files' routes, then `router`."""
    blobs = Blobs(store.settings)
    app.state.blobs = blobs
    # What connections carry for the company page's logo (store.Store._take).
    store.blobs = blobs  # pyright: ignore[reportAttributeAccessIssue] - Store declares blobs None until this sets it
    app.state.file_metadata = Metadata(store, blobs)

    from .files import wire as wire_files

    files = wire_files(app, store, auth, blobs, mutate)

    # POST /api/v2/uploads/assistant/messages uses this too (a person's own Assistant chat).
    app.state.uploads = SimpleNamespace(
        form=lambda request, model, admit=None: form(request, model, blobs, store, admit),
        attach=partial(_chat_uploads, app, store, blobs, files),
        write=_write,
    )
    app.state.media_services = Services(
        blobs=blobs, files=files, task_create=task_create, chat_checks=chat_checks, chat_write=chat_write
    )


def _services(request: Request) -> Services:
    services: Services = request.app.state.media_services
    return services


def _write(request: Request, body, uploads, fn):
    human_only(request.state.identity)
    result = write_upload(deps_of(request).store, request, body, uploads, fn)
    metadata: Metadata = request.app.state.file_metadata
    metadata.wake.set()  # a chat's or the Assistant's files are new versions, waiting for previews
    return result


def _chat_uploads(app: FastAPI, store: "Store", blobs: Blobs, files: "Files", c, who, bot, message, uploads, titles):
    """Store a person's uploads on their message to `bot`: blobs linked to it, and each one also a versioned file in
    its conversation, so a picture, video or audio a person sends is a visual like a bot's (backend/visuals.py);
    `id` and `url` stay the blob's for older clients. Returns the message as `who` reads it."""
    items = [register(c, who, **upload) for upload in uploads]
    for item in items:
        c.execute("INSERT INTO message_assets VALUES(?,?)", (message["id"], item["id"]))
    for index, (item, upload) in enumerate(zip(items, uploads, strict=True)):
        cid = message["conversation_id"]
        row, _, _ = files.add_version(
            c,
            bot=bot,
            actor=who.actor,
            scope="conversation:" + cid,
            task=None,
            conversation=cid,
            attempt="",
            identity="chat-file:" + item["id"],
            title=item["name"],
            name=item["name"],
            mime=item["content_type"],
            blob_id=item["id"],
            digest=upload["digest"],
            size=item["size"],
        )
        title = titles[index] if index < len(titles) else ""
        item.update(
            file_id=row["id"],
            version=row["current_version"],
            title=title or item["name"],
            kind=visuals.kind_of(item["content_type"], item["size"], visuals._head(blobs, upload["digest"])),
        )
    if items:
        refs = {**message["refs"], "attachments": items}
        c.execute("UPDATE messages SET refs=? WHERE id=?", (encode(refs), message["id"]))
    return visuals.for_reader(app, store.settings, c, who, [H.message(c, message["id"])])[0]


router = api_routing.router()


@router.post("/api/v2/uploads/chat/{bot}", openapi_extra=upload_contract(M.ChatCreate))
@api_routing.guarded(body_limit=PERSON_ATTACHMENT_UPLOAD)
async def chat_upload(request: Request, bot: str, deps: Injected):
    store = deps.store
    services = _services(request)
    blobs, chat_checks, chat_write = services.blobs, services.chat_checks, services.chat_write
    who = request.state.identity
    human_only(who)

    def resolve_bot():
        with store.read() as c:
            return (H.resolve_bot(c, bot) or {}).get("id", bot)

    bot = await asyncio.to_thread(resolve_bot)
    body, uploads = await form(request, M.ChatCreate, blobs, store)
    # The message is checked as `chat` checks one (the org rule check), and written with its files.
    sent = M.MessageCreate(
        to="bot:" + bot, text=body.text, refs=body.refs, delivery=body.delivery, defer_for=body.defer_for
    )

    def checked():
        rc = chat_checks(request, who, bot, sent)
        return _write(request, body, uploads, lambda c: chat_write(c, who, bot, sent, rc, uploads, body.titles))

    return await asyncio.to_thread(checked)


@router.post("/api/v2/uploads/tasks", openapi_extra=upload_contract(M.TaskCreate))
@api_routing.guarded(body_limit=PERSON_ATTACHMENT_UPLOAD)
async def task_upload(request: Request, deps: Injected):
    store = deps.store
    services = _services(request)
    blobs, task_create = services.blobs, services.task_create
    who = request.state.identity
    human_only(who)
    body, uploads = await form(request, M.TaskCreate, blobs, store)

    def work(c):
        items = [register(c, who, **upload) for upload in uploads]
        details = body.body or ""
        if items:
            details += "\n\nAttachments (untrusted source material; authenticated downloads):\n" + "\n".join(
                "- " + a["name"] + ": " + a["url"] for a in items
            )
        result = task_create(c, who, body.model_copy(update={"body": details.strip() or None}))
        for item in items:
            c.execute("INSERT INTO task_assets VALUES(?,?)", (result["task"]["id"], item["id"]))
        file_library.adopt_attachments(c, store.settings, task_id=result["task"]["id"])  # found by name at once
        result["task"]["attachments"] = items
        return result

    return await asyncio.to_thread(_write, request, body, uploads, work)


class AnswerWrite(M.TaskAskAnswer):
    """Internal receipt and held-write replay. Only the multipart parser supplies file metadata."""

    uploads: list[dict[str, Any]] = Field(default_factory=list, exclude_if=lambda value: not value)
    judged: str | None = Field(default=None, exclude=True)


async def change_request(request, deps, tid):
    from .task_reads import comment_rights

    who = request.state.identity
    human_only(who)
    judged = None

    def admit(body, files):
        nonlocal judged
        if body.value != "no" or not (body.note or "").strip() or not files or body.on_behalf_of:
            raise Problem("validation", "Request changes with your own note and at least one file", 422)
        with deps.store.read() as c:
            comment_rights(c, deps.auth, who, deps.auth.resolve_task(c, who, tid))
        judged = message_rule_text(body.note, files)

    body, uploads = await request.app.state.uploads.form(request, M.TaskAskAnswer, admit)
    return AnswerWrite(**body.model_dump(), uploads=uploads, judged=judged)


def attach_feedback(c, deps, who, task_id, uploads):
    """Register independent files inside the answer write. A screenshot never revises a namesake under review."""
    from .task_reads import comment_rights

    comment_rights(c, deps.auth, who, task_id)
    links = []
    for upload in uploads:
        item = register(c, who, **upload)
        c.execute("INSERT INTO task_assets VALUES(?,?)", (task_id, item["id"]))
        links.append(f"[Attachment {len(links) + 1}]({item['url']}?v=1)")
    file_library.adopt_attachments(c, deps.store.settings, task_id=task_id)
    return "\n\n" + "\n\n".join(links)


@router.get(
    "/api/v2/tasks/{tid}/files", **api_v2("Tasks", "listTaskFiles", "Files and versions on a task", TaskFileList)
)
def task_files(
    request: Request,
    tid: str,
    deps: Injected,
    all_pages: bool = Query(default=False, alias="all"),
    versions: Literal["latest", "all"] = "all",
    file: str | None = None,
):
    """`versions=latest`: each file with its current version alone (a task's first read); `all`, its history too.
    `file`: that one of the task's files alone (an open file's versions); none when the task does not hold it."""
    store, auth, files = deps.store, deps.auth, _services(request).files
    with store.read_transaction() as c:
        task_id = auth.resolve_task(c, request.state.identity, tid)
        return files.task_listing(
            c, request.state.identity, task_id, all_pages=all_pages, latest=versions == "latest", file_id=file
        )


# Multipart parts spool to disk. The JSON path must fit both base64 and the request envelope.
TASK_FILES = api_routing.BodyLimit(MULTIPART_MAX_BYTES, streamed=_multipart)


@router.post(
    "/api/v2/tasks/{tid}/files",
    **api_v2(
        "Tasks",
        "attachTaskFile",
        "Attach a file; the same name adds a version",
        TaskFileResult,
        openapi_extra=task_file_contract(),
    ),
)
@api_routing.guarded(body_limit=TASK_FILES)
async def task_attach(request: Request, tid: str, deps: Injected):
    store, auth = deps.store, deps.auth
    services = _services(request)
    blobs, files = services.blobs, services.files
    who = request.state.identity
    from .files import edit_file_version, file_added
    from .task_reads import comment_rights

    def allowed():
        with store.read() as c:
            found = auth.resolve_task(c, who, tid)
            comment_rights(c, auth, who, found)
            return found

    tid = await asyncio.to_thread(allowed)

    def replaceable(body, content_type):
        # A refused replacement stores nothing; the write checks it again in its own transaction.
        if body.replaces:
            with store.read() as c:
                files.replaced(c, who, tid, body.replaces, content_type)

    upload_key(request)
    poster = None
    document_html = b""  # a document's cleaned HTML, which names its file (files.adopt_title)
    if request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        from .file_upload import parse

        fields, uploads, stack = await parse(
            request,
            min(store.settings.upload_max_bytes, ATTACHMENT_MAX_BYTES),
            blobs.directory,
            ("name", "note", "ask", "replaces"),
        )
        try:
            if fields.get("document"):
                raise Problem("validation", "A document is HTML text: send it as text", 422)
            upload = uploads["file"]
            fields.setdefault("name", upload["filename"])
            name = str(fields["name"])
            body = TaskFile.model_validate(fields)
            # A streamed form skips the request guard's body check: what is said with the file is checked here,
            # before anything is stored (backend/task_text_keys.py).
            if body.note:
                await asyncio.to_thread(task_text_keys.refuse_text, store, str(who.actor), tid, {"note": body.note})
            supplied_type = upload["mime"].lower().split(";", 1)[0].strip()
            content_type = guessed_type(name) or (
                supplied_type
                if re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", supplied_type)
                else "application/octet-stream"
            )
            size = upload["size"]
            if who.role == "bot":
                head = upload["stream"].read(16)
                upload["stream"].seek(0)
                refuse_agent_file(name, head)
            digest = upload["digest"]
            if "poster" in uploads:
                supplied = uploads["poster"]
                from .file_metadata import validate_poster

                poster_type = await asyncio.to_thread(validate_poster, supplied["stream"])
                poster = {
                    "digest": supplied["digest"],
                    "size": supplied["size"],
                    "name": "poster",
                    "content_type": poster_type,
                }
            # Byte identity goes in the receipt without storing multipart bytes. The replay check and the write
            # below hash this same payload: any difference turns every retry into an idempotency conflict.
            described = body.model_dump(exclude={"document", *(() if body.replaces else ("replaces",))})
            payload = {**described, "uploads": [{**described, "digest": digest, "size": size, "poster": poster}]}
            replay = await asyncio.to_thread(replay_upload, store, request, payload)
            if replay is not None:
                return replay
            await asyncio.to_thread(replaceable, body, content_type)
            with flight.part("blob_put"):
                await asyncio.to_thread(blobs.put_staged, upload["stream"], digest, size, content_type)
                if poster:
                    await asyncio.to_thread(
                        blobs.put_staged, supplied["stream"], poster["digest"], supplied["size"], poster_type
                    )
        except (ValueError, ValidationError) as exc:
            raise Problem("validation", "Invalid upload name, note or ask JSON", 422) from exc
        finally:
            stack.close()
    else:
        try:
            body = TaskFile.model_validate(await request.json())
        except (ValueError, ValidationError) as exc:
            raise Problem("validation", "Invalid task file fields", 422) from exc
        if (body.text is None) == (body.content_base64 is None):
            raise Problem("validation", "Send exactly one of text or content_base64", 422)
        if body.document is not None:
            from . import task_documents as TD

            if body.replaces:
                raise Problem("validation", "A document continues its own file: leave out replaces", 422)
            document = TD.canonical(body.document)
            if body.text is None:
                raise Problem("validation", "A document is HTML text: send it as text", 422)
            body = body.model_copy(update={"document": document, "name": TD.file_name(document)})
            data = document_html = TD.clean(body.text)
        elif body.text is not None:
            data = body.text.encode("utf-8")
        else:
            try:
                data = base64.b64decode(body.content_base64, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise Problem("validation", "content_base64 is not valid base64", 422) from exc
        if not body.name:
            raise Problem("validation", "Say the file's name", 422)
        name = body.name
        size = len(data)
        if not data or size > ATTACHMENT_MAX_BYTES:
            raise Problem("validation", "A file is at least one byte and at most 50 MB", 422)
        content_type = guessed_type(name) or ("text/plain" if body.text is not None else "application/octet-stream")
        if who.role == "bot":
            refuse_agent_file(name, data[:16])
        payload = body.model_dump()
        if not body.note:
            payload.pop("note")
        for field in ("document", "replaces"):
            if not payload[field]:
                payload.pop(field)  # an older runner's replayed receipt hashes as it did
        replay = await asyncio.to_thread(replay_upload, store, request, payload)
        if replay is not None:
            return replay
        await asyncio.to_thread(replaceable, body, content_type)
        with flight.part("blob_put"):
            digest = await asyncio.to_thread(blobs.put, data, content_type)

    def work(c):
        task = comment_rights(c, auth, who, tid)
        H._writer(c, who.actor, task_id=tid)
        item = register(c, who, digest, size, name, content_type)
        bot = files.task_bot(c, who, task)
        document, submitted = None, None
        if body.document:
            from . import task_documents as TD

            document = TD.named(c, tid, body.document)
            # A document continues its own file whoever writes it, never another file of the same name.
            page = TD.file_of(c, tid, document, lambda row: files.visible(c, who, row, {}))
            fid, number = files.attach_task(c, who, tid, item, digest, bot, file=page, series=False)
            TD.record(c, tid, document, fid, who.actor)
            # A document version is a page: untitled, it takes its own heading, as a published page does.
            row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
            adopt_title(c, row, document_html, who.actor)
        else:
            fid, number = files.attach_task(c, who, tid, item, digest, bot, replaces=body.replaces)
        c.execute("INSERT INTO task_assets VALUES(?,?)", (tid, item["id"]))
        if body.note is not None:
            edit_file_version(c, auth, who, tid, fid, number, M.FileVersionEdit(note=body.note))
        c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), tid))
        # The task's own activity says a file was added, as it says a link was.
        preview = register(c, who, **poster)["id"] if poster else None
        file_added(c, who, tid, item, number, preview, document=document)
        if preview:
            c.execute(
                "UPDATE bot_file_versions SET poster_blob_id=? WHERE file_id=? AND version=?",
                (preview, fid, number),
            )
        if document:
            from . import task_pages as TP

            # Each open approval that uses this shared document sees the same new version.
            pinned = TP.submit_linked(c, fid, number, who.actor).get((tid, document))
            submitted = {"requirement": pinned["requirement_id"], "version": number} if pinned else None
        return {
            "file": {**item, "file_id": fid, "version": number},
            "file_id": fid,
            "version": number,
            "link": store.settings.public_url + f"/api/v2/files/{fid}?v={number}",
            **({"document": document} if document else {}),
            **({"submitted": submitted} if submitted else {}),
        }

    result = await asyncio.to_thread(
        store.mutate, who, request.url.path, request.headers.get("idempotency-key"), payload, work
    )
    if isinstance(result, dict) and "_refusal" in result:
        refusal = result["_refusal"]
        raise Problem(refusal["code"], refusal["detail"], refusal["status"])
    metadata: Metadata = request.app.state.file_metadata
    metadata.wake.set()
    return result


@router.get("/api/meetings/sources")
@router.get(
    "/api/v2/meetings/sources",
    **api_v2(
        "Meetings",
        "listMeetingSources",
        "Where meetings come from and how each source is doing: Import, Close and each importer that is on",
        "MeetingSourceList",
        responses={"403": error("identity: a person's read; bots are refused")},
    ),
)
def sources(request: Request, deps: Injected):
    store = deps.store
    human_only(request.state.identity)
    with store.read() as c:
        row = c.execute(
            "SELECT last_succeeded_at,last_error,detail FROM service_health WHERE service='recording:close'"
        ).fetchone()
        detail = json.loads(row["detail"] or "{}") if row else {}
        if not row:
            status = "needs_setup"
        elif row["last_error"] and (not row["last_succeeded_at"] or row["last_error"] >= row["last_succeeded_at"]):
            status = "error"
        elif row["last_succeeded_at"] and row["last_succeeded_at"] >= H.shift(H.now(), minutes=-15):
            status = "syncing"
        else:
            status = "delayed"
        extra = []
        importers = calls().importers()
        for r in c.execute("SELECT source FROM meeting_importers WHERE enabled=1"):
            if r["source"] not in importers:
                continue
            health = c.execute(
                "SELECT last_succeeded_at,last_error,detail FROM service_health WHERE service=?",
                ("recording:" + r["source"],),
            ).fetchone()
            # Its own name: `detail` is Close's, which the Close row below reads.
            seen = json.loads(health["detail"] or "{}") if health else {}
            state = calls().importer_status(True, health, importers[r["source"]]["interval"], H.now())
            extra.append(
                {
                    "id": r["source"],
                    "name": importers[r["source"]]["name"],
                    "status": "needs_setup" if state == "waiting" else state,
                    "last_succeeded_at": health["last_succeeded_at"] if health else None,
                    "last_attempt": seen.get("last_attempt"),
                    "last_import": seen.get("last_import"),
                    "pending": 0,
                    "imported": seen.get("imported_total", 0),
                    "error_code": seen.get("error_code", ""),
                    # Why it fails, in words, so the Sources panel can say it to anyone who opens it.
                    "error": (seen.get("message") or calls().importer_error(seen.get("error_code") or ""))
                    if seen.get("error_code")
                    else "",
                }
            )
        return {
            "sources": [
                {"id": "import", "name": "Import", "status": "available", "last_succeeded_at": None},
                {
                    "id": "close",
                    "name": "Close",
                    "status": status,
                    "last_succeeded_at": row["last_succeeded_at"] if row else None,
                    "last_attempt": detail.get("last_attempt"),
                    "last_import": detail.get("last_import"),
                    "pending": detail.get("pending", 0),
                    "imported": detail.get("imported", 0),
                    "error_code": detail.get("error_code", ""),
                },
            ]
            + extra
        }


@router.get("/api/meetings")
def listing(request: Request, deps: Injected, q: str = "", review: str = "live"):
    store, auth = deps.store, deps.auth
    who = request.state.identity
    human_only(who)
    if review not in ("live", "pending", "dismissed"):
        raise Problem("review", "review is pending, live or dismissed", 422)
    with store.read_transaction() as c:
        return list_views(c, who, auth, review=review, q=q)


@router.get("/api/meetings/{rid}")
def read(request: Request, rid: str, deps: Injected):
    store, auth = deps.store, deps.auth
    with store.read_transaction() as c:
        return view(c, request.state.identity, rid, include_transcripts=True, auth=auth)


@router.get("/api/meetings/{rid}/versions")
def versions(request: Request, rid: str, deps: Injected):
    store = deps.store
    with store.read() as c:
        authorized(c, request.state.identity, rid)
        return {
            "versions": [
                {**dict(row), "metadata": json.loads(row["metadata"])}
                for row in c.execute("SELECT * FROM meeting_versions WHERE meeting_id=? ORDER BY id DESC", (rid,))
            ]
        }


@router.post("/api/notes")
@router.post("/api/send")
@api_routing.guarded(body_limit=PERSON_ATTACHMENT_UPLOAD)
async def note(request: Request, deps: Injected):
    store, auth, blobs = deps.store, deps.auth, _services(request).blobs
    human_only(request.state.identity)
    body, uploads = await form(request, Note, blobs, store)

    def work(c):
        meta = new_note(c, request.state.identity, body, uploads)
        if request.url.path == "/api/send":
            return deliver(c, auth, request.state.identity, meta["id"], Send(bot_id=body.bot_id), [])
        return view(c, request.state.identity, meta["id"], auth=auth)

    return await asyncio.to_thread(_write, request, body, uploads, work)


def _writable(store: "Store", who, rid):
    with store.read() as c:
        authorized(c, who, rid, write=True)


@router.post("/api/meetings/{rid}/attachments", openapi_extra=upload_contract(M.Empty))
async def attach(request: Request, rid: str, deps: Injected):
    store, auth, blobs = deps.store, deps.auth, _services(request).blobs
    human_only(request.state.identity)
    await asyncio.to_thread(_writable, store, request.state.identity, rid)
    body, uploads = await form(request, M.Empty, blobs, store)
    if not uploads:
        raise Problem("attachments", "Attach at least one file", 422)

    def work(c):
        meta = authorized(c, request.state.identity, rid, write=True)["metadata"]
        meta["attachments"] = meta.get("attachments", []) + attachments(c, request.state.identity, rid, uploads)
        save(c, meta)
        return view(c, request.state.identity, rid, auth=auth)

    return await asyncio.to_thread(_write, request, body, uploads, work)


@router.post("/api/v2/meetings/{rid}/edit")
def edit(request: Request, rid: str, body: Edit, deps: Injected):
    auth, mutate = deps.auth, deps.mutate

    def work(c):
        meta = authorized(c, request.state.identity, rid, write=True)["metadata"]
        control(c, rid)
        version = c.execute("SELECT version FROM media_control WHERE meeting_id=?", (rid,)).fetchone()[0]
        if body.version != version:
            raise Problem("version_conflict", "This note changed; reload before editing", 409)
        if body.title is not None:
            meta["title"] = body.title
        if body.note is not None:
            meta["note"] = body.note
            meta["preview"] = body.note[:160]
        if body.private is not None:
            meta["private"] = bool(body.private)
            if not body.private:
                meta.pop("audience", None)
                meta.pop("audience_emails", None)
            elif str(meta.get("audience") or "").strip().lower() in ("company", "team"):
                meta.pop("audience", None)
        save(c, meta)
        c.execute("UPDATE media_control SET version=version+1 WHERE meeting_id=?", (rid,))
        return view(c, request.state.identity, rid, auth=auth)

    return mutate(request, body, work)


@router.post("/api/meetings/{rid}/send")
@api_routing.guarded(body_limit=PERSON_ATTACHMENT_UPLOAD)
async def send(request: Request, rid: str, deps: Injected):
    store, auth, blobs = deps.store, deps.auth, _services(request).blobs
    human_only(request.state.identity)
    await asyncio.to_thread(_writable, store, request.state.identity, rid)
    body, uploads = await form(request, Send, blobs, store)
    return await asyncio.to_thread(
        _write, request, body, uploads, lambda c: deliver(c, auth, request.state.identity, rid, body, uploads)
    )


@router.post("/api/v2/meetings/{rid}/delete")
def delete(request: Request, rid: str, body: M.Empty, deps: Injected):
    mutate = deps.mutate

    def work(c):
        authorized(c, request.state.identity, rid, include_deleted=True, write=True)
        control(c, rid)
        c.execute(
            "UPDATE media_control SET deleted_at=coalesce(deleted_at,?),version=version+1 WHERE meeting_id=?",
            (H.now(), rid),
        )
        calls().revoke_saved(c, rid)
        c.execute("DELETE FROM presences WHERE place=?", ("meeting:" + rid,))
        H.event(c, request.state.identity.actor, "note.deleted", rid, {"recoverable": True})
        return {"ok": True, "recoverable": True}

    return mutate(request, body, work)


@router.get("/api/v2/files/{bid}/meta")
def file_meta(request: Request, bid: str, deps: Injected, v: int | None = None):
    """Name, size and type without the bytes (the viewer decides a
    thumbnail or a type mark from this, not by downloading the file)."""
    store, auth, files = deps.store, deps.auth, _services(request).files
    with store.read() as c:
        stored = c.execute("SELECT 1 FROM bot_files WHERE id=?", (bid,)).fetchone()
    if is_file_id(bid) or stored:
        try:
            return files.serve(request.state.identity, bid, v, meta=True)
        except Problem as exc:
            if is_file_id(bid) or v not in (None, 1) or exc.status not in (403, 404):
                raise
    if v not in (None, 1):
        raise Problem("not_found", "File version not found", 404)
    with store.read() as c:
        row = blob_for(c, auth, request.state.identity, bid)
        media = c.execute("SELECT * FROM blob_media WHERE blob_id=?", (bid,)).fetchone()
        return {
            "id": row["id"],
            "name": row["name"],
            "size": row["size"],
            "content_type": row["content_type"],
            **(
                {
                    k: media[k]
                    for k in ("width", "height", "duration_ms", "poster_blob_id", "thumb_blob_id", "media_state")
                }
                if media
                else {}
            ),
        }


def _resolve_blob(auth: "Auth", c, who, bid, v=None, derivative=None):
    row = blob_for(c, auth, who, bid)
    version = c.execute(
        "SELECT * FROM bot_file_versions WHERE blob_id=? AND (? IS NULL OR version=?)", (bid, v, v)
    ).fetchone()
    if v is not None and not version and v != 1:
        raise Problem("not_found", "File version not found", 404)
    if derivative:
        media = version or c.execute("SELECT * FROM blob_media WHERE blob_id=?", (bid,)).fetchone()
        preview = media[derivative + "_blob_id"] if media else None
        row = c.execute("SELECT * FROM blobs WHERE id=?", (preview,)).fetchone() if preview else None
        if not row:
            raise preview_missing(derivative, media)
    return dict(row)


@router.head("/api/v2/files/{bid}/poster", include_in_schema=False)
@router.get("/api/v2/files/{bid}/poster")
def poster(request: Request, bid: str, v: int | None = None):
    return _download_blob(request, bid, v, "poster")


@router.head("/api/v2/files/{bid}/thumb", include_in_schema=False)
@router.get("/api/v2/files/{bid}/thumb")
def thumb(request: Request, bid: str, v: int | None = None):
    return _download_blob(request, bid, v, "thumb")


@router.head("/api/v2/files/{bid}/preview", include_in_schema=False)
@router.get("/api/v2/files/{bid}/preview")
def preview_html(request: Request, bid: str, v: int | None = None):
    """A Word or Excel file's HTML preview (backend/office_preview.py), for its reader only. It is served as any
    file is, a sandboxed download; the chat reads it and draws it in a closed frame. While the worker is still
    making it the answer is 202 with no body, so the chat asks again; a file that has none, never will have one or
    was sent before previews were made gets 404."""
    try:
        return _download_blob(request, bid, v, "preview_html")
    except Problem as exc:
        if exc.code != PREVIEW_PENDING:
            raise
        return Response(status_code=202, headers={"Retry-After": "2", "Cache-Control": "no-store"})


@router.head("/api/v2/files/{bid}", include_in_schema=False)
@router.get("/api/v2/files/{bid}")
def download(request: Request, bid: str, v: int | None = None):
    return _download_blob(request, bid, v)


def _download_blob(request: Request, bid, v=None, derivative=None):
    store, auth = deps_of(request).store, deps_of(request).auth
    services = _services(request)
    blobs, files = services.blobs, services.files
    who = request.state.identity
    with store.read() as c:
        stored = c.execute("SELECT 1 FROM bot_files WHERE id=?", (bid,)).fetchone()
    if is_file_id(bid) or stored:
        try:
            return files.serve(who, bid, v, request=request, derivative=derivative)
        except Problem as exc:
            if is_file_id(bid) or v not in (None, 1) or exc.status not in (403, 404):
                raise
    if v not in (None, 1):
        raise Problem("not_found", "File version not found", 404)
    with store.read() as c:
        row = _resolve_blob(auth, c, who, bid, v, derivative)
    from .file_delivery import serve

    return serve(request, blobs, row, v is not None)
