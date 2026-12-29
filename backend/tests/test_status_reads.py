"""The status page's task reads keep to what each reader may read: finished tasks are skipped, a private focus and
its messages stay checked, a bot's open asks count only on tasks the reader may read, and a status naming its task
counts without reading its finished private tasks."""

from backend import task_engine as E
from backend import task_privacy as privacy
from backend.events import status_line
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import assign, claim, post, ready, runner  # noqa: F401
from backend.tests.helpers.run_failures import setup
from backend.tests.helpers.status_reads import busy


def finish_private(store, slug):
    """Closes the private task `slug` owns and the private one it asked a person for; returns their ids."""
    with store.transaction() as c:
        ids = {
            row[0]
            for row in c.execute(
                "SELECT id FROM tasks WHERE private=1 AND ? IN (owner_id,requester_id)", ("bot:" + slug,)
            )
        }
        assert {
            row[0]
            for row in c.execute(
                f"SELECT owner_id='bot:{slug}' FROM tasks WHERE id IN ({','.join('?' * len(ids))})", tuple(ids)
            )
        } == {0, 1}
        for tid, owner in c.execute(
            f"SELECT id, owner_id FROM tasks WHERE id IN ({','.join('?' * len(ids))})", tuple(ids)
        ).fetchall():
            E.move(c, tid, E.DONE if owner == "bot:" + slug else E.CLOSED, H.TICO_ACTOR, "Finished")
    return ids


