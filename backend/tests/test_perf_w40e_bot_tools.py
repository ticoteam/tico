"""Wave 40E: what `bot_tools.prime_state` keeps reads as the row SQLite answers, a bot's tools page reads the tasks its
requests name together and without tags, and a heartbeat closes every request it settles in one read and one write."""

import contextlib

import pytest

from backend import bot_settings as BS
from backend import bot_tools as BT
from backend import hubdb as H
from backend import model_subscriptions as MS
from backend import read_cache
from backend.store import encode
from backend.tests.helpers.tasks_board import api, get  # noqa: F401 - the fixture

AT = "2026-01-01T00:00:00.000000Z"
TAG_READ = H.TASK_TAGS_SQL.partition("%s")[0]
TASK_READS = (H.TASK_SQL.partition("=")[0], H.TASK_ROW_SQL.partition("=")[0])  # one task, or several with IN


@contextlib.contextmanager
def watched(opened):
    """The connection `opened` lends and the statements run on it in the block."""
    seen = []
    with opened as c:
        c.set_trace_callback(seen.append)
        try:
            yield c, seen
        finally:
            c.set_trace_callback(None)


def ask(c, rid, bot, kind, entry, task_id=None, at=None):
    c.execute(
        "INSERT INTO bot_tool_requests(id,bot,kind,service,entry,task_id,requested_by,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (rid, bot, kind, entry["service"], encode(entry), task_id, "human:ben", at or H.now()),
    )


@pytest.fixture
def computers(api):  # noqa: F811 - the fixture
    """ops on a live computer, cpo on a revoked one, cmo on none."""
    with api.app.state.store.transaction() as c:
        for bot, runner, revoked in (("ops", "r-live", None), ("cpo", "r-gone", AT)):
            c.execute("UPDATE bot_config SET repo=? WHERE bot=?", (f"acme-co/{bot}", bot))
            c.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at,revoked_at) VALUES(?,?,'ana',?,?,?)",
                (runner, runner, "hash-" + runner, AT, revoked),
            )
            c.execute(  # a trigger made the row
                "UPDATE runner_states SET readiness=?, capabilities=? WHERE runner_id=?",
                (encode({"computer": runner}), encode(["cap-" + runner]), runner),
            )
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'human:ana')",
                (bot, runner, AT),
            )
    return api.app.state.store


def test_every_row_prime_state_keeps_reads_by_place_and_by_name_as_sqlites_own(computers):
    with computers.read_transaction() as c:
        BT.prime_state(c, ["ops", "cpo", "cmo", "ghost"])
        config = BS.one(c, "ops")["config"]
        assert config != "{}"
        expected = {
            (BT.REPO_SQL, "ops"): {"repo": "acme-co/ops"},
            (BT.REPO_SQL, "cpo"): {"repo": "acme-co/cpo"},
            (BT.STATE_CONFIG_SQL, "ops"): {"config": config, "repo": "acme-co/ops"},
            (BT.STATE_CONFIG_SQL, "ghost"): None,
            (MS.RUNNER_READINESS_SQL, "r-live"): {"readiness": encode({"computer": "r-live"})},
            (MS.RUNNER_READINESS_SQL, "r-gone"): {"readiness": encode({"computer": "r-gone"})},
            (MS.RUNNER_CAPABILITIES_SQL, "r-live"): {"capabilities": encode(["cap-r-live"])},
            (MS.RUNNER_CAPABILITIES_SQL, "r-gone"): None,
        }
        for (statement, key), want in expected.items():
            assert ("one", statement, (key,)) in read_cache.cache(c), "primed, not read again"
            for row in (read_cache.one(c, statement, (key,)), c.execute(statement, (key,)).fetchone()):
                if want is None:
                    assert row is None, (statement, key)
                    continue
                assert [row[n] for n in range(len(want))] == list(want.values()) == list(tuple(row)), statement
                assert {name: row[name] for name in want} == want == dict(row), statement
                assert list(row.keys()) == list(want), statement


