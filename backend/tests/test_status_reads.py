"""The status page reads each table once for every bot, and says exactly what each bot's own status line says."""

from backend import holds, usage_limits
from backend import task_engine as E
from backend import task_privacy as privacy
from backend.events import prime_status_lines, status_line
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import assign, claim, post, ready, runner  # noqa: F401
from backend.tests.helpers.run_failures import failing, hold_bot, setup
from backend.tests.helpers.status_reads import busy, page


def lines(api, slugs, primed):
    """Every bot's status line from one snapshot, and the statements it took."""
    store, auth, who = api.app.state.store, api.app.state.auth, api.app.state.store.settings.test_identities["ana-test"]
    seen = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        default = usage_limits.company(c)
        inputs = privacy.status_inputs(c, slugs)
        if primed:
            prime_status_lines(c, slugs)
        out = {slug: status_line(c, who, slug, default, inputs[slug], auth=auth) for slug in slugs}
        c.set_trace_callback(None)
    return out, len(seen)


def test_primed_status_lines_match_each_bots_own_and_read_each_table_once(api, monkeypatch):
    machine = setup(api, monkeypatch)
    hold_bot(api, machine, monkeypatch)  # ops: held after five failed runs, its last stop on record
    assign(api, machine, "doc-updater")
    ready(api, machine, ["ops", "doc-updater"])
    post(api, "tasks", {"owner": "doc-updater", "title": "Update the guide", "body": "Please update it."})
    live = claim(api, machine, "doc-updater")
    post(api, f"attempts/{live['id']}/started", {"thread_id": "t-live"}, machine["token"])  # a live run
    with api.app.state.store.transaction() as c:
        for slug, state in (("cpo", "idle"), ("finance", "idle"), ("assistant", "crashed"), ("inbox", "idle")):
            H.status_set(c, H.TICO_ACTOR, slug, state=state, focus="Checked the queue")
        holds.put(
            c, holds.RUNAWAY, "bot", "cpo", actor=H.TICO_ACTOR, details={"window": "hour", "runs": 301, "budget": 300}
        )
        failing(c, "finance", 2, until_at=H.shift(H.now(), seconds=600))
        usage_limits.save_own(c, "assistant", {"daily_usd": 0.000001}, "human:ana")
    slugs = ["assistant", "cpo", "doc-updater", "finance", "inbox", "ops", "product-design"]
    each, plain = lines(api, slugs, primed=False)
    together, primed = lines(api, slugs, primed=True)
    assert together == each
    assert each["ops"]["stopped"] == "run_hold" and each["cpo"]["stopped"] == "budget"
    assert each["finance"]["backoff"] and each["doc-updater"]["state"] == "running"
    # Seven single-row reads a bot become one read a table: what is left does not grow with the bots.
    # One read a table for every bot: idle bots added to the page add no statements, where each added several.
    fewer = [s for s in slugs if s not in ("inbox", "product-design")]
    assert lines(api, fewer, primed=True)[1] == primed < lines(api, fewer, primed=False)[1] < plain


