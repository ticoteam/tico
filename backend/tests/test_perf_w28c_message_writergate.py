"""A bot's message that names no room takes the single write lock once, for the write itself: the checks before it find the
person's chat Home in a read, and lock only to make a Home that is archived. The harness lookup behind that Home answers
from the roster's shared declarations as it does from the statement that builds one."""

import contextlib
import sys

import pytest

from backend import bot_home_merge, roster_clock, threads
from backend import bot_settings as BS
from backend.store import H
from backend.tests.helpers.api import post
from backend.tests.helpers.bot_home_merge import merge_api, room
from backend.tests.helpers.org_rules import as_bot
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)

TOKEN = "ops-test"


@pytest.fixture
def ops(api):
    """The app, with ops signed in as itself."""
    as_bot(api, "ops", TOKEN)
    return api


@pytest.fixture
def moved(ops):
    """ops's Home, which took Ana's old chat with ops."""
    with ops.app.state.store.transaction() as c:
        home = threads.home(c, "bot:ops", create=True)["id"]
        H.say(c, "human:ana", "bot:ops", "Before the move", conversation_id=room(c, "human:ana", "ops"))
    assert merge_api(ops)["rooms"] == 1
    return home


@contextlib.contextmanager
def locks_taken(api, monkeypatch):
    """Where requests to the message route take the write lock, in order: `message_checks` or `mutate`. Only locks taken
    under the route count, so a background worker's never do."""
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


def sent(api, monkeypatch, **body):
    """ops's message, as stored, and the locks its request took."""
    with locks_taken(api, monkeypatch) as locks:
        answer = post(api, "messages", {"text": "The launch note is ready.", **body}, token=TOKEN)
    with api.app.state.store.read() as c:
        return H.message(c, answer["id"]), locks


def homes(api):
    """ops's open Homes."""
    with api.app.state.store.read() as c:
        return [
            r[0]
            for r in c.execute(
                "SELECT id FROM conversations WHERE audience='home' AND owner_id='bot:ops' AND archived_at IS NULL"
            )
        ]


def archive(api, home):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), home))


@pytest.mark.parametrize(
    "to,kind,recipient",
    [
        ("bot:finance", "say", "bot:finance"),
        ("finance", "say", "bot:finance"),
        ("human:ana", "notice", "human:ana"),
        ("human:ana", "say", "human:ana"),  # the move never reached ops: the chat stays the pair's own
    ],
)
def test_a_message_that_goes_to_no_home_locks_only_to_write(ops, monkeypatch, to, kind, recipient):
    message, locks = sent(ops, monkeypatch, to=to, kind=kind)
    assert locks == ["mutate"]
    assert message["recipient_id"] == recipient and message["conversation_id"] not in homes(ops)


@pytest.mark.parametrize("to", ["human:ana", "ana"])
def test_a_message_to_a_person_lands_in_the_open_home_and_locks_only_to_write(ops, moved, monkeypatch, to):
    message, locks = sent(ops, monkeypatch, to=to)
    assert locks == ["mutate"]
    assert message["conversation_id"] == moved and homes(ops) == [moved]


@pytest.mark.parametrize("to", ["human:ana", "ana"])
def test_an_archived_home_is_made_again_before_the_checks(ops, moved, monkeypatch, to):
    archive(ops, moved)
    message, locks = sent(ops, monkeypatch, to=to)
    assert locks == ["message_checks", "mutate"]
    assert homes(ops) == [message["conversation_id"]] != [moved]
    again, locks = sent(ops, monkeypatch, to=to, text="The page is live too.")
    assert locks == ["mutate"] and again["conversation_id"] == message["conversation_id"]


def test_a_notice_makes_no_home_when_the_home_is_archived(ops, moved, monkeypatch):
    archive(ops, moved)
    message, locks = sent(ops, monkeypatch, to="human:ana", kind="notice")
    assert locks == ["mutate"]
    assert homes(ops) == [] and message["conversation_id"] != moved


def test_an_unknown_recipient_is_refused_without_the_lock_or_a_home(ops, monkeypatch):
    with locks_taken(ops, monkeypatch) as locks:
        for kind in ("say", "notice"):
            post(ops, "messages", {"to": "nobody", "text": "Hello", "kind": kind}, token=TOKEN, expected=404)
    assert locks == [] and homes(ops) == []


def test_a_synced_bot_is_told_from_the_shared_declarations_as_from_its_own_row(api):
    """`legacy` is named by a row whose settings are stored under its slug; dune has none."""
    store = api.app.state.store
    declared = {
        "amber": {"runtime": "claude", "harness": "claude"},
        "fir": {"harness": "grokbot"},
        "cedar": {},
        "legacy": {"harness": "dots"},
    }
    with store.transaction() as c:
        for bot, config in declared.items():
            c.execute("INSERT INTO bots(id,slug,display_name) VALUES(?,?,?)", (bot, bot, bot.title()))
            c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,))
            BS.write(c, bot, config)
    bots = [{"id": b, "slug": b} for b in ("amber", "fir", "cedar", "dune")] + [{"id": "b-1", "slug": "legacy"}]

    def answers(shares):
        seen = []
        with store.read_transaction() as c:
            assert roster_clock.configs(c) is not None  # warm, as after any earlier request
        with store.read_transaction() as c:
            if not shares:
                c.roster_rows = None
            c.set_trace_callback(seen.append)
            try:
                found = {b["slug"]: bot_home_merge._synced(c, b) for b in bots}
            finally:
                c.set_trace_callback(None)
        return found, [sql for sql in seen if "bot_settings" in sql or "json_remove" in sql]

    expected = {"amber": False, "fir": True, "cedar": False, "dune": False, "legacy": True}
    assert answers(shares=True) == (expected, [])
    found, builds = answers(shares=False)
    assert found == expected and builds

    with store.transaction() as c:
        BS.update(c, "amber", {"harness": "muse"})
        assert bot_home_merge._synced(c, bots[0])  # the write reads its own change
    assert answers(shares=True) == ({**expected, "amber": True}, [])
