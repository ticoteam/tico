"""ReadIndex's tag history (backend/privacy_index.py): a tag is read by key while few are asked about, with the same
answer the whole history gives, and an event check about a target that is no tag never reads the whole history."""

import json

import pytest

from backend import privacy_index
from backend.auth import Identity
from backend.config import Settings
from backend.privacy_index import ReadIndex
from backend.store import H, Store

BOB = Identity("human:bob", "human")


def _task(c, tid, private):
    c.execute(
        "INSERT INTO tasks(id,title,requester_id,owner_id,status,private,created_at,updated_at) "
        "VALUES(?,?,'human:ana','bot:ops','open',?,?,?)",
        (tid, tid, private, H.now(), H.now()),
    )


def _tag(c, tag):
    c.execute(
        "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)", (tag, tag, tag, H.now(), H.now())
    )


def _attach_event(c, tag, detail):
    c.execute(
        "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,'human:ana','tag.attach',?,?)",
        (H.new_id(), H.now(), tag, detail),
    )


@pytest.fixture
def store(tmp_path):
    s = Store(Settings(db_path=tmp_path / "hub.sqlite"))
    s.initialize(seed_market=False)
    with s.transaction() as c:
        _task(c, "secret", 1)  # bob may not read it
        _task(c, "plain", 0)
        for tag in ("on-secret", "was-on-secret", "mixed", "detached-plain", "malformed", "gone-task", "empty"):
            _tag(c, tag)
        c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES('secret','on-secret')")
        _attach_event(c, "was-on-secret", json.dumps({"task_id": "secret"}))  # attached once, since detached
        c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES('secret','mixed')")
        _attach_event(c, "mixed", json.dumps({"task": "plain"}))
        _attach_event(c, "detached-plain", json.dumps({"task_id": "plain"}))
        _attach_event(c, "malformed", "{not json")
        _attach_event(c, "gone-task", json.dumps({"task_id": "no-such-task"}))
    return s


TAGS = ("on-secret", "was-on-secret", "mixed", "detached-plain", "malformed", "gone-task", "empty", "not-a-tag")
# A tag whose every attached task (now or ever) is one bob may not read hides from him; any other tag does not.
HIDDEN = {"on-secret", "was-on-secret"}


def _snapshot(store, read):
    with store.read() as c:
        c.execute("BEGIN")
        try:
            return read(c)
        finally:
            c.rollback()


def test_keyed_and_whole_history_tag_checks_agree(store):
    def both(c):
        keyed = ReadIndex(c, BOB)
        whole = ReadIndex(c, BOB)
        whole.tags()
        return (
            {t: keyed.tag(t, False) for t in TAGS},
            {t: whole.tag(t, False) for t in TAGS},
            {t: keyed.tag_links(t) for t in TAGS},
            {t: whole.tag_links(t) for t in TAGS},
            {t: keyed.tag(t, True) for t in TAGS},
        )

    keyed, whole, keyed_links, whole_links, template = _snapshot(store, both)
    assert keyed == whole
    assert {t for t, ok in keyed.items() if not ok} == HIDDEN
    assert keyed_links == whole_links
    assert all(template.values()), "a template reads whatever it was attached to"


def test_an_event_check_reads_only_its_own_target_history(store):
    def check(c):
        ran = []
        index = ReadIndex(c, BOB)
        c.set_trace_callback(lambda sql: ran.append(sql))
        try:
            answers = {t: index.event(t, "human:ana", H.now(), "{}") for t in ("not-a-tag", "on-secret", "mixed")}
        finally:
            c.set_trace_callback(None)
        return answers, ran

    answers, ran = _snapshot(store, check)
    assert answers == {"not-a-tag": True, "on-secret": False, "mixed": True}
    assert not any("FROM task_tags" in sql and "WHERE" not in sql.split("FROM task_tags", 1)[1] for sql in ran)
    assert not any("action='tag.attach'" in sql and "target=" not in sql for sql in ran)


def test_many_distinct_tags_switch_to_the_whole_history(store, monkeypatch):
    monkeypatch.setattr(privacy_index, "TAG_KEYED", 2)

    def check(c):
        index = ReadIndex(c, BOB)
        answers = [index.tag(t, False) for t in TAGS]
        return answers, index._tags is not None

    answers, bulk = _snapshot(store, check)
    assert bulk
    assert {t for t, ok in zip(TAGS, answers, strict=True) if not ok} == HIDDEN
