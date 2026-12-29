"""An idle poll does not scan an unchanged notice queue again, and a task's run panel reads its runs together."""

import json
import re
import sqlite3
from contextlib import contextmanager

import pytest

from backend import execution, row_clock, usage_limits, views
from backend.auth import Identity
from backend.models import Claim
from backend.store import H, encode
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.statement_scope import measuring, recorder

NOTICES = "EXISTS (SELECT 1 FROM snoozes sz WHERE sz.task_id=t.id"
COUNT = "SELECT value FROM row_clock WHERE name='obsolete_notices'"


def computer(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    rid = machine["runner_id"]
    return machine, Identity("runner:" + rid, "runner", runner_id=rid)


def add_bot(c, bot, rid=None):
    c.execute("INSERT INTO bots(id,slug,state,created_at) VALUES(?,?,'active',?)", (bot, bot, H.now()))
    if rid:
        c.execute("INSERT INTO assignments VALUES(?,?,1,?,?)", (bot, rid, H.now(), H.TICO_ACTOR))


def add_task(c, tid, owner="human:ana"):
    c.execute(
        "INSERT INTO tasks(id,title,requester_id,owner_id,status,private,created_at,updated_at) "
        "VALUES(?,?,'human:ana',?,'open',0,?,?)",
        (tid, tid, owner, H.now(), H.now()),
    )


def move(c, tid, sql, args=()):
    """One write of a task's status, owner or pipeline, past the guard only task_engine opens."""
    c.execute("INSERT OR REPLACE INTO task_move_guards(id,open,task_id) VALUES(1,1,?)", (tid,))
    c.execute(sql, args)
    c.execute("UPDATE task_move_guards SET open=0,task_id=NULL WHERE id=1")


def set_status(c, tid, status):
    move(c, tid, "UPDATE tasks SET status=? WHERE id=?", (status, tid))


def add_notice(c, mid, bot, cid, refs, *, body="Checks passed", job=True, **columns):
    row = {"sender_id": H.TICO_ACTOR, "kind": "notice", **columns}
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,refs) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (mid, cid, row["sender_id"], "bot:" + bot, row["kind"], body, H.now(), encode(refs)),
    )
    if job:
        c.execute("INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,?,?)", (mid, mid, bot, H.now()))


