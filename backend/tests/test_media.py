import asyncio
import base64
import json
from contextlib import contextmanager
import threading

import httpx
import pytest

from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.files import turn
from backend.tests.helpers.live_meetings import attach, chunk, live  # noqa: F401
from backend.tests.helpers.media import import_meeting


def test_a_private_meeting_reaches_its_participants_and_nobody_else(api):
    invited = import_meeting(api, "ben-test", title="Comp review", private=True, participants=["Cara@Acme.example"])[
        "id"
    ]
    elsewhere = import_meeting(api, "cara-test", title="Board prep", private=True, participants=["ana@acme.example"])[
        "id"
    ]
    # The spelling in the participant list is not the spelling in the roster; the match ignores case.
    assert api.get("/api/meetings/" + invited, headers=headers("cara-test")).json()["can_edit"] is False
    assert api.get("/api/meetings/" + elsewhere, headers=headers("ben-test")).status_code == 403
    assert [r["id"] for r in api.get("/api/meetings", headers=headers("ben-test")).json()] == [invited]
    assert sorted(r["id"] for r in api.get("/api/meetings", headers=headers()).json()) == sorted([invited, elsewhere])


def test_chat_upload_runs_sqlite_reads_off_the_event_loop(api, monkeypatch):
    store = api.app.state.store
    orig_read = store.read
    read_threads: list[int | None] = []

    @contextmanager
    def tracked_read():
        read_threads.append(threading.current_thread().ident)
        with orig_read() as c:
            yield c

    monkeypatch.setattr(store, "read", tracked_read)

    async def run():
        loop_thread = threading.current_thread().ident
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/api/v2/uploads/chat/ops",
                data={"text": "Review this file"},
                files={"files": ("note.txt", b"hello", "text/plain")},
                headers=headers("ben-test"),
            )
            assert response.status_code == 200, response.text
        return loop_thread

    loop_thread = asyncio.run(run())
    assert len(read_threads) >= 1
    assert loop_thread not in read_threads, f"SQLite read ran on event loop thread {loop_thread}: {read_threads}"


def test_sending_a_meeting_includes_typed_instructions_at_the_top_of_the_task(api):
    rid = import_meeting(
        api,
        "ben-test",
        title="Q2 planning",
        private=False,
        transcript="Ben: We need to track three delivery risks before launch.",
    )["id"]
    sent = api.post(
        f"/api/meetings/{rid}/send",
        json={"bot_id": "ops", "instructions": "Pull out the top three Q2 risks."},
        headers=headers("ben-test"),
    )
    assert sent.status_code == 200, sent.text
    tid = sent.json()["task"]
    task = get(api, f"tasks/{tid}", "ben-test")["task"]
    body = task["request"]["text"]
    assert body.startswith("Pull out the top three Q2 risks.\n\n")
    assert "three delivery risks before launch" in body


