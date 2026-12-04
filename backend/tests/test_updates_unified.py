"""One update kind on one cadence: the migration that folds open daily/weekly requests into it, the slot rule that
decides who is due, the (bot, day) key a legacy row shares, the update turn's cleanup list, and what a request asks a
bot and a manager. Fixtures are made-up strings only."""

import sqlite3
from pathlib import Path

from backend import updates
from backend.store import H
from backend.tests.helpers.api import restrict
from backend.tests.helpers.bot_contact import bot

DAY = "2026-09-29"  # a Tuesday
MIGRATION = next(Path(updates.__file__).parent.joinpath("migrations").glob("*_update_unify_queue.sql"))


def test_the_migration_keeps_one_open_request_per_author_and_day_and_leaves_history_alone():
    db = sqlite3.connect(":memory:")
    db.executescript(
        "CREATE TABLE update_queue(id TEXT PRIMARY KEY, bot TEXT, kind TEXT, day TEXT, rank INTEGER, state TEXT, "
        "reason TEXT, done_at TEXT, UNIQUE(bot, kind, day));"
        "CREATE TABLE updates(id TEXT PRIMARY KEY, bot TEXT, kind TEXT, day TEXT, UNIQUE(bot, kind, day));"
    )
    db.executemany(
        "INSERT INTO update_queue(id,bot,kind,day,rank,state) VALUES(?,?,?,?,?,?)",
        [
            ("a", "ops", "daily", DAY, 2, "queued"),
            ("b", "ops", "weekly", DAY, 1, "sent"),
            ("c", "finance", "daily", DAY, 0, "queued"),
            ("d", "ops", "daily", "2026-09-28", 0, "posted"),
            ("e", "ops", "weekly", "2026-09-28", 0, "skipped"),
        ],
    )
    db.executemany(
        "INSERT INTO updates(id,bot,kind,day) VALUES(?,?,?,?)",
        [("u1", "ops", "daily", "2026-09-28"), ("u2", "ops", "weekly", "2026-09-28")],
    )
    db.executescript(MIGRATION.read_text())
    rows = {r[0]: r[1:] for r in db.execute("SELECT id, kind, state, reason FROM update_queue")}
    assert rows["b"] == ("update", "sent", None), "the lowest rank keeps the day"
    assert rows["a"][1:] == ("skipped", "merged into unified update") and rows["a"][0] == "daily"
    assert rows["c"] == ("update", "queued", None)
    assert rows["d"] == ("daily", "posted", None) and rows["e"] == ("weekly", "skipped", None), "history keeps its kind"
    assert db.execute("SELECT done_at FROM update_queue WHERE id='a'").fetchone()[0]
    assert db.execute("SELECT count(*) FROM updates").fetchone()[0] == 2, "posted updates are untouched"
    db.execute("INSERT INTO updates VALUES('u3','ops','update',?)", (DAY,))
    for table in ("updates", "update_queue"):
        try:
            db.execute(f"INSERT INTO {table}(id,bot,kind,day) VALUES('dup','ops','update',?)", (DAY,))
        except sqlite3.IntegrityError:
            continue
        raise AssertionError(f"{table}: a second update row for one author and day")


def test_a_slot_is_the_cadences_latest_day_counted_from_a_friday():
    assert updates.slot(DAY, 1) == DAY
    assert updates.slot(DAY, 7) == "2026-09-25", "the Friday before"
    assert updates.slot("2026-10-02", 7) == "2026-10-02", "a Friday is its own slot"


def asked(c, author, day, **row):
    fields = {"state": "skipped", "rank": 0, "tries": 0, "redo": 0, **row}
    c.execute(
        "INSERT INTO update_queue(id,bot,kind,day,rank,state,tries,redo,sent_at,reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            H.new_id(),
            author,
            fields.get("kind", updates.KIND),
            day,
            fields["rank"],
            fields["state"],
            fields["tries"],
            fields["redo"],
            fields.get("sent_at"),
            fields.get("reason"),
        ),
    )


