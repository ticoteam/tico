"""An agent whose turns its Paid by signs in is not "not ready" in Health, and one its computer truly cannot start leaves
for another computer of its Pool that can."""

import pytest

from backend import cloud_machines as CM
from backend import agent_subscriptions, health, login_holds, queue_refusals, runner_online
from backend import pool_scheduler as scheduler
from backend.store import H, encode
from backend.tests.helpers.api import post
from backend.tests.helpers.cloud_machines import cloud, work, write_transactions  # noqa: F401 - cloud is a fixture
from backend.tests.helpers.cloud_machines_shared import balance, base_computer
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import add as add_plan
from backend.tests.helpers.model_subscriptions import codex_file, company, machine, on, pick
from backend.tests.helpers.pools import GB, add, away, host, pool, where
from backend.tests.helpers.statement_scope import measuring, recorder

MODEL = "claude-sonnet-5-5"
SIGNED_OUT = {
    "ready": False,
    "runtime": "claude",
    "harness": "claude",
    "model": MODEL,
    "sign_in": "missing",
    "repository_present": True,
    "configuration_valid": True,
    "published": True,
    "problems": ["Claude login required"],
}
NO_CHECKOUT = {
    **SIGNED_OUT,
    "sign_in": "ready",
    "repository_present": False,
    "published": None,
    "problems": ["No clone"],
}


def says(api, computer, *, claude="ready", installed=True, free=70, **bots):
    """What the computer reports: its Claude sign-in, its disk and its row on each of these bots."""
    tool = {"installed": installed, "state": "idle"}
    document = {
        "schema_version": 1,
        "isolated": False,
        "harnesses": {"claude-code": tool},
        "runtimes": {"claude": {"installed": installed, "authenticated": claude}},
        "disk": {"total_bytes": 100 * GB, "free_bytes": free * GB},
        "bots": bots,
    }
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=?,last_seen_at=? WHERE runner_id=?",
            (encode(document), H.now(), computer["runner_id"]),
        )


# ----------------------------------------------------------------------------- Health


def paid_by(api, **row):
    """ops on a plan, on a computer with no Claude sign-in of its own; returns (computer, plan id)."""
    setup(api)
    company(api)
    on(api, "ops", "claude", MODEL)
    computer = machine(api)
    plan = add_plan(api)["id"]
    pick(api, "ops", "claude", plan)
    says(api, computer, claude="missing", ops={**SIGNED_OUT, **row})
    return computer, plan


def queued_since(api, minutes):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE jobs SET created_at=? WHERE bot_id='ops' AND state='queued'", (H.shift(H.now(), minutes=-minutes),)
        )


def shown(api, statements=None):
    """(slow, stuck) as Health lists ops, on the claim's rows it reads once for every bot."""
    store = api.app.state.store
    with store.read_transaction() as c:
        if statements is not None:
            c.set_trace_callback(recorder(statements))
        try:
            loads = health._prime_claims(c, store.settings)
            online = {r["id"] for r in runner_online.online_rows(c)}
            if statements is None:
                _, slow, stuck = health._waiting(c, online, store.settings, None, loads)
            else:
                with measuring(statements):
                    _, slow, stuck = health._waiting(c, online, store.settings, None, loads)
        finally:
            c.set_trace_callback(None)
    return [r for r in slow if r["bot"] == "ops"], [r for r in stuck if r["bot"] == "ops"]


def test_work_a_plan_signs_in_is_not_stuck_and_costs_health_no_read(api):
    paid_by(api)
    post(api, "chat/ops", {"text": "Please check the totals."})
    assert shown(api) == ([], [])
    statements = []
    shown(api, statements)
    assert statements and not [q for q in statements if "FROM agent_subscriptions" in q]


def test_a_plan_at_its_limit_is_the_reason_not_the_computers_missing_sign_in(api):
    _, plan = paid_by(api)
    post(api, "chat/ops", {"text": "Please check the totals."})
    with api.app.state.store.transaction() as c:
        login_holds.record(c, "", login_holds.subscription_login(plan), "claude", H.now(), error="usage limit reached")
    queued_since(api, 30)
    slow, stuck = shown(api)
    assert [r["reason"] for r in stuck] == ["payer_wait"]
    assert [r["reason"] for r in slow] == ["payer_wait"]


