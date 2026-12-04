"""One update kind on one cadence: the migration that folds open daily/weekly requests into it, the time to live that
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


def test_who_is_due_counts_from_the_last_post_or_request_sent_not_what_was_queued(api):
    hour_ago, two_hours_ago = H.shift(H.now(), hours=-1), H.shift(H.now(), hours=-2)
    with api.app.state.store.transaction() as c:
        updates.set_settings(c, "ops", 2)
        assert updates.is_due(c, "ops"), "never asked: due"
        asked(c, "ops", "2026-09-25", state="missed")  # queued, never sent (paused or busy)
        assert updates.is_due(c, "ops"), "a request never sent is no ask"
        asked(c, "ops", "2026-09-26", state="missed", sent_at=hour_ago)
        assert not updates.is_due(c, "ops"), "asked an hour ago and never answered: not asked again yet"
        c.execute("UPDATE update_queue SET sent_at=? WHERE bot='ops'", (two_hours_ago,))
        assert updates.is_due(c, "ops")
        updates.post(c, "ops", "- Synthetic words")
        assert not updates.is_due(c, "ops") and updates.is_due(c, "ops", H.shift(H.now(), hours=2, seconds=1))


def test_a_retry_or_a_redo_keeps_when_the_bot_was_asked(api):
    """A weekly bot asked late in the evening is not asked again the next morning: a retry or a redo clears the
    request's send, never when it was asked; an `asked_at` an older install wrote counts the same."""
    hour_ago = H.shift(H.now(), hours=-1)
    with api.app.state.store.transaction() as c:
        updates.set_settings(c, "ops", 168)
        asked(c, "ops", DAY, state="sent", sent_at=hour_ago)
        row = c.execute("SELECT * FROM update_queue WHERE bot='ops'").fetchone()
        updates._retry_or_miss(c, row, "its run ended without posting an update")
        assert c.execute("SELECT sent_at FROM update_queue WHERE bot='ops'").fetchone()[0] is None
        assert not updates.is_due(c, "ops"), "the retry keeps the ask"
        c.execute("UPDATE update_queue SET state='sent', sent_at=?, asked_at=NULL, tries=0", (hour_ago,))
        updates.redo(c, DAY, ["ops"])
        assert not updates.is_due(c, "ops"), "the redo keeps the ask"
        c.execute("UPDATE update_queue SET sent_at=NULL, asked_at=?", (hour_ago,))
        assert not updates.is_due(c, "ops"), "an older install's asked_at counts"
        c.execute("UPDATE update_queue SET asked_at=?", (H.shift(H.now(), hours=-169),))
        assert updates.is_due(c, "ops")


def test_a_redo_asked_before_the_build_neither_stops_it_nor_gets_a_second_row(api):
    with api.app.state.store.transaction() as c:
        asked(c, "ops", DAY, state="queued", redo=1)
        built = updates.build_queue(c, DAY)
        assert built >= 1, "the day's queue is still built"
        rows = c.execute("SELECT kind, redo FROM update_queue WHERE bot='ops' AND day=?", (DAY,)).fetchall()
        assert [tuple(r) for r in rows] == [(updates.KIND, 1)], "ops keeps its redo row"
        assert updates.build_queue(c, DAY) == 0, "once a day"


def test_the_queue_asks_bots_only_and_settles_a_persons_old_request(api):
    with api.app.state.store.transaction() as c:
        asked(c, "human:ana", updates.today(), state="queued")
        assert updates.build_queue(c, updates.today()) >= 1
        updates.dispatch(c, build=False)
        row = c.execute("SELECT state, reason FROM update_queue WHERE bot='human:ana'").fetchone()
        assert tuple(row) == ("skipped", "people write no updates")
        assert c.execute("SELECT count(*) FROM update_queue WHERE bot LIKE 'human:%'").fetchone()[0] == 1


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
    body = text.split("Your team's latest updates (each as of when it was posted):")[1].split("\n", 2)[1]
    assert len(body) <= updates.TEAM_BODY_CHARS + 1
    steer = [x for x in text.splitlines() if x.startswith("- Research —")]
    assert steer == ["- Research — no check-in — 1 runs / 1 no-change — 0 unlinked open tasks"]
    assert "$" not in text.split("Your reports (since your last update):")[1]


