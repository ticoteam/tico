"""What a runner's lifecycle calls, a bot's message with no room named and two task checks no longer pay for: a privacy
read of an answer that names nothing, the write lock for a Home nobody would make, and tags nobody reads."""

import contextlib
import json
import sys

import pytest

from backend import bot_home_merge, reconnects, task_privacy, threads
from backend import bot_settings as BS
from backend.store import H
from backend.tests.helpers.api import post, restrict, setup_attempt
from backend.tests.helpers.assistant import assistant_turn, turn_message
from backend.tests.helpers.bot_home_merge import merge_api, room
from backend.tests.helpers.org_rules import as_bot
from backend.tests.helpers.task_lanes import new_task
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)

TOKEN = "ops-test"


@pytest.fixture
def checks(monkeypatch):
    """The payloads require_payload checks, which still runs."""
    seen, original = [], task_privacy.require_payload

    def recorded(c, who, payload, *args, **kwargs):
        seen.append(payload)
        return original(c, who, payload, *args, **kwargs)

    monkeypatch.setattr(task_privacy, "require_payload", recorded)
    return seen


def started(api):
    machine, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "session-1"}, machine["token"])
    return machine["token"], f"attempts/{attempt['id']}/"


def test_a_lifecycle_answer_is_checked_only_when_it_is_replayed(api, checks):
    machine, _, attempt = setup_attempt(api)
    token, base = machine["token"], f"attempts/{attempt['id']}/"

    def call(path, body):
        """The answer of a first call, which checks nothing after its commit, and of its retry, which is checked."""
        checks.clear()
        first = post(api, base + path, body, token, key="w30a-" + path)
        assert checks == [], path
        assert post(api, base + path, body, token, key="w30a-" + path) == first
        assert checks == [first], path
        return first

    place = call("start-place", {})
    assert place["reserved"] is True and set(place) == {"reserved", "start_until"}
    assert call("started", {"thread_id": "session-1"}) == {"started": True}
    assert call("thread", {"thread_id": "session-2"}) == {"thread_id": "session-2"}
    follow = post(api, "chat/ops", {"text": "Also include the weekly numbers"})
    post(api, base + "inputs", {}, token)
    assert call(f"inputs/{follow['id']}/ack", {}) == {"acknowledged": True}
    post(api, base + "complete", {"outcome": "completed", "text": "Suite running.", "last_seq": 0}, token)
    done = {"commands": [{"description": "Run the suite", "exit": 0, "tail": "12 passed"}]}
    assert call("background-done", done) == {"woke": True}
    assert call("late-reply", {"text": "Tests passed.", "asked": []}) == {"woke": True}


def test_an_empty_poll_is_not_checked_and_one_with_a_message_is(api, checks):
    token, base = started(api)
    checks.clear()
    assert post(api, base + "inputs", {}, token)["messages"] == []
    assert checks == []
    follow = post(api, "chat/ops", {"text": "Also include the weekly numbers"})
    post(api, base + "inputs", {}, token)  # the write takes it into the run
    checks.clear()
    again = post(api, base + "inputs", {}, token)  # still unacknowledged: read again without the write
    assert [m["id"] for m in again["messages"]] == [follow["id"]]
    assert again in checks


@pytest.mark.parametrize(
    "voice,checked",
    [({"closed": True}, False), ({"closed": False}, True), ({"closed": False, "turn": {"text": "Hello"}}, True)],
)
def test_a_live_calls_poll_is_checked_and_a_closed_ones_is_not(api, checks, monkeypatch, voice, checked):
    token, base = started(api)
    answer = {"messages": [], "call_voice": voice}
    monkeypatch.setattr(api.app.state.execution, "idle_inputs", lambda *args, **kwargs: answer)
    checks.clear()
    assert post(api, base + "inputs", {}, token) == answer
    assert (answer in checks) is checked


def test_an_assistant_runs_empty_poll_is_refused_once_its_person_may_not_sign_in(api):
    """Execution.attempt reads the run as the Assistant, which still reads the task; only the payload check asks for the
    person it works for."""
    machine, attempt = assistant_turn(api, "cara-test")
    token, base = machine["token"], f"attempts/{attempt['id']}/"
    post(api, base + "started", {"thread_id": "session-1"}, token)
    with api.app.state.store.transaction() as c:
        plan = H.task_create(c, "human:ana", "Launch plan", "Dates for the launch.", "human:ben", lint=False)
        chat = H.conversation(c, H.message(c, turn_message(api, attempt))["conversation_id"])
        refs = {"task": plan["id"], "quiet": True}
        note = H._write_message(c, H.TICO_ACTOR, "bot:assistant", "Plan notes", chat, "notice", refs, None, None)
        c.execute(
            "INSERT INTO attempt_inputs(attempt_id,message_id,acked_at) VALUES(?,?,?)",
            (attempt["id"], note["id"], H.now()),
        )
    assert post(api, base + "inputs", {}, token)["messages"] == []
    post(api, "access/humans/cara", {"sign_in": False})
    assert post(api, base + "inputs", {}, token, expected=403)["error"]["code"] == "privacy"