def test_primed_status_lines_offer_the_same_held_run_for_review(api, monkeypatch):
    # A crashed bot offers its newest held run for review; with a stop on record, only that run's own held job.
    # The clock is fixed, so jobs share a created time: the last one written is the newest, read one by one or together.
    # assistant and finance repeat ops's and cpo's shapes, so the page's held runs add no statements per bot.
    from backend.store import encode

    machine = setup(api, monkeypatch, tasks=9)
    first = claim(api, machine)
    with api.app.state.store.transaction() as c:
        jobs = [row[0] for row in c.execute("SELECT id FROM jobs WHERE bot_id='ops' ORDER BY rowid")]
        for job, bot, created, run, state, started in (
            (jobs[0], "ops", "2026-10-24T11:00:00.000000Z", "old", "failed", True),
            (jobs[1], "ops", H.now(), "tie-first", "failed", True),
            (jobs[2], "ops", H.now(), "tie-last", "expired", False),
            (jobs[3], "cpo", "2026-10-24T11:00:00.000000Z", "marked", "expired", True),
            (jobs[4], "cpo", H.now(), "newer", "failed", True),
            (jobs[5], "assistant", "2026-10-24T11:00:00.000000Z", "coo-old", "failed", True),
            (jobs[6], "assistant", H.now(), "coo-new", "expired", False),
            (jobs[7], "finance", "2026-10-24T11:00:00.000000Z", "finance-marked", "expired", True),
            (jobs[8], "finance", H.now(), "finance-newer", "failed", True),
        ):
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
                "started_at,finished_at) SELECT ?,?,?,runner_id,generation,?,?,lease_until,?,?,? FROM attempts WHERE id=?",
                (run, job, bot, "hash-" + run, state, created, created if started else None, H.now(), first["id"]),
            )
            c.execute(
                "UPDATE jobs SET bot_id=?,state='uncertain',created_at=?,attempt_id=? WHERE id=?",
                (bot, created, run, job),
            )
        c.execute("UPDATE attempts SET state='expired' WHERE id=?", (first["id"],))
        c.execute("DELETE FROM registry_metadata WHERE key='last-stop:ops'")
        for slug, run in (("cpo", "marked"), ("finance", "finance-marked")):
            c.execute(
                "INSERT OR REPLACE INTO registry_metadata VALUES(?,?)",
                ("last-stop:" + slug, encode({"attempt_id": run, "at": H.now()})),
            )
        for slug in ("ops", "cpo", "assistant", "finance"):
            H.status_set(c, H.TICO_ACTOR, slug, state="crashed", focus="Checked the queue")
    each = lines(api, ["assistant", "cpo", "finance", "ops"], primed=False)[0]
    together, primed = lines(api, ["assistant", "cpo", "finance", "ops"], primed=True)
    assert together == each and lines(api, ["cpo", "ops"], primed=True)[1] == primed
    assert (each["assistant"]["last_stop"]["attempt_id"], each["finance"]["last_stop"]["attempt_id"]) == (
        "coo-new",
        "finance-marked",
    )
    ops, cpo = each["ops"]["last_stop"], each["cpo"]["last_stop"]
    assert (ops["attempt_id"], ops["kind"], ops["action"]) == ("tie-last", "never_started", "review")
    assert ops["reason"].startswith("Its computer refused the run before it started.")
    assert (cpo["attempt_id"], cpo["kind"], cpo["action"]) == ("marked", "stopped", "review")
    assert "lease ran out" in cpo["reason"]


def test_primed_computers_are_each_read_once_and_give_each_bot_what_it_reads_alone(api):
    """prime_machines reads each computer's row once for all of its bots (its readiness report names every one of them,
    9 MB a page on TIDY, Nov 19, when read once per bot), and each bot's machine() is what it reads alone: two bots on one
    computer, a bot on a revoked computer, and one with no computer at all."""
    from backend import views

    store = api.app.state.store
    one, two = runner(api), runner(api, label="Other Mac")
    for bot, computer in (("ops", one), ("finance", one), ("cpo", two)):
        assign(api, computer, bot)
    ready(api, one, ["ops", "finance"])
    ready(api, two, ["cpo"])
    with store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), two["runner_id"]))
    slugs = ["ops", "finance", "cpo", "inbox"]
    with store.read_transaction() as c:
        alone = {slug: views.machine(c, slug) for slug in slugs}
    seen = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)  # once: setting one clears the snapshot's cache (store.pooled)
        views.prime_machines(c, slugs)
        primed = len(seen)
        together = {slug: views.machine(c, slug) for slug in slugs}
        c.set_trace_callback(None)
    primed, after = seen[:primed], seen[primed:]
    assert together == alone
    assert alone["ops"]["online"] and alone["ops"]["machine"]["runner_id"] == one["runner_id"]
    assert not alone["cpo"]["online"] and alone["cpo"]["machine"]["runner_id"] == two["runner_id"]
    assert alone["inbox"]["machine"] is None
    computers = [sql for sql in primed if "runners_with_state" in sql]
    assert len(computers) == 1 and "assignments" not in computers[0], computers  # not once per bot, through the join
    assert not [sql for sql in after if "assignments" in sql], after


def unprimed(monkeypatch):
    """The pages as they read before priming: every bot's rows and every question's message one at a time."""
    from backend import events, views

    for module, name in ((views, "prime_machines"), (privacy, "prime_messages"), (events, "prime_status_lines")):
        monkeypatch.setattr(module, name, lambda *args: None)


PAGES = ("/api/status", "/api/v2/status")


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