def add_attempt(c, aid, job, bot, rid, state, **columns):
    row = {
        "id": aid,
        "job_id": job,
        "bot_id": bot,
        "runner_id": rid,
        "generation": 1,
        "token_hash": aid,
        "state": state,
        "lease_until": H.shift(H.now(), hours=1),
        "created_at": H.now(),
        **columns,
    }
    c.execute(f"INSERT INTO attempts({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


@contextmanager
def steps(c):
    """The statements and SQLite VM instructions the block runs on `c`."""
    seen, count = [], [0]

    def step():
        count[0] += 1
        return 0

    c.set_progress_handler(step, 1)
    c.set_trace_callback(recorder(seen))
    try:
        with measuring(seen):
            yield seen, count
    finally:
        c.set_trace_callback(None)
        c.set_progress_handler(None, 0)


def poll(api, who, bot="ops"):
    """One idle poll's answer, its notice sweeps and its VM steps."""
    with api.app.state.store.read() as c, steps(c) as (seen, count):
        answer = api.app.state.execution.idle_claim(c, who, Claim(bot=bot), key="poll")
    return answer, sum(NOTICES in sql for sql in seen), count[0]


def clock(api):
    with api.app.state.store.read() as c:
        return c.execute(COUNT).fetchone()[0]


def test_an_unchanged_queue_is_swept_once(api, monkeypatch):
    machine, who = computer(api)
    store = api.app.state.store
    cid = post(api, "chat/finance", {"text": "Count these"})["conversation_id"]
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
        for i in range(32):
            add_bot(c, f"other-{i}", who.runner_id)
            for n in range(16):
                add_task(c, f"open-{i}-{n}")
                add_notice(c, f"queued-{i}-{n}", f"other-{i}", cid, {"task": f"open-{i}-{n}"})
        add_attempt(c, "live", None, "other-0", who.runner_id, "running", lane="other")
    ready(api, machine, ["ops"])

    first, second = poll(api, who), poll(api, who)
    print("first poll", first[1:], "second poll", second[1:])
    assert first[0] == second[0] and first[0]["attempt"] is None
    assert (first[1], second[1]) == (1, 0)
    assert first[2] - second[2] > 10_000 and second[2] < 5_000

    # A lease renewal, a heartbeat and a task edit leave the queue as it was.
    before = clock(api)
    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id='live'", (H.shift(H.now(), hours=2),))
        c.execute("UPDATE tasks SET title='Renamed',updated_at=? WHERE id='open-0-0'", (H.now(),))
    ready(api, machine, ["ops"])
    assert clock(api) == before and poll(api, who)[1] == 0

    # None at one time says nothing about an earlier one, where a snooze that has ended since was still running.
    earlier = H.shift(H.now(), seconds=-5)
    with monkeypatch.context() as patch:
        patch.setattr(H, "now", lambda: earlier)
        assert [poll(api, who)[1] for _ in range(2)] == [1, 0]
    assert poll(api, who)[1] == 0

    # A claim that finds work rechecks that one job under the write lock, never the whole queue.
    sent = post(api, "chat/ops", {"text": "Count these too"})
    with traced(api) as seen:
        assert claim(api, machine, "ops")["job_id"] == sent["id"]
    sweeps = [sql for sql in seen[seen.index("BEGIN IMMEDIATE") :] if NOTICES in sql]
    assert sweeps and all(sent["id"] in sql for sql in sweeps)

    # A second computer has its own answer; a database without the counter is swept each time, as before.
    _, other = computer_named(api, "Spare Mac")
    assert [poll(api, other)[1] for _ in range(2)] == [1, 0]
    with store.transaction() as c:
        c.execute("DELETE FROM row_clock WHERE name='obsolete_notices'")
    ready(api, machine, ["ops"])
    assert [poll(api, who)[:2] for _ in range(2)] == [(first[0], 1)] * 2


def computer_named(api, label):
    machine = runner(api, label=label)
    ready(api, machine, [])
    rid = machine["runner_id"]
    return machine, Identity("runner:" + rid, "runner", runner_id=rid)


# Each: what the notice `n` starts with, kept from being obsolete by one thing, and the one write that makes it obsolete.
# Tasks: `fin` (done) and `cur` (open). Rooms: `room` (no task). Attempt `past` has ended, `live` runs, `paused` yielded.
SNOOZED = {"task": "cur", "filed_in": "past"}
SNOOZE = "INSERT INTO snoozes(id,task_id,by_id,until_at,created_at,ended_at) VALUES('z','cur','human:ana',{},'2026',{})"
PR = {"task": "cur", "wake": "pr_checks_done", "pr_head": "aaa"}
LINK = (
    "INSERT INTO task_links(id,task_id,kind,url,state,created_at,detail) "
    "VALUES('{0}','cur','pr','https://git.acme.example/{0}','{1}','2026','{{\"head_sha\":\"{2}\"}}')"
)
RESUME = "INSERT INTO job_recovery VALUES('n','past','resume','','human:ana','2026')"
CHANGES = {
    "task ends": ({"task": "cur"}, [], "UPDATE tasks SET status='done' WHERE id='cur'"),
    "task leaves a person's act on the engine": (
        {"task": "fin", "caused_by": "human:ana"},
        [],
        "UPDATE tasks SET pipeline_id=(SELECT id FROM pipelines LIMIT 1) WHERE id='fin'",
    ),
    "snoozed task made": (
        {"task": "late", "filed_in": "past"},
        [SNOOZE.format("NULL", "NULL").replace("'cur'", "'late'")],
        "INSERT INTO tasks(id,title,owner_id,status,created_at,updated_at) "
        "VALUES('late','Late','bot:held','open','2026','2026')",
    ),
    "task given to the bot": (
        SNOOZED,
        ["UPDATE tasks SET owner_id='human:ana' WHERE id='cur'", SNOOZE.format("NULL", "NULL")],
        "UPDATE tasks SET owner_id='bot:held' WHERE id='cur'",
    ),
    "snooze starts": (SNOOZED, [], SNOOZE.format("NULL", "NULL")),
    "snooze reopens": (SNOOZED, [SNOOZE.format("NULL", "'2026'")], "UPDATE snoozes SET ended_at=NULL WHERE id='z'"),
    "snooze is extended": (
        SNOOZED,
        [SNOOZE.format("'2026'", "NULL")],
        "UPDATE snoozes SET until_at='2999' WHERE id='z'",
    ),
    "filing turn ends": (
        {**SNOOZED, "filed_in": "live"},
        [SNOOZE.format("NULL", "NULL")],
        "UPDATE attempts SET state='completed' WHERE id='live'",
    ),
    "filing turn is deleted": (
        {**SNOOZED, "filed_in": "live"},
        [SNOOZE.format("NULL", "NULL")],
        "DELETE FROM attempts WHERE id='live'",
    ),
    "pull request is linked": (PR, [], LINK.format("one", "open", "bbb")),
    "head moves": (
        PR,
        [LINK.format("one", "open", "aaa")],
        "UPDATE task_links SET detail='{\"head_sha\":\"bbb\"}' WHERE id='one'",
    ),
    "pull request reopens": (
        PR,
        [LINK.format("one", "closed", "bbb")],
        "UPDATE task_links SET state='open' WHERE id='one'",
    ),
    "link to the head goes": (
        PR,
        [LINK.format("one", "open", "aaa"), LINK.format("two", "open", "bbb")],
        "DELETE FROM task_links WHERE id='one'",
    ),
    "job is released": (
        {"task": "fin"},
        ["UPDATE jobs SET held=1 WHERE id='n'"],
        "UPDATE jobs SET held=0 WHERE id='n'",
    ),
    "job is queued again": (
        {"task": "fin"},
        ["UPDATE jobs SET state='uncertain' WHERE id='n'"],
        "UPDATE jobs SET state='queued' WHERE id='n'",
    ),
    "job is added": (
        {"task": "fin"},
        ["DELETE FROM jobs WHERE id='n'"],
        "INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES('n','n','held','2026')",
    ),
    "job's try changes": (
        {"task": "fin"},
        [RESUME, "UPDATE jobs SET attempt_id='past' WHERE id='n'"],
        "UPDATE jobs SET attempt_id='other' WHERE id='n'",
    ),
    "bot moves here": (
        {"task": "fin"},
        ["UPDATE assignments SET runner_id='{spare}' WHERE bot='held'"],
        "UPDATE assignments SET runner_id='{runner}' WHERE bot='held'",
    ),
    "bot is assigned": (
        {"task": "fin"},
        ["DELETE FROM assignments WHERE bot='held'"],
        "INSERT INTO assignments VALUES('held','{runner}',1,'2026','keeper')",
    ),
    "refs change": ({"task": "cur"}, [], "UPDATE messages SET refs='{\"task\":\"fin\"}' WHERE id='n'"),
    "room gets a task": ({}, [], "UPDATE conversations SET task_id='fin' WHERE id='room'"),
    "message moves room": (
        {},
        ["INSERT INTO conversations(id,task_id,created_at) VALUES('ended','fin','2026')"],
        "UPDATE messages SET conversation_id='ended' WHERE id='n'",
    ),
    "becomes a notice": (
        {"task": "fin"},
        ["UPDATE messages SET kind='message' WHERE id='n'"],
        "UPDATE messages SET kind='notice' WHERE id='n'",
    ),
    "resume is forgotten": (
        {"task": "fin"},
        [RESUME, "UPDATE jobs SET attempt_id='past' WHERE id='n'"],
        "DELETE FROM job_recovery WHERE job_id='n'",
    ),
    "resume becomes a dismissal": (
        {"task": "fin"},
        [RESUME, "UPDATE jobs SET attempt_id='past' WHERE id='n'"],
        "UPDATE job_recovery SET decision='dismiss' WHERE job_id='n'",
    ),
    # No DELETE trigger fires for the row a REPLACE takes out.
    "resume is replaced": (
        {"task": "fin"},
        [RESUME, "UPDATE jobs SET attempt_id='past' WHERE id='n'"],
        "INSERT OR REPLACE INTO job_recovery VALUES('n','live','resume','','keeper','2026')",
    ),
    "pause is withdrawn": (
        {"task": "fin"},
        ["UPDATE jobs SET attempt_id='paused' WHERE id='n'"],
        "UPDATE attempts SET result='{}' WHERE id='paused'",
    ),
}


def test_every_write_that_makes_a_notice_obsolete_reaches_the_next_poll(api):
    """Each case ends the kept answer by one write alone, and the claim that follows cancels the notice."""
    machine, who = computer(api)
    store = api.app.state.store
    spare = computer_named(api, "Spare Mac")[1].runner_id
    names = "n|fin|cur|late|room|ended|past|other|live|paused|z|one|two"
    failed = []
    with store.transaction() as c:
        add_bot(c, "held")
    for case, (name, (refs, arrange, change)) in enumerate(CHANGES.items()):
        ready(api, machine, ["ops"])

        def own(text, case=case):
            """The text with each row it names made this case's own."""
            text = text.replace("{runner}", who.runner_id).replace("{spare}", spare)
            return re.sub(rf"""(['"])({names})\1""", rf"\1\2-{case}\1", text)

        def run(c, sql, own=own):
            sql = own(sql)
            if found := re.match(r"UPDATE tasks .* WHERE id='(\S+)'$", sql):
                move(c, found[1], sql)
            else:
                assert c.execute(sql).rowcount == 1, sql

        with store.transaction() as c:
            c.execute("INSERT INTO assignments VALUES('held',?,1,?,?)", (who.runner_id, H.now(), H.TICO_ACTOR))
            c.execute("INSERT INTO conversations(id,created_at) VALUES(?,?)", (f"room-{case}", H.now()))
            add_task(c, f"fin-{case}")
            set_status(c, f"fin-{case}", "done")
            add_task(c, f"cur-{case}", "bot:held")
            for aid, state in (("past", "completed"), ("other", "completed"), ("live", "running")):
                add_attempt(c, f"{aid}-{case}", None, "held", who.runner_id, state)
            yielded = {"started_at": H.now(), "result": encode({"yielded": True})}
            add_attempt(c, f"paused-{case}", None, "held", who.runner_id, "interrupted", **yielded)
            body = "New task from Ana: count"
            add_notice(c, f"n-{case}", "held", f"room-{case}", json.loads(own(json.dumps(refs))), body=body)
            for sql in arrange:
                run(c, sql)
        kept = [poll(api, who)[:2] for _ in range(2)]
        with store.transaction() as c:
            run(c, change)
        answer, sweeps, _ = poll(api, who)
        claim(api, machine, "ops")
        with store.transaction() as c:
            state = c.execute("SELECT state FROM jobs WHERE id=?", (f"n-{case}",)).fetchone()[0]
            got = (kept[0][0] is not None, [n for _, n in kept], answer, sweeps, state)
            if got != (True, [1, 0], None, 1, "canceled"):
                failed.append((name, got))
            c.execute("DELETE FROM assignments WHERE bot='held'")
            c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='held'")
            c.execute("UPDATE attempts SET state='completed' WHERE bot_id='held' AND state='running'")
    assert not failed, failed


def test_every_column_the_sweep_reads_moves_the_count(api):
    """A new column in execution.obsolete_notices_sql fails here until a trigger follows it."""
    read = set()

    def authorize(action, table, column, _db, source):
        # The view reads every column it has; the sweep's own reads name the view, and its ref_ columns are parts of refs.
        if action == sqlite3.SQLITE_READ and column and source != "message_refs":
            if table == "message_refs":
                table, column = "messages", "refs" if column.startswith("ref_") else column
            read.add((table, column))
        return sqlite3.SQLITE_OK

    with api.app.state.store.read() as c:
        c.set_authorizer(authorize)
        try:
            c.execute("SELECT 1 " + execution.obsolete_notices_sql(c), ("r", H.TICO_ACTOR, H.now())).fetchall()
        finally:
            c.set_authorizer(None)
        followed = set()
        for (sql,) in c.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'row_clock_obsolete_%'"
        ):
            if found := re.search(r"AFTER UPDATE OF (\S+) ON (\w+)", sql):
                followed |= {(found[2], column) for column in found[1].split(",")}
    assert read and read == followed, (read - followed, followed - read)


