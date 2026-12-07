import asyncio
from contextlib import contextmanager
import threading

import httpx

from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner  # noqa: F401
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
