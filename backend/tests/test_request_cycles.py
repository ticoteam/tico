"""What a request reads is freed when the request ends, by reference count alone. An object in a reference cycle waits
for the cyclic collector instead, with every row it reaches, and a pass of that stops every thread of the server."""

import gc
import sqlite3
import weakref
from types import SimpleNamespace

import pytest

from backend import agent_subscriptions, files, live_privacy
from backend.agent_subscriptions import Inputs
from backend.auth import Identity
from backend.claim_loads import Loads

ANA = Identity("human:ana", "owner", "ana@acme.example")


@pytest.fixture
def no_collector():
    gc.collect()
    gc.disable()
    yield
    gc.set_debug(0)
    gc.garbage.clear()
    gc.enable()


def _loads(payers):
    return Loads(None, None, None, {}, {}, {}, {}, {}, {}, payers=payers)


def test_a_claims_reads_are_freed_with_the_claim(no_collector):
    c = sqlite3.connect(":memory:")
    payers = Inputs({}, {})
    loads = _loads(payers)
    assert payers.remembered(c, "plan", lambda: True, loads=loads) is True
    gone = weakref.ref(loads), weakref.ref(payers)
    del loads, payers
    assert [ref() for ref in gone] == [None, None]


def test_an_answer_is_kept_for_the_loads_it_was_asked_with_only(monkeypatch):
    c = sqlite3.connect(":memory:")
    payers, asked = Inputs({}, {}), []

    def ask(loads):
        return payers.remembered(c, "plan", lambda: asked.append(1) or len(asked), loads=loads)

    first, second = _loads(payers), _loads(payers)
    assert [ask(first), ask(second), ask(None)] == [1, 2, 3]
    assert [ask(first), ask(second), ask(None)] == [1, 2, 3]
    c.execute("CREATE TABLE t(id)")
    c.execute("INSERT INTO t VALUES(1)")
    assert ask(first) == 4, "a write asks again"
    stand_in = SimpleNamespace(holds={})
    assert [ask(stand_in), ask(stand_in)] == [5, 5], "a stand-in takes no weak reference"
    # A new Loads can take the id of one that is gone: with one id for all, each still has its own answer.
    monkeypatch.setattr(agent_subscriptions, "id", lambda _: 1, raising=False)
    assert [ask(_loads(payers)) for _ in range(3)] == [6, 7, 8]


def test_a_snapshots_meeting_sources_are_freed_with_it(api, no_collector):
    with api.app.state.store.read() as c:
        room = c.execute("SELECT id FROM conversations LIMIT 1").fetchone()
        index = live_privacy.Sources(c)
        cid = room[0] if room else "no-room"
        assert index.bound_conversation(cid) is False
        assert index.conversation(cid) == frozenset() and index.attempt("no-run") == frozenset()
        gone = weakref.ref(index)
        del index
        assert gone() is None


def test_meeting_sources_ask_once_for_each_room_and_keep_a_bounded_number(api, monkeypatch):
    asked = []
    monkeypatch.setattr(live_privacy.Sources, "_room", lambda self, cid: asked.append(cid) or "")
    monkeypatch.setattr(live_privacy, "KEPT", 2)
    with api.app.state.store.read() as c:
        index = live_privacy.Sources(c)
        for cid in ("a", "a", "b", "b", "c", "c"):
            assert index.room(cid) == ""
        assert asked == ["a", "b", "c"] and len(index.rooms) <= 2


def test_reading_a_messages_page_references_leaves_nothing_to_collect(api, no_collector):
    with api.app.state.store.read() as c:
        refs = {"options": [{"label": "Ship it"}]}
        files.readable_page_refs(c, api.app.state.auth, ANA, refs)
        gc.collect()  # what the first call imported
        gc.set_debug(gc.DEBUG_SAVEALL)
        assert files.readable_page_refs(c, api.app.state.auth, ANA, refs) == refs
        gc.collect()
        left = {getattr(x, "__qualname__", "") for x in gc.garbage if type(x).__name__ == "function"}
    assert not [name for name in left if name.startswith("readable_page_refs")]


def test_a_removed_page_is_found_however_deep_it_is():
    mark = {"removed": True, "label": sorted(files.REMOVED_LABELS)[0]}
    assert files._removed_page({"a": [{"b": mark}]}) and files._removed_page([mark])
    assert not files._removed_page({"a": [{"removed": True, "label": "Ship it"}], "b": "text"})