def test_who_is_due_counts_what_was_asked_not_what_was_queued(api):
    with api.app.state.store.transaction() as c:
        updates.set_settings(c, "ops", every_days=7)
        assert updates.is_due(c, "ops", DAY), "never asked: due"
        asked(c, "ops", "2026-09-25", state="missed")  # queued on the slot, never sent (paused or busy)
        assert updates.last_asked(c, "ops") is None and updates.is_due(c, "ops", DAY), "the next day catches up"
        asked(c, "ops", "2026-09-26", state="missed", tries=1)
        assert updates.last_asked(c, "ops") == "2026-09-26" and not updates.is_due(c, "ops", DAY)
        assert updates.is_due(c, "ops", "2026-10-02"), "the next slot asks again"
        asked(c, "finance", "2026-09-28", kind="daily", reason=updates.LEGACY_ASKED_REASONS[0])
        assert updates.last_asked(c, "finance") == "2026-09-28", "the old zero-work skip was an ask"
        asked(c, "finance", DAY, redo=1, sent_at=H.now(), state="posted")
        assert updates.last_asked(c, "finance") == "2026-09-28", "a redo is not the cadence's ask"


def test_a_redo_asked_before_the_build_neither_stops_it_nor_gets_a_second_row(api):
    with api.app.state.store.transaction() as c:
        asked(c, "ops", DAY, state="queued", redo=1)
        built = updates.build_queue(c, DAY)
        assert built >= 1, "the day's queue is still built"
        rows = c.execute("SELECT kind, redo FROM update_queue WHERE bot='ops' AND day=?", (DAY,)).fetchall()
        assert [tuple(r) for r in rows] == [(updates.KIND, 1)], "ops keeps its redo row"
        assert updates.build_queue(c, DAY) == 0, "once a day"


def test_people_are_drafted_weekly_unless_set_and_keyed_by_their_person(api):
    with api.app.state.store.transaction() as c:
        assert updates.settings(c, "human:ana")["every_days"] == 7
        assert "human:ana" in updates.drafted_people(c)
        assert updates.build_queue(c, DAY, "assistant") >= 1
        assert c.execute("SELECT kind FROM update_queue WHERE bot='human:ana' AND day=?", (DAY,)).fetchone()[0] == (
            updates.KIND
        )


def test_a_post_on_a_legacy_day_updates_that_row_in_place(api):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO updates(id,bot,kind,day,headline,body,created_at,updated_at,slides) "
            "VALUES('legacy','ops','weekly',?,'x','- Old words',?,?,'{}')",
            (DAY, H.now(), H.now()),
        )
        posted = updates.post(c, "ops", "- New words", day=DAY)
        row = c.execute("SELECT id, kind, body, slides FROM updates WHERE bot='ops' AND day=?", (DAY,)).fetchall()
    assert posted["id"] == "legacy" and [tuple(r) for r in row] == [("legacy", "weekly", "- New words", None)]


def test_a_requeue_puts_a_legacy_request_back_in_place(api):
    with api.app.state.store.transaction() as c:
        asked(c, "ops", DAY, kind="daily", state="posted", redo=1)
        updates.requeue(c, "ops", DAY, 3, "redo")
        rows = c.execute("SELECT kind, state, rank, redo FROM update_queue WHERE bot='ops'").fetchall()
        assert [tuple(r) for r in rows] == [("daily", "queued", 3, 1)], "one request per author and day"
        updates.requeue(c, "finance", DAY, 4, None)
        assert c.execute("SELECT kind FROM update_queue WHERE bot='finance'").fetchone()[0] == updates.KIND


def task(c, title, **changes):
    made = H.task_create(c, "human:ana", title, "Synthetic body", "bot:ops", lint=False, private=False)
    if changes:
        sets = ",".join(f"{k}=?" for k in changes)
        c.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*changes.values(), made["id"]))
    return c.execute("SELECT * FROM tasks WHERE id=?", (made["id"],)).fetchone()