def test_a_snoozed_tasks_notice_rests_and_is_not_stuck(api):
    paid_by(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Wait for a decision", "", "bot:ops", private=False, lint=False)
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops' AND state='queued'")
        notice = H._wake(c, H.task(c, task["id"]), "bot:ops", "A related task moved.", {"wake": "update"})
        H.task_snooze(c, "human:ana", task["id"], "Approve the plan first.")
        # A job that exists anyway, as a deferred delivery's deadline does: the snooze took back the engine's wakes.
        c.execute("UPDATE jobs SET state='queued' WHERE message_id=?", (notice["id"],))
    queued_since(api, 240)
    slow, stuck = shown(api)
    assert stuck == []
    assert [(r["reason"], r["resting"]) for r in slow] == [("task_wait", True)]


@pytest.mark.parametrize("missing", ["checkout", "settings", "tool", "plan", "plan_for_this_tool"])
def test_what_a_plan_does_not_cover_is_still_not_ready(api, missing):
    row = {"checkout": {"repository_present": False}, "settings": {"configuration_valid": False}}.get(missing, {})
    computer, _ = paid_by(api, **row)
    if missing == "tool":
        says(api, computer, claude="missing", installed=False, ops=SIGNED_OUT)
    if missing in ("plan", "plan_for_this_tool"):
        pick(api, "ops", "claude")
    if missing == "plan_for_this_tool":
        pick(api, "ops", "codex", add_plan(api, "codex_login", codex_file(), name="Company ChatGPT")["id"])
        with api.app.state.store.read() as c:
            assert list(agent_subscriptions.picks(c, "ops")) == ["codex"]
    post(api, "chat/ops", {"text": "Please check the totals."})
    assert [(r["reason"], r["problem"]) for r in shown(api)[1]] == [("not_ready", "Claude login required")]


# ----------------------------------------------------------------------------- the Pool


def refused(cloud, *minutes):  # noqa: F811
    """The scheduler's looks at the queue, this many minutes ago each."""
    with cloud.store.transaction() as c:
        for ago in minutes:
            queue_refusals.observe(c, cloud.store.settings, CM.stamp(cloud.at[0] - 60 * ago))


def not_ready(cloud, row=SIGNED_OUT, claude="missing", looks=(11, 7, 3, 0), sibling=True):  # noqa: F811
    """ops with queued work on a Pool computer that cannot start it, beside one that can; returns (Pool, here, there)."""
    api = cloud.api
    company(api)
    on(api, "ops", "claude", MODEL)
    pid = pool(api)
    here = add(api, pid)
    there = add(api, pid) if sibling else None
    host(api, pid, here, "ops")
    says(api, here, claude=claude, ops=row)
    if there:
        says(api, there)
    work(cloud)
    with cloud.store.transaction() as c:
        c.execute("UPDATE assignments SET updated_at=?", (CM.stamp(cloud.at[0] - 86400),))
    refused(cloud, *looks)
    with cloud.store.read() as c:
        assert queue_refusals.state(c, "ops")["reason"] == "not_ready"
    return pid, here, there


def looked(cloud, monkeypatch):  # noqa: F811
    """The write transactions one look over the Pools opens, as the manager runs it."""
    with monkeypatch.context() as patched:
        opened = write_transactions(cloud.store, patched)
        cloud.store.write_if_due(lambda c: scheduler.balance(c, cloud.execution, cloud.at[0], (), True))
    return len(opened)


@pytest.mark.parametrize("row,claude", [(SIGNED_OUT, "missing"), (NO_CHECKOUT, "ready")])
def test_a_bot_its_computer_cannot_start_moves_to_one_that_can(cloud, monkeypatch, row, claude):  # noqa: F811
    _, here, there = not_ready(cloud, row, claude)
    assert looked(cloud, monkeypatch) == 1
    assert where(cloud.api) == there["runner_id"]
    with cloud.store.read() as c:
        [moved] = c.execute("SELECT detail FROM events WHERE action='cloud_machine.base_moved'").fetchall()
        assert H._json(moved[0], {}) == {
            **{"from": here["runner_id"], "to": there["runner_id"]},
            **{"reason": "not_ready", "jobs": 1},
        }
        assert c.execute("SELECT state FROM jobs WHERE bot_id='ops'").fetchone()[0] == "queued"
    assert looked(cloud, monkeypatch) == 0


@pytest.mark.parametrize("looks", [(9, 5, 1), (20, 16, 12)])
def test_a_refusal_that_is_young_or_no_longer_seen_moves_nothing(cloud, monkeypatch, looks):  # noqa: F811
    _, here, _ = not_ready(cloud, looks=looks)
    assert looked(cloud, monkeypatch) == 0 and where(cloud.api) == here["runner_id"]


def test_a_sign_in_repaired_since_the_last_look_keeps_the_bot(cloud, monkeypatch):  # noqa: F811
    _, here, _ = not_ready(cloud)
    says(cloud.api, here, ops={**SIGNED_OUT, "ready": True, "sign_in": "ready", "problems": []})
    assert looked(cloud, monkeypatch) == 0 and where(cloud.api) == here["runner_id"]


def unpublished(cloud, c, here):  # noqa: F811
    c.execute(
        "UPDATE runner_states SET readiness=json_set(readiness,'$.bots.ops.published',json('false')) WHERE runner_id=?",
        (here["runner_id"],),
    )


def unpublished_and_not_checked_out(cloud, c, here):  # noqa: F811
    unpublished(cloud, c, here)
    c.execute(
        "UPDATE runner_states SET readiness=json_set(readiness,'$.bots.ops.repository_present',json('false')) "
        "WHERE runner_id=?",
        (here["runner_id"],),
    )


def pinned(cloud, c, here):  # noqa: F811
    c.execute("INSERT INTO assignment_pins(bot) VALUES('ops')")


def running(cloud, c, here):  # noqa: F811
    c.execute(
        "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,lease_until) "
        "VALUES('live','ops',?,'running',?,?,?)",
        (here["runner_id"], H.now(), H.now(), H.shift(H.now(), minutes=5)),
    )


def holding_a_worktree(cloud, c, here):  # noqa: F811
    task = H.task_create(c, "human:ana", "Work", "Keep checkout", "bot:ops")
    c.execute(
        """INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,branch,path,detail)
        VALUES(?,?,'worktree','',?,'present','bot:ops',?,'Acme/product','tico/work','tasks/work',?)""",
        (H.new_id(), task["id"], H.now(), here["runner_id"], encode({"owner": "bot:ops", "checkout_state": "ready"})),
    )


def on_its_own_machine(cloud, c, here):  # noqa: F811
    c.execute(
        "INSERT INTO cloud_machines(bot,mode,placement,runner_id,updated_at) VALUES('ops','cloud','own',?,?)",
        (here["runner_id"], H.now()),
    )


@pytest.mark.parametrize(
    "tied",
    [unpublished, unpublished_and_not_checked_out, pinned, running, holding_a_worktree, on_its_own_machine],
    ids=lambda f: f.__name__,
)
def test_a_bot_tied_to_its_computer_stays_and_the_look_writes_nothing(cloud, monkeypatch, tied):  # noqa: F811
    _, here, _ = not_ready(cloud)
    with cloud.store.transaction() as c:
        tied(cloud, c, here)
    assert looked(cloud, monkeypatch) == 0 and where(cloud.api) == here["runner_id"]


@pytest.mark.parametrize("sibling", ["none", "signed out", "no tool", "offline", "low disk", "full"])
def test_with_no_computer_that_can_take_it_nothing_moves_or_is_written(cloud, monkeypatch, sibling):  # noqa: F811
    api = cloud.api
    _, here, there = not_ready(cloud, sibling=sibling != "none")
    if sibling == "signed out":
        says(api, there, claude="missing")
    elif sibling == "no tool":
        says(api, there, installed=False)
    elif sibling == "offline":
        away(api, there, 900)
    elif sibling == "low disk":
        says(api, there, free=12)
    elif sibling == "full":
        with cloud.store.transaction() as c:
            c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (there["runner_id"],))
    assert looked(cloud, monkeypatch) == 0 and where(api) == here["runner_id"]