def test_status_task_reads_skip_finished_tasks_come_back_as_one_row_and_keep_private_focus_and_message_checks(
    api, monkeypatch
):
    # Dev 509: OR-ing owner and requester read every task the bots ever had; on a long-lived team that was most of
    # a second of each status page. Finished company tasks now cost nothing: the work done stays the same.
    machine = setup(api, monkeypatch, tasks=4)
    busy(api, machine, 0, 6)
    slugs = [f"busy-{n}" for n in range(6)]
    store = api.app.state.store
    finished = finish_private(store, "busy-1")

    def read():
        steps = [0]
        with store.read_transaction() as c:
            inputs = privacy.status_inputs(c, slugs)
            actors = ["bot:" + slug for slug in slugs]
            marks = " IN (" + ",".join("?" * len(actors)) + ")"
            # Only the task read is counted: each new task also gets a room under a random id, and where those ids
            # fall moves the later reads' index seeks by a step or two, whatever the tasks' status.
            c.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1), 1)
            c.execute(privacy.status_tasks_sql(marks), actors * 4).fetchall()
            c.set_progress_handler(None, 1)
            # The rows an unindexed read of the same filter gives: live or private tasks a bot owns or asked for.
            wanted = {
                tuple(t)
                for t in c.execute(
                    f"SELECT {privacy.STATUS_TASK_SELECT} FROM tasks WHERE (owner_id{marks} OR requester_id{marks}) "
                    f"AND {privacy.STATUS_TASKS_SQL}",
                    actors * 2,
                )
            }
        got = {slug: sorted(tuple(t[k] for k in t) for t in kinds["tasks"]) for slug, kinds in inputs.items()}
        assert {t for rows in got.values() for t in rows} == wanted
        return got, steps[0]

    before, steps = read()
    # Finished private tasks still come back, one the bot owns and one it asked for: they decide whose eyes its focus
    # is kept from, and only the private part of the read finds them.
    assert {t[0] for t in before["busy-1"] if t[4] and t[3] not in H.ACTIVE_STATUSES} == finished
    with store.transaction() as c:
        for n in range(40):
            task = H.task_create(
                c,
                "bot:" + slugs[n % 6],
                f"Old {n}",
                "Done long ago. " * 200,
                "bot:" + slugs[(n + 1) % 6],
                private=False,
            )
            E.move(c, task["id"], E.DONE if n % 2 else E.CLOSED, H.TICO_ACTOR, "Finished")
    after, more = read()
    # Seeks move a step or two with the random ids of new rows; reading the 40 finished tasks costs far more than 5.
    assert after == before and abs(more - steps) <= 5 and steps

    # Tico Team: the status task read stepped 1,100 rows a page (850 of them private tasks), each step the GIL given up
    # and taken back; with other requests running Python it took 100 ms to 1 s for 2 ms of SQLite work. The rows now
    # come back as one row of JSON: the same rows, values and types, for many bots and for one.
    with store.transaction() as c:
        shared = H.task_create(c, "human:ben", "Reader copy", "Read along.", "bot:busy-2", private=True)
        c.execute("UPDATE tasks SET readers=json_array('human:cara') WHERE id=?", (shared["id"],))
        H.task_create(c, "bot:busy-3", "Asked only", "For a person.", "human:cara", private=False)  # requester only
        done = H.task_create(c, "bot:busy-0", "Done company work", "Old.", "bot:busy-0", private=False)
        E.move(c, done["id"], E.DONE, H.TICO_ACTOR, "Finished")
    actors = [f"bot:busy-{n}" for n in range(4)]
    marks = " IN (" + ",".join("?" * len(actors)) + ")"

    def typed(rows):
        return sorted(tuple((k, type(v).__name__, v) for k, v in row.items()) for row in rows)

    with store.read_transaction() as c:
        stepped = [dict(row) for row in c.execute(privacy.status_tasks_sql(marks), actors * 4)]
        seen = []
        c.set_trace_callback(seen.append)
        packed = privacy.status_tasks(c, marks, actors * 4)
        c.set_trace_callback(None)
        assert len(seen) == 1 and len(c.execute(seen[0]).fetchall()) == 1
        assert [list(row) for row in packed] == [privacy.STATUS_TASK_COLUMNS.split(",")] * len(packed)
        assert typed(packed) == typed(stepped)
        for bot in actors:
            assert typed(privacy.status_tasks(c, "=?", (bot,) * 4)) == typed(
                dict(row) for row in c.execute(privacy.status_tasks_sql("=?"), (bot,) * 4)
            )
    ids = {row["id"] for row in packed}
    assert shared["id"] in ids and done["id"] not in ids
    assert any(row["private"] and row["status"] not in H.ACTIVE_STATUSES for row in packed)
    assert any(H.task_readers(row) == ["human:cara"] and row["status"] == "open" for row in packed)
    assert any(row["owner_id"] == "human:cara" and row["requester_id"] == "bot:busy-3" for row in packed)

    # A status line with no task id hides its focus when any private task of the bot is unreadable to the viewer:
    # once that task is finished only the private part of the status task read finds it.
    # Guard S4: Owner chain visibility requires a live browser session (`direct_human=True`), never bearer tokens.
    from dataclasses import replace

    with store.transaction() as c:
        c.execute("UPDATE bot_status SET task_id=NULL, focus='Drafting the offer letter' WHERE bot='busy-1'")
    for who, focus in (
        (replace(store.settings.test_identities["ana-test"], direct_human=True), "Drafting the offer letter"),
        (store.settings.test_identities["ana-test"], ""),
        (store.settings.test_identities["ben-test"], ""),
        (replace(store.settings.test_identities["cara-test"], direct_human=True), ""),
    ):
        with store.read_transaction() as c:
            row = c.execute("SELECT * FROM bot_status WHERE bot='busy-1'").fetchone()
            batched = privacy.status(c, who, row, **privacy.status_inputs(c, ["busy-1"])["busy-1"])
            alone = privacy.status(c, who, row)
        assert batched["focus"] == alone["focus"] == focus

    # The status page checks its open jobs' messages for the job list and again for the queue counts. The second
    # check reuses the first in the same snapshot; a task turning private in that snapshot is seen at once.
    ben = privacy.actor(store.settings.test_identities["ben-test"])
    with store.read_transaction() as c:
        (task,) = c.execute(
            "SELECT id FROM tasks WHERE owner_id='bot:busy-0' AND private=0 AND title LIKE 'Work busy-0 1'"
        )
        asks = [
            {"id": row[0]}
            for row in c.execute(
                "SELECT id FROM messages WHERE json_extract(refs,'$.task_id')=? OR conversation_id IN "
                "(SELECT id FROM conversations WHERE task_id=?)",
                (task[0], task[0]),
            )
        ]
        assert asks
        first = privacy.readable_messages(c, ben, asks)
        assert first == asks
        # Counted by the checks it runs: a trace hook would itself discard the snapshot's cache.
        checks, check = [], privacy.message_readable
        monkeypatch.setattr(privacy, "message_readable", lambda *args, **kw: checks.append(1) or check(*args, **kw))
        assert privacy.readable_messages(c, ben, asks) == first and checks == []
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (task[0],))
        assert privacy.readable_messages(c, ben, asks) == [] and len(checks) == len(asks)


