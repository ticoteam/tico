"""Visual attachment storage I/O runs outside SQLite's WriterGate (backend/visuals.py prepare/attach).

Covers:
- Task comments (`POST /api/v2/tasks/{tid}/comments`) with raster image + dirty SVG + chat-file copy
- Chat messages (`POST /api/v2/messages`, `POST /api/v2/chat/{bot}`, `POST /api/v2/conversations/{cid}/messages`)
- Zero-TOCTOU visibility re-checks inside the write transaction + orphan GC queuing via `file_library.queue_purge`
- Rollback / DB failure orphan queuing (never eager deletion of content-addressed digests)
- Idempotency replays skipping redundant storage I/O
"""

import base64
import hashlib
import json
import threading
import uuid

from backend import file_library
from backend import visuals as V
from backend.store import H, Problem
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.org_rule_check import color_rule, ruled  # noqa: F401
from backend.tests.helpers.visuals import PNG, bot_reply, media_settled

DIRTY_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
    b'<image href="https://evil.example/track.png" width="10" height="10"/>'
    b"<rect width=\"10\" height=\"10\" fill=\"#000\"/></svg>"
)
CLEAN_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'


class _ObservedWriterGate:
    """Track admissions on each thread while using the real gate to serialize writes."""

    def __init__(self, gate):
        self.gate = gate
        self._thread = threading.local()

    @property
    def queue(self):
        return self.gate.queue

    def acquire(self):
        self.gate.acquire()
        self._thread.holds_writer = True

    def release(self):
        self.gate.release()
        self._thread.holds_writer = False

    def held_here(self):
        return getattr(self._thread, "holds_writer", False)


def _observe_writer(store, monkeypatch):
    writer = _ObservedWriterGate(store.writer)
    monkeypatch.setattr(store, "writer", writer)
    return writer


def _instrument_storage(api, monkeypatch):
    """Assert visual storage calls run outside the calling thread's writer admission."""
    # Upload metadata can read the same blobs independently of the attachment request.
    api.app.state.file_metadata.wake.set()
    media_settled(api)
    writer = _observe_writer(api.app.state.store, monkeypatch)
    blobs = api.app.state.blobs
    events: list[tuple[str, str]] = []

    real_open_range = blobs.open_range
    real_get = blobs.get
    real_put = blobs.put

    def checked_open_range(digest, start=0, end=None):
        assert not writer.held_here(), "blobs.open_range must not run while holding SQLite WriterGate"
        events.append(("open_range", digest))
        return real_open_range(digest, start, end)

    def checked_get(digest):
        assert not writer.held_here(), "blobs.get must not run while holding SQLite WriterGate"
        events.append(("get", digest))
        return real_get(digest)

    def checked_put(data, content_type="application/octet-stream"):
        assert not writer.held_here(), "blobs.put must not run while holding SQLite WriterGate"
        digest = real_put(data, content_type)
        events.append(("put", digest))
        return digest

    monkeypatch.setattr(blobs, "open_range", checked_open_range)
    monkeypatch.setattr(blobs, "get", checked_get)
    monkeypatch.setattr(blobs, "put", checked_put)
    return events


def _upload_task_file(api, tid, name, data, token="ana-test"):
    made = api.post(
        f"/api/v2/tasks/{tid}/files",
        json={"name": name, "content_base64": base64.b64encode(data).decode()},
        headers=headers(token),
    )
    assert made.status_code == 200, made.text
    return made.json()["file_id"]