def test_an_older_snapshot_and_a_writer_never_hide_a_newer_notice(api):
    _, who = computer(api)
    store = api.app.state.store

    def look(c):
        return row_clock.obsolete_notices(
            c,
            who.runner_id,
            H.now(),
            lambda: (
                c.execute(
                    "SELECT 1 " + execution.obsolete_notices_sql(c), (who.runner_id, H.TICO_ACTOR, H.now())
                ).fetchone()
                is not None
            ),
        )

    with store.transaction() as c:
        add_bot(c, "held", who.runner_id)
        c.execute("INSERT INTO conversations(id,created_at) VALUES('room',?)", (H.now(),))
        add_task(c, "open")
        add_notice(c, "n", "held", "room", {"task": "open"})
    with store.read_transaction() as old:
        old.execute(COUNT).fetchone()
        with store.transaction() as c:
            set_status(c, "open", "done")
            assert look(c)
        with store.read_transaction() as c:
            assert look(c)
        assert not look(old)
        with store.read_transaction() as c:
            assert look(c)
    # What a write that rolls back saw is not kept.
    with pytest.raises(RuntimeError), store.transaction() as c:
        set_status(c, "open", "open")
        assert not look(c)
        raise RuntimeError("roll back")
    with store.read_transaction() as c:
        assert look(c)