def test_the_migration_keeps_the_sent_request_over_a_lower_ranked_queued_one():
    db = sqlite3.connect(":memory:")
    db.executescript(
        "CREATE TABLE update_queue(id TEXT PRIMARY KEY, bot TEXT, kind TEXT, day TEXT, rank INTEGER, state TEXT, "
        "reason TEXT, done_at TEXT, UNIQUE(bot, kind, day));"
        "CREATE TABLE updates(id TEXT PRIMARY KEY, bot TEXT, kind TEXT, day TEXT, UNIQUE(bot, kind, day));"
    )
    db.executemany(
        "INSERT INTO update_queue(id,bot,kind,day,rank,state) VALUES(?,?,?,?,?,?)",
        [
            ("queued-first", "ops", "daily", DAY, 0, "queued"),
            ("sent-later", "ops", "weekly", DAY, 5, "sent"),
            ("sent-3", "finance", "daily", DAY, 3, "sent"),
            ("sent-1", "finance", "weekly", DAY, 1, "sent"),
        ],
    )
    db.executescript(MIGRATION.read_text())
    rows = {r[0]: r[1:] for r in db.execute("SELECT id, kind, state FROM update_queue")}
    assert rows["sent-later"] == ("update", "sent"), "the request out keeps the day: its job settles against it"
    assert rows["queued-first"] == ("daily", "skipped")
    assert rows["sent-1"] == ("update", "sent") and rows["sent-3"] == ("daily", "skipped"), "two out: the lower rank"


def test_an_earlier_post_that_day_does_not_settle_a_request_still_out(api):
    day = updates.today()
    earlier = H.shift(H.now(), minutes=-30)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO updates(id,bot,kind,day,headline,body,created_at,updated_at) "
            "VALUES('legacy','ops','daily',?,'x','- Synthetic earlier words',?,?)",
            (day, earlier, earlier),
        )
        asked(c, "ops", day, state="sent", sent_at=H.now())
        row = c.execute("SELECT * FROM update_queue WHERE bot='ops' AND day=?", (day,)).fetchone()
        assert updates.settle_sent(c, row) is True, "still going: its run and receipts are waited for"
        assert c.execute("SELECT state FROM update_queue WHERE id=?", (row["id"],)).fetchone()[0] == "sent"
        updates.post(c, "ops", "- Synthetic new words", day=day)
        assert updates.settle_sent(c, row) is False
        assert c.execute("SELECT state FROM update_queue WHERE id=?", (row["id"],)).fetchone()[0] == "posted"


def test_a_scheduled_request_on_a_day_already_posted_is_not_sent(api):
    day = updates.today()
    with api.app.state.store.transaction() as c:
        updates.post(c, "ops", "- Synthetic words", day=day)
        asked(c, "ops", day, state="queued")
        updates.dispatch(c, build=False)
        row = c.execute(
            "SELECT state, message_id, reason FROM update_queue WHERE bot='ops' AND day=?", (day,)
        ).fetchone()
    assert (row["state"], row["message_id"]) == ("posted", None), "asked already: no second request"
    assert row["reason"] == updates.ALREADY_POSTED


def test_a_historical_redo_reads_nothing_posted_or_run_after_its_day(api, monkeypatch):
    bot(api, "research", "Research")
    monkeypatch.setattr(
        updates,
        "direct_reports",
        lambda c, author, chart=None: [H.resolve_bot(c, "research")["id"]] if author == "ops" else [],
    )
    then, later = "2026-09-29T18:00:00.000000Z", H.now()
    with api.app.state.store.transaction() as c:
        research = H.resolve_bot(c, "research")["id"]
        updates.post(c, research, "- Synthetic report then", day="2026-09-28")
        c.execute("UPDATE updates SET created_at=?, updated_at=? WHERE bot=?", (then, then, research))
        updates.post(c, research, "- Synthetic report later", day=updates.today())
        for at in (then, later):
            c.execute(
                "INSERT INTO attempts(id,bot_id,created_at,state,writes,did_nothing) VALUES(?,?,?,'completed',0,1)",
                (H.new_id(), research, at),
            )
        c.execute(
            "INSERT INTO goals(id,title,owner_id,created_at,created_by_id,updated_at) "
            "VALUES('g_r','Synthetic goal',?,?,'human:ana',?)",
            (H.bot_actor(research), then, then),
        )
        for at, signal in ((then, "at_risk"), (later, "on_track")):
            c.execute(
                "INSERT INTO goal_checkins(id,goal_id,created_at,author,sender_id,body,signal) "
                "VALUES(?,'g_r',?,?,?,'Synthetic check-in',?)",
                (H.new_id(), at, H.bot_actor(research), H.bot_actor(research), signal),
            )
        text = updates.request_text(c, "ops", DAY, redo=True)
        asked(c, "ops", DAY, state="sent", redo=1, sent_at=H.now())
        posted = updates.post(c, "ops", "- Synthetic redo", day=DAY)
        then_id = c.execute("SELECT id FROM updates WHERE bot=? AND day='2026-09-28'", (research,)).fetchone()[0]
    assert "Synthetic report then" in text and "Synthetic report later" not in text
    assert "- Research — at risk (2026-09-29) — 1 runs / 1 no-change" in text
    assert posted["inputs"] == [{"id": then_id, "author": research}], "its links stop at the day's end too"