def test_task_comment_visuals_run_storage_io_outside_writer_gate(api, monkeypatch):
    task = post(api, "tasks", {"owner": "ops", "title": "Task visuals lock test", "body": "body"}, "ana-test")
    tid = task["id"]
    png_fid = _upload_task_file(api, tid, "chart.png", PNG)
    dirty_svg_fid = _upload_task_file(api, tid, "badge.svg", DIRTY_SVG)
    clean_svg_fid = _upload_task_file(api, tid, "clean.svg", CLEAN_SVG)

    events = _instrument_storage(api, monkeypatch)

    resp = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={
            "text": "Visuals attached",
            "attachments": [
                {"ref": f"{png_fid}@1", "title": "Chart"},
                {"ref": f"{dirty_svg_fid}@1", "title": "Badge"},
                {"ref": f"{clean_svg_fid}@1", "title": "Clean"},
            ],
        },
        headers=headers("ana-test", key="vis-task-comment-1"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [v["kind"] for v in body["visuals"]] == ["image", "svg", "svg"]
    # Dirty SVG gets cleaned into version 2 and reports the stripped remote href.
    assert body["visuals"][1]["ref"] == f"{dirty_svg_fid}@2"
    assert body["visuals"][1]["unembedded"] == ["https://evil.example/track.png"]
    # Clean SVG stays at version 1.
    assert body["visuals"][2]["ref"] == f"{clean_svg_fid}@1"
    assert body["visuals"][2]["unembedded"] == []

    # Storage I/O actually ran (and was verified outside WriterGate by _instrument_storage).
    kinds = [kind for kind, _ in events]
    assert "open_range" in kinds
    assert kinds.count("get") == 2
    assert kinds.count("put") == 1

    # No orphan purge queued because the transaction committed cleanly.
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM blob_purges").fetchone()[0] == 0

    # Idempotency replay returns the cached answer without touching blob storage again.
    events.clear()
    replay = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={
            "text": "Visuals attached",
            "attachments": [
                {"ref": f"{png_fid}@1", "title": "Chart"},
                {"ref": f"{dirty_svg_fid}@1", "title": "Badge"},
                {"ref": f"{clean_svg_fid}@1", "title": "Clean"},
            ],
        },
        headers=headers("ana-test", key="vis-task-comment-1"),
    )
    assert replay.status_code == 200, replay.text
    assert events == []


def test_task_comment_chat_file_copy_runs_storage_io_outside_writer_gate(api, monkeypatch):
    """Sharing a person's chat SVG upload onto a task (comment_file copy path) stages SVG cleaning outside WriterGate."""
    uploaded = api.post(
        "/api/v2/uploads/chat/ops",
        files={"files": ("shared.svg", DIRTY_SVG, "image/svg+xml")},
        data={"text": "Here is an SVG"},
        headers=headers("ana-test", key="vis-chat-upload-1"),
    )
    assert uploaded.status_code == 200, uploaded.text
    chat_blob_id = uploaded.json()["message"]["refs"]["attachments"][0]["id"]
    task = post(api, "tasks", {"owner": "ops", "title": "Share SVG", "body": "body"}, "ana-test")

    events = _instrument_storage(api, monkeypatch)
    resp = api.post(
        f"/api/v2/tasks/{task['id']}/comments",
        json={"text": "Sharing from chat", "attachments": [f"{chat_blob_id}@1"]},
        headers=headers("ana-test", key="vis-share-chat-svg"),
    )
    assert resp.status_code == 200, resp.text
    visuals = resp.json()["visuals"]
    assert len(visuals) == 1 and visuals[0]["kind"] == "svg"
    assert visuals[0]["unembedded"] == ["https://evil.example/track.png"]
    assert any(kind == "get" for kind, _ in events)
    assert any(kind == "put" for kind, _ in events)


