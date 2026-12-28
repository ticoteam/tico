"""A person's Inbox marks (backend/inbox_marks.py) and the migration that made them the one store of Needs-you snoozes.

Guards: every `ask_snoozes` row moves to `inbox_marks` under the ref the Inbox and Needs you both read, with its version,
and the old table goes (no second store to drift from); the table refuses a row whose state and its fields disagree;
the garbage collection removes only rows that hold nothing now and never a pin or a current Done on a thread that
still mentions the person. A snooze of an ask (#3769), made with PUT /api/v2/inbox/marks: it leaves that person's list
and count until its time and stays in everyone else's; the task and its bot are untouched; it comes back at the time,
or when the ask is asked again; only a person the ask waits on snoozes it, for themselves, at most a year on. Fictional
people only."""

import importlib
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from backend import events
from backend import inbox_marks as M
from backend import task_engine as E
from backend import task_pages as P
from backend import threads
from backend import waiting_on as W
from backend.auth import Identity
from backend.blobs import Blobs
from backend.store import H, Problem
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.page_requirement import _page, _pipeline, _say, _task
from backend.tests.helpers.thread_seed import members_thread

MIGRATION = importlib.import_module("backend.migrations.20261205234103_inbox_marks")
ASK_SNOOZES = """
CREATE TABLE ask_snoozes (
  id INTEGER PRIMARY KEY, person_id TEXT NOT NULL, visit_id TEXT NOT NULL, requirement_id TEXT NOT NULL,
  task_id TEXT NOT NULL, asked_at TEXT NOT NULL, ask_version TEXT NOT NULL, snoozed_until TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)
"""
NOW = "2026-12-05T00:00:00.000000Z"
LATER = "2026-12-06T00:00:00.000000Z"


def test_the_migration_moves_every_snooze_under_the_inboxs_ref_and_drops_the_old_table():
    conn = sqlite3.connect(":memory:")
    conn.execute(ASK_SNOOZES)
    rows = [
        ("human:ben", "v1", "r1", "t1", NOW, "hash-1"),  # an ask on a task
        ("human:ben", "qmark", "mark-1", "t1", NOW, ""),  # a bot's ❓
        ("human:ana", "goal", "proposal:p1", "", NOW, NOW),  # a goal's decision
        ("human:ana", "tico_ok", "card-1", "", NOW, "card-1"),  # a Confirm card
    ]
    conn.executemany(
        "INSERT INTO ask_snoozes (person_id, visit_id, requirement_id, task_id, asked_at, ask_version, snoozed_until, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [(*r, LATER, NOW, NOW) for r in rows],
    )
    MIGRATION.up(conn)
    moved = conn.execute(
        "SELECT person_id, item_ref, state, until, at_version, state_at, pinned, by FROM inbox_marks ORDER BY item_ref"
    ).fetchall()
    # state_at is when it was snoozed (the old row's updated_at): Needs you's early wake reads it
    assert moved == [
        ("human:ben", "ask:v1:r1", "snoozed", LATER, f"{NOW}|hash-1", NOW, 0, "human:ben"),
        ("human:ana", "goal:proposal:p1", "snoozed", LATER, f"{NOW}|{NOW}", NOW, 0, "human:ana"),
        ("human:ben", "qmark:mark-1", "snoozed", LATER, f"{NOW}|", NOW, 0, "human:ben"),
        ("human:ana", "tico_ok:card-1", "snoozed", LATER, f"{NOW}|card-1", NOW, 0, "human:ana"),
    ]
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='ask_snoozes'").fetchone() is None
    MIGRATION.up(conn)
    assert conn.execute("SELECT count(*) FROM inbox_marks").fetchone()[0] == 4, "a second run changes nothing"


def test_the_table_refuses_a_state_without_its_fields():
    conn = sqlite3.connect(":memory:")
    MIGRATION.up(conn)
    insert = (
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, by, created_at, "
        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
    )
    for bad in (
        ("snoozed", None, "v", NOW),
        ("done", LATER, "v", NOW),
        ("done", None, None, NOW),
        (None, None, "v", None),
        ("x", None, "v", NOW),
        ("done", None, "v", None),  # a state with no time it was set
        (None, None, None, NOW),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("id-" + str(bad), "human:ben", "thread:t", *bad, 0, "human:ben", NOW, NOW))
    conn.execute(
        insert, ("ok", "human:ben", "thread:t", None, None, None, None, 1, "human:ben", NOW, NOW)
    )  # a pin alone