def test_a_redo_of_a_past_day_is_asked_like_any_request_and_leaves_a_fresh_bot_fresh(api):
    friday = "2026-09-25"
    with api.app.state.store.transaction() as c:
        updates.set_settings(c, "ops", 168)
        asked(c, "ops", friday, state="posted", sent_at=H.now())
        updates.post(c, "ops", "- Synthetic words")
        updates.redo(c, friday, ["ops"])
        row = c.execute("SELECT redo, sent_at, state FROM update_queue WHERE bot='ops' AND day=?", (friday,)).fetchone()
        assert tuple(row) == (1, None, "queued"), "the redo is asked like any request"
        assert not updates.is_due(c, "ops"), "its latest update is still fresh"


def test_a_snoozed_tasks_old_ask_stays_out_of_the_cleanup_list(api):
    old = H.shift(H.now(), days=-10)
    with api.app.state.store.transaction() as c:
        snoozed = task(c, "Synthetic snoozed ask")
        ask_mark(c, snoozed["id"], old)
        c.execute(
            "INSERT INTO snoozes(id,task_id,by_id,created_at) VALUES(?,?,'bot:ops',?)",
            (H.new_id(), snoozed["id"], H.now()),
        )
        assert updates.quiet_tasks(c, "ops", H.now()) == []


def test_a_retry_asks_only_for_the_post_and_never_the_cleanup_again(api):
    day = updates.today()
    with api.app.state.store.transaction() as c:
        task(c, "Synthetic stale task", updated_at=H.shift(H.now(), days=-10))
        asked(c, "ops", day, state="queued", tries=1)
        row = c.execute("SELECT * FROM update_queue WHERE bot='ops' AND day=?", (day,)).fetchone()
        body = updates.send_request(c, row)["body"]
    for repeated in ("Clean up", "tico_goal_checkin", "file at most one task", "Learnings for", "Steer from"):
        assert repeated not in body, repeated
    assert "tico_update_create" in body and "Open:\n- Synthetic stale task" in body, "the facts to write from stay"
    assert body.startswith(updates.RETRY_LEAD.format(day=day))


def test_a_legacy_double_post_day_reads_the_row_written_last_everywhere(api):
    from backend import automation_actions

    day = updates.today()
    older, newer = H.shift(H.now(), minutes=-20), H.shift(H.now(), minutes=-10)
    with api.app.state.store.transaction() as c:
        for uid, kind, body, at in (
            ("d1", "daily", "- Synthetic daily", older),
            ("w1", "weekly", "- Synthetic weekly", newer),
        ):
            c.execute(
                "INSERT INTO updates(id,bot,kind,day,headline,body,created_at,updated_at) VALUES(?,'ops',?,?,'x',?,?,?)",
                (uid, kind, day, body, at, at),
            )
        assert "Synthetic weekly" in automation_actions._pointer(c, "ops", "Synthetic briefing")
        assert "What you posted then:\n- Synthetic weekly" in updates.request_text(c, "ops", day, redo=True)
        assert updates.post(c, "ops", "- Synthetic new words", day=day)["id"] == "w1"
        assert updates.day_update(c, "ops", day, "id")["id"] == "w1"
        asked(c, "ops", day, kind="daily", state="skipped", rank=0)
        asked(c, "ops", day, kind="weekly", state="queued", rank=5)
        updates.requeue(c, "ops", day, 9, "again")
        rows = {r["kind"]: (r["state"], r["rank"]) for r in c.execute("SELECT * FROM update_queue WHERE bot='ops'")}
    assert rows == {"daily": ("skipped", 0), "weekly": ("queued", 9)}, "the open request is the one asked again"


def test_a_requests_window_starts_at_the_latest_post_but_never_past_the_cadence(api):
    recent_at, old_at = H.shift(H.now(), hours=-3), H.shift(H.now(), days=-30)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO updates(id,bot,kind,day,headline,body,created_at,updated_at) "
            "VALUES('u-new','ops','update','2026-09-28','x','- New',?,?)",
            (recent_at, recent_at),
        )
        assert updates.window(c, "ops", every_hours=24) == recent_at
        c.execute("UPDATE updates SET created_at=?, updated_at=? WHERE id='u-new'", (old_at, old_at))
        floor = updates.window(c, "ops", every_hours=24)
        assert old_at < floor <= H.now() and floor >= H.shift(H.now(), hours=-24, seconds=-5)