def test_chat_and_conversation_visuals_run_storage_io_outside_writer_gate(api, monkeypatch):
    """POST /api/v2/messages, POST /api/v2/conversations/{cid}/messages, and POST /api/v2/chat/{bot} all stage
    storage I/O outside WriterGate."""
    _, attempt = turn(api)
    png_made = publish(api, attempt, name="shot.png", text=None, content_base64=base64.b64encode(PNG).decode())
    assert png_made.status_code == 200, png_made.text
    png_fid = png_made.json()["file"]["id"]

    svg_made = publish(api, attempt, name="card.svg", text=None, content_base64=base64.b64encode(DIRTY_SVG).decode())
    assert svg_made.status_code == 200, svg_made.text
    svg_fid = svg_made.json()["file"]["id"]

    events = _instrument_storage(api, monkeypatch)

    # 1. Bot reply via POST /api/v2/messages
    sent = bot_reply(
        api,
        attempt,
        attachments=[{"ref": f"{png_fid}@1", "title": "Shot"}, {"ref": f"{svg_fid}@1", "title": "Card"}],
    )
    assert sent.status_code == 200, sent.text
    msg = sent.json()
    cid = msg["conversation_id"]
    assert [v["kind"] for v in msg["visuals"]] == ["image", "svg"]
    assert msg["visuals"][1]["ref"] == f"{svg_fid}@2"
    assert msg["visuals"][1]["unembedded"] == ["https://evil.example/track.png"]
    assert any(k == "open_range" for k, _ in events)
    assert any(k == "get" for k, _ in events)
    assert any(k == "put" for k, _ in events)

    # 2. Person reply via POST /api/v2/conversations/{cid}/messages
    events.clear()
    conv_reply = api.post(
        f"/api/v2/conversations/{cid}/messages",
        json={"text": "Re-posting", "attachments": [f"{png_fid}@1", f"{svg_fid}@1"]},
        headers=headers("ben-test", key="vis-conv-reply-1"),
    )
    assert conv_reply.status_code == 200, conv_reply.text
    assert any(k == "open_range" for k, _ in events)
    assert any(k == "get" for k, _ in events)
    assert any(k == "put" for k, _ in events)

    # 3. Person chat via POST /api/v2/chat/{bot} (conversation_id is resolved inside H.say)
    events.clear()
    chat_resp = api.post(
        "/api/v2/chat/ops",
        json={"text": "In direct chat", "attachments": [f"{png_fid}@1", f"{svg_fid}@1"]},
        headers=headers("ben-test", key="vis-direct-chat-1"),
    )
    assert chat_resp.status_code == 200, chat_resp.text
    assert any(k == "open_range" for k, _ in events)
    assert any(k == "get" for k, _ in events)
    assert any(k == "put" for k, _ in events)


def test_unauthorized_attachment_touches_no_storage_and_toctou_queues_orphan_purge(api, monkeypatch):
    """Unauthorized callers never trigger blob reads/puts in prepare; if access is revoked or DB write fails after
    staging a cleaned SVG, the transaction fails safely and queues orphan purge instead of eager deletion."""
    _, attempt = turn(api)
    svg_made = publish(
        api, attempt, name="private_chart.svg", text=None, content_base64=base64.b64encode(DIRTY_SVG).decode()
    )
    assert svg_made.status_code == 200, svg_made.text
    svg_fid = svg_made.json()["file"]["id"]

    events = _instrument_storage(api, monkeypatch)

    # Cara cannot access Ben's chat with Ops — prepare must NOT read or write storage.
    denied = api.post(
        "/api/v2/chat/ops",
        json={"text": "Steal", "attachments": [f"{svg_fid}@1"]},
        headers=headers("cara-test", key="vis-denied-1"),
    )
    assert denied.status_code == 404
    assert events == []

    # Simulate TOCTOU: archive the file AFTER prepare succeeds and BEFORE attach runs inside the write transaction.
    real_attach = V.attach

    def archiving_attach(c, who, files, blobs, items, **kwargs):
        c.execute("UPDATE bot_files SET archived=1 WHERE id=?", (svg_fid,))
        return real_attach(c, who, files, blobs, items, **kwargs)

    monkeypatch.setattr(V, "attach", archiving_attach)
    events.clear()
    toctou = api.post(
        "/api/v2/chat/ops",
        json={"text": "Raced", "attachments": [f"{svg_fid}@1"]},
        headers=headers("ben-test", key="vis-toctou-1"),
    )
    assert toctou.status_code == 404
    staged = [digest for kind, digest in events if kind == "put"]
    assert len(staged) == 1
    staged_digest = staged[0]
    # Bytes stay in storage (never eagerly deleted!) and are safely queued in blob_purges.
    assert api.app.state.blobs.get(staged_digest)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT kind FROM blob_purges WHERE digest=?", (staged_digest,)).fetchone()["kind"] == "svg"