def ask_mark(c, task_id, at):
    c.execute(
        "INSERT INTO question_marks(id,message_id,conversation_id,room_id,task_id,bot_id,person_id,line,created_at) "
        "VALUES(?,?,?,?,?,'bot:ops','ana','Synthetic ask',?)",
        (H.new_id(), H.new_id(), H.new_id(), H.new_id(), task_id, at),
    )


def test_the_cleanup_list_is_own_stale_shared_work_and_old_asks_at_most_eight(api):
    old, since = H.shift(H.now(), days=-10), H.shift(H.now(), days=-1)
    with api.app.state.store.transaction() as c:
        stale = task(c, "Synthetic stale task", updated_at=old)
        snoozed = task(c, "Synthetic snoozed task", updated_at=old)
        c.execute(
            "INSERT INTO snoozes(id,task_id,by_id,created_at) VALUES(?,?,'bot:ops',?)",
            (H.new_id(), snoozed["id"], H.now()),
        )
        task(c, "Synthetic private task", updated_at=old, private=1)
        task(c, "Synthetic fresh task")
        asked_on = task(c, "Synthetic asked task")
        ask_mark(c, asked_on["id"], old)
        ask_mark(c, "", old)  # a ❓ in a chat: private chat text
        lines = updates.quiet_tasks(c, "ops", since)
        assert f"#{stale['number']} Synthetic stale task" in lines
        assert f"#{asked_on['number']} ❓ Synthetic asked task" in lines
        assert not any("snoozed" in x or "private" in x or "fresh" in x for x in lines), lines
        assert len(lines) == 2
        for n in range(10):
            task(c, f"Synthetic extra {n}", updated_at=old)
        assert len(updates.quiet_tasks(c, "ops", since)) == updates.CLEANUP_MAX


def test_the_request_lists_goal_ids_with_a_persons_colour_and_asks_for_signals(api):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO goals(id,title,owner_id,status,status_note,status_by_id,status_source,created_at,"
            "created_by_id,updated_at) VALUES('g_1','Synthetic goal','bot:ops','red','Synthetic note','human:ana',"
            "'person',?,'human:ana',?)",
            (H.now(), H.now()),
        )
        text = updates.request_text(c, "ops", DAY)
    assert "g_1 Synthetic goal [red, set by" in text and '"Synthetic note"' in text
    assert "--signal on_track|at_risk|off_track" in text
    assert "Never open a new ❓; if closing a task is refused, snooze it instead." in text
    assert "at most one open task" in text and "Do not start the work in this turn" in text


def test_a_manager_steers_from_counts_and_clipped_latest_updates_of_reports_it_may_read(api, monkeypatch):
    bot(api, "research", "Research")
    monkeypatch.setattr(
        updates,
        "direct_reports",
        lambda c, author, chart=None: [H.resolve_bot(c, "research")["id"], "finance"] if author == "ops" else [],
    )
    with api.app.state.store.transaction() as c:
        research = H.resolve_bot(c, "research")["id"]
        restrict(c, "finance", people=["ana"])
        assert updates.readable_reports(c, "ops") == [research], "a report it may not read stays out"
        updates.post(c, research, "- Synthetic older report", day="2026-09-28")
        updates.post(c, research, "- Synthetic " + "long " * 200, day=DAY)
        updates.post(c, "finance", "- Synthetic restricted report", day=DAY)
        c.execute(
            "INSERT INTO attempts(id,bot_id,created_at,state,writes,did_nothing) VALUES(?,?,?,'completed',0,1)",
            (H.new_id(), research, H.now()),
        )
        text = updates.request_text(c, "ops", DAY)
    assert "Synthetic older report" not in text, "the latest update per report only"
    assert "Synthetic restricted report" not in text
    body = text.split("Your team's latest updates:")[1].split("\n", 2)[1]
    assert len(body) <= updates.TEAM_BODY_CHARS + 1
    steer = [x for x in text.splitlines() if x.startswith("- Research —")]
    assert steer == ["- Research — no check-in — 1 runs / 1 no-change — 0 unlinked open tasks"]
    assert "$" not in text.split("Your reports (since your last update):")[1]