def _mark(c, ref, state=None, until=None, version=None, pinned=0, person="human:ben"):
    c.execute(
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, by, created_at, "
        "updated_at) VALUES (lower(hex(randomblob(16))),?,?,?,?,?,?,?,?,?,?)",
        (person, ref, state, until, version, H.now() if state else None, pinned, person, H.now(), H.now()),
    )


def test_collect_removes_only_what_holds_nothing_and_never_a_pin_or_a_current_done(api):
    current = members_thread(api, members=("human:ben",), title="Current")
    moved = members_thread(api, members=("human:ben",), title="Moved")
    closed = members_thread(api, members=("human:ben",), title="Closed")
    with api.app.state.store.transaction() as c:
        for tid in (current, moved, closed):
            threads.post(c, "human:cara", tid, "@ben the lease?")
    with api.app.state.store.transaction() as c:
        found = c.execute("SELECT id FROM conversations WHERE id IN (?,?,?)", (current, moved, closed)).fetchall()
        assert len(found) == 3
        from backend import inbox_threads

        now_at = inbox_threads.versions(c, [current, moved, closed])
        _mark(c, "thread:" + current, "done", None, now_at[current])
        _mark(c, "thread:" + moved, "done", None, now_at[moved])
        _mark(c, "thread:" + closed, "done", None, now_at[closed])
        _mark(c, "ask:v:old", "snoozed", H.shift(H.now(), minutes=-1), "a|b")  # its time came
        _mark(c, "ask:v:pinned", "snoozed", H.shift(H.now(), minutes=-1), "a|b", pinned=1)
        _mark(c, "ask:v:later", "snoozed", H.shift(H.now(), days=1), "a|b")
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", moved, "And the deposit?")  # a new version: the Done holds nothing now
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.shift(H.now(), days=-31), closed))
    with api.app.state.store.transaction() as c:
        gone = M.collect(c, "human:ben")
        kept = sorted(r[0] for r in c.execute("SELECT item_ref FROM inbox_marks"))
    assert gone == 3
    assert kept == ["ask:v:later", "ask:v:pinned", "thread:" + current]


ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"