def test_db_failure_after_staging_cleaned_svg_queues_orphan_purge(api, monkeypatch):
    """If store.mutate fails after prepare stages a cleaned SVG blob, the blob is queued in blob_purges."""
    task = post(api, "tasks", {"owner": "ops", "title": "Fail comment", "body": "body"}, "ana-test")
    tid = task["id"]
    svg_fid = _upload_task_file(api, tid, "fail.svg", DIRTY_SVG)
    events = _instrument_storage(api, monkeypatch)

    def failing_mutate(*args, **kwargs):
        raise Problem("db_busy", "Simulated DB failure", 503, True)

    monkeypatch.setattr(api.app.state.store, "mutate", failing_mutate)
    resp = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Will fail", "attachments": [f"{svg_fid}@1"]},
        headers=headers("ana-test", key=f"vis-fail-{uuid.uuid4()}"),
    )
    assert resp.status_code == 503
    staged = [digest for kind, digest in events if kind == "put"]
    assert len(staged) == 1
    staged_digest = staged[0]
    assert api.app.state.blobs.get(staged_digest)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT kind FROM blob_purges WHERE digest=?", (staged_digest,)).fetchone()["kind"] == "svg"


def test_rule_hold_replay_for_comment_and_message_stages_visuals_outside_writer_gate(ruled, monkeypatch):
    """Held comments and messages skip visual storage I/O while held, then stage SVG cleaning outside WriterGate
    when a reviewer sends them anyway via `/api/v2/rule-holds/{id}/send`."""
    api, _ = ruled
    color_rule(api, if_broken="escalate")

    # 1. Held task comment with a dirty SVG
    task = post(api, "tasks", {"owner": "ops", "title": "Held visual comment", "body": "body"}, "ana-test")
    tid = task["id"]
    task_svg_fid = _upload_task_file(api, tid, "held_task.svg", DIRTY_SVG)

    events = _instrument_storage(api, monkeypatch)
    held_comment = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Our favorite color is blue", "attachments": [f"{task_svg_fid}@1"]},
        headers=headers("ops-test", key="vis-held-comment-1"),
    )
    assert held_comment.status_code == 200, held_comment.text
    hold_id = held_comment.json()["held"]["id"]
    # Skipped storage I/O because org_rule_check already held the write!
    assert events == []

    view = api.get(f"/api/v2/rule-holds/{hold_id}", headers=headers("ana-test"))
    assert view.status_code == 200, view.text
    nonce = view.json()["nonce"]
    replayed_comment = api.post(
        f"/api/v2/rule-holds/{hold_id}/send",
        json={"nonce": nonce},
        headers=headers("ana-test", key="vis-replay-comment-1"),
    )
    assert replayed_comment.status_code == 200, replayed_comment.text
    assert replayed_comment.json()["hold"]["state"] == "sent"
    assert replayed_comment.json()["result"]["visuals"][0]["ref"] == f"{task_svg_fid}@2"
    assert any(kind == "get" for kind, _ in events)
    assert any(kind == "put" for kind, _ in events)

    # 2. Held chat message with a dirty SVG
    _, attempt = turn(api)
    msg_svg = publish(api, attempt, name="held_msg.svg", text=None, content_base64=base64.b64encode(DIRTY_SVG).decode())
    assert msg_svg.status_code == 200, msg_svg.text
    msg_svg_fid = msg_svg.json()["file"]["id"]

    events.clear()
    conv_id = attempt["conversation_id"] if "conversation_id" in attempt else attempt["message"]["conversation_id"]
    held_msg = api.post(
        "/api/v2/messages",
        json={
            "to": "human:ben",
            "text": "Our favorite color is green",
            "conversation_id": conv_id,
            "attachments": [{"ref": f"{msg_svg_fid}@1", "title": "Held"}],
        },
        headers=headers(attempt["token"]),
    )
    assert held_msg.status_code == 200, held_msg.text
    msg_hold_id = held_msg.json()["held"]["id"]
    assert events == []

    msg_view = api.get(f"/api/v2/rule-holds/{msg_hold_id}", headers=headers("ana-test"))
    assert msg_view.status_code == 200, msg_view.text
    msg_nonce = msg_view.json()["nonce"]
    replayed_msg = api.post(
        f"/api/v2/rule-holds/{msg_hold_id}/send",
        json={"nonce": msg_nonce},
        headers=headers("ana-test", key="vis-replay-msg-1"),
    )
    assert replayed_msg.status_code == 200, replayed_msg.text
    assert replayed_msg.json()["hold"]["state"] == "sent"
    assert replayed_msg.json()["result"]["visuals"][0]["ref"] == f"{msg_svg_fid}@2"
    assert any(kind == "get" for kind, _ in events)
    assert any(kind == "put" for kind, _ in events)


