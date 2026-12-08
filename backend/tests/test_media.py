import asyncio
from contextlib import contextmanager
import threading

import httpx

from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner  # noqa: F401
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
