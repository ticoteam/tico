"""Priming a queue reads each task its messages are about once, whole and without tags, and the checks after it read
that same row; a reconnect card's writes read its task without tags. Who reads what stays the same."""

import json
import re
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from backend import reconnects as R
from backend import task_privacy as privacy
from backend.store import H

ANA, BEN, CARA, OPS = "human:ana", "human:ben", "human:cara", "bot:ops"
FAR_OFF = "2999-01-01T00:00:00Z"
# A read of task rows by id: whole (H.task_untagged, H.prime_tasks) or the parties alone (privacy._task_rows).
TASK_READ = re.compile(r"SELECT (\*|id,private,owner_id\S*) FROM tasks\b")


@contextmanager
def statements(c):
    """What `c` runs. Setting a trace starts the read cache again, so each test primes and reads inside one."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def task_reads(seen):
    return [s for s in seen if TASK_READ.search(s)]


def tag_reads(seen):
    return [s for s in seen if "task_tags" in s]


@pytest.fixture
def store(api):
    return api.app.state.store


def make(c, title, requester=BEN, owner=BEN, private=False):
    """A tagged task's id."""
    tid = H.task_create(c, requester, title, "Body", owner, private=private, lint=False)["id"]
    c.execute(
        "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)",
        ("tag-" + tid, "tag-" + tid.lower(), title, H.now(), H.now()),
    )
    c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (tid, "tag-" + tid))
    return tid


@pytest.fixture
def queue(store):
    """Ben's open, private and other private tasks, and a queued message about the first two, one about the open task
    that names the other private one, and one about a task that is not there."""
    with store.transaction() as c:
        ids = {title: make(c, title, private=title != "open") for title in ("open", "private", "other")}
        refs = {
            "1-open": ("open", {}),
            "2-private": ("private", {}),
            "3-gone": ("open", {"task": "gone"}),
            "4-names": ("open", {"task": ids["open"], "also": [ids["other"]]}),
        }
        for mid, (title, ref) in refs.items():
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
                "SELECT ?,conversation_id,?,?,'say','Hello',?,'2021-01-01T00:00:00Z' FROM tasks WHERE id=?",
                (mid, BEN, OPS, json.dumps(ref), ids[title]),
            )
        for title, failed_at in (("open", "2020-01-01T00:00:00Z"), ("private", FAR_OFF)):
            c.execute(
                "INSERT INTO task_reconnects(task_id,key,bot,owner,service,label,person,fix,created_at) "
                "VALUES(?,'verify:rn:codex:_default','ops',?,'codex','Codex',?,?,?)",
                (ids[title], BEN, BEN, json.dumps({"failed_at": failed_at}), H.now()),
            )
    return ids


def queued(c):
    return c.execute("SELECT * FROM messages WHERE id GLOB '[1-4]-*' ORDER BY id").fetchall()


def answers(c, messages, ids):
    """What a claim asks of its queue: who reads each message, which tasks wait on a verify card, which are private."""
    return (
        {who: [privacy.message_readable(c, who, m) for m in messages] for who in (BEN, CARA)},
        [R.verify_waits(c, tid) for tid in ids],
        privacy.private_tasks(c, ids),
    )


def test_a_primed_queue_reads_each_task_once_without_tags_and_answers_the_same(store, queue):
    ids = [*queue.values(), "gone"]
    with store.read_transaction() as c:
        unprimed = answers(c, queued(c), ids)
    with store.read_transaction() as c, statements(c) as seen:
        messages = queued(c)
        privacy.prime_queued(c, messages[:3])  # these name no task but their own
        assert len(task_reads(seen)) == 1
        privacy.prime_queued(c, messages)
        assert len(task_reads(seen)) == 2  # the other task the last one names, alone
        privacy.prime_queued(c, messages)
        assert answers(c, messages, ids) == unprimed
        assert len(task_reads(seen)) == 2 and not tag_reads(seen)
    reads, waits, private = unprimed
    # Cara reads neither the private task's message nor the one that names another private task.
    assert [reads[who][i] for who in (BEN, CARA) for i in (0, 1, 3)] == [True, True, True, True, False, False]
    assert waits == [False, True, False, False]
    assert private == {queue["private"], queue["other"], "gone"}


def test_priming_nothing_or_a_message_in_no_room_reads_no_task(store, queue):
    with store.read_transaction() as c, statements(c) as seen:
        privacy.prime_queued(c, [])
        privacy.prime_queued(c, [{**dict(queued(c)[0]), "id": "loose", "conversation_id": None}])
        assert seen and not task_reads(seen) and not tag_reads(seen)