def test_prepare_partial_failure_queues_staged_svg_and_direct_attach_fallback_works(api, monkeypatch):
    """If prepare fails after staging an earlier dirty SVG, the already-staged digest is queued for purge.
    Also verifies direct `visuals.attach(..., prepared=None)` fallback still sanitizes SVGs."""
    task = post(api, "tasks", {"owner": "ops", "title": "Partial fail", "body": "body"}, "ana-test")
    tid = task["id"]
    svg1 = _upload_task_file(api, tid, "one.svg", DIRTY_SVG)
    svg2 = _upload_task_file(
        api,
        tid,
        "two.svg",
        DIRTY_SVG.replace(b"track.png", b"other.png"),
    )

    real_put = api.app.state.blobs.put
    staged_digests = []

    def flaky_put(data, content_type="application/octet-stream"):
        if staged_digests:
            raise Problem("blob_storage", "S3 unavailable on second upload", 503, True)
        digest = real_put(data, content_type)
        staged_digests.append(digest)
        return digest

    monkeypatch.setattr(api.app.state.blobs, "put", flaky_put)
    resp = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Two SVGs", "attachments": [f"{svg1}@1", f"{svg2}@1"]},
        headers=headers("ana-test", key="vis-partial-fail-1"),
    )
    assert resp.status_code == 503
    assert len(staged_digests) == 1
    with api.app.state.store.read() as c:
        assert (
            c.execute("SELECT kind FROM blob_purges WHERE digest=?", (staged_digests[0],)).fetchone()["kind"] == "svg"
        )

    # Direct attach without prepared (backwards-compatible fallback) still cleans SVGs.
    monkeypatch.setattr(api.app.state.blobs, "put", real_put)
    with api.app.state.store.transaction() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
        out, report = V.attach(c, who, api.app.state.files, api.app.state.blobs, [f"{svg1}@1"], task_id=tid)
    assert out[0]["kind"] == "svg" and report[0]["ref"] == f"{svg1}@2"
    assert report[0]["unembedded"] == ["https://evil.example/track.png"]


def test_still_used_protects_digest_referenced_in_pending_rule_hold(api):
    """Pending org_rule_holds protect un-registered upload digests from queue_purge/drain, and prepare()
    does not track already-referenced cleaned SVG digests for orphan cleanup."""
    blobs = api.app.state.blobs
    store = api.app.state.store
    data = b"pending-rule-hold-upload-bytes"
    digest = blobs.put(data, "image/png")

    hold_id = f"hold-{uuid.uuid4().hex[:8]}"
    payload = json.dumps({"replay": {"files": {"uploads": [{"digest": digest, "size": len(data), "name": "a.png"}]}}})
    with store.transaction() as c:
        c.execute(
            "INSERT INTO org_rule_holds(id, operation, payload, author, nonce, state, created_at) "
            "VALUES(?, 'chat_upload', ?, 'human:ana', 'n1', 'held', ?)",
            (hold_id, payload, H.now()),
        )
        assert file_library.still_used(c, digest) is True
        file_library.queue_purge(c, digest, "", H.now())
        assert c.execute("SELECT 1 FROM blob_purges WHERE digest=?", (digest,)).fetchone() is None
        # Even if a purge row was already queued before the hold, drain keeps the bytes while held.
        c.execute("INSERT INTO blob_purges(digest, kind, queued_at) VALUES(?, '', ?)", (digest, H.now()))

    blobs._fresh.clear()
    assert file_library.drain(store, blobs) == 0
    assert blobs.get(digest) == data

    # Once the hold is no longer pending ('kept'), still_used returns False.
    with store.transaction() as c:
        c.execute("UPDATE org_rule_holds SET state='kept' WHERE id=?", (hold_id,))
        assert file_library.still_used(c, digest) is False

    # Already-referenced cleaned SVG digest is not added to prepared.staged.
    cleaned_bytes, _ = V.clean(DIRTY_SVG, "svg", base=False)
    cleaned_digest = blobs.put(cleaned_bytes, "image/svg+xml")
    task = post(api, "tasks", {"owner": "ops", "title": "Already referenced", "body": "body"}, "ana-test")
    tid = task["id"]
    svg_fid = _upload_task_file(api, tid, "already.svg", DIRTY_SVG)
    with store.transaction() as c:
        from backend.blobs import register

        who = api.app.state.auth.identity_for_actor(c, "human:ana")
        register(c, who, cleaned_digest, len(cleaned_bytes), "existing.svg", "image/svg+xml")
    with store.read() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
    prepared = V.prepare(store, who, api.app.state.files, blobs, [f"{svg_fid}@1"], task_id=tid)
    assert cleaned_digest not in prepared.staged