def test_sending_a_private_meeting_preserves_audience_and_refuses_bots_outside_it(live):
    # A participants-only meeting sent to a bot whose manager (ana) is outside the meeting is refused,
    # so sending it cannot leak the transcript to someone who wasn't in the meeting.
    mid_restricted = post(live, "live-meetings", {"title": "Comp review", "visibility": "private"}, token="ben-test")[
        "id"
    ]
    post(live, f"live-meetings/{mid_restricted}/access", {"add": ["cara"]}, token="ben-test")
    chunk(live, mid_restricted, 1, 0, 1000, "Keep these salary bands confidential.", token="ben-test")
    post(live, f"live-meetings/{mid_restricted}/control", {"action": "end"}, token="ben-test")
    restricted = post(live, f"live-meetings/{mid_restricted}/finalize", {}, token="ben-test")["meeting_id"]
    post(
        live,
        f"meetings/{restricted}/review",
        {"action": "approve", "private": True, "audience": "participants"},
        token="ben-test",
    )
    refused = live.post(
        f"/api/meetings/{restricted}/send",
        json={"bot_id": "ops", "instructions": "Summarize the bands."},
        headers=headers("ben-test"),
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "meeting_audience"

    # A private meeting where every human who sees the destination bot's tasks is in the meeting
    # creates a private task readable only by the meeting's participants (and the bot), with
    # the typed instructions preserved at the top.
    mid = post(live, "live-meetings", {"title": "Exec sync", "visibility": "private"})["id"]
    post(live, f"live-meetings/{mid}/access", {"add": ["ben"]})
    chunk(live, mid, 1, 0, 1000, "Private board numbers for Q2.")
    post(live, f"live-meetings/{mid}/control", {"action": "end"})
    rid = post(live, f"live-meetings/{mid}/finalize", {})["meeting_id"]
    post(live, f"meetings/{rid}/review", {"action": "approve", "private": True, "audience": "participants"})

    sent = live.post(
        f"/api/meetings/{rid}/send",
        json={"bot_id": "ops", "instructions": "Draft the board memo."},
        headers=headers(),
    )
    assert sent.status_code == 200, sent.text
    tid = sent.json()["task"]
    task = get(live, f"tasks/{tid}")["task"]
    assert task["private"] is True
    assert task["request"]["text"].startswith("Draft the board memo.\n\n")
    assert "Private board numbers for Q2." in task["request"]["text"]
    assert get(live, f"tasks/{tid}", "ben-test")["task"]["id"] == tid
    assert live.get(f"/api/v2/tasks/{tid}", headers=headers("cara-test")).status_code in (403, 404)


def test_chat_accepts_25_captioned_files_including_one_over_the_old_request_limit(api):
    files = [("files", ("big.pdf", b"%PDF-1.7\n" + b"x" * 21_000_000, "application/pdf"))]
    files.extend(("files", (f"note-{i}.txt", str(i).encode(), "text/plain")) for i in range(24))
    upload = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "Review these files", "titles": json.dumps([f"File {i}" for i in range(25)])},
        files=files,
        headers=headers("ben-test"),
    )
    assert upload.status_code == 200, upload.text
    too_many = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "Review these files"},
        files=files[1:] + [("files", ("extra.txt", b"extra", "text/plain"))] * 2,
        headers=headers("ben-test"),
    )
    assert too_many.status_code == 413, too_many.text


@pytest.mark.parametrize("multipart", [False, True])
def test_agent_task_files_allow_document_names_and_refuse_credentials(api, multipart):
    _, attempt = turn(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Setup guide", "body": "Describe the environment"}, "ben-test")
    path = f"/api/v2/tasks/{task['id']}/files"
    samples = {
        "env-setup.md": b"# Setup guide",
        "credentials-flow.html": b"<p>Sign-in flow</p>",
        "secret-handling.pdf": b"%PDF-1.7\n",
        "credentials-screen.png": b"\x89PNG\r\n\x1a\n",
    }
    blocked = [
        ".env",
        ".env.local.txt",
        "cert.pem",
        "signing.key",
        "id_rsa",
        ".netrc",
        "credentials.yaml",
        ".credentials.txt",
    ]
    for name in [*samples, *blocked]:
        data = samples.get(name, b"example")
        body = (
            {"files": {"file": (name, data)}}
            if multipart
            else {"json": {"name": name, "content_base64": base64.b64encode(data).decode()}}
        )
        uploaded = api.post(path, headers=headers(attempt["token"]), **body)
        if name in samples:
            assert uploaded.status_code == 200, uploaded.text
        else:
            assert uploaded.status_code == 422 and uploaded.json()["error"]["code"] == "file_refused", uploaded.text


def test_a_task_accepts_base64_past_the_old_json_cap(api):
    task = post(api, "tasks", {"owner": "ops", "title": "Review the contract", "body": "Read the attached file"})
    data = b"%PDF-1.7\n" + b"x" * 12_000_000
    uploaded = api.post(
        f"/api/v2/tasks/{task['id']}/files",
        json={"name": "contract.pdf", "content_base64": base64.b64encode(data).decode()},
        headers=headers(),
    )
    assert uploaded.status_code == 200, uploaded.text