def at(**shift):
    return (datetime.now(timezone.utc) + timedelta(**shift)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def ask_ben(api, line="OK the launch note?"):
    """Ana asks Ben for an OK on a task of hers; (task, the ask's Needs-you id in Ben's list)."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, "Write the launch note", "Due Friday.", ANA, lint=False)
        asked = H.task_ask(c, ANA, task["id"], BEN, line, kind="ok", seen_version=H.task(c, task["id"])["version"])
    return task, needs_id(api, asked["requirement_id"])


def needs_id(api, requirement_id, token="ben-test"):
    items = get(api, "needs-you", token=token)["items"]
    return next(i["id"] for i in items if i.get("requirement_id") == requirement_id)


def ids(api, token):
    return [i["id"] for i in get(api, "needs-you", token=token)["items"]]


def count(api, token):
    return get(api, "needs-you?count=true", token=token)["count"]


def snoozed(api, token="ben-test"):
    """The Inbox's snoozed section: (item ref, until) of each."""
    items = get(api, "inbox?section=snoozed", token=token)["items"]
    return [(i["item_ref"], i.get("until")) for i in items]


def version_of(api, ref, token):
    """The item's version as the person's Inbox shows it, in any section; "" when it is not theirs."""
    for section in ("main", "hidden", "snoozed"):
        for item in get(api, f"inbox?lane=tasks&section={section}", token=token)["items"]:
            if item["item_ref"] == ref:
                return item["item_version"]
    return ""


def snooze(api, item, until, token="ben-test", expected=200):
    """The person's snooze of a Needs-you ask, as the Inbox makes it: on the version they saw."""
    ref = M.ref_of(item)
    body = {"item_ref": ref, "state": "snoozed", "until": until, "expected_version": version_of(api, ref, token)}
    return put(api, "inbox/marks", body, token=token, expected=expected)


def unsnooze(api, item, token="ben-test"):
    return put(api, "inbox/marks", {"item_ref": M.ref_of(item), "clear_state": True}, token=token)


def test_a_snoozed_ask_leaves_only_that_persons_list_and_count_and_undo_brings_it_back(api):
    task, item = ask_ben(api)
    with api.app.state.store.transaction() as c:
        H.task_create(c, BEN, "Book the venue", "", BEN, lint=False)  # Ana has nothing of Ben's: her list is her own
    ana_before, ben_before = (ids(api, "ana-test"), count(api, "ana-test")), count(api, "ben-test")
    until = at(hours=1)
    done = snooze(api, item, until)
    assert (done["state"], done["until"]) == ("snoozed", until)
    assert item not in ids(api, "ben-test") and count(api, "ben-test") == ben_before - 1
    assert (ids(api, "ana-test"), count(api, "ana-test")) == ana_before, "nobody else's list moves"
    read = get(api, "needs-you", token="ben-test")
    assert read["snoozed_until"] == until, "the page reads the list again when it comes back"
    held = get(api, f"needs-you?version={read['version']}", token="ben-test")
    assert held["unchanged"] and held["snoozed_until"] == until, "a list it still holds says when to read again too"
    assert [ref for ref, _ in snoozed(api)] == [M.ref_of(item)]
    assert snoozed(api, "ana-test") == [], "nobody reads another person's snoozes"
    # Still Ben's to answer, on the task as everyone reads it.
    with api.app.state.store.read() as c:
        waits = W.of(c, E.task(c, task["id"]))
        assert [(w.state, w.who) for w in waits if w.ask] == [(W.PERSON, BEN)]
    unsnooze(api, item)
    assert item in ids(api, "ben-test") and count(api, "ben-test") == ben_before
    assert get(api, "needs-you", token="ben-test")["snoozed_until"] is None


def test_a_snooze_is_stored_at_the_ask_it_hides_and_refused_to_anyone_it_does_not_wait_on(api):
    _task, item = ask_ben(api)
    with api.app.state.store.read_transaction() as c:
        listed = M._needs(c, api.app.state.auth, Identity(BEN, "human"), count_only=True, snoozed="keep")
    whole = next(i for i in listed if i["id"] == item)
    snooze(api, item, at(hours=1))
    with api.app.state.store.read() as c:
        stored = c.execute(
            "SELECT item_ref, at_version, state, by FROM inbox_marks WHERE person_id=?", (BEN,)
        ).fetchone()
    assert stored["item_ref"] == "ask:" + item and (stored["state"], stored["by"]) == ("snoozed", BEN)
    assert stored["at_version"].partition("|")[0] == whole["since"]
    for token in ("ana-test", "cara-test"):  # the one who asked, and someone it does not wait on
        snooze(api, item, at(hours=1), token=token, expected=404)
    snooze(api, "nope:nothing", at(hours=1), expected=404)
    put(api, "inbox/marks", {"item_ref": M.ref_of(item), "clear_state": True}, token="cara-test", expected=404)
    assert item not in ids(api, "ben-test"), "nobody changes another person's snooze"
    with api.app.state.store.read() as c:
        assert [r[0] for r in c.execute("SELECT person_id FROM inbox_marks")] == [BEN]


def test_the_task_and_its_bot_are_untouched(api):
    """The snooze is the person's: no task snooze, no new task version, no task change for anyone, no wake; the only
    change is a `needs` row for that person."""
    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        task = H.task_create(c, ANA, "Write the launch note", "", "bot:builder", lint=False)
        asked = H.task_ask(
            c, "bot:builder", task["id"], BEN, "OK the headline?", kind="ok", shows=X.shown(c),
            seen_version=task["version"],
        )  # fmt: skip
        before = E.task(c, task["id"])
        mark = events.mark(c)
    snooze(api, needs_id(api, asked["requirement_id"]), at(days=1))
    with api.app.state.store.read() as c:
        after = E.task(c, task["id"])
        assert after["version"] == before["version"] and not after.get("snooze")
        assert c.execute("SELECT count(*) FROM snoozes WHERE task_id=?", (task["id"],)).fetchone()[0] == 0
        changes = [tuple(r) for r in c.execute("SELECT topic, subject_id FROM changes WHERE seq > ?", (mark,))]
        assert ("tasks", task["id"]) not in changes and {s for t, s in changes if t == "needs"} == {BEN}
        assert [(w.state, w.who) for w in W.of(c, after) if w.ask] == [(W.PERSON, BEN)]


def test_it_comes_back_at_its_time_with_nothing_run(api):
    _, item = ask_ben(api)
    snooze(api, item, at(minutes=5))
    assert item not in ids(api, "ben-test")
    with api.app.state.store.transaction() as c:  # five minutes on
        c.execute("UPDATE inbox_marks SET until=?", (at(seconds=-1),))
    assert item in ids(api, "ben-test")
    assert snoozed(api) == []


def test_count_and_list_report_the_next_expiry_in_server_time(api, monkeypatch):
    # the web app times its next read from these (never its own clock), the list's alone while the list is open
    _, item = ask_ben(api)
    snooze(api, item, at(hours=1))
    now = at()
    until = H.shift(now, seconds=60)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE inbox_marks SET until=?", (until,))
    monkeypatch.setattr(H, "now", lambda: now)
    read = get(api, "needs-you?count=true", token="ben-test")
    assert read["snooze_refresh_in_ms"] == 60_000
    assert get(api, "needs-you?limit=50", token="ben-test")["snooze_refresh_in_ms"] == 60_000
    assert get(api, "needs-you?count=true", token="ana-test")["snooze_refresh_in_ms"] is None
    monkeypatch.setattr(H, "now", lambda: until)
    after = get(api, "needs-you?count=true", token="ben-test")
    assert after["snooze_refresh_in_ms"] is None and after["flow_count"] == read["flow_count"] + 1


def test_given_to_someone_else_the_ask_is_in_their_list(api):
    """The snooze is Ben's alone: given to Cara, the ask is hers to answer at once."""
    task, item = ask_ben(api)
    snooze(api, item, at(days=7))
    with api.app.state.store.transaction() as c:
        H.task_give(c, BEN, task["id"], item.partition(":")[2], CARA, H.task(c, task["id"])["version"])
    assert item in ids(api, "cara-test")


def test_until_is_to_come_and_at_most_a_year_on(api):
    _, item = ask_ben(api)
    for until, said in ((at(minutes=-1), "to come"), (at(days=400), "a year"), ("soon-ish!!", "ISO-8601")):
        refused = snooze(api, item, until, expected=422)
        assert said in str(refused), refused
    snooze(api, item, at(days=365))


def test_a_bot_or_anyone_acting_for_the_person_but_their_assistant_is_refused():
    me = Identity(BEN, "human", "ben@acme.example")
    assert M.person(me) == BEN
    assert M.person(replace(me, via_token=True)) == BEN, "their own API token"
    assert M.person(replace(me, via="assistant", via_token=True, task_actor="bot:assistant")) == BEN
    for who in (
        Identity("bot:builder", "bot"),
        replace(me, via="botops", task_actor="bot:botops"),
        replace(me, via="page_chat"),
        replace(me, task_actor="bot:builder"),
        replace(me, view="view-1"),
        Identity("human:tico-support", "human", support="app"),
    ):
        with pytest.raises(Problem) as refused:
            M.person(who)
        assert refused.value.status == 403, who


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    return company


def snooze_row(c, person, item, until):
    """`person`'s snooze of a waiting_on.needs ask, as PUT /api/v2/inbox/marks stores it."""
    version = f"{item['since']}|{M._version(c, item)}"
    M._write(c, person, M.ref_of(W.ask_id(item)), person, state="snoozed", until=until, version=version)


def at_of(c):
    return c.execute("SELECT until FROM inbox_marks").fetchone()[0]


def test_a_new_version_of_the_page_is_not_hidden(store):
    """A snooze holds only while the ask is the one snoozed: the bot's next version is asked again, and back."""
    with store.transaction() as c:
        for slug in ("writer", "manager"):
            X.bot(c, slug)
        _pipeline(c, person=ANA)
        row = _task(c)
        fid, _ = _page(c, store)
        made = P.attach(
            c, row["id"], "Spec page", "page:" + fid, "bot:writer", seen_version=E.task(c, row["id"])["version"]
        )
        _say(c, made, "met")
        (item,) = [i for i in W.needs(c, ANA) if i["kind"] == "ask"]
        _visit_id, requirement_id = W.ask_id(item).split(":")
        snooze_row(c, ANA, item, at(days=7))
        assert [i for i in W.needs(c, ANA) if i["kind"] == "ask"] == []
        assert [i["snoozed_until"] for i in W.needs(c, ANA, "only")] == [at_of(c)]
        assert W.needs_by_person(c).get(ANA, []) == W.needs(c, ANA), "every person's pass agrees"
        _page(c, store, "<p>v2</p>", fid=fid)
        second = P.attach(
            c, row["id"], "Spec page", "page:" + fid, "bot:writer", seen_version=E.task(c, row["id"])["version"]
        )
        _say(c, second, "met")
        assert [i["requirement_id"] for i in W.needs(c, ANA) if i["kind"] == "ask"] == [requirement_id]
        assert W.needs(c, ANA, "only") == []


def test_never_stuck_counts_a_snoozed_ask_as_listed(store):
    """Rule 3 (each person's turn shows in their Needs you) holds while the person snoozed the ask."""
    from backend import never_stuck

    with store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, manager=None)
        task = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
        E.add_requirement(
            c, task["id"], "bot:builder", "ok", BEN, "OK the headline", shows=X.shown(c), seen_version=task["version"]
        )
        (item,) = [i for i in W.needs(c, BEN) if i["kind"] == "ask"]
        snooze_row(c, BEN, item, at(days=1))
        assert W.needs(c, BEN) == []
        # never_stuck only checks: rule 3 expects the person's Needs you to list each of their waits once, and leaves
        # out the asks they snoozed. The ask is still Ben's turn, the bot's own waits are checked as before, and no
        # rule breaks, so nothing is retried, woken or held over it.
        assert [(w.state, w.who) for w in W.of(c, E.task(c, task["id"])) if w.ask] == [(W.PERSON, BEN)]
        assert [b for b in never_stuck.rules_hold(c) if task["id"] in b] == []
        c.execute("DELETE FROM inbox_marks")
        assert [b for b in never_stuck.rules_hold(c) if task["id"] in b] == [], "the same with the snooze gone"