def test_savepoint_rollback_on_public_comment_with_svg_queues_orphan_purge(api, monkeypatch):
    """When H.task_comment rolls back an inner savepoint (public comment with attachments) while the outer
    transaction commits a refusal event, the newly staged cleaned SVG is still queued in blob_purges."""
    task = post(api, "tasks", {"owner": "ops", "title": "Public savepoint", "body": "body"}, "ana-test")
    tid = task["id"]
    unique_dirty_svg = DIRTY_SVG.replace(b"track.png", b"savepoint-track.png")
    svg_fid = _upload_task_file(api, tid, "pub.svg", unique_dirty_svg)
    events = _instrument_storage(api, monkeypatch)

    resp = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Public comment", "public": True, "attachments": [f"{svg_fid}@1"]},
        headers=headers("ana-test", key="vis-public-savepoint-1"),
    )
    assert resp.status_code == 422, resp.text
    staged = [digest for kind, digest in events if kind == "put"]
    assert len(staged) == 1
    staged_digest = staged[0]
    with api.app.state.store.read() as c:
        assert c.execute("SELECT 1 FROM blobs WHERE digest=?", (staged_digest,)).fetchone() is None
        assert c.execute("SELECT kind FROM blob_purges WHERE digest=?", (staged_digest,)).fetchone()["kind"] == "svg"


def test_error_precedence_and_concurrent_idempotency_replay_during_storage_outage(ruled, monkeypatch):
    """Storage errors captured during prepare() are re-raised inside attach() so 404s, concurrent idempotency
    replays, and Send Anyway keep exact original precedence without in-lock storage I/O."""
    api, _ = ruled
    store = api.app.state.store
    blobs = api.app.state.blobs

    task = post(api, "tasks", {"owner": "ops", "title": "Precedence", "body": "body"}, "ana-test")
    tid = task["id"]
    png_fid = _upload_task_file(api, tid, "first.png", PNG)
    svg_fid = _upload_task_file(api, tid, "second.svg", DIRTY_SVG)

    # 1. Missing 1st attachment beats 503 storage outage on 2nd SVG (and prepare never touches storage).
    writer = _observe_writer(store, monkeypatch)
    get_calls = []

    def failing_get(digest):
        assert not writer.held_here(), "blobs.get must not run under WriterGate"
        get_calls.append(digest)
        raise Problem("blob_storage", "S3 outage", 503, True)

    monkeypatch.setattr(blobs, "get", failing_get)
    missing_first = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Missing first", "attachments": ["missing-file@1", f"{svg_fid}@1"]},
        headers=headers("ana-test", key="vis-prec-missing-1"),
    )
    assert missing_first.status_code == 404
    assert get_calls == []

    # 2. TOCTOU: 1st attachment deleted between prepare() and attach() still yields 404 (beats deferred 503 on 2nd).
    real_attach = V.attach

    def detach_first_before_attach(c, who, files, b, items, **kwargs):
        c.execute("UPDATE bot_files SET task_id=NULL WHERE id=?", (png_fid,))
        return real_attach(c, who, files, b, items, **kwargs)

    monkeypatch.setattr(V, "attach", detach_first_before_attach)
    toctou_first = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Deleted first", "attachments": [f"{png_fid}@1", f"{svg_fid}@1"]},
        headers=headers("ana-test", key="vis-prec-toctou-1"),
    )
    assert toctou_first.status_code == 404
    assert len(get_calls) == 1
    monkeypatch.setattr(V, "attach", real_attach)

    # 3. Concurrent idempotency replay wins even when storage is down after prepare's saved() check missed.
    monkeypatch.undo()
    key = "vis-prec-replay-concurrent-1"
    first_ok = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Committed once", "attachments": [f"{svg_fid}@1"]},
        headers=headers("ana-test", key=key),
    )
    assert first_ok.status_code == 200, first_ok.text

    monkeypatch.setattr(store, "writer", writer)
    monkeypatch.setattr(store, "saved", lambda *a, **kw: False)  # simulate concurrent commit after saved()
    monkeypatch.setattr(blobs, "get", failing_get)
    replayed = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Committed once", "attachments": [f"{svg_fid}@1"]},
        headers=headers("ana-test", key=key),
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["comment"]["id"] == first_ok.json()["comment"]["id"]

    # 4. Send Anyway during a storage outage does NOT fall back to calling blobs.get inside WriterGate.
    monkeypatch.undo()
    color_rule(api, if_broken="escalate")
    held = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Our favorite color is red", "attachments": [f"{svg_fid}@1"]},
        headers=headers("ops-test", key="vis-prec-hold-1"),
    )
    assert held.status_code == 200, held.text
    hold_id = held.json()["held"]["id"]
    nonce = api.get(f"/api/v2/rule-holds/{hold_id}", headers=headers("ana-test")).json()["nonce"]

    get_calls.clear()
    monkeypatch.setattr(store, "writer", writer)
    monkeypatch.setattr(blobs, "get", failing_get)
    replay_outage = api.post(
        f"/api/v2/rule-holds/{hold_id}/send",
        json={"nonce": nonce},
        headers=headers("ana-test", key="vis-prec-hold-send-1"),
    )
    assert replay_outage.status_code == 503
    assert len(get_calls) == 1  # ran once in prepare() outside WriterGate, zero times inside attach()