def test_status_pages_read_a_fixed_number_of_statements_and_show_each_person_what_they_showed_before(api, monkeypatch):
    # Dev 509: on a team of about sixty bots these pages took 353 and 700 statements, 3.5-4 s each.
    machine = setup(api, monkeypatch, tasks=4)
    busy(api, machine, 0, 6)
    small = {path: page(api, monkeypatch, path)[1] for path in PAGES}
    busy(api, machine, 6, 6)
    big = {path: page(api, monkeypatch, path) for path in PAGES}
    assert {path: count for path, (_, count) in big.items()} == small
    # Each bot is woken for its two tasks that are its turn; the two that wait on Ana's answers queue nothing.
    assert len(big["/api/v2/status"][0]["bots"]) >= 12 and len(big["/api/status"][0]["queued"]) >= 24
    # Ana owns the company; Ben is not on the private tasks, the bots' asks to Ana, or the Inbox bot.
    for token in ("ana-test", "ben-test"):
        primed = {path: page(api, monkeypatch, path, token)[0] for path in PAGES}
        with monkeypatch.context() as patched:
            unprimed(patched)
            plain = {path: page(api, monkeypatch, path, token)[0] for path in PAGES}
        assert primed == plain
        lines = {line["bot"]: line for line in primed["/api/v2/status"]["bots"]}
        assert lines["busy-0"]["state"] == "running" and lines["busy-2"]["last_stop"]
        assert any(line["needs_human"] for line in lines.values())
    assert "inbox" not in {line["bot"] for line in page(api, monkeypatch, "/api/v2/status", "ben-test")[0]["bots"]}
    # Control: without the priming each added bot adds statements again, so the counts above do measure it.
    unprimed(monkeypatch)
    plain = {path: page(api, monkeypatch, path)[1] for path in PAGES}
    assert all(plain[path] > small[path] + 12 for path in PAGES)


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
            c.execute(privacy.status_tasks_sql(marks), actors * 5).fetchall()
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
        stepped = [dict(row) for row in c.execute(privacy.status_tasks_sql(marks), actors * 5)]
        seen = []
        c.set_trace_callback(seen.append)
        packed = privacy.status_tasks(c, marks, actors * 5)
        c.set_trace_callback(None)
        assert len(seen) == 1 and len(c.execute(seen[0]).fetchall()) == 1
        assert [list(row) for row in packed] == [privacy.STATUS_TASK_COLUMNS.split(",")] * len(packed)
        assert typed(packed) == typed(stepped)
        for bot in actors:
            assert typed(privacy.status_tasks(c, "=?", (bot,) * 5)) == typed(
                dict(row) for row in c.execute(privacy.status_tasks_sql("=?"), (bot,) * 5)
            )
    ids = {row["id"] for row in packed}
    assert shared["id"] in ids and done["id"] not in ids
    assert any(row["private"] and row["status"] not in H.ACTIVE_STATUSES for row in packed)
    assert any(H.task_readers(row) == ["human:cara"] and row["status"] == "open" for row in packed)
    assert any(row["owner_id"] == "human:cara" and row["requester_id"] == "bot:busy-3" for row in packed)

    # A status line with no task id hides its focus when any private task of the bot is unreadable to the viewer:
    # once that task is finished only the private part of the status task read finds it.
    with store.transaction() as c:
        c.execute("UPDATE bot_status SET task_id=NULL, focus='Drafting the offer letter' WHERE bot='busy-1'")
    for token, focus in (("ana-test", "Drafting the offer letter"), ("ben-test", "")):
        who = store.settings.test_identities[token]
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


def test_status_pages_read_no_statement_per_bot_whose_status_names_a_task_off_its_list(api, monkeypatch):
    # TIDY, Nov 19: a bot's status still named a task that had finished, was gone or was not the bot's (114 of 120
    # statuses), so each status line read that task alone: 33 of /api/status's 119 statements. They are read for all
    # bots at once now, and each line says what it said before.
    machine = setup(api, monkeypatch, tasks=4)
    store = api.app.state.store

    def off_list(first, count):
        with store.transaction() as c:
            other = H.task_create(c, "human:ana", f"Ben's own {first}", "Not a bot's.", "human:ben")["id"]
            for n in range(first, first + count):
                c.execute("UPDATE bot_status SET task_id=? WHERE bot=?", (other if n % 2 else f"gone-{n}", f"busy-{n}"))

    busy(api, machine, 0, 6)
    off_list(0, 6)
    small = {path: page(api, monkeypatch, path)[1] for path in PAGES}
    busy(api, machine, 6, 6)
    off_list(6, 6)
    big = {path: page(api, monkeypatch, path) for path in PAGES}
    assert {path: count for path, (_, count) in big.items()} == small
    with monkeypatch.context() as patched:
        patched.setattr(privacy, "_prime_focus", lambda *args: None)
        plain = {path: page(api, monkeypatch, path) for path in PAGES}
    assert {path: body for path, (body, _) in plain.items()} == {path: body for path, (body, _) in big.items()}
    # Control: without the read for all bots, each one's status reads its task again.
    assert all(plain[path][1] >= big[path][1] + 4 for path in PAGES), ({p: plain[p][1] for p in PAGES}, small)