def runs(api, rid, tid, count):
    """`count` ended runs on the task, each started by its own notice from Tico in a room of its own, newest last. Every
    fifth room is a private one Ana belongs to; the others are the task's."""
    with api.app.state.store.transaction() as c:
        for n in range(count):
            aid, at = f"{tid}-{n:02d}", H.shift(H.now(), minutes=n - 100)
            c.execute(
                "INSERT INTO conversations(id,kind,subject,task_id,participants,created_at,scope) "
                "SELECT ?,kind,subject,task_id,participants,created_at,scope FROM conversations "
                "WHERE id=(SELECT conversation_id FROM tasks WHERE id=?)",
                (f"room-{aid}", tid),
            )
            if n % 5 == 4:
                c.execute(
                    "UPDATE conversations SET task_id=NULL,room_key=NULL,audience='members' WHERE id=?",
                    (f"room-{aid}",),
                )
                c.execute(
                    "INSERT INTO thread_members(id,thread_id,actor,added_by,created_at,updated_at) "
                    "VALUES(?,?,'human:ana','human:ana',?,?)",
                    (f"member-{aid}", f"room-{aid}", at, at),
                )
            add_notice(c, f"told-{aid}", "ops", f"room-{aid}", {"task": tid}, body=f"Told {n}", job=False)
            c.execute(
                "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
                (f"job-{aid}", f"told-{aid}", at, aid),
            )
            state = "interrupted" if n % 4 == 1 else "completed"
            add_attempt(c, aid, f"job-{aid}", "ops", rid, state, task_id=tid, created_at=at, started_at=at)
            c.execute(
                "INSERT INTO attempt_diagnostics(attempt_id,end_reason,last_event) VALUES(?,?,'tool')",
                (aid, f"End {n}"),
            )
            notes = [("diagnostic", {"fallback": "first", "text": "Older note"})]
            if n % 4 == 2:
                notes += [("diagnostic", {"fallback": "codex", "text": f"Moved {n}"}), ("diagnostic", {"other": 1})]
            if n % 4 == 1:
                notes = [("status", {"yielded": "Older pause"}), ("status", {"yielded": f"Paused {n}"})]
            if n % 4 in (0, 3):
                notes = [
                    ("tool", {"tool": "Bash", "status": "started", "item_id": "s", "summary": "wc", "background": True})
                ]
            for seq, (kind, payload) in enumerate(notes, 1):
                c.execute(
                    "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)",
                    (aid, seq, kind, encode(payload), at),
                )