def test_hosted_mode_visual_view_runs_s3_head_outside_writer_gate(api, monkeypatch):
    """In hosted visual mode (visual_origin='' with blobs.edge), prepare() warms visual_ready outside WriterGate so
    thread_api.py's visual_view runs zero S3 HEAD calls while holding the SQLite write lock."""
    store = api.app.state.store
    blobs = api.app.state.blobs
    monkeypatch.setattr(store.settings, "visual_origin", "")

    _, attempt = turn(api)
    page_body = b"<html><body><p>Hosted page</p></body></html>"
    made = publish(api, attempt, name="hosted.html", text=page_body.decode())
    assert made.status_code == 200, made.text
    page_fid = made.json()["file"]["id"]
    page_digest = hashlib.sha256(page_body).hexdigest()

    writer = _observe_writer(store, monkeypatch)
    head_calls = []

    class FakeSources:
        def read_s3(self, operation, **options):
            assert not writer.held_here(), f"S3 {operation} must not run while holding SQLite WriterGate"
            head_calls.append((operation, options["Key"]))
            checksum = base64.b64encode(bytes.fromhex(page_digest)).decode()
            return (
                {
                    "ContentLength": len(page_body),
                    "ChecksumSHA256": checksum,
                    "ContentType": "text/html",
                    "ContentDisposition": "attachment",
                    "Metadata": {"sha256": page_digest},
                },
                None,
            )

    fake_settings = type("S", (), {"blob_bucket": "hosted-bucket", "blob_prefix": "c/acme"})()
    monkeypatch.setattr(blobs, "edge", {"location": "hosted-bucket/c/acme"})
    monkeypatch.setattr(blobs, "_edge_seen", {})
    monkeypatch.setattr(
        blobs, "place_at", lambda loc: (fake_settings, FakeSources()) if loc == "hosted-bucket/c/acme" else None
    )
    monkeypatch.setattr(blobs, "target", lambda: type("T", (), {"settings": fake_settings})())

    conv_id = attempt["conversation_id"] if "conversation_id" in attempt else attempt["message"]["conversation_id"]
    sent = api.post(
        f"/api/v2/conversations/{conv_id}/messages",
        json={"text": "Hosted visual", "attachments": [{"ref": f"{page_fid}@1", "title": "Hosted"}]},
        headers=headers("ben-test", key="vis-hosted-head-1"),
    )
    assert sent.status_code == 200, sent.text
    [att] = sent.json()["message"]["refs"]["attachments"]
    assert att["kind"] == "page" and att["src"] and att["src"].startswith("/visuals/")
    assert len(head_calls) == 1