def test_stopped_runs_of_each_uncertain_bot_cost_a_bounded_number_of_statements(api, monkeypatch):
    # A bot with a stopped run costs its own queries on the status page (held runs, Tico's leftovers, the
    # queued work behind them). Its runs are read for all bots together, so each further bot adds fewer statements
    # than before (about ten, now about seven); the bot's own checks still read per bot.
    machine = setup(api, monkeypatch, tasks=4)
    busy(api, machine, 0, 6)
    store = api.app.state.store

    def stop(count):
        with store.transaction() as c:
            c.execute(
                "UPDATE jobs SET state='uncertain' WHERE id IN "
                "(SELECT id FROM jobs WHERE state='queued' GROUP BY bot_id LIMIT ?)",
                (count,),
            )

    stop(2)
    two = page(api, monkeypatch, "/api/status")[1]
    stop(6)
    six = page(api, monkeypatch, "/api/status")
    assert len(six[0]["health_issues"]) >= 6
    assert (six[1] - two) / 4 <= 8


def test_status_page_reads_a_fixed_number_of_statements_for_bots_whose_plan_sign_in_lapsed(api, monkeypatch):
    # Post-release p95 (task 3d54dc12): a bot the computer reads as ready only because a plan signed its runtime in,
    # with the plan now lapsed, read its declaration and its computer's row again for every such bot on each poll
    # (views._lapsed_plan). Forty of them cost two statements each more than four did.
    from backend.tests.helpers.api import runner
    from backend.tests.helpers.threads_list_queries import add_bots

    r = runner(api)
    assigned = set()

    def lapse(slugs):
        for slug in slugs:
            if slug not in assigned:
                assign(api, r, slug)
                assigned.add(slug)
        with api.app.state.store.read() as c:
            ids = {slug: (H.resolve_bot(c, slug) or {}).get("id", slug) for slug in slugs}
        bots = {
            ids[slug]: {
                "ready": True,
                "runtime": "claude",
                "sign_in": "ready",
                "problems": [],
                "repository_present": True,
                "configuration_valid": True,
            }
            for slug in slugs
        }
        ready_doc = {
            "schema_version": 1,
            "bots": bots,
            "runtimes": {"claude": {"installed": True, "authenticated": "missing"}},
        }
        post(
            api, "runners/heartbeat", {"version": "test", "platform": "test", "readiness": ready_doc}, token=r["token"]
        )
        return ids

    add_bots(api, 0, 4)
    lapse([f"desk-{n}" for n in range(4)])
    small_body, small = page(api, monkeypatch, "/api/status")
    add_bots(api, 4, 36)
    lapse([f"desk-{n}" for n in range(40)])
    big_body, big = page(api, monkeypatch, "/api/status")
    assert big <= small + 5, (small, big)
    assert any(issue.get("bot") == "desk-39" for issue in big_body["health_issues"])
    assert len(big_body["health_issues"]) > len(small_body["health_issues"])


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