def panel(api, tid, token="ana-test"):
    with traced(api) as seen:
        response = api.get(f"/api/v2/tasks/{tid}/run-view", headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json(), seen


def test_the_run_panel_reads_its_runs_together(api):
    machine, who = computer(api)
    few = post(api, "tasks", {"owner": "ops", "title": "Count a few", "body": "Count."})["id"]
    many = post(api, "tasks", {"owner": "ops", "title": "Count many", "body": "Count."})["id"]
    warm = post(api, "tasks", {"owner": "ops", "title": "Count first", "body": "Count."})["id"]
    for tid, count in ((warm, 1), (few, 5), (many, 20)):
        runs(api, who.runner_id, tid, count)
    panel(api, warm)  # what the first panel of any task reads
    five, five_sql = panel(api, few)
    twenty, twenty_sql = panel(api, many)
    print("statements for 5 runs", len(five_sql), "for 20", len(twenty_sql))
    assert (len(five["runs"]), len(twenty["runs"])) == (5, 20)
    for n, run in enumerate(reversed(twenty["runs"])):
        assert run["id"] == f"{many}-{n:02d}"
        assert (run["told"], run["end_reason"], run["last_event"]) == (f"Told {n}", f"End {n}", "tool")
        assert run["moved"] == (f"Moved {n}" if n % 4 == 2 else None)
        assert run["paused"] == (f"Paused {n}" if n % 4 == 1 else None)
        assert [s["summary"] for s in run["background"]] == (["wc"] if n % 4 in (0, 3) else [])
    assert len(five_sql) == len(twenty_sql), (len(five_sql), len(twenty_sql))


def test_the_run_panel_still_checks_each_run(api):
    """Runs in a person's own chat, and one that took in a private task, stay out of another reader's panel, and more
    hidden runs than one page is read of do not push the readable ones off it."""
    machine, who = computer(api)
    tid = post(api, "tasks", {"owner": "ops", "title": "Count", "body": "Count."})["id"]
    chat = post(api, "chat/ops", {"text": "Mine"})["conversation_id"]
    hidden = 30  # more than run_view reads together
    runs(api, who.runner_id, tid, hidden + 3)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET conversation_id=? WHERE id IN "
            f"(SELECT message_id FROM jobs WHERE attempt_id LIKE '{tid}-%' ORDER BY created_at DESC LIMIT {hidden})",
            (chat,),
        )
        add_task(c, "secret")
        c.execute("UPDATE tasks SET private=1 WHERE id='secret'")
        c.execute("UPDATE messages SET refs=? WHERE id=?", (encode({"task": "secret"}), f"told-{tid}-00"))
    assert [r["id"] for r in get(api, f"tasks/{tid}/run-view", token="cara-test")["runs"]] == [
        f"{tid}-02",
        f"{tid}-01",
    ]
    mine = get(api, f"tasks/{tid}/run-view")["runs"]
    assert [r["id"] for r in mine] == [f"{tid}-{n:02d}" for n in range(hidden + 2, hidden - 18, -1)]


def test_group_names_are_read_without_a_copy(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata VALUES('people',?)",
            (encode({"people": [], "org_groups": {"exports": {"name": "Exports", "parent": ""}}}),),
        )
        c.execute("UPDATE bot_config SET team='exports' WHERE bot='ops'")
    copies = []
    monkeypatch.setattr(usage_limits, "deepcopy", lambda value: copies.append(value) or dict(value))
    with store.read_transaction() as c:
        default = usage_limits.company(c)
        copies.clear()
        named, chains = usage_limits.groups(c, default, shared=True)
        assert usage_limits.label(c, "group:exports", default) == "the Exports group"
        assert usage_limits.members(c, "group:exports", default) == {"ops"} and chains["ops"] == ["exports"]
        assert not copies and named is views.roster(c, shared=True)["org_groups"]
        with pytest.raises(TypeError):
            named["exports"]["name"] = "Changed"
        # A caller that did not ask for the shared one still gets a copy, the same one through a pass.
        assert usage_limits.groups(c, default)[0] is usage_limits.groups(c, default)[0] is not named
        assert len(copies) == 1