def test_the_tools_page_hides_unreadable_tasks_and_reads_them_together_without_tags(api, monkeypatch):  # noqa: F811
    store = api.app.state.store
    with store.transaction() as c:
        tasks = [
            H.task_create(c, "human:ben", f"Add tool {n}", "Details.", "bot:cpo", private=bool(n % 2), lint=False)["id"]
            for n in range(6)
        ]
        for n, task_id in enumerate(tasks):
            ask(c, f"q{n}", "ops", "add", {"service": f"svc{n}"}, task_id)
    snapshot, seen, changed = store.read_transaction, [], []

    @contextlib.contextmanager
    def read_transaction():
        with watched(snapshot()) as (c, ran):
            before = c.total_changes
            yield c
            changed.append(c.total_changes - before)
        seen.extend(ran)

    monkeypatch.setattr(store, "read_transaction", read_transaction)
    for token, hidden in (("ben-test", set()), ("priya-test", {1, 3, 5})):
        seen.clear()
        page = get(api, "bots/ops/tools", token=token)
        shown = {t["id"]: (t.get("task_id"), t.get("pending")) for t in page["tools"] if t["id"].startswith("pending-")}
        assert shown == {
            f"pending-q{n}": (None, None) if n in hidden else (task_id, "add") for n, task_id in enumerate(tasks)
        }
        assert sum(sql.startswith(TASK_READS) for sql in seen) == 1
        assert not any(sql.startswith(TAG_READ) for sql in seen)
    assert changed and not any(changed)  # the page only reads


def test_a_report_settles_every_bots_requests_in_one_read_and_one_write(api):  # noqa: F811
    store = api.app.state.store
    old, new = H.shift(H.now(), seconds=-700), H.shift(H.now(), seconds=-500)
    reads = {"service": "posthog", "can": ["read"]}
    with store.transaction() as c:
        ask(c, "ops-add-listed", "ops", "add", {"service": "Slack"})
        ask(c, "ops-add-missing", "ops", "add", {"service": "github"}, at=old)
        ask(c, "ops-remove-gone", "ops", "remove", {"service": "notion"}, at=new)
        ask(c, "ops-remove-listed", "ops", "remove", {"service": "slack"}, at=old)
        ask(c, "ops-update-made", "ops", "update", reads)
        ask(c, "ops-update-waiting", "ops", "update", {**reads, "can": ["read", "write"]}, at=old)
        ask(c, "cpo-remove-old", "cpo", "remove", {"service": "slack"}, at=old)
        ask(c, "cpo-remove-new", "cpo", "remove", {"service": "slack"}, at=new)
        ask(c, "cpo-add-old", "cpo", "add", {"service": "slack"}, at=old)
        ask(c, "cmo-remove-old", "cmo", "remove", {"service": "slack"}, at=old)

    def settle(reported, **how):
        """The requests this report closed, and how many statements read and wrote them."""
        with watched(store.transaction()) as (c, seen):
            before = pending(c)
            seen.clear()
            BT.reconcile(c, reported, **how)
            ran = [sql for sql in seen if "bot_tool_requests" in sql]
            # Each text once: the trace may repeat a statement for the triggers it fires.
            counts = [len({sql for sql in ran if sql.startswith(verb)}) for verb in ("SELECT", "UPDATE")]
            assert reported or seen == []
            return before - pending(c), counts

    def pending(c):
        return {row[0] for row in c.execute("SELECT id FROM bot_tool_requests WHERE state='pending'")}

    assert settle({}) == (set(), [0, 0])
    # cpo's computer lists nothing, so only a removal past ten minutes closes; cmo is not in the report.
    report = {"ops": [{"service": "slack"}, reads, "junk"], "cpo": None}
    closed = {"ops-add-listed", "ops-remove-gone", "ops-update-made", "cpo-remove-old"}
    assert settle(report) == (closed, [1, 1])
    assert settle(report) == (set(), [1, 0])
    # A complete report is believed at once, and only for the bots it covers.
    assert settle({"cpo": [], "cmo": [{"service": "slack"}]}, complete=True) == ({"cpo-remove-new"}, [1, 1])
    with store.read() as c:
        states = dict(c.execute("SELECT id,state FROM bot_tool_requests").fetchall())
    waiting = {"ops-add-missing", "ops-remove-listed", "ops-update-waiting", "cpo-add-old", "cmo-remove-old"}
    assert states == {**dict.fromkeys(closed | {"cpo-remove-new"}, "done"), **dict.fromkeys(waiting, "pending")}