def test_deleting_the_task_deletes_its_snoozes(api):
    from backend import task_delete

    task, item = ask_ben(api)
    snooze(api, item, at(days=1))
    with api.app.state.store.transaction() as c:
        task_delete.delete_tasks(c, [task["id"]], apply=True, actor=ANA)
        assert c.execute("SELECT count(*) FROM inbox_marks WHERE item_ref=?", ("ask:" + item,)).fetchone()[0] == 0
    assert snoozed(api) == []


def test_a_new_version_of_a_page_the_ask_shows_unpinned_ends_the_snooze(api):
    """An ask that shows `page:<id>` (no version) shows whatever version the page has: once there is a new one, it
    asks something else, and it is back."""
    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "writer")
        task = H.task_create(c, ANA, "Write the price page", "", ANA, lint=False)
        fid, _ = _page(c, store, "<h1>Approve 10 dollars</h1>")
        c.execute("UPDATE bot_files SET scope=?, task_id=? WHERE id=?", ("task:" + task["id"], task["id"], fid))
        asked = H.task_ask(
            c, ANA, task["id"], BEN, "OK the price page?", kind="ok", shows=[f"page:{fid}"],
            seen_version=H.task(c, task["id"])["version"],
        )  # fmt: skip
    item = needs_id(api, asked["requirement_id"])
    snooze(api, item, at(days=7))
    assert item not in ids(api, "ben-test")
    with store.transaction() as c:
        _page(c, store, "<h1>Approve 100000 dollars</h1>", fid=fid)
    assert item in ids(api, "ben-test"), "the page it shows is not the one snoozed"
    assert snoozed(api) == [], "nothing listed comes back"


