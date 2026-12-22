"""GET /api/v2/live/brief works out Needs you once and reads its tasks, asks and messages together: what it answers is
what each entry read on its own gives, and more entries read no more one at a time."""

import re
from collections import Counter

from backend import live_routes as B
from backend import task_asks, waiting_on
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import as_member, get
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
ONE_ROW = re.compile(r"FROM (tasks|requirements|ok_grants|bots)( tasks)? WHERE (id|requirement_id) ?= ?'")


def budget(c, bot, n):
    """An OK bound to a budget raise, on the private task filed for it."""
    line = f"Raise the {bot} budget {n}?"
    subject = f"budget_raise:{bot}-{n}"
    return task_asks.ask_ok(c, "bot:" + bot, BEN, line, shows=[], subject=subject, content={"amount": 100 + n})


def seed(api, *numbers):
    """For each number, one of every kind of entry Ben gets, in the order the bots are named here."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id='cpo'")  # a stopped bot is given no task
        for n in numbers:
            budget(c, "assistant", n)  # filed as Tico's: it is from its asker
            budget(c, "ops", n)
            note = X.new_task(c, ANA, f"Launch note {n}", assignee="bot:finance")
            X.ok_ask(c, note["id"], "bot:finance", BEN, f"OK headline {n}?", shows=X.shown(c, bot="finance"))
            # Cara is asked and may not open it, so it is Ben's to share with her.
            price = X.new_task(c, ANA, f"Price {n}", assignee="bot:doc-updater")
            X.ok_ask(c, price["id"], "bot:doc-updater", CARA, "OK the price?")
            c.execute(
                "UPDATE tasks SET private=1, requester_id='bot:doc-updater', assignee_id=? WHERE id=?",
                (BEN, price["id"]),
            )
            X.new_task(c, ANA, f"Plan {n}", assignee="bot:cpo")
        # Ben's bot cannot run: one cause, however many tasks.
        c.execute("UPDATE bots SET state='quarantined' WHERE id='cpo'")
        c.execute("UPDATE bot_status SET state='quarantined' WHERE bot='cpo'")


def say(api):
    """Two messages Ben, no Admin here, reads around one that names a private task he may not."""
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        secret = H.task_create(c, ANA, "Private work", "Hidden", CARA, private=True, lint=False)
        H.say(c, "bot:ops", BEN, "The  deploy\nis out")
        hidden = H.say(c, "bot:ops", BEN, "About the private work")
        c.execute("UPDATE messages SET refs=json_set(refs,'$.task',?) WHERE id=?", (secret["id"], hidden["id"]))
        H.say(c, "bot:finance", BEN, "The books are closed")


def brief(api):
    return get(api, "live/brief", token="ben-test")


def one_by_one(c, entries):
    """`relevant` with every row read on its own, from no snapshot."""
    assert not c.in_transaction
    return sorted((row for entry in entries if (row := B._row(c, entry))), key=B._rank)


def test_the_brief_says_who_waits_on_the_person_what_was_said_and_what_is_stuck(api, monkeypatch):
    seed(api, 1, 2)
    say(api)
    asked, granted, needs, grant = [], Counter(), waiting_on.needs, task_asks.grant
    monkeypatch.setattr(waiting_on, "needs", lambda c, *a, **k: asked.append(a) or needs(c, *a, **k))
    monkeypatch.setattr(task_asks, "grant", lambda c, rid: granted.update([rid]) or grant(c, rid))
    found, statements = traced(api, lambda: brief(api))

    assert asked == [(BEN,)]
    assert len(granted) == 6 and set(granted.values()) == {1}, granted  # each OK's grant is asked for once
    assert not [sql for sql in statements if "task_tags" in sql]
    assert [(g["who"], g["name"], g["items"]) for g in found["lineup"]] == [
        ("bot:assistant", "assistant", 2),
        ("bot:ops", "ops", 2),
        ("bot:finance", "finance", 2),
        ("bot:doc-updater", "doc-updater", 2),
    ]
    assert [g["top"] for g in found["lineup"]][2:] == ["OK headline 1?", "Price 1"]
    assert [(m["from"], m["kind"], m["text"]) for m in found["said"]] == [
        ("finance", "say", "The books are closed"),
        ("ops", "say", "The deploy is out"),
    ]
    assert found["stuck"] == 1
    assert isinstance(found["alerts"], list)


def test_rows_are_the_same_read_together_or_on_their_own(api):
    seed(api, 1, 2)
    store = api.app.state.store
    with store.read_transaction() as c:
        entries = waiting_on.needs(c, BEN)
        together = B.relevant(c, BEN, entries=entries)
        assert B.relevant(c, BEN) == together
        # Cara reads the company's task alone: the OKs' tasks and the private one are not hers.
        assert [row["from"] for row in B.relevant(c, BEN, CARA, entries=entries)] == ["bot:finance"] * 2
        assert B.relevant(c, BEN, entries=[]) == []
    with store.read() as c:
        assert one_by_one(c, entries) == together
        assert B._row(c, {"kind": "paused"}) is None
        assert B._row(c, {**entries[0], "task_id": "gone"}) is None
        ask = next(entry for entry in entries if entry["kind"] == "ask")
        assert B._row(c, {**ask, "requirement_id": "gone"}) is None
    with store.read() as c:
        assert B.relevant(c, BEN) == together

    by = {}
    for row in together:
        by.setdefault(row["from"], []).append(row)
    assert {who: len(rows) for who, rows in by.items()} == dict.fromkeys(
        ("bot:assistant", "bot:ops", "bot:finance", "bot:doc-updater"), 2
    )
    assert all(row["preview_only"] and row["kind"] == "ok" for who in ("bot:assistant", "bot:ops") for row in by[who])
    for row in by["bot:finance"]:
        assert row["shows"] == row["source"] and row["shows"][0].startswith("page:") and "preview_only" not in row
    for row in by["bot:doc-updater"]:
        assert row["kind"] == "task" and row["body"] == "What to do and how to tell it is done."
        assert row["missing"] == ["Cara can't see this task"]


def test_more_entries_read_no_more_tasks_asks_or_bots_one_at_a_time(api):
    def reads():
        with api.app.state.store.read_transaction() as c:
            entries = waiting_on.needs(c, BEN)
        with api.app.state.store.read_transaction() as c:  # nothing Needs you read is kept: these are all its own
            statements = []
            c.set_trace_callback(statements.append)
            rows = B.relevant(c, BEN, entries=entries)
            c.set_trace_callback(None)
        return (
            len(rows),
            [sql for sql in statements if ONE_ROW.search(sql)],
            Counter(
                table for sql in statements for table in re.findall(r"FROM (tasks|requirements|ok_grants|bots)\b", sql)
            ),
        )

    seed(api, 1)
    few = reads()
    seed(api, 2, 3, 4)
    many = reads()
    assert (few[0], many[0]) == (4, 16)
    assert few[1] == many[1] == []
    assert few[2] == many[2], (few[2], many[2])
