"""A commit that logs changes wakes the streams they are for by itself (backend/store.py `transaction`), whoever wrote
it: a request, the scheduler, a worker thread, or another process on the same database (backend/process_bell.py). The
timed looks (events.RUNNER_FALLBACK_SECONDS, FALLBACK_SECONDS) are only for a ring that got lost."""

import asyncio
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

from backend import events as E
from backend import hubdb as H
from backend.tests.helpers.api import assign, post, runner, setup_attempt
from backend.tests.helpers.api import ready as says
from backend.tests.helpers.events import live, ready, topic  # noqa: F401 - live is a fixture
from backend.tests.helpers.wait import wait_for

SOON = 10.0  # far under NEVER, and enough for a busy computer
NEVER = 600.0


@pytest.fixture
def no_looks(api):
    """The shared readers never look, so only a ring wakes a stream."""
    store = api.app.state.store
    E.bell(store)._every = E.runner_bell(store)._every = NEVER
    return store


def marks(store, *computers):
    bell = E.runner_bell(store)
    return [bell.mark(m["runner_id"]) for m in computers]


def test_any_commit_that_logs_work_rings_its_computer_only_and_only_once_committed(api):
    """No writer opts in: a new background write that queues work needs no flag to be heard."""
    store = api.app.state.store
    a, b = runner(api, label="A"), runner(api, label="B")
    assign(api, a, "ops")
    before, people = marks(store, a, b), E.bell(store).generation
    with store.transaction() as c:
        H.say(c, "human:ana", "bot:ops", "Please summarize the current work.")
        assert marks(store, a, b) == before and E.bell(store).generation == people, "nothing rings before the commit"
    after = marks(store, a, b)
    assert after[0] != before[0] and after[1] == before[1]
    assert E.bell(store).generation == people + 1, "one commit, one ring"
    with pytest.raises(RuntimeError), store.transaction() as c:
        H.say(c, "human:ana", "bot:ops", "Never committed.")
        raise RuntimeError
    with store.transaction() as c:
        c.execute("SELECT 1")
    assert marks(store, a, b) == after and E.bell(store).generation == people + 1


def test_a_request_rings_once_and_run_output_never_wakes_a_computer(api):
    store = api.app.state.store
    r, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t1"}, token=r["token"])
    before, people = marks(store, r), E.bell(store).generation
    said = {"seq": 1, "kind": "delta", "payload": {"text": "Working on it.", "delta_kind": "text"}}
    post(api, f"attempts/{attempt['id']}/events", {"events": [said]}, token=r["token"])
    assert marks(store, r) == before and E.bell(store).generation == people + 1


def test_a_key_asked_from_a_computers_secrets_file_wakes_it(api):
    """`request_import` writes with a plain transaction: its computer heard of it up to five seconds later."""
    store = api.app.state.store
    r = runner(api)
    assign(api, r, "ops")
    says(api, r, ["ops"])
    before = marks(store, r)
    post(api, "credential-imports", {"bot": "ops", "env": "ACME_TOKEN", "name": "Acme", "kind": "token"})
    assert marks(store, r) != before


@pytest.mark.slow
def test_a_background_write_reaches_the_computer_and_the_open_chat_without_a_look(api, no_looks, live):  # noqa: F811
    r = runner(api)
    assign(api, r, "ops")
    computer = live(r["token"], path="/api/v2/runners/me/events")
    ready(computer)
    person = live("ana-test", "?topics=messages")
    ready(person)
    with no_looks.transaction() as c:
        said = H.say(c, "human:ana", "bot:ops", "Please summarize the current work.")
    computer.until(topic("runner", kind="work"), timeout=SOON)
    person.until(topic("messages", id=said["id"]), timeout=SOON)


WRITER = """
    import sys
    from pathlib import Path
    from backend import hubdb as H
    from backend.config import Settings
    from backend.store import Store
    with Store(Settings(db_path=Path(sys.argv[1]))).transaction() as c:
        H.say(c, "human:ana", "bot:ops", "From Slack.")
"""


def test_another_process_rings_the_server(api, no_looks, monkeypatch):
    """The Slack gateway is a process of its own: its commit cannot reach the server's doorbells but through the socket."""
    from backend import process_bell

    a, b = runner(api, label="A"), runner(api, label="B")
    assign(api, a, "ops")
    folder = Path(tempfile.mkdtemp(dir="/tmp"))  # a socket path is at most about 100 bytes
    path = process_bell.path
    monkeypatch.setattr(process_bell, "path", lambda db, name: str(folder / Path(path(db, name)).name))
    write = textwrap.dedent(WRITER).replace(
        "with Store",
        f"from backend import process_bell as P\nP.path = lambda db, name: {str(folder)!r} + '/' + "
        "Path(db).name + '.' + name + '.sock'\nwith Store",
        1,
    )

    async def run():
        stop = asyncio.Event()
        hears = asyncio.create_task(E.hear_other_processes(no_looks, stop))
        try:
            await asyncio.to_thread(wait_for, lambda: no_looks.hears_others, "the server listens")
            bell = E.runner_bell(no_looks)
            waits = [asyncio.create_task(bell.wait(m, 60)) for m in marks(no_looks, a, b)]
            await asyncio.sleep(0)
            db = str(no_looks.settings.db_path)
            done = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-c", write, db], capture_output=True, text=True, timeout=60
            )
            assert done.returncode == 0, done.stderr
            assert await asyncio.wait_for(waits[0], SOON) is True
            assert not waits[1].done(), "only the computer it is for"
            waits[1].cancel()
        finally:
            began = time.monotonic()
            stop.set()
            await hears
            assert time.monotonic() - began < 5 and not no_looks.hears_others
        assert not list(folder.glob("*.sock")), "it leaves no socket behind"

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(folder)


# Each opens its own connection before the server serves, or ends a read or a file of its own: no stream waits on it.
OWN_COMMITS = {
    "backend/boot.py",
    "backend/compute_ledger.py",
    "backend/doc_sources.py",
    "backend/docs.py",
    "backend/roster_clock.py",
}


def test_the_hub_commits_only_through_the_store():
    """A write that commits elsewhere rings nobody. Use `store.transaction()`, `write` or `mutate`."""
    root = Path(E.__file__).parent
    found = {
        str(path.relative_to(root.parent))
        for path in root.rglob("*.py")
        if not {"tests", "migrations"} & set(path.relative_to(root).parts)
        and re.search(r"\.commit\(\)", path.read_text())
    }
    assert found - {"backend/store.py"} <= OWN_COMMITS