def test_an_ok_whose_words_change_ends_the_snooze(api):
    """A stage's OK whose words change in the pipeline's settings (same requirement, same visit) asks something
    else: it is back."""
    from backend import pipeline_settings as PS

    with api.app.state.store.transaction() as c:
        stage = {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "line": "Approve 10 dollars?", "person": BEN, "who_oks": "people_only"}]}  # fmt: skip
        X.pipeline(c, "approval", "Approval", (stage,), manager=ANA)
        task = X.new_task(c, ANA, "Budget", "approval", assignee=ANA)
    put(api, "inbox/sources", {"modes": {"pipeline:approval": "all"}}, token="ben-test")
    item = next(i["id"] for i in get(api, "needs-you", token="ben-test")["items"] if i.get("task_id") == task["id"])
    snooze(api, item, at(days=7))
    assert item not in ids(api, "ben-test")
    with api.app.state.store.transaction() as c:
        config = PS.read(c, "approval")
        config["stages"][0]["requirements"][0]["line"] = "Approve 100000 dollars?"
        PS.save(c, ANA, config, seen_version=config["settings_version"])
    assert item in ids(api, "ben-test"), "new words are a new ask, not hidden"
    # Snoozed again, the same words keep it out; it is the new words that end it, not the save.
    snooze(api, item, at(days=7))
    with api.app.state.store.transaction() as c:
        config = PS.read(c, "approval")
        PS.save(c, ANA, config, seen_version=config["settings_version"])
    assert item not in ids(api, "ben-test")