@pytest.fixture
def moved(api):
    """ops's Home, which took Ana's old chat with ops; ops signed in as itself."""
    as_bot(api, "ops", TOKEN)
    with api.app.state.store.transaction() as c:
        home = threads.home(c, "bot:ops", create=True)["id"]
        H.say(c, "human:ana", "bot:ops", "Before the move", conversation_id=room(c, "human:ana", "ops"))
    assert merge_api(api)["rooms"] == 1
    return home


@contextlib.contextmanager
def locks_taken(api, monkeypatch):
    """Where the message route takes the write lock, in order: `message_checks` or `mutate`."""
    locks, writer = [], api.app.state.store.writer
    acquire = writer.acquire

    def recorded():
        frame, names = sys._getframe(1), []
        while frame:
            names.append(frame.f_code.co_name)
            if names[-1] == "say" and frame.f_code.co_filename.endswith("thread_api.py"):
                locks.append(next((n for n in names if n in ("message_checks", "mutate")), "say"))
                break
            frame = frame.f_back
        return acquire()

    with monkeypatch.context() as patched:
        patched.setattr(writer, "acquire", recorded)
        yield locks


def archive(c, home):
    c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), home))


def excluded(c, home, monkeypatch):
    archive(c, home)
    monkeypatch.setenv("TICO_ASSISTANT_BOT", "ops")


def synced(c, home, monkeypatch):
    archive(c, home)
    BS.update(c, "ops", {"harness": "muse"})


def unreadable(c, home, monkeypatch):
    restrict(c, "ops", people=["ben"])
    assert not threads.readable(c, threads.actor_viewer(c, "human:cara"), home)


def archived(c, home, monkeypatch):
    archive(c, home)


@pytest.mark.parametrize("state,missing", [(excluded, False), (synced, False), (unreadable, False), (archived, True)])
def test_only_a_home_that_would_be_made_takes_the_lock_before_the_checks(api, moved, monkeypatch, state, missing):
    def homes(c):
        return {r[0] for r in c.execute("SELECT id FROM conversations WHERE audience='home' AND owner_id='bot:ops'")}

    with api.app.state.store.transaction() as c:
        state(c, moved, monkeypatch)
    with api.app.state.store.transaction() as c:
        assert bot_home_merge.chat_home_missing(c, "human:cara", "bot:ops") is missing
        before = homes(c)
        c.execute("SAVEPOINT made")
        bot_home_merge.home_for_chat(c, "human:cara", "bot:ops")
        assert (homes(c) != before) is missing, "the answer is what making the Home does"
        c.execute("ROLLBACK TO made")
    with locks_taken(api, monkeypatch) as locks:
        answer = post(api, "messages", {"to": "human:cara", "text": "The launch note is ready."}, token=TOKEN)
    assert locks == (["message_checks", "mutate"] if missing else ["mutate"])
    with api.app.state.store.read() as c:
        landed = H.message(c, answer["id"])["conversation_id"]
        assert landed != moved and (landed in homes(c)) is missing


def untagged(api, ask):
    """What `ask` answers on a read, which reads no tags."""
    seen = []
    with api.app.state.store.read() as c:
        c.set_trace_callback(seen.append)
        try:
            answer = ask(c)
        finally:
            c.set_trace_callback(None)
    assert seen and not [sql for sql in seen if "task_tags" in sql]
    return answer


def test_a_verify_wait_reads_no_tags(api):
    task = new_task(api, "Price the Acme deal")

    def refused_at(seconds):
        with api.app.state.store.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO task_reconnects(task_id,key,bot,owner,service,label,person,fix,created_at) "
                "VALUES(?,'verify:r1:codex:_default','ops','bot:ops','verify','Codex','human:ana',?,?)",
                (task["id"], json.dumps({"failed_at": H.shift(H.now(), seconds=seconds)}), H.now()),
            )

    def waits(c):
        return reconnects.verify_waits(c, task["id"])

    assert untagged(api, waits) is False  # no card
    post(api, f"tasks/{task['id']}/comments", {"text": "Verified it", "to": "bot:ops"})
    refused_at(60)  # after the person wrote
    assert untagged(api, waits) is True
    refused_at(-60)  # before they wrote
    assert untagged(api, waits) is False


def test_a_private_task_thread_reads_no_tags(api):
    task = new_task(api, "Price the Acme deal")

    def private(task_id):
        return untagged(api, lambda c: threads.private_task_thread(c, {"task_id": task_id}))

    assert private(task["id"]) is False
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (task["id"],))
    assert private(task["id"]) is True
    assert private("no-such-task") is True
    with api.app.state.store.read() as c:
        assert threads.private_task_thread(c, {"task_id": None}) is False