def test_a_sleeping_paid_machine_is_not_woken_for_it(cloud, monkeypatch):  # noqa: F811
    api = cloud.api
    pid, here, _ = not_ready(cloud, sibling=False)
    paid = add(api, pid, paid=base_computer(cloud, CM.SHARED, 75, hq=True))
    says(api, paid)
    away(api, paid, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
    cloud.hq.machines["m-_shared"]["state"] = "stopped"
    with cloud.store.read() as c:
        assert [m["id"] for m in scheduler.options(c, pid, "ops")][-1] == paid["runner_id"], (
            "an offline bot could go there"
        )
    assert looked(cloud, monkeypatch) == 0 and where(api) == here["runner_id"]
    cloud.tick()
    assert where(api) == here["runner_id"] and not {"start", "create"} & set(cloud.hq.actions())


def test_a_bot_that_can_start_nowhere_does_not_go_round_the_pool(cloud):  # noqa: F811
    api = cloud.api
    _, here, there = not_ready(cloud)
    balance(cloud)
    assert where(api) == there["runner_id"]
    says(api, here)
    says(api, there, claude="missing", ops=SIGNED_OUT)

    def an_hour_later(hours):
        cloud.at[0] += 3600 * hours
        refused(cloud, 11, 7, 3, 0)
        balance(cloud)
        return where(api)

    assert an_hour_later(1) == there["runner_id"], "It moved for this an hour ago"
    assert an_hour_later(5) == here["runner_id"]