def test_a_snooze_ends_when_the_bot_that_asked_writes_on_the_task(api):
    """A person who snoozes a bot's OK and writes in the task's chat leaves it with the bot: it is the bot's turn to
    read what they wrote. Their own words leave it snoozed; the asking bot's next message on the task brings it back."""
    with api.app.state.store.transaction() as c:
        X.bot(c, "writer")
        task = H.task_create(c, "bot:writer", "Draft the launch note", "Due Friday.", "bot:writer", lint=False)
        asked = X.ok_ask(c, task["id"], "bot:writer", BEN, "OK Friday as the launch date?")
    item = needs_id(api, asked["requirement_id"])
    snooze(api, item, at(days=7))
    post(api, f"tasks/{task['id']}/comments", {"text": "Fine, unless the venue moves."}, token="ben-test")
    assert item not in ids(api, "ben-test"), "the person's reply leaves it with the bot"
    with api.app.state.store.transaction() as c:
        H.task_comment(c, "bot:writer", task["id"], "Thanks. Is Friday the 14th or the 21st?")
    assert item in ids(api, "ben-test"), "the bot wrote back: the ask is in the person's Flow again"


def test_pinning_an_ask_whose_snooze_ended_early_keeps_it_awake(api):
    """The early end reads when the snooze was set, never when the row last changed: a pin made after the bot wrote back
    leaves the ask in Needs you, where a pin that moved the snooze's time would hide it again."""
    with api.app.state.store.transaction() as c:
        X.bot(c, "writer")
        task = H.task_create(c, "bot:writer", "Draft the launch note", "Due Friday.", "bot:writer", lint=False)
        asked = X.ok_ask(c, task["id"], "bot:writer", BEN, "OK Friday as the launch date?")
    item = needs_id(api, asked["requirement_id"])
    snooze(api, item, at(days=7))
    assert item not in ids(api, "ben-test")
    with api.app.state.store.transaction() as c:
        H.task_comment(c, "bot:writer", task["id"], "Is Friday the 14th or the 21st?")
    assert item in ids(api, "ben-test"), "the bot wrote back: awake"
    put(api, "inbox/marks", {"item_ref": M.ref_of(item), "pinned": True}, token="ben-test")
    assert item in ids(api, "ben-test"), "the pin leaves the snooze ended"
    with api.app.state.store.read() as c:
        row = c.execute("SELECT pinned, state FROM inbox_marks WHERE item_ref=?", (M.ref_of(item),)).fetchone()
    assert tuple(row) == (1, "snoozed")