def test_the_parties_come_from_a_whole_row_already_read_until_a_write(store, queue):
    columns = ("id", "private", "owner_id", "requester_id", "assignee_id", "readers", "live_meeting_id")
    ids = [*queue.values(), "gone"]

    def parties(c):
        rows = privacy._task_rows(c, ids)
        return {tid: row and {name: row[name] for name in columns} for tid, row in rows.items()}

    with store.read_transaction() as c:
        expected = parties(c)
    with store.read_transaction() as c, statements(c) as seen:
        H.task_untagged(c, queue["open"])
        H.task_untagged(c, "gone")
        H.prime_tasks(c, [queue["private"]], with_tags=False)
        H._one(c, H.TASK_ROW_SQL, (queue["other"],))  # the engine's own one-task read
        already = len(task_reads(seen))
        assert parties(c) == expected and expected["gone"] is None
        assert len(task_reads(seen)) == already == 4
    with store.transaction() as c:
        H.task_untagged(c, queue["open"])
        assert privacy.readable(c, CARA, [queue["open"]])
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (queue["open"],))
        assert not privacy.readable(c, CARA, [queue["open"]])
        assert privacy.readable(c, BEN, [queue["open"]])


@pytest.fixture
def tagged(monkeypatch):
    """The functions of reconnects.py that ask H.task for a task's tags, from here on."""
    asked, original = set(), H.hydrate_task_tags

    def hydrate(conn, rows):
        caller = sys._getframe(2).f_code  # who called H.task
        if Path(caller.co_filename).name == "reconnects.py":
            asked.add(caller.co_name)
        return original(conn, rows)

    monkeypatch.setattr(H, "hydrate_task_tags", hydrate)
    return asked


def standing(c, tid):
    return [
        dict(r)
        for r in c.execute("SELECT * FROM task_reconnects WHERE task_id=? AND fixed_at IS NULL ORDER BY key", (tid,))
    ]


def test_a_card_opens_stands_and_wakes_its_task_once_without_reading_tags(store, tagged):
    key = "google:ana@acme.example"

    def card(c, tid, person):
        return R.open(c, tid, "ops", key, "google", "Google (ana@acme.example)", person, {"kind": "google"})

    with store.transaction() as c:
        tid, hidden = make(c, "Send the quote", owner=OPS), make(c, "Price the deal", owner=OPS, private=True)
        assert card(c, hidden, CARA) is None  # she cannot read it
        assert card(c, "gone", ANA) is None
        assert card(c, tid, ANA)["person"] == ANA
        [wait] = standing(c, tid)
        with statements(c) as seen:
            assert R._standing(c, wait) == "live"
            assert R._standing(c, {**wait, "owner": "bot:other"}) == "gone"
            assert R._standing(c, {**wait, "task_id": "gone"}) == "gone"
            assert seen and not tag_reads(seen)
        assert R.deliver(c, tid) is False  # the card still stands
        assert R.fixed(c, key) == [tid]
        assert R.deliver(c, tid) is False and standing(c, tid) == []  # one wake, not two
        wakes = c.execute(
            "SELECT recipient_id FROM messages WHERE json_extract(refs,'$.reconnected')=? AND json_extract(refs,'$.task')=?",
            (key, tid),
        ).fetchall()
        assert [w["recipient_id"] for w in wakes] == [OPS]
    assert not tagged


def test_a_task_made_private_moves_its_card_to_a_fixer_who_reads_it_without_reading_tags(store, tagged):
    with store.transaction() as c:
        tid = make(c, "Send the quote", requester=ANA, owner=OPS)
        R.open(c, tid, "ops", R.login_key("r1", "codex"), "login", "Codex on Acme Mac", CARA, {"kind": "login"})
        assert [w["person"] for w in standing(c, tid)] == [CARA]
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (tid,))
        R.access_changed(c, tid)
        assert [w["person"] for w in standing(c, tid)] == [ANA]  # the company's owner, who asked for it
    assert not tagged


def test_a_subscriptions_card_goes_to_its_owner_only_when_they_read_the_task_and_reads_no_tags(store, tagged):
    plan = {"id": "plan", "owner_id": CARA, "name": "Team"}

    def card(c, tid):
        return R._subscription_card(
            c, store.settings, "ops", "claude", tid, plan, R.verify_key("r1", "claude", "", "plan"), ""
        )

    with store.transaction() as c:
        shared = make(c, "Send the quote", requester=ANA, owner=OPS)
        hidden = make(c, "Price the deal", requester=ANA, owner=OPS, private=True)
        assert card(c, shared)["person"] == CARA
        assert card(c, hidden)["person"] == ANA
        assert card(c, "gone") is None
    assert not tagged
