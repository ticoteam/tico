"""History must not dominate idle scheduler polls or the queue's privacy check."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from backend import automations, go_live, heartbeat, maintenance, scheduler
from backend.store import encode
from backend.tests.helpers.task_privacy_reads import traced

AT = datetime(2026, 12, 1, tzinfo=timezone.utc)
NOW = scheduler.stamp(AT)


@pytest.fixture
def ctx(api):
    return heartbeat.Context(scheduler.Scheduler(api.app.state.store, api.app.state.execution), AT)


def history(c):
    c.execute(
        "INSERT INTO maintenance_runs(id,occurrence_key,trigger,started_at,heartbeat_at) "
        "VALUES('cycle','cycle','schedule',?,?)",
        (NOW, NOW),
    )
    c.executemany(
        "INSERT INTO maintenance_run_steps(id,maintenance_run_id,step,status,started_at) VALUES(?,'cycle',?,?,?)",
        [(i, "update", ("ran", "skipped", "failed")[i % 3], NOW) for i in range(900)]
        + [("a", "update", "pending", NOW), ("b", "learn", "pending", NOW)],
    )
    c.executemany(
        "INSERT INTO update_queue(id,bot,kind,day,rank,state) VALUES(?,?,'update',?,1,?)",
        [(i, f"bot-{i}", f"2026-10-{i % 30 + 1:02}", "done") for i in range(900)]
        + [("a", "ops", "2026-12-02", "queued"), ("b", "finance", "2026-12-01", "sent")],
    )
    c.executemany(
        "INSERT INTO automation_mail_actions(id,automation_id,mailbox,msg_id,action,args,state,created_at,claimed_at) "
        "VALUES(?,'auto','box',?,'archive','{}',?,?,?)",
        [(i, i, "done", NOW, None) for i in range(900)] + [("a", "a", "claimed", NOW, NOW)],
    )
    c.executemany(
        "INSERT INTO automation_runs(id,automation_id,version,started_at,status,finished_at,claimed_at,wake_at) "
        "VALUES(?,?,1,?,?,?,?,?)",
        [(i, f"auto-{i % 50}", NOW, ("ok", "skipped", "failed")[i % 3], NOW, None, None) for i in range(900)]
        + [
            ("a", "auto", NOW, "running", None, NOW, None),
            ("b", "auto", NOW, "skipped", NOW, NOW, None),
            ("c", "auto", NOW, "waiting", None, None, NOW),
            ("d", "auto", NOW, "failed", NOW, None, NOW),
        ],
    )


def test_poll_plans_before_and_after_analyze(api, ctx):
    # Capture the idle path before adding work that would short-circuit later probes.
    with ctx.store.transaction() as c:
        automations.ensure_builtins(c, settings=ctx.settings)
        automations.sync_system_mirrors(c)
        c.execute("UPDATE automations SET enabled=0")

    def polls():
        with ctx.store.read() as c:
            assert not automations._tick_needs_write(c, AT, NOW, ctx.settings)
            assert not scheduler._updates_due(c, AT, build=False)
        maintenance._complete_updates(ctx.store)
        with ctx.store.transaction() as c:
            c.execute(
                "INSERT INTO automation_runs(id,automation_id,version,started_at,status,wake_at) "
                "VALUES('due','auto',1,?,'waiting',?)",
                (NOW, NOW),
            )
        automations.tick(ctx.store, AT, drain=False)

    _, statements = traced(api, polls)
    statements = list(dict.fromkeys(statements))
    expected = {
        "WHERE status='running' AND claimed_at": ("automation_runs_claimed", 2),
        "WHERE status='skipped' AND claimed_at": ("automation_runs_claimed", 2),
        "WHERE status='waiting' AND wake_at<=": ("automation_runs_wake", 2),
        "FROM automation_mail_actions WHERE state='claimed'": ("automation_mail_claimed", 2),
        "FROM maintenance_run_steps WHERE step='update'": ("maintenance_run_steps_pending", 1),
        "SELECT 1 FROM update_queue": ("update_queue_open", 3),
    }
    queries = {}
    for fragment, (index, count) in expected.items():
        matches = [s for s in statements if fragment in s]
        assert len(matches) == count, (fragment, matches)
        queries.update(dict.fromkeys(matches, index))
    # Intake also checks held runs, so its full query can seek by automation_id instead.
    (intake,) = [s for s in statements if s.startswith("SELECT DISTINCT automation_id FROM automation_runs")]
    queries[intake] = "SEARCH automation_runs"
    queries["SELECT 1 FROM automation_runs WHERE status='failed' AND wake_at<=? LIMIT 1"] = "automation_runs_wake"
    failures = []
    with ctx.store.transaction() as c:
        history(c)
        for stats in ("fresh", "analyzed"):
            if stats == "analyzed":
                c.execute("ANALYZE")
            for sql, index in queries.items():
                params = (NOW,) if "?" in sql else ()
                plan = " | ".join(row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql, params))
                print(stats, sql.split(" WHERE ")[-1][:60], plan)
                if "SCAN " in plan or "SEARCH " not in plan or index not in plan:
                    failures.append((stats, sql, plan))
    assert not failures


def queue(c, count):
    for fid, bot, audience in (("open", "ops", {"everyone": True}), ("listed", "finance", {"people": ["ben"]})):
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,first_activity_at,last_activity_at) "
            "VALUES(?,?,'bot',?,?,'page','tico_blob',?,?)",
            (fid, bot, fid, fid, NOW, NOW),
        )
        c.execute(
            "INSERT INTO pages(file_id,audience,own_permissions,created_at,updated_at) VALUES(?,?,1,?,?)",
            (fid, encode(audience), NOW, NOW),
        )
    expected = {}
    for i in range(count):
        tid, mid, job = f"task-{i}", f"message-{i}", f"job-{i}"
        private, listed = i % 4 == 1, i % 4 == 2
        c.execute(
            "INSERT INTO tasks(id,title,private,requester_id,owner_id,created_at,updated_at) "
            "VALUES(?,'Review',?,'human:ben','human:ben',?,?)",
            (tid, private, NOW, NOW),
        )
        room, parent = f"room-{i}", f"parent-{i}"
        c.execute("INSERT INTO conversations(id,kind,created_at) VALUES(?,'chat',?)", (room, NOW))
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
            "VALUES(?,?,'human:ben','bot:ops','say','See page',?,?)",
            (parent, room, encode({"target": {"file": "listed" if listed else "open"}}), NOW),
        )
        c.execute(
            "INSERT INTO messages(id,conversation_id,in_reply_to,sender_id,recipient_id,kind,body,refs,created_at) "
            "VALUES(?,?,?,'human:ben','bot:ops','say','Review this',?,?)",
            (mid, room, parent, encode({"task": tid}), NOW),
        )
        c.execute("INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,'ops',?)", (job, mid, NOW))
        expected[job] = "canceled" if private or listed else "queued"
    return expected


@pytest.mark.parametrize("count", [8, 40, 64])
def test_drop_unreadable_batches_only_the_read(api, ctx, count):
    with ctx.store.transaction() as c:
        expected = queue(c, count)
    _, trace = traced(api, lambda: scheduler.step_drop_unreadable(ctx))
    statements = trace[trace.index("BEGIN") + 1 : trace.index("COMMIT")]
    print(count, "jobs,", len(statements), "read statements")
    with ctx.store.read() as c:
        assert dict(c.execute("SELECT id,state FROM jobs WHERE id LIKE 'job-%'")) == expected
    assert sorted(step for _, _, step in ctx.holds) == sorted(
        "drop_unreadable:" + job for job, state in expected.items() if state == "canceled"
    )
    # The first window includes the snapshot's shared lookups. A second window adds only batch reads.
    assert len(statements) <= (28 if count <= 50 else 36), statements


def pending(c, bot, **record):
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (go_live.PREFIX + bot, encode(record)))


def test_idle_go_live_never_takes_the_writer(api, ctx):
    def idle():
        (_, quiet), statements = traced(api, lambda: scheduler.step_go_live_expiry(ctx))
        assert quiet
        assert "BEGIN IMMEDIATE" not in statements

    idle()
    with ctx.store.transaction() as c:
        pending(c, "ops", requested_at=NOW)
        pending(c, "finance", failed={"code": "expired"})
    idle()
    assert not ctx.holds


def test_go_live_rechecks_under_one_timed_write(ctx, monkeypatch):
    due = scheduler.stamp(AT - timedelta(days=go_live.EXPIRY_DAYS))
    with ctx.store.transaction() as c:
        pending(c, "ops", requested_at=due)
        pending(c, "finance", requested_at="invalid")
        pending(c, "cpo", requested_at=due)
    locked = ctx.locked

    @contextmanager
    def renewed_before_lock(step):
        with ctx.store.transaction() as c:
            c.execute(
                "UPDATE registry_metadata SET value=? WHERE key=?",
                (encode({"requested_at": NOW}), go_live.PREFIX + "cpo"),
            )
        with locked(step) as c:
            yield c

    monkeypatch.setattr(ctx, "locked", renewed_before_lock)
    assert not scheduler.step_go_live_expiry(ctx)[1]
    assert scheduler.step_go_live_expiry(ctx)[1]
    assert [step for _, _, step in ctx.holds] == ["go_live_expiry"]
    with ctx.store.read() as c:
        records = {bot: row for _, bot, row in go_live.rows(c)}
        assert records["cpo"] == {"requested_at": NOW}
        assert records["ops"]["failed"]["code"] == records["finance"]["failed"]["code"] == "expired"