def test_main_chat_work_is_readable_in_the_status_read_and_live_updates(api):
    from backend import events
    from backend.tests.helpers.api import get

    store, auth = api.app.state.store, api.app.state.auth
    secret = post(api, "tasks", {"owner": "ops", "title": "Private current task", "body": "Please", "private": True})
    with store.transaction() as c:
        H.status_set(c, H.TICO_ACTOR, "ops", state="running", focus=secret["title"], task_id=secret["id"])
        # The fixture models the first job already running so it cannot count as waiting.
        c.execute("UPDATE jobs SET state='running' WHERE bot_id='ops'")
        cursor = events.latest(c)
    post(api, "tasks", {"owner": "ops", "title": "Public next task", "body": "Please", "private": False})
    post(api, "tasks", {"owner": "ops", "title": "Private next task", "body": "Please", "private": True})

    for token, title, count in (("ana-test", secret["title"], 2), ("cara-test", None, 1)):
        line = get(api, "status?bot=ops", token)["status"]
        assert (line["state"], line["working_on"], line["waiting"]) == ("running", title, count)
        with store.read() as c:
            changes, _, _, _ = events.read(c, auth, store.settings.test_identities[token], cursor, topics=("bots",))
        assert [event["status"] for _, _, event in changes if event["bot"] == "ops"] == [line]

    with store.transaction() as c:
        cursor = events.latest(c)
        c.execute("UPDATE tasks SET readers=json_array('human:cara') WHERE id=?", (secret["id"],))
    with store.read() as c:
        changes, _, _, _ = events.read(c, auth, store.settings.test_identities["cara-test"], cursor, topics=("bots",))
    assert changes[-1][2]["status"]["working_on"] == secret["title"]
    with store.transaction() as c:
        cursor = events.latest(c)
        c.execute("UPDATE tasks SET readers='[]' WHERE id=?", (secret["id"],))
    with store.read() as c:
        changes, _, _, _ = events.read(c, auth, store.settings.test_identities["cara-test"], cursor, topics=("bots",))
    assert changes[-1][2]["status"]["working_on"] is None

    with store.transaction() as c:
        cursor = events.latest(c)
        c.execute("UPDATE tasks SET title='Renamed private task' WHERE id=?", (secret["id"],))
    with store.read() as c:
        changes, _, _, _ = events.read(c, auth, store.settings.test_identities["cara-test"], cursor, topics=("bots",))
        assert not changes
        changes, _, _, _ = events.read(c, auth, store.settings.test_identities["ana-test"], cursor, topics=("bots",))
        assert changes[-1][2]["status"]["working_on"] == "Renamed private task"

    with store.transaction() as c:
        cursor = events.latest(c)
        H.status_set(c, H.TICO_ACTOR, "ops", state="idle", task_id="")
    with store.read() as c:
        changes, _, _, _ = events.read(c, auth, store.settings.test_identities["cara-test"], cursor, topics=("bots",))
    line = changes[-1][2]["status"]
    assert line["state"] == "idle" and "working_on" not in line and "waiting" not in line


def test_main_chat_waiting_excludes_another_persons_dm_and_follows_cancellation(api):
    from backend import events
    from backend.tests.helpers.api import get

    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        H.status_set(c, H.TICO_ACTOR, "ops", state="running")
        cursor = events.latest(c)
    thread = post(api, "threads/dm", {"members": ["bot:ops"], "body": "Please check this"}, token="ben-test")

    def updates(token, after):
        with store.read() as c:
            rows, _, _, _ = events.read(c, auth, store.settings.test_identities[token], after, topics=("bots",))
        return [event["status"]["waiting"] for _, _, event in rows if event["bot"] == "ops"]

    assert get(api, "status?bot=ops", "ben-test")["status"]["waiting"] == 1
    assert get(api, "status?bot=ops", "cara-test")["status"]["waiting"] == 0
    assert updates("ben-test", cursor) == [1]
    assert updates("cara-test", cursor) == []

    with store.transaction() as c:
        cursor = events.latest(c)
        changed = c.execute(
            "UPDATE jobs SET state='canceled' WHERE bot_id='ops' AND state='queued' "
            "AND message_id IN (SELECT id FROM messages WHERE conversation_id=?)",
            (thread["id"],),
        )
        assert changed.rowcount == 1
    assert updates("ben-test", cursor) == [0]
    assert updates("cara-test", cursor) == []


def test_main_chat_waiting_drops_live_when_the_sender_deletes_a_queued_message(api):
    from backend import events
    from backend.tests.helpers.api import get, headers

    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        H.status_set(c, H.TICO_ACTOR, "ops", state="running")
    thread = post(api, "threads/dm", {"members": ["bot:ops"], "body": "Please check this"}, token="ben-test")
    with store.read() as c:
        (queued,) = [row["message_id"] for row in c.execute("SELECT message_id FROM jobs WHERE state='queued'")]
        assert c.execute("SELECT conversation_id FROM messages WHERE id=?", (queued,)).fetchone()[0] == thread["id"]
        cursor = events.latest(c)

    def updates(token):
        with store.read() as c:
            rows, _, _, _ = events.read(c, auth, store.settings.test_identities[token], cursor, topics=("bots",))
        return [event["status"]["waiting"] for _, _, event in rows if event["bot"] == "ops"]

    # Someone outside the direct chat cannot delete the message, and hears nothing about its turn.
    assert api.delete(f"/api/v2/messages/{queued}", headers=headers("cara-test")).status_code in (403, 404)
    assert get(api, "status?bot=ops", "ben-test")["status"]["waiting"] == 1
    assert updates("ben-test") == [] and updates("cara-test") == []

    assert api.delete(f"/api/v2/messages/{queued}", headers=headers("ben-test")).status_code == 200
    assert get(api, "status?bot=ops", "ben-test")["status"]["waiting"] == 0
    assert updates("ben-test") == [0]
    assert updates("cara-test") == []