def test_a_bots_open_asks_count_in_its_needs_human_only_on_tasks_the_reader_may_read(api):
    # The e2e contract scenario: a bot's ask put to a person is something it waits on a person for, so it counts in
    # needs_human (hubdb.status_counts). The status line counts it again per reader: an ask on a private task the
    # reader cannot open is not counted for them, so the number never hints that the task is there.
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        H.status_set(c, H.TICO_ACTOR, "ops", state="idle", focus="")
        shared = H.task_create(c, "human:ana", "Check the vendor list", "Compare them.", "bot:ops", private=False)
        secret = H.task_create(c, "human:ana", "Acme acquisition", "Look into it.", "bot:ops", private=True)
        for task in (shared, secret):
            version = H.task(c, task["id"])["version"]
            shows = X.shown(c)
            H.task_ask(
                c,
                "bot:ops",
                task["id"],
                "human:ana",
                "Spend $5 on the test?",
                kind="ok",
                shows=shows,
                seen_version=version,
            )
        assert H.status_counts(c, "bot:ops")[1] == 2
    with store.read_transaction() as c:
        seen = {
            token: status_line(c, store.settings.test_identities[token], "ops", auth=auth)["needs_human"]
            for token in ("ana-test", "ben-test")
        }
    assert seen == {"ana-test": 2, "ben-test": 1}


def test_a_status_naming_its_task_counts_without_checking_its_finished_private_tasks(api, monkeypatch):
    """A bot's open and waiting counts are of its open tasks: a finished private task of its decides only an unnamed
    focus, so a status that names its task never checks those again (a busy team's bots hold hundreds, on every poll)."""
    store = api.app.state.store
    with store.transaction() as c:
        bot = X.bot(c, "scribe")
        live = H.task_create(c, "human:ana", "Write the notes", "Draft them.", bot, lint=False)
        done = [
            H.task_create(c, "human:ana", f"Old notes {n}", "Old.", bot, private=True, lint=False) for n in range(3)
        ]
        for task in done:
            H.task_close(c, "human:ana", task["id"], "Not needed.")
    who = store.settings.test_identities["ana-test"]
    row = {"bot": "scribe", "task_id": live["id"], "focus": "Writing", "last_result": "", "reason": ""}
    checked, real = [], privacy.task_readable
    monkeypatch.setattr(privacy, "task_readable", lambda c, who, task: checked.append(task["id"]) or real(c, who, task))
    with store.read_transaction() as c:
        inputs = privacy.status_inputs(c, ["scribe"])["scribe"]
        assert {task["id"] for task in done} <= {task["id"] for task in inputs["tasks"]}
        shown = privacy.status(c, who, {**row, "open_tasks": 0, "needs_human": 0}, **inputs)
        assert not {task["id"] for task in done} & set(checked), checked
        plain = privacy.status(c, who, {**row, "focus": "Unnamed", "task_id": None}, **inputs)
    assert shown["focus"] == "Writing" and shown["open_tasks"] == 1 and shown["needs_human"] == 0
    # An unnamed focus still checks every private task, finished ones too.
    assert plain["focus"] == "Unnamed" and {task["id"] for task in done} <= set(checked)


def test_past_statuses_check_each_private_task_once_however_many_there_are(api, monkeypatch):
    """A long history of a bot with many private tasks: a second or more a page when each past status checked them all."""
    store = api.app.state.store
    with store.transaction() as c:
        bot = X.bot(c, "scribe")
        live = H.task_create(c, "human:ana", "Write the notes", "Draft them.", bot, lint=False)
        kept = [
            H.task_create(c, "human:ana", f"Her notes {n}", "Hers.", bot, private=True, lint=False) for n in range(3)
        ]
        for n, tid in enumerate([None, live["id"], kept[0]["id"]] * 5):
            c.execute(
                "INSERT INTO bot_status_history(id,bot,state,focus,task_id,started_at) VALUES(?,'scribe','idle',?,?,?)",
                (f"past{n}", f"Past {n}", tid, f"2026-12-01T00:00:{n:02d}+00:00"),
            )
    checked, real = [], privacy.task_readable
    monkeypatch.setattr(privacy, "task_readable", lambda c, who, task: checked.append(task["id"]) or real(c, who, task))
    seen = {}
    for token in ("ana-test", "ben-test"):
        checked.clear()
        who = store.settings.test_identities[token]
        with store.read_transaction() as c:
            rows = [row for row in privacy.status_history(c, who, "scribe") if row["id"].startswith("past")]
        seen[token] = [row["focus"] for row in reversed(rows)]
        # Each private task once at most, then the one a row names, or the one she may not read that hides the rest.
        assert len(rows) == 15 and sum(checked.count(task["id"]) for task in kept) <= 3 + 10, checked
    assert seen["ana-test"] == [f"Past {n}" for n in range(15)]
    # Ben may read none of her tasks: what named one, or none at all, says nothing; the company task's stays.
    assert seen["ben-test"] == [f"Past {n}" if n % 3 == 1 else "" for n in range(15)]
