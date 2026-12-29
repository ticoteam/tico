import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend import (
    bot_settings as BS,
    bot_stops,
    cloud_machines,
    cloud_machines_manager,
    compute_pool,
    execution,
    gateway_connection,
    hubdb_pools as pools,
    hybrid_cloud,
    models,
    models_preset,
    plan_exits,
    providers,
    start_places,
    worktree_waits,
)
from backend.scheduler import Scheduler
from backend.store import H, digest, encode
from backend.tests.helpers.api import assign, claim, expire, get, headers, post, put, runner, settled
from backend.tests.helpers.cloud_machines import SIZES, FakeHQ, write_transactions
from backend.tests.helpers.login_holds import events
from backend.tests.helpers.model_subscriptions import add, on, pick

from backend.tests.helpers.turns_at_once import set_computer
from backend.tests.helpers.compute_pool import heartbeat, machine, prepare, saturate_base, SWITCH, PREP

REAL_BASE_BUSY = compute_pool.base_busy
AUTOSCALE = "settings/burst-autoscale"


@pytest.fixture
def fleet(api, monkeypatch):
    # Tests that exercise the real gate can leave waits recorded on an advanced clock.
    monkeypatch.setattr(compute_pool, "_BASE_WAITS", {})
    # Base is busy unless a test says otherwise: the gate itself is tested on its own (base_busy).
    monkeypatch.setattr(compute_pool, "base_busy", lambda *_: True)
    store = api.app.state.store
    base, burst = machine(api, "_shared"), machine(api, "_burst:1")
    on(api, "ops", "codex", providers.recommended("openai", "codex"))
    assign(api, base, "ops")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='acme/ops' WHERE bot='ops'")
    return store, base, burst


def queue(api, text="Take the next turn"):
    return post(api, "chat/ops", {"text": text})


def queue_prepared(api, burst):
    put(api, SWITCH, {"enabled": True})
    queue(api)
    return prepare(api, burst)


def placement(store):
    with store.read() as c:
        return tuple(c.execute("SELECT runner_id,generation FROM assignments WHERE bot='ops'").fetchone())


def test_setting_defaults_off_and_is_admin_only(api, fleet):
    store, base, burst = fleet
    assert get(api, SWITCH) == {"enabled": False}
    get(api, SWITCH, token="cara-test", expected=403)
    put(api, SWITCH, {"enabled": True}, token="cara-test", expected=403)
    body = heartbeat(api, burst)
    before = models.Heartbeat.model_validate(body).model_dump()
    before["readiness"]["bots"]["ops"].pop("burst_preparation", None)
    path = "/api/v2/runners/heartbeat"
    with store.transaction() as c:
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            ("runner:" + burst["runner_id"], path, "legacy-beat", digest(encode(before)), '{"legacy":true}', H.now()),
        )
    assert post(api, "runners/heartbeat", body, burst["token"], key="legacy-beat")["legacy"]
    queue(api)
    assert get(api, PREP, token=burst["token"]) == []
    assert claim(api, burst, "ops") is None
    assert placement(store) == (base["runner_id"], 1)
    assert claim(api, base, "ops")["generation"] == 1


def test_assignment_replays_a_key_from_before_pinning(api, fleet):
    store, base, _ = fleet
    body = {"runner_id": base["runner_id"], "expected_generation": 0}
    path = "bots/ops/assignment"
    with store.transaction() as c:
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            (
                "human:ana",
                "/api/v2/" + path,
                "old-assignment",
                digest(encode({**body, "on_behalf_of": None})),
                '{"generation":1}',
                H.now(),
            ),
        )
    assert post(api, path, body, key="old-assignment") == {"generation": 1}
    assert placement(store) == (base["runner_id"], 1)


def test_two_burst_claims_commit_only_one_assignment_and_reservation(api, fleet):
    store, _, burst = fleet
    other = machine(api, "_burst:2")
    queue_prepared(api, burst)
    assert get(api, PREP, token=other["token"]) == []
    with store.transaction() as c:
        c.execute("UPDATE cloud_machines SET state='starting' WHERE bot='_burst:1'")
    prepare(api, other)
    with store.transaction() as c:
        c.execute("UPDATE cloud_machines SET state='running' WHERE bot='_burst:1'")
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda r: claim(api, r, "ops"), (burst, other)))
    (winner,) = [attempt for attempt in claims if attempt]
    rid = (burst, other)[claims.index(winner)]["runner_id"]
    assert winner["start_reserved"] and winner["generation"] == 2
    assert placement(store) == (rid, 2)
    with store.read() as c:
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT a.runner_id,a.generation,a.id,p.start_until IS NOT NULL "
                "FROM attempts a JOIN start_places p ON p.attempt_id=a.id WHERE a.bot_id='ops'"
            )
        ] == [(rid, 2, winner["id"], 1)]
        assert c.execute("SELECT placement FROM cloud_machines WHERE bot='ops'").fetchone()[0] == "shared"


@pytest.mark.parametrize("invalid", ["configuration_valid", "repository_present"])
def test_preparation_rotates_past_failed_checkouts(api, fleet, invalid):
    store, base, burst = fleet
    for bot in ("cpo", "finance"):
        on(api, bot, "codex", providers.recommended("openai", "codex"))
        assign(api, base, bot)
        with store.transaction() as c:
            c.execute("UPDATE bot_config SET repo=? WHERE bot=?", (f"acme/{bot}", bot))
    base_check = heartbeat(api, base)["readiness"]["bots"]["ops"]
    heartbeat(api, base, bots={bot: base_check for bot in ("ops", "cpo", "finance")})
    # An idle worker has no assignments or preparation reports yet.
    heartbeat(api, burst, bots={})
    put(api, SWITCH, {"enabled": True})
    for bot in ("ops", "cpo", "finance"):
        post(api, f"chat/{bot}", {"text": "Take the next turn"})

    for bot in ("ops", "cpo"):
        (entry,) = get(api, PREP, token=burst["token"])
        assert entry["bot"] == bot
        # Older runners can stamp a ticket on an invalid checkout. An origin mismatch has no ticket.
        report = (
            {**base_check, "burst_preparation": entry["burst_preparation"], invalid: False}
            if bot == "ops"
            else base_check
        )
        heartbeat(api, burst, bots={bot: report})
        assert claim(api, burst, bot) is None

    assert prepare(api, burst)["bot"] == "finance"
    assert claim(api, burst, "finance")["burst_repository"] == "acme/finance"


def test_refused_reservation_rolls_back_the_entire_claim(api, fleet, monkeypatch):
    store, base, burst = fleet
    queue_prepared(api, burst)
    monkeypatch.setattr(start_places, "admit", lambda *args: {"reserved": False})
    assert claim(api, burst, "ops") is None
    assert placement(store) == (base["runner_id"], 1)
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM attempts WHERE bot_id='ops'").fetchone()[0] == 0
        assert c.execute("SELECT state FROM jobs WHERE bot_id='ops'").fetchone()[0] == "queued"


@pytest.mark.parametrize("reason", ["pin", "voice", "live", "unresolved", "task_turn", "own_machine"])
def test_excluded_work_stays_on_base(api, fleet, reason):
    store, base, burst = fleet
    queue_prepared(api, burst)
    if reason == "pin":
        post(api, "bots/ops/assignment", {"runner_id": base["runner_id"], "expected_generation": 1, "pinned": True})
        assert get(api, "bots/ops")["assignment"]["pinned"] is True
    if reason in ("live", "unresolved"):
        active = claim(api, base, "ops")
        queue(api)
        if reason == "unresolved":
            with store.transaction() as c:
                c.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (active["job_id"],))
                c.execute("UPDATE attempts SET state='expired' WHERE id=?", (active["id"],))
    with store.transaction() as c:
        if reason == "voice":
            c.execute(
                "UPDATE messages SET refs=json_set(refs,'$.live_meeting',json(?)) "
                "WHERE id IN (SELECT message_id FROM jobs WHERE bot_id='ops')",
                ('{"voice_call":"test"}',),
            )
        if reason == "task_turn":
            task = H.task_create(c, "human:ana", "Work", "Keep a checkout", "bot:ops")
            c.execute(
                "UPDATE messages SET refs=json_set(refs,'$.task',?) WHERE id IN (SELECT message_id FROM jobs)",
                (task["id"],),
            )
        if reason == "own_machine":
            c.execute("UPDATE cloud_machines SET placement='own' WHERE bot='ops'")
    assert get(api, PREP, token=burst["token"]) == []
    assert claim(api, burst, "ops") is None
    assert placement(store)[0] == base["runner_id"]


@pytest.mark.parametrize("outcome", ["completed", "interrupted", "expired", "late", "revoke", "gone", "no_base"])
def test_guest_returns_when_its_turn_settles(api, fleet, outcome, monkeypatch):
    store, base, burst = fleet
    queue_prepared(api, burst)
    attempt = claim(api, burst, "ops")
    assert attempt
    manager, hq = api.app.state.cloud_machines, FakeHQ()
    manager.step(hq, "ops", cloud_machines.now())
    manager.step(hq, "_burst:1", cloud_machines.now())
    assert hq.calls == [] and placement(store) == (burst["runner_id"], 2)
    put(api, SWITCH, {"enabled": False})
    if outcome in ("completed", "expired", "late", "gone"):
        post(api, f"attempts/{attempt['id']}/started", {"thread_id": "thread"}, token=burst["token"])
    if outcome in ("expired", "late"):
        expire(api, attempt["id"])
        if outcome == "expired":
            assert claim(api, base, "ops") is None  # Sweeps the overdue attempt.
            manager.step(hq, "ops", cloud_machines.now())
            assert placement(store) == (burst["runner_id"], 2)
            assert post(api, f"attempts/{attempt['id']}/renew", {}, burst["token"])["lease_seconds"] > 0
    if outcome == "gone":
        hq = cloud_machines.HQ("", "")
        monkeypatch.setattr(
            hq,
            "call",
            lambda *_: {"machines": [{"id": "_burst:1", "key": "_burst:1", "state": "failed", "last_error": "gone"}]},
        )
        manager.sync(hq, cloud_machines.now())
    elif outcome in ("revoke", "no_base"):
        with store.transaction() as c:
            c.execute("UPDATE assignments SET generation=3 WHERE bot='ops'")
            if outcome == "no_base":
                c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), base["runner_id"]))
        assert post(api, f"computers/{burst['runner_id']}/revoke", {"confirm_assigned": True})["revoked"] == (
            outcome == "revoke"
        )
    else:
        path = f"attempts/{attempt['id']}/complete"
        body = {"outcome": "completed" if outcome in ("expired", "late") else outcome, "last_seq": 0}
        receipt = post(api, path, body, burst["token"], key="completion")
        assert post(api, path, body, burst["token"], key="completion") == receipt
    expected = (burst["runner_id"], 4) if outcome == "no_base" else (base["runner_id"], 4 if outcome == "revoke" else 3)
    assert placement(store) == expected
    with store.read() as c:
        assert bool(c.execute("SELECT 1 FROM burst_guests").fetchone()) == (outcome == "no_base")
        if outcome in ("expired", "late"):
            assert c.execute("SELECT state FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0] == "completed"
        if outcome == "no_base":
            assert c.execute("SELECT return_pending FROM burst_guests").fetchone()[0] == "revoke"
            assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (burst["runner_id"],)).fetchone()[0] is None
        if outcome == "gone":
            assert cloud_machines.row(c, "_burst:1")["last_error"] == "gone"
            assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (burst["runner_id"],)).fetchone()[0]
            assert c.execute("SELECT state FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0] == "uncertain"
            assert not c.execute(
                "SELECT 1 FROM registry_metadata WHERE key=?", (cloud_machines.REPLACES_KEY + "_burst:1",)
            ).fetchone()
    if outcome == "no_base":
        get(api, PREP, token=burst["token"], expected=401)
        with store.transaction() as c:
            code = cloud_machines.mint(c, "_shared", "ana")
        replacement = post(api, "runners/enroll", {"code": code, "label": "replacement", "platform": "test"})
        assert placement(store) == (replacement["runner_id"], 5)
        with store.read() as c:
            assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (burst["runner_id"],)).fetchone()[0]
            assert not c.execute("SELECT 1 FROM burst_guests").fetchone()


@pytest.mark.parametrize("runner_state", ["silent_started", "lost_reply", "restarted"])
def test_silent_guest_returns_after_restore_window(api, fleet, monkeypatch, runner_state):
    store, base, burst = fleet
    queue_prepared(api, burst)
    attempt = claim(api, burst, "ops")
    aid, job = attempt["id"], attempt["job_id"]
    started = runner_state == "silent_started"
    if started:
        post(api, f"attempts/{aid}/started", {"thread_id": "burst-thread"}, burst["token"])
    expire(api, aid)
    scheduler = Scheduler(store, api.app.state.execution)
    scheduler.tick()
    assert placement(store) == (burst["runner_id"], 2)
    with store.read() as c:
        finished_at = c.execute("SELECT finished_at FROM attempts WHERE id=?", (aid,)).fetchone()[0]
    if runner_state == "restarted":
        # The restarted runner is online and polls without this attempt among its local work.
        heartbeat(api, burst)
        assert claim(api, burst, "ops") is None
    if started:
        post(api, f"jobs/{job}/retry", {"acknowledge_uncertain_effects": True}, expected=409)
    put(api, SWITCH, {"enabled": False})
    early = H.shift(finished_at, seconds=execution.STALL_MAX - 1)
    monkeypatch.setattr(H, "now", lambda: early)
    scheduler.tick()
    assert placement(store) == (burst["runner_id"], 2)
    deadline = H.shift(finished_at, seconds=execution.STALL_MAX)
    monkeypatch.setattr(H, "now", lambda: deadline)
    scheduler.tick()
    assert placement(store) == (base["runner_id"], 3)
    with store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0] == (
            "uncertain" if started else "queued"
        )
        assert bool(compute_pool.recovery_hold(c, aid)) == started
        assert not c.execute("SELECT 1 FROM burst_guests").fetchone()
    if started:
        post(api, f"attempts/{aid}/renew", {}, burst["token"], expected=409)
        assert claim(api, base, "ops") is None
    else:
        heartbeat(api, base)
        settled(api, base)
        resumed = claim(api, base, "ops")
        assert resumed and resumed["job_id"] == job


def base_turns(store, base, limit):
    with store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=? WHERE id=?", (limit, base["runner_id"]))


def test_a_free_base_is_never_drained(api, fleet, monkeypatch):
    store, base, burst = fleet
    monkeypatch.setattr(compute_pool, "base_busy", REAL_BASE_BUSY)
    clock = [cloud_machines.now()]
    monkeypatch.setattr(cloud_machines, "now", lambda: clock[0])
    queue_prepared(api, burst)
    with store.transaction() as c:  # however long it has been queued
        c.execute("UPDATE jobs SET created_at=? WHERE state='queued'", (H.shift(H.now(), seconds=-3600),))
    assert claim(api, burst, "ops") is None  # Base could take it: it stays there
    assert placement(store) == (base["runner_id"], 1)
    saturate_base(api, store, base)
    assert claim(api, burst, "ops") is None  # Base busy from now
    clock[0] += cloud_machines.BURST_WAIT - 1
    base_turns(store, base, 2)
    assert claim(api, burst, "ops") is None  # Base has room again: its wait starts over
    base_turns(store, base, 1)
    assert claim(api, burst, "ops") is None
    clock[0] += 1
    assert claim(api, burst, "ops") is None  # BURST_WAIT since queued, but busy for only a second
    clock[0] += cloud_machines.BURST_WAIT - 1
    moved = claim(api, burst, "ops")
    assert moved and moved["burst_repository"] == "acme/ops"
    assert placement(store) == (burst["runner_id"], 2)


def test_a_paused_base_lends_no_bot_to_an_overflow_computer(api, fleet):
    _, base, burst = fleet
    queue_prepared(api, burst)
    set_computer(api, base, 0)
    assert get(api, PREP, token=burst["token"]) == [] and claim(api, burst) is None
    set_computer(api, base, 1)
    assert claim(api, burst)["bot"] == "ops"


def test_a_pool_computer_takes_a_second_bot_while_the_first_runs(api, fleet):
    store, base, burst = fleet
    on(api, "cpo", "codex", providers.recommended("openai", "codex"))
    assign(api, base, "cpo")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='acme/cpo' WHERE bot='cpo'")
    report = heartbeat(api, base)["readiness"]["bots"]["ops"]
    heartbeat(api, base, bots={"ops": report, "cpo": report})
    put(api, SWITCH, {"enabled": True})
    queue(api)
    post(api, "chat/cpo", {"text": "Take the next turn"})
    (first,) = get(api, PREP, token=burst["token"])
    heartbeat(api, burst, first)
    one = claim(api, burst, first["bot"])
    assert one
    post(api, f"attempts/{one['id']}/started", {"thread_id": "first"}, burst["token"])
    (second,) = get(api, PREP, token=burst["token"])
    assert second["bot"] != first["bot"]
    prepared = {entry["bot"]: {**report, "burst_preparation": entry["burst_preparation"]} for entry in (first, second)}
    heartbeat(api, burst, bots=prepared)
    two = claim(api, burst, second["bot"])
    assert two and two["burst_repository"] == f"acme/{second['bot']}"
    with store.read() as c:
        assert {row[0] for row in c.execute("SELECT runner_id FROM assignments WHERE bot IN ('ops','cpo')")} == {
            burst["runner_id"]
        }
        assert (
            c.execute("SELECT count(*) FROM burst_guests WHERE runner_id=?", (burst["runner_id"],)).fetchone()[0] == 2
        )


def make_sticky(api, store, burst):
    entry = queue_prepared(api, burst)
    attempt = claim(api, burst, "ops")
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "burst"}, burst["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])
    with store.read() as c:
        assert c.execute("SELECT return_pending FROM burst_guests WHERE bot='ops'").fetchone()[0] == "sticky"
    return entry, attempt


@pytest.mark.parametrize("reason", ["voice", "task", "browser_host"])
def test_a_sticky_turn_it_cannot_run_there_sends_the_bot_home_without_canceling(api, fleet, monkeypatch, reason):
    store, base, burst = fleet
    _, attempt = make_sticky(api, store, burst)
    queue(api, "Join the call")
    with store.transaction() as c:
        if reason == "task":  # its worktree stays on Base
            task = H.task_create(c, "human:ana", "Work", "Keep a checkout", "bot:ops")
            c.execute(
                "UPDATE messages SET refs=json_set(refs,'$.task',?) "
                "WHERE id IN (SELECT message_id FROM jobs WHERE bot_id='ops' AND state='queued')",
                (task["id"],),
            )
        if reason == "voice":
            c.execute(
                "UPDATE messages SET refs=json_set(refs,'$.live_meeting',json(?)) "
                "WHERE id IN (SELECT message_id FROM jobs WHERE bot_id='ops' AND state='queued')",
                ('{"voice_call":"test"}',),
            )
    if reason == "browser_host":
        from backend import browser_commands

        monkeypatch.setattr(browser_commands, "host_id", lambda _c: burst["runner_id"])
    assert claim(api, burst, "ops") is None
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)
    with store.read() as c:
        assert not c.execute("SELECT 1 FROM burst_guests").fetchone()
        assert c.execute("SELECT state FROM jobs WHERE bot_id='ops' ORDER BY created_at DESC").fetchone()[0] == "queued"


def test_a_bot_with_a_task_checkout_spills_a_chat_turn_and_its_task_turn_and_checkout_stay_on_base(api, fleet):
    """A coding bot's checkout ties only its task turns to Base: a chat turn spills, the checkout stays on Base (not
    left behind, still Base's to back up, and Base's for a new one), and a task turn sends the bot home to it."""
    from backend import worktrees as W
    from backend.auth import Identity

    store, base, burst = fleet
    with store.transaction() as c:
        task = H.task_create(c, "human:ana", "Work", "Keep a checkout", "bot:ops")
        c.execute("UPDATE jobs SET state='canceled'")  # its idle task waits on nothing
        link = H.new_id()
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,detail) "
            "VALUES(?,?,'worktree','',?,'present','bot:ops',?,'acme/ops',?)",
            (link, task["id"], H.now(), base["runner_id"], json.dumps({"owner": "bot:ops", "checkout_state": "ready"})),
        )
    _, attempt = make_sticky(api, store, burst)
    assert placement(store)[0] == burst["runner_id"]
    with store.transaction() as c:
        assert W.home_computer(c, "ops") == base["runner_id"] == worktree_waits._computer(c, "ops")["id"]
        own = Identity("runner:" + base["runner_id"], "runner", runner_id=base["runner_id"])
        assert not [a for a in W.heartbeat(c, own, [], True) if a["link_id"] == link]
        row = c.execute("SELECT computer_id,state,detail FROM task_links WHERE id=?", (link,)).fetchone()
        assert (row["computer_id"], row["state"]) == (base["runner_id"], "present")
        assert not {"left_behind", "cleanup_requested"} & json.loads(row["detail"]).keys()
    queue(api, "Carry on with the task")
    with store.transaction() as c:
        c.execute(
            "UPDATE messages SET refs=json_set(refs,'$.task',?) "
            "WHERE id IN (SELECT message_id FROM jobs WHERE bot_id='ops' AND state='queued')",
            (task["id"],),
        )
    assert claim(api, burst, "ops") is None  # held for its checkout's computer (worktree_home)
    with store.transaction() as c:
        compute_pool.send_home_base_only(c, api.app.state.store.settings)  # the manager's look
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)
    turn = claim(api, base, "ops")
    with store.read() as c:
        assert (
            c.execute(
                "SELECT json_extract(m.refs,'$.task') FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?",
                (turn["job_id"],),
            ).fetchone()[0]
            == task["id"]
        )
        row = c.execute("SELECT computer_id,state,detail FROM task_links WHERE id=?", (link,)).fetchone()
        assert (row["computer_id"], row["state"]) == (base["runner_id"], "present")
        assert json.loads(row["detail"]) == {"owner": "bot:ops", "checkout_state": "ready"}


def test_a_sticky_guests_routed_plan_turn_sends_it_home_though_the_pool_computer_passes_it_over(api, fleet):
    store, base, burst = fleet
    entry, attempt = make_sticky(api, store, burst)
    on(api, "ops", "claude", providers.recommended("anthropic", "claude"))
    heartbeat(api, base, runtime="claude")
    heartbeat(api, burst, entry, runtime="claude")
    exit_runner = runner(api)
    subscription = add(api)
    pick(api, "ops", "claude", subscription["id"])
    put(api, "model-subscriptions/plan-exits/ana", {"runner_id": exit_runner["runner_id"]})
    with store.transaction() as c:
        plan_exits.set_enabled(c, True, "human:ana")
    queue(api, "Use the plan")
    claim(api, burst, "ops")
    api.app.state.cloud_machines.burst_guests(cloud_machines.now())
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)
    with store.read() as c:
        assert not c.execute("SELECT 1 FROM burst_guests").fetchone()
        assert c.execute("SELECT state FROM jobs WHERE bot_id='ops' ORDER BY created_at DESC").fetchone()[0] == "queued"


def test_choosing_its_own_machine_sends_a_sticky_guest_home(api, fleet):
    store, base, burst = fleet
    _, attempt = make_sticky(api, store, burst)
    with store.transaction() as c:
        cloud_machines.bind(c, api.app.state.execution, "ops", lasting=True)  # still shared: it stays
    assert placement(store)[0] == burst["runner_id"]
    with store.transaction() as c:
        c.execute("UPDATE cloud_machines SET placement='own' WHERE bot='ops'")
        cloud_machines.bind(c, api.app.state.execution, "ops", lasting=True)
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)


@pytest.mark.parametrize("rule", ["inbox-only", "browser-host"])
def test_a_guest_due_back_counts_as_its_bases_bot_for_isolation(api, fleet, monkeypatch, rule):
    store, base, burst = fleet
    _, attempt = make_sticky(api, store, burst)
    body = {"enabled": True} if rule == "inbox-only" else {"on": True}
    refused = post(api, f"computers/{base['runner_id']}/{rule}", body, expected=409)["error"]
    assert "ops" in refused["detail"]
    # Made so meanwhile all the same: the guest is not moved onto it, and waits where it is for a person.
    from backend import browser_commands

    monkeypatch.setattr(browser_commands, "host_id", lambda _c: base["runner_id"])
    with store.transaction() as c:
        compute_pool.send_home(c, burst["runner_id"], "ops", "idle")
    assert placement(store) == (burst["runner_id"], attempt["generation"])
    monkeypatch.undo()
    with store.transaction() as c:
        compute_pool.return_guests(c, burst["runner_id"])
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)


def test_only_a_sticky_guest_is_picked_on_its_pool_computer(api, fleet):
    store, base, burst = fleet
    make_sticky(api, store, burst)
    queue(api, "One more")
    selector = api.app.state.execution

    def picked():
        with store.read() as c:
            runner_row = c.execute("SELECT * FROM runners_with_state WHERE id=?", (burst["runner_id"],)).fetchone()
            return selector._candidate(c, models.Claim(), runner_row, None, False, None, (), burst["runner_id"])

    assert picked()["bot_id"] == "ops"
    for pending in ("", "idle"):  # a borrowed turn out, or going home: the oldest-waiter pick reads this too
        with store.transaction() as c:
            c.execute("UPDATE burst_guests SET return_pending=? WHERE bot='ops'", (pending,))
        assert picked() is None


def test_a_pool_computer_short_of_disk_or_credit_takes_no_bot(api, fleet, monkeypatch):
    store, base, burst = fleet
    put(api, SWITCH, {"enabled": True})
    queue(api)

    def disk(free):
        with store.transaction() as c:
            c.execute(
                "UPDATE runner_states SET readiness=json_set(readiness,'$.disk',json(?)) WHERE runner_id=?",
                (json.dumps({"free_bytes": free, "total_bytes": 100 * 10**9}), burst["runner_id"]),
            )

    disk(0)
    assert get(api, PREP, token=burst["token"]) == []
    assert claim(api, burst, "ops") is None
    disk(start_places.BUILD_DISK_BYTES)
    monkeypatch.setattr(cloud_machines.cloud_access, "frozen", lambda *_: True)
    assert get(api, PREP, token=burst["token"]) == []
    assert claim(api, burst, "ops") is None
    monkeypatch.undo()
    monkeypatch.setattr(compute_pool, "base_busy", lambda *_: True)
    prepare(api, burst)
    disk(start_places.BUILD_DISK_BYTES)
    assert claim(api, burst, "ops")
    assert placement(store)[0] == burst["runner_id"]


def test_an_unhealthy_pool_computer_recalls_every_guest_while_another_waits_to_go(api, fleet):
    store, base, burst = fleet
    entry, attempt = make_sticky(api, store, burst)
    on(api, "cpo", "codex", providers.recommended("openai", "codex"))
    assign(api, base, "cpo")
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='acme/cpo' WHERE bot='cpo'")
    report = heartbeat(api, base)["readiness"]["bots"]["ops"]
    heartbeat(api, base, bots={"ops": report, "cpo": report})
    post(api, "chat/cpo", {"text": "Take the next turn"})
    (second,) = get(api, PREP, token=burst["token"])
    heartbeat(api, burst, bots={"ops": report, "cpo": {**report, "burst_preparation": second["burst_preparation"]}})
    assert claim(api, burst, "cpo")
    with store.transaction() as c:
        # cpo is due back but its turn is still out there; ops lives there.
        c.execute("UPDATE burst_guests SET return_pending='ineligible' WHERE bot='cpo'")
        cloud_machines.save(c, "_burst:1", burst_managed=1, ttl_s=3600, heartbeat_at=cloud_machines.now())
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-3600), burst["runner_id"]),
        )
    api.app.state.cloud_machines.burst_guests(cloud_machines.now())
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)


def test_a_look_over_guests_takes_the_writer_only_to_recall_or_return_one(api, fleet, monkeypatch):
    store, _, burst = fleet
    _, attempt = make_sticky(api, store, burst)
    queue(api, "Take one more turn")
    turn = claim(api, burst, "ops")
    assert turn
    manager = api.app.state.cloud_machines
    opened = write_transactions(store, monkeypatch)

    def look():
        opened.clear()
        manager.burst_guests(cloud_machines.now())
        with store.read() as c:
            guest = c.execute("SELECT return_pending FROM burst_guests WHERE bot='ops'").fetchone()
        return list(opened), guest and guest[0]

    assert look() == ([], "sticky")
    with store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-3600), burst["runner_id"]),
        )
    assert look() == ([{"notify": True}], "drain")  # gone offline: due back once its turn there ends
    assert look() == ([], "drain")
    assert placement(store) == (burst["runner_id"], attempt["generation"])
    with store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed',finished_at=? WHERE id=?", (H.now(), turn["id"]))
    assert look() == ([{"notify": True}], None)
    assert placement(store)[1] == attempt["generation"] + 1
    assert look() == ([], None)


def test_a_launch_that_cannot_start_yet_never_takes_the_writer(api, fleet, scaler, monkeypatch):
    store, base, _ = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    with store.transaction() as c:
        c.execute("DELETE FROM cloud_machines WHERE bot='_burst:1'")
    saturate_base(api, store, base)
    queue(api)
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_WAIT
    manager.sync(hq, clock[0])
    opened = write_transactions(store, monkeypatch)

    def look():
        opened.clear()
        manager.scale_burst(hq, clock[0])
        return len(opened), hq.actions()

    with store.transaction() as c:
        hybrid_cloud.refused(c, "frozen", 402, None, clock[0])
    assert look() == look() == (0, [])  # HQ is not asked again yet
    with store.transaction() as c:
        hybrid_cloud.clear(c, "frozen")
        cloud_machines.burst_backoff(c, clock[0] + 10)
    assert look() == look() == (0, [])  # the last launch failed a moment ago
    clock[0] += 10
    writes, actions = look()
    assert writes and actions == ["create"]


def test_a_drained_pool_computer_is_deleted_only_once_its_task_checkouts_are_saved(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    (worker,) = hq.machines
    with store.transaction() as c:
        task = H.task_create(c, "human:ana", "Work", "Keep a checkout", "bot:ops")
        c.execute("UPDATE jobs SET state='canceled'")
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,detail) "
            "VALUES('left',?,'worktree','',?,'present','bot:ops',?,'acme/ops','{}')",
            (task["id"], H.now(), burst["runner_id"]),
        )

    def look():
        hq._machine(worker, state="running", pending=None)
        with store.transaction() as c:
            cloud_machines.save(
                c, "_burst:1", state="running", drain_started_at=clock[0], stop_until=None, next_try_at=None
            )
        return manager.step(hq, "_burst:1", clock[0])

    assert look() == "stop" and hq.actions() == ["stop"]  # its disk, the checkout's only copy, is kept
    with store.transaction() as c:
        c.execute("UPDATE task_links SET state='removed' WHERE id='left'")
    assert look() == "delete"


def test_a_drained_pool_computer_holding_a_settled_guest_is_stopped_not_deleted(api, fleet, scaler):
    store, base, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    with store.transaction() as c:
        c.execute(
            "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
            ("ops", burst["runner_id"], 1, base["runner_id"], "settled"),
        )
        cloud_machines.save(c, "_burst:1", drain_started_at=clock[0], active_at=clock[0] - 2 * 3600)
    assert manager.step(hq, "_burst:1", clock[0]) == "stop"


def test_an_unenrolled_pool_computer_is_deleted_only_once_hq_confirms(api, fleet, scaler):
    store, _, _ = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    worker = hq.create("_burst:2", "large", "synthetic", "https://acme.example")["id"]
    hq._machine(worker, state="running")
    with store.transaction() as c:
        c.execute("INSERT INTO cloud_machines(bot,size) VALUES('_burst:2','large')")
        cloud_machines._save_burst_launch(c, "_burst:2", managed=1)
        cloud_machines.save(
            c, "_burst:2", machine_id=worker, state="running", machine_size="large", drain_started_at=clock[0]
        )
    assert manager.step(hq, "_burst:2", clock[0]) == "delete"
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:2")["state"] == "running"  # HQ has not confirmed it
    confirm_deletes(manager, hq, clock)
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:2")["state"] == "deleted"


def test_spilling_off_an_unseeded_base_keeps_it_open_to_its_guest(api, fleet, monkeypatch):
    store, base, burst = fleet
    from backend import inbox_isolation, people, views

    monkeypatch.setattr(people, "inbox_person", lambda slug, _roster: {"id": "riley"} if slug == "cpo" else None)
    on(api, "cpo", "codex", providers.recommended("openai", "codex"))
    assign(api, base, "cpo")
    with store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (inbox_isolation.KEY,))
    _, attempt = make_sticky(api, store, burst)  # Base is left holding only the inbox bot
    with store.transaction() as c:
        assert base["runner_id"] not in inbox_isolation.inbox_only(c, views.roster(c), save=True)
        compute_pool.send_home(c, burst["runner_id"], "ops", "idle")
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)


def test_a_sticky_guest_is_placed_until_its_own_machine_is_chosen(api, fleet):
    store, _, burst = fleet
    make_sticky(api, store, burst)
    own = runner(api, label="Own machine")
    with store.transaction() as c:
        assert not cloud_machines.unplaced(c, "ops")  # still shared: no write, no bind on every look
        c.execute("UPDATE cloud_machines SET placement='own',runner_id=? WHERE bot='ops'", (own["runner_id"],))
        assert cloud_machines.unplaced(c, "ops")


def test_a_recalled_guest_holds_every_lapsed_turn_of_its_generation_for_recovery(api, fleet):
    store, _, burst = fleet
    make_sticky(api, store, burst)
    queue(api, "One more")
    turn = claim(api, burst, "ops")
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "one"}, burst["token"])
    queue(api, "And another")

    def clone(c, table, row_id, **changes):
        row = dict(c.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())
        row.update(changes)
        c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))

    with store.transaction() as c:
        # A second lane's turn on the same generation, out at the same time.
        job, aid = c.execute("SELECT id FROM jobs WHERE bot_id='ops' AND state='queued'").fetchone()[0], H.new_id()
        clone(c, "attempts", turn["id"], id=aid, job_id=job, lane="second-lane", token_hash=aid)
        c.execute("UPDATE jobs SET attempt_id=? WHERE id=?", (aid, job))
        c.execute("UPDATE attempts SET state='expired',finished_at=? WHERE id IN (?,?)", (H.now(), turn["id"], aid))
        c.execute("UPDATE jobs SET state='queued' WHERE id IN (?,?)", (turn["job_id"], job))
        compute_pool.recall(c, burst["runner_id"])
        states = [row[0] for row in c.execute("SELECT state FROM jobs WHERE id IN (?,?)", (turn["job_id"], job))]
    assert states == ["uncertain", "uncertain"]


def test_a_guest_sent_home_holds_a_lapsed_turn_for_recovery(api, fleet):
    store, base, burst = fleet
    make_sticky(api, store, burst)
    queue(api, "One more")
    turn = claim(api, burst, "ops")
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "one"}, burst["token"])
    with store.transaction() as c:
        c.execute("UPDATE attempts SET state='expired',finished_at=? WHERE id=?", (H.now(), turn["id"]))
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (turn["job_id"],))
        compute_pool.send_home(c, burst["runner_id"], "ops", "ineligible")
        assert c.execute("SELECT state FROM jobs WHERE id=?", (turn["job_id"],)).fetchone()[0] == "uncertain"
    assert placement(store)[0] == base["runner_id"]


def test_an_unmanaged_pool_computer_gone_offline_sends_its_sticky_guests_home(api, fleet):
    store, base, burst = fleet
    _, attempt = make_sticky(api, store, burst)
    manager = api.app.state.cloud_machines
    manager.burst_guests(cloud_machines.now())
    assert placement(store)[0] == burst["runner_id"]  # online: it stays
    with store.transaction() as c:
        assert not cloud_machines.burst_managed(c, burst["runner_id"])
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-3600), burst["runner_id"]),
        )
    manager.burst_guests(cloud_machines.now())
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)


def test_an_offline_pool_computer_sends_its_sticky_guests_home(api, fleet):
    store, base, burst = fleet
    entry, attempt = make_sticky(api, store, burst)
    manager = api.app.state.cloud_machines
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", burst_managed=1, ttl_s=3600, heartbeat_at=cloud_machines.now())
    heartbeat(api, burst, entry, lease=True)
    manager.burst_guests(cloud_machines.now())
    assert placement(store)[0] == burst["runner_id"]  # healthy: it stays
    with store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-3600), burst["runner_id"]),
        )
    manager.burst_guests(cloud_machines.now())
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)


def test_every_turn_on_a_managed_pool_computer_is_fenced_by_its_lease(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    queue(api)
    (entry,) = get(api, PREP, burst["token"])
    heartbeat(api, burst, entry, lease=True)
    attempt = claim(api, burst, "ops")
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "burst"}, burst["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])
    queue(api, "Take one more turn")
    sticky = claim(api, burst, "ops")
    assert sticky and "burst_repository" not in sticky
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", drain_started_at=clock[0])
    refused = post(api, f"attempts/{sticky['id']}/started", {"thread_id": "sticky"}, burst["token"], expected=409)
    assert refused["error"]["code"] == "burst_draining"


def test_routed_plan_cannot_claim_after_preparation(api, fleet):
    store, base, burst = fleet
    put(api, SWITCH, {"enabled": True})
    on(api, "ops", "claude", providers.recommended("anthropic", "claude"))
    heartbeat(api, base, runtime="claude")
    heartbeat(api, burst, runtime="claude")
    exit_runner = runner(api)
    subscription = add(api)
    pick(api, "ops", "claude", subscription["id"])
    put(api, "model-subscriptions/plan-exits/ana", {"runner_id": exit_runner["runner_id"]})
    queue(api)
    prepare(api, burst)
    with store.transaction() as c:
        plan_exits.set_enabled(c, True, "human:ana")
        assert plan_exits.routed(c, {"kind": "claude_token", "owner_id": "human:ana"}, require_ready=False)
    assert get(api, PREP, token=burst["token"]) == []
    assert claim(api, burst, "ops") is None
    assert placement(store) == (base["runner_id"], 1)


def test_managed_checkout_mismatch_returns_to_base_and_waits_for_worker_readiness(api, fleet, scaler):
    store, base, burst = fleet
    enable_scaler(api, store)
    queue(api)
    (entry,) = get(api, PREP, token=burst["token"])
    prepared = heartbeat(api, burst, entry, lease=True, revision="a" * 12)
    attempt = claim(api, burst, "ops")
    aid, job = attempt["id"], attempt["job_id"]
    post(
        api,
        f"attempts/{aid}/complete",
        {"outcome": "interrupted", "last_seq": 0, "burst_checkout": "mismatch"},
        burst["token"],
    )
    assert placement(store) == (base["runner_id"], 3)
    with store.read() as c:
        assert not compute_pool.recovery_hold(c, aid)
        assert execution.failed_starts(c, job) == 0
    heartbeat(api, base, runtime="pi", revision="b" * 12)
    assert get(api, PREP, token=burst["token"]) == []
    prepared["readiness"]["bots"]["ops"]["repository_revision"] = "c" * 12
    post(api, "runners/heartbeat", prepared, token=burst["token"])
    assert get(api, PREP, token=burst["token"])[0]["bot"] == "ops"
    assert claim(api, base, "ops")["job_id"] == job


def test_a_late_burst_hand_back_forgets_what_the_run_was_handed(api, fleet, scaler):
    # The lease lapses under a burst start that never ran; its late checkout-mismatch report settles it. What the claim
    # handed it for the Gateway is forgotten then, as an ordinary hand-back forgets it (FV-15).
    store, base, burst = fleet
    enable_scaler(api, store)
    queue(api)
    (entry,) = get(api, PREP, token=burst["token"])
    heartbeat(api, burst, entry, lease=True, revision="a" * 12)
    attempt = claim(api, burst, "ops")
    aid = attempt["id"]
    with store.transaction() as c:
        gateway_connection.hand_out(c, aid, {"model": gateway_connection.MODEL_PREFIX + "synthetic"})
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-1), aid))
    post(
        api,
        f"attempts/{aid}/complete",
        {"outcome": "interrupted", "last_seq": 0, "burst_checkout": "mismatch"},
        burst["token"],
    )
    with store.read() as c:
        # The late report's own branch: expired by the lapse, then marked as a planned hand-back.
        state, result = c.execute("SELECT state,result FROM attempts WHERE id=?", (aid,)).fetchone()
        assert (state, json.loads(result)) == ("expired", {"planned_hand_back": 1})
        assert gateway_connection.handed(c, aid) == {}


@pytest.mark.parametrize("issue", ["unpublished", "quota", "fallback"])
def test_burst_holds_checkout_and_session_recovery_on_base(api, fleet, issue):
    store, base, burst = fleet
    queue_prepared(api, burst)
    attempt = claim(api, burst, "ops")
    aid, job = attempt["id"], attempt["job_id"]
    [assignment] = get(api, "runners/assignments", burst["token"])
    assert assignment["bot"] == "ops" and assignment["burst_guest"] is True
    body = {"outcome": "interrupted", "last_seq": 0}
    post(api, f"attempts/{aid}/started", {"thread_id": "primary"}, burst["token"])
    saved = {"thread_id": "fallback", "runtime": "codex", "harness": "codex", "model": "synthetic", "profile": ""}
    if issue in ("quota", "fallback"):
        body.update(outcome="failed", limited=True, last_seq=events(api, burst, attempt, [("tool", "Read")]))
        if issue == "fallback":
            body.update(fallback="codex", source_continuation=saved)
    else:
        body["burst_checkout"] = issue
    if issue == "unpublished":
        with store.transaction() as c:
            c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), base["runner_id"]))
    post(api, f"attempts/{aid}/complete", body, burst["token"])
    if issue == "unpublished":
        [assignment] = get(api, "runners/assignments", burst["token"])
        assert assignment["burst_guest"] is True
        with store.transaction() as c:
            assert compute_pool.recovery_hold(c, aid)
            c.execute("UPDATE runners SET revoked_at=NULL WHERE id=?", (base["runner_id"],))
            assert compute_pool.return_guests(c, burst["runner_id"])
    assert placement(store) == (base["runner_id"], 3)
    with store.transaction() as c:
        c.execute("UPDATE attempts SET finished_at=? WHERE id=?", (H.shift(H.now(), hours=-5), aid))
        api.app.state.execution.auto_reconcile(c)
        assert c.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0] == "uncertain"
        if issue == "fallback":
            assert execution.source_continuation(c, job)["thread_id"] == saved["thread_id"]
        if issue == "quota":
            assert execution.continuation_run(c, job)["thread_id"] == "primary"
    assert claim(api, base, "ops") is None
    path = f"jobs/{job}/retry"
    retry = {"acknowledge_uncertain_effects": True}
    fresh = {**retry, "fresh_session": True}
    if issue in ("quota", "fallback"):
        post(api, path, retry, expected=409)
        post(api, path, {**fresh, "acknowledge_uncertain_effects": False}, expected=409)
        post(api, path, fresh, token="cara-test", expected=403)
        assert post(api, path, fresh, key="fresh-session") == {"job_id": job, "state": "queued"}
        assert post(api, path, fresh, key="fresh-session")["state"] == "queued"
        assert get(api, PREP, token=burst["token"]) == []
        resumed = claim(api, base, "ops")
        assert resumed["job_id"] == job and resumed["fresh_session"] is True
        assert not resumed.get("continue_thread") and not resumed.get("source_continuation")
        assert resumed["recovery"]["resume_session"] is False
    else:
        post(api, path, fresh, expected=409)


def test_provision_during_borrow_uses_base(api, fleet):
    store, base, burst = fleet
    heartbeat(api, base, worktrees=True)
    queue_prepared(api, burst)
    assert claim(api, burst, "ops")
    with store.transaction() as c:
        task = H.task_create(c, "human:ana", "Work", "Provision a checkout", "bot:ops")
    link = post(api, f"tasks/{task['id']}/worktrees", {"repo": "acme/ops"})
    with store.read() as c:
        assert (
            c.execute("SELECT computer_id FROM task_links WHERE id=?", (link["link_id"],)).fetchone()[0]
            == base["runner_id"]
        )


@pytest.mark.parametrize("phase", ["_offer", "start_claimed"])
def test_burst_failure_leaves_base_work_claimable(api, fleet, phase, monkeypatch):
    _, base, burst = fleet
    queue_prepared(api, burst)
    owner = compute_pool if phase == "_offer" else api.app.state.execution
    original = getattr(owner, phase)

    def fail(*args):
        if phase == "_offer" or any(isinstance(arg, dict) and arg.get("burst") for arg in args):
            raise RuntimeError("Burst check failed")
        return original(*args)

    monkeypatch.setattr(owner, phase, fail)
    assert claim(api, burst, "ops") is None
    assert claim(api, base, "ops")


@pytest.mark.parametrize("stale", [False, True], ids=["still-there", "base-took-it"])
def test_a_borrowed_turn_is_rechecked_alone_and_planned_again_in_a_read(api, fleet, monkeypatch, stale):
    """The claim's write reads only the one job its snapshot chose to take off Base. When that job went meanwhile, the
    next is chosen in a new snapshot, never by reading Base's queue under the write lock."""
    store, base, burst = fleet
    queue_prepared(api, burst)
    planned, rechecked, offer = [], [], compute_pool.offer

    def looked(c, *args, job=None, skip=(), **kwargs):
        found = offer(c, *args, job=job, skip=skip, **kwargs)
        picked = found and found["id"]
        if getattr(c, "write_transaction", False):
            rechecked.append((job and job["id"], picked))
        else:
            planned.append((picked, list(skip)))
            if stale and picked:
                with store.transaction() as write:
                    write.execute("UPDATE jobs SET state='canceled' WHERE id=?", (picked,))
        return found

    monkeypatch.setattr(compute_pool, "offer", looked)
    attempt = claim(api, burst, "ops")
    chosen = planned[0][0]
    assert chosen
    if stale:
        assert attempt is None and placement(store) == (base["runner_id"], 1)
        assert rechecked == [(chosen, None)]
        assert planned[1:] == [(None, [chosen])], "planned again once, passing over the job that went"
    else:
        assert attempt["job_id"] == chosen and placement(store) == (burst["runner_id"], 2)
        assert rechecked == [(chosen, chosen)] and len(planned) == 1


@pytest.mark.parametrize("changed", ["generation", "repository", "harness", "runner"])
def test_preparation_is_bound_to_the_reported_checkout(api, fleet, changed):
    store, base, burst = fleet
    entry = queue_prepared(api, burst)
    if changed == "generation":
        assign(api, base, "ops", generation=1)
    elif changed == "repository":
        with store.transaction() as c:
            c.execute("UPDATE bot_config SET repo='acme/renamed' WHERE bot='ops'")
    elif changed == "harness":
        heartbeat(api, burst, {**entry, "config": {**entry["config"], "harness": "pi"}})
    else:
        burst = machine(api, "_burst:2")
        heartbeat(api, burst, entry)
    assert claim(api, burst, "ops") is None
    assert placement(store)[0] == base["runner_id"]


@pytest.mark.parametrize(
    "refusal", [cloud_machines.Refused("daily_budget", 429), cloud_machines.Refused("unreachable")]
)
def test_renewal_fences_new_guests_until_hq_confirms(api, fleet, refusal, monkeypatch):
    store, _, burst = fleet
    queue_prepared(api, burst)
    manager, hq = api.app.state.cloud_machines, FakeHQ()
    at = cloud_machines.now() + cloud_machines.HEARTBEAT + 1
    monkeypatch.setattr(cloud_machines, "now", lambda: at)
    hq.fail["heartbeat"] = [refusal]
    assert manager.step(hq, "_burst:1", at) == "heartbeat"
    assert claim(api, burst, "ops") is None
    with store.read() as c:
        row = cloud_machines.row(c, "_burst:1")
        assert row["heartbeat_at"] + row["ttl_s"] > at
        at = row["next_try_at"]
    assert manager.step(hq, "_burst:1", at) == "heartbeat"
    assert claim(api, burst, "ops")


def test_claim_needs_start_and_drain_time_on_confirmed_lease(api, fleet, monkeypatch):
    store, _, burst = fleet
    queue_prepared(api, burst)
    with store.read() as c:
        row = cloud_machines.row(c, "_burst:1")
    boundary = row["heartbeat_at"] + row["ttl_s"] - start_places.START_SECONDS - cloud_machines.BURST_DRAIN_SECONDS
    monkeypatch.setattr(cloud_machines, "now", lambda: boundary + 1)
    assert claim(api, burst, "ops") is None
    monkeypatch.setattr(cloud_machines, "now", lambda: boundary)
    assert claim(api, burst, "ops")


def test_preparation_uses_the_next_eligible_job_and_idle_slot(api, fleet):
    store, _, burst = fleet
    second, tenth = machine(api, "_burst:2"), machine(api, "_burst:10")
    put(api, SWITCH, {"enabled": True})
    first = queue(api)
    before = prepare(api, burst)
    queue(api, "Next")
    with store.transaction() as c:
        job = c.execute("SELECT id FROM jobs WHERE message_id=?", (first["id"],)).fetchone()[0]
        bot_stops.hold_job(c, store.settings, job, "RuntimeError")
    assert get(api, PREP, token=burst["token"])[0]["burst_preparation"] == before["burst_preparation"]
    heartbeat(api, burst, capable=False)
    assert get(api, PREP, token=tenth["token"]) == []
    assert claim(api, second, "ops") is None
    prepare(api, second)
    assert claim(api, second, "ops")["job_id"] != job


@pytest.mark.parametrize("signed_in", [True, False])
def test_preparation_matches_runner_manifests_and_gateway_switch(api, fleet, signed_in, monkeypatch):
    from backend.tests.helpers.models_preset import choose, on_claude

    monkeypatch.setenv("TICO_GATEWAY_KEY", "synthetic-test-key")

    store, base, burst = fleet
    choose(api, models_preset.RECOMMENDED)
    on_claude(api, "ops")
    with store.transaction() as c:
        c.execute("UPDATE bots SET slug='operator' WHERE id='ops'")
    heartbeat(api, base, runtime="codex", signed_in=False)
    with store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=json_remove(readiness,'$.runtimes') WHERE runner_id=?",
            (base["runner_id"],),
        )
    heartbeat(api, burst, runtime="claude", signed_in=signed_in)
    put(api, SWITCH, {"enabled": True})
    queue(api)
    (entry,) = get(api, PREP, token=burst["token"])
    assert entry["config"]["name"] == "operator"
    heartbeat(api, burst, entry, signed_in=signed_in)
    assert claim(api, burst, "ops")["config"]["runtime"] == ("claude" if signed_in else "pi")


@pytest.fixture
def scaler(api, fleet, monkeypatch):
    monkeypatch.setenv("TICO_GATEWAY_KEY", "synthetic-test-key")
    store, base, burst = fleet
    hq = FakeHQ()
    hq.sizes = [{**size, "cpu": 8} for size in SIZES if size["name"] == "large"]
    worker = hq.create("_burst:1", "large", "synthetic", "https://acme.example")
    hq._machine(worker["id"], state="running")
    hq.calls.clear()
    clock = [cloud_machines.now()]
    monkeypatch.setattr(cloud_machines, "now", lambda: clock[0])
    with store.transaction() as c:
        BS.write(c, "ops", models_preset.on_gateway(BS.read(c, "ops")))
        cloud_machines.save(
            c, "_burst:1", machine_id=worker["id"], machine_size="large", size="large", active_at=clock[0]
        )
    heartbeat(api, base, runtime="pi")
    heartbeat(api, burst, runtime="pi", lease=True)
    return api.app.state.cloud_machines, hq, clock


def offer_budget(store):
    with store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                cloud_machines.SIZES_KEY,
                encode({"sizes": [{"name": "large", "cpu": 8}], "caps": {"daily_budget_usd": 1.25}}),
            ),
        )


def enable_scaler(api, store):
    offer_budget(store)
    put(api, SWITCH, {"enabled": True})
    assert put(api, AUTOSCALE, {"enabled": True}) == {"enabled": True}
    with store.transaction() as c:
        assert not cloud_machines.row(c, "_burst:1")["burst_managed"]
        cloud_machines.save(c, "_burst:1", burst_managed=1)


def test_autoscale_defaults_off_requires_admin_and_rehome_but_no_daily_budget(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    assert get(api, AUTOSCALE) == {"enabled": False}
    get(api, AUTOSCALE, "cara-test", expected=403)
    put(api, AUTOSCALE, {"enabled": True}, "cara-test", expected=403)
    put(api, AUTOSCALE, {"enabled": True}, expected=409)
    put(api, SWITCH, {"enabled": True})
    assert put(api, AUTOSCALE, {"enabled": True}) == {"enabled": True}
    put(api, AUTOSCALE, {"enabled": False})
    manager.scale_burst(hq, clock[0])
    clock[0] += 3600
    manager.scale_burst(hq, clock[0])
    with store.read() as c:
        assert cloud_machines.burst_lease(c, burst["runner_id"]) is None
        assert cloud_machines.row(c, "_burst:1")["drain_started_at"] is None
    assert hq.calls == []


def test_autoscale_waits_for_saturation_prefers_parked_and_backs_off_for_hq_cap(api, fleet, scaler):
    store, base, _ = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    worker = next(iter(hq.machines))
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", state="stopped")
    hq._machine(worker, state="stopped")
    manager.sync(hq, clock[0])
    hq.calls.clear()
    queue(api)
    manager.scale_burst(hq, clock[0])
    clock[0] += 31
    manager.scale_burst(hq, clock[0])
    assert not hq.calls  # Base can take this turn.
    with store.transaction() as c:
        cloud_machines.save(c, "_shared", state="stopped")
    manager.scale_burst(hq, clock[0])
    clock[0] += 31
    manager.scale_burst(hq, clock[0])
    with store.transaction() as c:
        cloud_machines.save(c, "_shared", state="starting", start_asked_at=clock[0])
    clock[0] += 31
    manager.scale_burst(hq, clock[0])
    assert not hq.calls
    with store.transaction() as c:
        cloud_machines.save(c, "_shared", state="running", start_asked_at=None)
    saturate_base(api, store, base)
    manager.scale_burst(hq, clock[0])
    clock[0] += 29
    manager.scale_burst(hq, clock[0])
    assert not hq.calls
    hq.fail["start"] = [cloud_machines.Refused("daily_budget", 429)]
    clock[0] += 1
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    assert [call for call in hq.calls if call[0] == "start"] == [("start", worker, None)]
    clock[0] += cloud_machines.FROZEN_RETRY - 1
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["start"]
    clock[0] += 1
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    clock[0] += 31
    manager.scale_burst(hq, clock[0])
    assert [call for call in hq.calls if call[0] == "start"] == [
        ("start", worker, None)
    ] * 2  # The second launch remains unresolved.
    assert len({launch["request_id"] for launch in hq.launch_options}) == 2


def test_autoscale_avoids_hq_keys_and_keeps_a_lost_create_intent(api, fleet, scaler):
    store, base, _ = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    with store.transaction() as c:
        c.execute("DELETE FROM cloud_machines WHERE bot='_burst:1'")
    saturate_base(api, store, base)
    queue(api)
    manager.scale_burst(hq, clock[0])
    clock[0] += 30
    manager.sync(hq, clock[0])
    hq.fail["create"] = [cloud_machines.Refused("unreachable")]
    manager.scale_burst(hq, clock[0])
    assert [(call[0], call[1], call[2]) for call in hq.calls if call[0] == "create"] == [
        ("create", "_burst:2", "large")
    ]
    [options] = hq.launch_options
    assert options["managed"] is True and len(options["request_id"]) <= 64
    clock[0] += 31
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["create"]


def test_lost_managed_create_adopts_only_an_hq_managed_machine(api, fleet, scaler, monkeypatch):
    store, _, _ = fleet
    manager, fake, clock = scaler
    enable_scaler(api, store)
    key = "_burst:1"
    with store.transaction() as c:
        cloud_machines.save(c, key, machine_id=None, runner_id=None, create_asked_at=clock[0])
    (mid,) = fake.machines
    hq = cloud_machines.HQ("synthetic", "https://acme.example")
    monkeypatch.setattr(hq, "call", lambda _method: fake.list())

    manager.sync(hq, clock[0])
    fake._machine(mid, managed=False)
    manager.sync(hq, clock[0])
    with store.read() as c:
        current = cloud_machines.row(c, key)
        assert current["machine_id"] is None
        assert current["create_asked_at"] == clock[0]

    fake._machine(mid, managed=True)
    manager.sync(hq, clock[0])
    with store.read() as c:
        assert cloud_machines.row(c, key)["machine_id"] == mid


def test_autoscale_fences_an_in_flight_resume_through_opt_out(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    worker = next(iter(hq.machines))
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", state="stopped", start_asked_at=clock[0])
    hq._machine(worker, state="stopped", pending="start")
    put(api, AUTOSCALE, {"enabled": False})
    manager.sync(hq, clock[0])
    with store.read() as c:
        current = cloud_machines.row(c, "_burst:1")
        assert current["burst_managed"] and current["drain_started_at"] is not None
    hq._machine(worker, state="running", pending=None)
    manager.sync(hq, clock[0])
    with store.read() as c:
        assert cloud_machines.burst_lease(c, burst["runner_id"])["draining"]
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"  # it never ran a turn: nothing left to push
    confirm_deletes(manager, hq, clock)
    with store.read() as c:
        current = cloud_machines.row(c, "_burst:1")
        assert current["burst_managed"] and current["state"] == "deleted"


def test_autoscale_backs_off_company_after_never_enrolled_worker(api, fleet, scaler):
    store, base, _ = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    worker = next(iter(hq.machines))
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", enroll_by=clock[0], runner_id=None, burst_launch_at=clock[0] - 960)
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"
    with store.read() as c:
        assert (
            float(
                c.execute("SELECT value FROM registry_metadata WHERE key=?", (cloud_machines.BURST_NEXT,)).fetchone()[0]
            )
            == clock[0] + cloud_machines.BURST_FAILURE_WAIT
        )
        assert c.execute("SELECT 1 FROM events WHERE action='cloud_machine.burst_launch_failed'").fetchone()
    saturate_base(api, store, base)
    queue(api)
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_FAILURE_WAIT - 1
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["delete"]
    assert hq.machines[worker]["state"] == "deleted"


def test_burst_backoff_keeps_the_later_deadline_exactly(company):
    """The scaler reopens launches at the very deadline it wrote. On SQLite 3.45 (CI's Ubuntu 24.04) a later deadline
    kept by an SQL max() came back as 15 digits, a few microseconds late: this value read 1795546269.91224."""
    later = 1795546269.9122357
    with company.transaction() as c:
        for at in (later - 3570, later, later - 1):
            cloud_machines.burst_backoff(c, at)
        (value,) = c.execute("SELECT value FROM registry_metadata WHERE key=?", (cloud_machines.BURST_NEXT,)).fetchone()
    assert float(value) == later


def test_launch_failures_back_off_then_retry_on_their_own_reusing_dead_keys(api, fleet, scaler):
    store, base, _ = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    saturate_base(api, store, base)
    queue(api)
    old = next(iter(hq.machines))
    hq._machine(old, state="failed")  # HQ keeps listing each failed machine: its key is free all the same
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_WAIT
    keys = []
    for count in range(1, 5):
        manager.sync(hq, clock[0])
        manager.scale_burst(hq, clock[0])
        assert hq.actions() == ["create"] * count
        mid = next(reversed(hq.machines))
        keys.append(hq.machines[mid]["key"])
        hq._machine(mid, state="failed")
        manager.sync(hq, clock[0])
        with store.read() as c:
            assert cloud_machines.burst_failures(c) == count
            # One notice when the third launch in a row fails; launches carry on after each backoff regardless.
            notices = c.execute(
                "SELECT count(*) FROM messages WHERE kind='notice' AND json_extract(refs,'$.cloud_machine') IS NOT NULL"
            ).fetchone()[0]
            assert notices == int(count >= 3)
        manager.scale_burst(hq, clock[0] + cloud_machines.BURST_FAILURE_WAIT - 1)
        assert hq.actions() == ["create"] * count  # nothing during the backoff
        clock[0] += cloud_machines.BURST_FAILURE_WAIT
    # Failed keys are made again, never a new key per failure.
    assert set(keys) == {"_burst:1"}


def test_ready_worker_resets_launch_failures(api, fleet, scaler):
    store, _, _ = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", burst_launch_at=clock[0])
        c.execute("INSERT INTO registry_metadata VALUES(?, '2')", (cloud_machines.BURST_FAILURES,))
    manager.step(hq, "_burst:1", clock[0])
    with store.read() as c:
        assert cloud_machines.burst_failures(c) == 0
        assert cloud_machines.row(c, "_burst:1")["burst_launch_at"] is None


@pytest.mark.parametrize("in_flight", [True, False])
def test_a_stale_overflow_image_counts_as_a_failed_launch_and_backs_off(api, fleet, scaler, in_flight):
    """A pool computer whose runner comes up below the floor runs nothing: its launch fails, whether or not it was
    already counted ready, so the scaler waits BURST_FAILURE_WAIT instead of making another stale one every BURST_WAIT."""
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", burst_launch_at=clock[0] if in_flight else None)
    stale = {"version": "test", "platform": "linux", "release": "0.6.100"}
    post(api, "runners/heartbeat", stale, token=burst["token"])
    post(api, "runners/heartbeat", stale, token=burst["token"])  # counted once
    with store.read() as c:
        row = cloud_machines.row(c, "_burst:1")
        assert row["problem"] == cloud_machines.STALE_IMAGE and row["burst_launch_at"] is None
        assert cloud_machines.burst_failures(c) == 1
        (wait,) = c.execute("SELECT value FROM registry_metadata WHERE key=?", (cloud_machines.BURST_NEXT,)).fetchone()
        assert float(wait) == clock[0] + cloud_machines.BURST_FAILURE_WAIT
    post(api, "runners/heartbeat", {**stale, "release": "0.6.900"}, token=burst["token"])
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["problem"] == ""


def test_failed_parked_disk_is_replaced_without_adopting_a_pilot(api, fleet, scaler):
    store, base, _ = fleet
    manager, hq, clock = scaler
    offer_budget(store)
    put(api, SWITCH, {"enabled": True})
    put(api, AUTOSCALE, {"enabled": True})
    pilot = next(iter(hq.machines))
    hq._machine(pilot, state="stopped")
    parked = hq.create("_burst:2", "large", "synthetic", "https://acme.example")["id"]
    machine(api, "_burst:2")
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:2", machine_id=parked, state="stopped", burst_managed=1)
    hq._machine(parked, state="failed")
    manager.sync(hq, clock[0])
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:2")["runner_id"] is None
        assert cloud_machines.burst_failures(c) == 0
    hq.calls.clear()
    saturate_base(api, store, base)
    queue(api)
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_WAIT
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["create"]
    assert hq.calls[-1][1] == "_burst:2"  # its own failed machine, still listed, frees the key


def test_autoscale_deletes_a_worker_that_never_confirms_lease_support(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    heartbeat(api, burst, runtime="pi")
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", burst_launch_at=clock[0] - cloud_machines.CREATE_HOLD - 1, ttl_s=None)
    assert manager.step(hq, "_burst:1", clock[0]) is None
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["drain_started_at"] == clock[0]
        assert (
            float(
                c.execute("SELECT value FROM registry_metadata WHERE key=?", (cloud_machines.BURST_NEXT,)).fetchone()[0]
            )
            == clock[0] + cloud_machines.BURST_FAILURE_WAIT
        )
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"
    assert hq.actions() == ["delete"]


def confirm_deletes(manager, hq, clock):
    """The deletion sweep asks HQ again, which now no longer knows the machine: the delete is confirmed."""
    clock[0] += cloud_machines.SYNC
    manager.cleanup_deletions(hq, clock[0])


def test_autoscale_deletes_an_empty_worker_after_its_cooldown(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    heartbeat(api, burst, runtime="pi", lease=False)
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["burst_launch_at"] is None
    clock[0] += cloud_machines.BURST_COOLDOWN_S
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", heartbeat_at=clock[0])

    manager.scale_burst(hq, clock[0])
    # Deleted, never parked: no stopped disk to expire or resume on an old release.
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"
    assert hq.actions() == ["delete"]
    worker = next(iter(hq.machines))
    # HQ took the request but has not confirmed: the row stays and its computer is not revoked.
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["state"] == "running"
        assert not c.execute("SELECT revoked_at FROM runners WHERE id=?", (burst["runner_id"],)).fetchone()[0]
    # HQ lists it running with no delete under way: the row comes back, and the next look deletes again.
    hq._machine(worker, state="running", pending=None)
    clock[0] += cloud_machines.SYNC
    manager.sync(hq, clock[0])
    with store.read() as c:
        assert not cloud_machines.row(c, "_burst:1")["deleting"]
    clock[0] += cloud_machines.STOP_HOLD
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"
    confirm_deletes(manager, hq, clock)
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["state"] == "deleted"
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (burst["runner_id"],)).fetchone()[0]


def fixed_pool(store, base):
    """Base and `ops` in a Pool that runs a set number of Tico machines and may overflow."""
    with store.transaction() as c:
        pid = pools.create(c, "Default", None)["id"]
        pools.update(c, pid, {"tico_machines_mode": "fixed", "burst_enabled": 1})
        pools.add(c, pid, base["runner_id"], "human:ana")
        pools.set_bot(c, "ops", pid, "human:ana")


def switch_pool(api, on):
    path = "/api/v2/pools/default"
    assert api.patch(path, json={"burst_enabled": on}, headers=headers()).status_code == 200


def borrow(api, burst):
    """`ops` runs a borrowed turn on the overflow computer."""
    queue(api)
    (entry,) = get(api, PREP, burst["token"])
    heartbeat(api, burst, entry, lease=True)
    attempt = claim(api, burst, "ops")
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "burst"}, burst["token"])
    return attempt


def finish(api, burst, attempt):
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])


def test_burst_disabled_returns_guests_and_deletes_empty_workers(api, fleet, scaler):
    """A fixed Pool turns overflow off while the company settings stay on, then takes it back."""
    store, base, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    fixed_pool(store, base)
    attempt = borrow(api, burst)
    switch_pool(api, False)
    assert placement(store)[0] == burst["runner_id"]  # its turn there ends first
    finish(api, burst, attempt)
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)

    queue(api, "Stay at home")
    assert get(api, PREP, burst["token"]) == [] and claim(api, burst, "ops") is None
    home = claim(api, base, "ops")
    assert home
    post(api, f"attempts/{home['id']}/started", {"thread_id": "base"}, base["token"])
    finish(api, base, home)

    # Lent to nobody, the empty worker goes by the usual cooldown, and nothing rented is left at HQ.
    clock[0] += cloud_machines.BURST_COOLDOWN_S + 60  # turns end on the real clock, a moment after this one began
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", heartbeat_at=clock[0])
    manager.scale_burst(hq, clock[0])
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"
    confirm_deletes(manager, hq, clock)
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["state"] == "deleted"
        assert not c.execute("SELECT 1 FROM cloud_machine_deletions UNION ALL SELECT 1 FROM burst_guests").fetchone()
        assert compute_pool.bases(c) == []

    switch_pool(api, True)
    with store.read() as c:
        assert [row["id"] for row in compute_pool.bases(c)] == [base["runner_id"]]
        assert pools.find(c, "default")["tico_machines_mode"] == "fixed"
    hq.calls.clear()
    saturate_base(api, store, base)
    queue(api, "Borrow again")
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_WAIT
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["create"]


def test_a_guest_of_a_pool_already_off_goes_home_on_the_next_look(api, fleet, scaler):
    store, base, burst = fleet
    manager, _, clock = scaler
    enable_scaler(api, store)
    fixed_pool(store, base)
    finish(api, burst, borrow(api, burst))
    assert placement(store)[0] == burst["runner_id"]
    with store.transaction() as c:  # off without its switch
        pools.update(c, "default", {"burst_enabled": 0})
    manager.burst_guests(clock[0])
    assert placement(store)[0] == base["runner_id"]


def stop_worker(api, scaler, burst):
    """The overflow computer, stopped right after its one borrowed turn because the company turned overflow off."""
    manager, hq, clock = scaler
    attempt = borrow(api, burst)
    put(api, AUTOSCALE, {"enabled": False})
    finish(api, burst, attempt)
    assert manager.step(hq, "_burst:1", clock[0]) == "stop"
    return next(iter(hq.machines)), attempt["id"]


def ordinary_turn(c, aid, ended, *, uncertain=False):
    """`aid` as a turn that borrowed no checkout. An uncertain one has no `job.held` event that names a checkout."""
    c.execute("UPDATE attempts SET wake='{}',finished_at=? WHERE id=?", (ended, aid))
    if uncertain:
        c.execute("UPDATE jobs SET state='uncertain' WHERE id=(SELECT job_id FROM attempts WHERE id=?)", (aid,))


STOPPED_WITH = [
    "nothing",
    "up an hour since",
    "guest",
    "placed bot",
    "recovery",
    "ordinary recovery",
    "steered recovery",
    "launch",
    "provider",
    "unpushed",
    "resumed",
]


@pytest.mark.parametrize("left", STOPPED_WITH)
def test_a_stopped_worker_is_deleted_only_once_nothing_is_left_on_it(api, fleet, scaler, left):
    store, base, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    worker, aid = stop_worker(api, scaler, burst)
    assert placement(store)[0] == base["runner_id"]
    if left == "steered recovery":
        queue(api, "And check the docs")
    with store.transaction() as c:
        if left == "guest":
            c.execute(
                "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
                ("ops", burst["runner_id"], 2, base["runner_id"], "settled"),
            )
        elif left == "placed bot":  # its assignment points there though no guest row says so
            c.execute("UPDATE assignments SET runner_id=? WHERE bot='ops'", (burst["runner_id"],))
        elif left == "recovery":
            row = c.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
            compute_pool.hold_for_recovery(c, row, checkout="unpublished")
            c.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (row["job_id"],))
        elif left == "launch":
            cloud_machines.save(c, "_burst:1", burst_launch_at=clock[0])
        elif left == "unpushed":  # an ordinary turn there: its runner pushes only after reporting it complete
            c.execute("UPDATE attempts SET wake='{}' WHERE id=?", (aid,))
        elif left in ("up an hour since", "resumed", "ordinary recovery", "steered recovery"):
            ended = H.shift(H.now(), seconds=-2 * cloud_machines.BURST_COOLDOWN_S)
            ordinary_turn(c, aid, ended, uncertain=left == "ordinary recovery")
            hq._machine(worker, started_at=H.shift(ended, seconds=-3600))
            if left == "steered recovery":  # its own message was canceled: only the one steered into it is uncertain
                c.execute("UPDATE jobs SET state='canceled' WHERE id=(SELECT job_id FROM attempts WHERE id=?)", (aid,))
                steered = c.execute("UPDATE jobs SET state='uncertain',attempt_id=? WHERE state='queued'", (aid,))
                assert steered.rowcount == 1
            if left == "resumed":  # stopped right after that turn and started again just now
                cloud_machines.save(c, "_burst:1", woke_at=clock[0] - 60)
    if left == "provider":
        hq._machine(worker, pending="start")
    clock[0] += cloud_machines.SYNC
    manager.sync(hq, clock[0])
    if left == "launch":  # a sync settles a launch HQ lists as stopped: this one is asked for after it
        with store.transaction() as c:
            cloud_machines.save(c, "_burst:1", burst_launch_at=clock[0])
    hq.calls.clear()
    if left not in ("nothing", "up an hour since"):
        assert manager.step(hq, "_burst:1", clock[0]) is None and hq.calls == []
        return
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"
    confirm_deletes(manager, hq, clock)
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["state"] == "deleted"
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (burst["runner_id"],)).fetchone()[0]


@pytest.mark.parametrize("left", ["ordinary recovery", "placed bot"])
def test_a_drained_worker_is_stopped_not_deleted_while_something_is_left_on_it(api, fleet, scaler, left):
    store, base, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    fixed_pool(store, base)
    attempt = borrow(api, burst)
    switch_pool(api, False)
    finish(api, burst, attempt)
    clock[0] += cloud_machines.BURST_COOLDOWN_S + 60
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", heartbeat_at=clock[0])
    manager.scale_burst(hq, clock[0])
    with store.transaction() as c:
        assert cloud_machines.row(c, "_burst:1")["drain_started_at"] is not None
        if left == "placed bot":
            c.execute("UPDATE assignments SET runner_id=? WHERE bot='ops'", (burst["runner_id"],))
        else:
            ordinary_turn(c, attempt["id"], H.now(), uncertain=True)
    assert manager.step(hq, "_burst:1", clock[0]) == "stop"


def test_a_stopped_worker_is_not_deleted_on_an_old_list_while_hq_is_asked_again(api, fleet, scaler, monkeypatch):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    stop_worker(api, scaler, burst)
    clock[0] += cloud_machines.SYNC
    manager.sync(hq, clock[0])  # listed as stopped
    clock[0] += cloud_machines.SYNC
    answer, listed = threading.Event(), hq.list

    def slow():
        answer.wait(30)
        return listed()

    monkeypatch.setattr(hq, "list", slow)
    monkeypatch.setattr(cloud_machines, "HQ_PATIENCE", 0.1)
    hq.calls.clear()
    try:
        assert manager.call({cloud_machines_manager.LIST}, lambda: manager.read_list(hq, clock[0]))  # as `tick` asks
        assert manager.synced == clock[0]  # before HQ has answered
        assert manager.step(hq, "_burst:1", clock[0]) is None and hq.actions() == []
    finally:
        answer.set()
        assert manager.calls.settle(30)
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"


def test_a_stopped_worker_whose_pool_is_gone_is_deleted_once_no_pool_may_overflow(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    stop_worker(api, scaler, burst)
    put(api, AUTOSCALE, {"enabled": True})
    clock[0] += cloud_machines.SYNC
    manager.sync(hq, clock[0])
    with store.transaction() as c:
        c.execute("DELETE FROM cloud_machine_pools WHERE bot='_burst:1'")
    assert manager.step(hq, "_burst:1", clock[0]) is None  # a company with no Pool goes by its own switch
    with store.transaction() as c:
        for name, on in (("Default", 1), ("Other", 0)):
            pools.update(c, pools.create(c, name, None)["id"], {"burst_enabled": on})
    assert manager.step(hq, "_burst:1", clock[0]) is None  # Default may still borrow it
    switch_pool(api, False)
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"


def test_a_sticky_guest_keeps_its_worker_past_the_cooldown_and_returns_when_idle(api, fleet, scaler):
    store, base, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    queue(api)
    (entry,) = get(api, PREP, burst["token"])
    heartbeat(api, burst, entry, lease=True)
    attempt = claim(api, burst, "ops")
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "burst"}, burst["token"])
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])
    with store.read() as c:
        assert c.execute("SELECT return_pending FROM burst_guests WHERE bot='ops'").fetchone()[0] == "sticky"
    clock[0] += cloud_machines.BURST_COOLDOWN_S
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", heartbeat_at=clock[0])
    manager.scale_burst(hq, clock[0])
    assert manager.step(hq, "_burst:1", clock[0]) != "delete"
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["drain_started_at"] is None
    assert placement(store) == (burst["runner_id"], attempt["generation"])

    # Its next turn runs on the pool computer as on any computer: no borrowed checkout, no move.
    queue(api, "Take one more turn")
    sticky = claim(api, burst, "ops")
    assert sticky and sticky["generation"] == attempt["generation"] and "burst_repository" not in sticky
    post(api, f"attempts/{sticky['id']}/started", {"thread_id": "sticky"}, burst["token"])
    post(api, f"attempts/{sticky['id']}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])
    assert placement(store) == (burst["runner_id"], attempt["generation"])

    # Its last turn ended 19 minutes ago, though it was placed there long before: under 20 minutes idle.
    with store.transaction() as c:
        c.execute(
            "UPDATE attempts SET finished_at=? WHERE bot_id='ops'",
            (H.shift(H.now(), seconds=-(compute_pool.BURST_BOT_IDLE_S - 60)),),
        )
        c.execute(
            "UPDATE assignments SET updated_at=? WHERE bot='ops'",
            (H.shift(H.now(), seconds=-compute_pool.BURST_BOT_IDLE_S - 1),),
        )
        compute_pool.return_idle(c)
    assert placement(store)[0] == burst["runner_id"]  # idle under 20 minutes: it stays
    with store.transaction() as c:
        c.execute(
            "UPDATE attempts SET finished_at=? WHERE bot_id='ops'",
            (H.shift(H.now(), seconds=-compute_pool.BURST_BOT_IDLE_S - 1),),
        )
        c.execute(
            "UPDATE assignments SET updated_at=? WHERE bot='ops'",
            (H.shift(H.now(), seconds=-compute_pool.BURST_BOT_IDLE_S - 1),),
        )
    manager.burst_guests(clock[0])
    assert placement(store) == (base["runner_id"], attempt["generation"] + 1)
    with store.read() as c:
        assert not c.execute("SELECT 1 FROM burst_guests").fetchone()


def test_autoscale_deletes_after_its_cooldown_and_wakes_only_the_selected_runner(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    other = machine(api, "_burst:2")
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:2", burst_managed=1, active_at=clock[0] - 100)
    heartbeat(api, other, runtime="pi", lease=True)
    queue(api)
    with store.read() as c:
        since = c.execute("SELECT max(seq) FROM changes").fetchone()[0]
    manager.scale_burst(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    with store.read() as c:
        hints = c.execute(
            "SELECT subject_id FROM changes WHERE seq>? AND topic='runner' AND kind='assignments'", (since,)
        )
        assert [row[0] for row in hints] == [burst["runner_id"]]
        assert cloud_machines.row(c, "_burst:2")["active_at"] == clock[0] - 100
    assert get(api, PREP, burst["token"])[0]["bot"] == "ops"
    # A preparation hint can stay outstanding when the checkout cannot take the turn.
    clock[0] += cloud_machines.BURST_COOLDOWN_S - 1
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", heartbeat_at=clock[0])
        cloud_machines.save(c, "_burst:2", heartbeat_at=clock[0])
    manager.scale_burst(hq, clock[0])
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["drain_started_at"] is None
    clock[0] += 1
    manager.scale_burst(hq, clock[0])
    with store.read() as c:
        assert cloud_machines.row(c, "_burst:1")["drain_started_at"] == clock[0]
    assert hq.calls == []
    assert manager.step(hq, "_burst:1", clock[0]) == "delete"
    assert [call[0] for call in hq.calls] == ["delete"]


@pytest.mark.parametrize("start_first", [False, True])
def test_autoscale_drain_serializes_with_started_and_guest_return(api, fleet, scaler, start_first):
    store, base, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    queue(api)
    (entry,) = get(api, PREP, burst["token"])
    heartbeat(api, burst, entry, lease=True)
    answer = post(api, "jobs/claim", {"bot": "ops", "start_places": True}, burst["token"])
    attempt = answer["attempt"]
    assert attempt["generation"] == 2 and answer["burst_lease"]["run_seconds"] > 0
    aid = attempt["id"]
    path = f"attempts/{aid}/started"
    body = {"thread_id": "burst"}
    if start_first:
        post(api, path, body, burst["token"], key="start-race")
    put(api, AUTOSCALE, {"enabled": False})
    assert manager.step(hq, "_burst:1", clock[0]) is None
    if start_first:
        assert post(api, path, body, burst["token"], key="start-race")["started"]
        post(api, f"attempts/{aid}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])
    else:
        assert post(api, path, body, burst["token"], expected=409)["error"]["code"] == "burst_draining"
        assert claim(api, base, "ops") is None
        post(
            api,
            f"attempts/{aid}/events",
            {"events": [{"seq": 1, "kind": "status", "payload": {"yielded": "Draining", "planned_drain": True}}]},
            burst["token"],
        )
        post(
            api, f"attempts/{aid}/complete", {"outcome": "interrupted", "last_seq": 1, "yielded": True}, burst["token"]
        )
        returned = claim(api, base, "ops")
        assert returned["generation"] == 3 and returned["job_id"] == attempt["job_id"]
        post(api, f"attempts/{returned['id']}/started", {"thread_id": "base"}, base["token"])
    # Drained right after a turn its runner may still be pushing: stopped, its disk kept, never deleted.
    assert manager.step(hq, "_burst:1", clock[0]) == "stop"
    with store.read() as c:
        started = c.execute(
            "SELECT generation FROM attempts WHERE job_id=? AND started_at IS NOT NULL", (attempt["job_id"],)
        )
        assert [row[0] for row in started] == [2 if start_first else 3]


def test_autoscale_lost_renewal_cannot_extend_the_reported_cutoff(api, fleet, scaler):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    body = heartbeat(api, burst, runtime="pi", lease=True)
    path = "runners/heartbeat"

    def lease():
        return post(api, path, body, burst["token"], key="same-heartbeat")["burst_lease"]["run_seconds"]

    first = lease()
    clock[0] += cloud_machines.HEARTBEAT + 1
    hq.fail["heartbeat"] = [cloud_machines.Refused("unreachable")]
    assert manager.step(hq, "_burst:1", clock[0]) == "heartbeat"
    assert lease() == first - cloud_machines.HEARTBEAT - 1
    with store.read() as c:
        assert cloud_machines.held(c, burst["runner_id"])


@pytest.mark.parametrize("ttl", [0, 30])
def test_shorter_renewal_preserves_cutoff_until_it_runs_low(api, fleet, scaler, monkeypatch, ttl):
    store, _, burst = fleet
    manager, hq, clock = scaler
    enable_scaler(api, store)
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", ttl_s=600, heartbeat_at=clock[0])
    queue(api)
    (entry,) = get(api, PREP, burst["token"])
    prepare_body = heartbeat(api, burst, entry, lease=True)
    original = int(clock[0] * 1000)
    clock[0] += cloud_machines.HEARTBEAT + 1
    monkeypatch.setattr(hq, "heartbeat", lambda _: ttl)
    assert manager.step(hq, "_burst:1", clock[0]) == "heartbeat"
    report = post(api, "runners/heartbeat", prepare_body, burst["token"])
    assert report["burst_lease"] == {"confirmed_at_ms": original, "run_seconds": 479, "draining": False}
    clock[0] += 300
    assert manager.step(hq, "_burst:1", clock[0]) == "heartbeat"
    assert claim(api, burst, "ops") is None
    report = post(api, "runners/heartbeat", prepare_body, burst["token"])
    assert report["burst_lease"] == {
        "confirmed_at_ms": original,
        "run_seconds": 179,
        "draining": True,
    }


def test_overflow_computer_visibility_in_operations_and_computers_api(api, fleet):
    _, base, burst = fleet
    queue_prepared(api, burst)
    assert claim(api, burst, "ops") is not None

    ops = get(api, "operations", "ana-test")
    by_id = {c["id"]: c for c in ops["computers"]}
    assert by_id[base["runner_id"]]["overflow"] is False
    assert by_id[base["runner_id"]]["bots"] == []
    assert by_id[burst["runner_id"]]["overflow"] is True
    assert by_id[burst["runner_id"]]["bots"] == ["ops"]
    assert by_id[burst["runner_id"]]["cloud_machine"]["bot"] is None
    assert by_id[burst["runner_id"]]["cloud_machine"]["shared"] is False

    listed = {c["id"]: c for c in get(api, "computers", "ana-test")["computers"]}
    assert listed[base["runner_id"]]["overflow"] is False
    assert listed[base["runner_id"]]["bots"] == []
    assert listed[burst["runner_id"]]["overflow"] is True
    assert listed[burst["runner_id"]]["bots"] == ["ops"]


def test_revoke_blocks_overflow_computer_with_active_guests_until_confirmed(api, fleet):
    _, _, burst = fleet
    queue_prepared(api, burst)
    assert claim(api, burst, "ops") is not None

    blocked = post(api, f"computers/{burst['runner_id']}/revoke", {}, "ana-test", expected=409)
    assert blocked["error"]["code"] == "computer_has_active_bots"
    assert "ops" in blocked["error"]["detail"]

    confirmed = post(api, f"computers/{burst['runner_id']}/revoke", {"confirm_assigned": True}, "ana-test")
    assert confirmed["revoked"] is True


def test_a_bot_on_base_2_spills_over_only_when_base_2_is_busy_and_comes_back_to_base_2(api, fleet, monkeypatch):
    store, base, burst = fleet
    base2 = machine(api, "_shared:2")
    assign(api, base2, "ops", generation=1)
    with store.read() as c:
        assert cloud_machines.row(c, "ops")["base"] == "_shared:2"
    asked = []

    def busy(c, executor, on, job):
        asked.append(on["id"])
        return on["id"] == busy_base[0]

    monkeypatch.setattr(compute_pool, "base_busy", busy)
    busy_base = [base["runner_id"]]
    queue_prepared(api, burst)
    assert claim(api, burst, "ops") is None  # Base 1 is busy, but ops waits on Base 2
    assert set(asked) == {base2["runner_id"]} and placement(store) == (base2["runner_id"], 2)
    busy_base[0] = base2["runner_id"]
    attempt = claim(api, burst, "ops")
    assert attempt and placement(store) == (burst["runner_id"], 3)
    with store.read() as c:
        assert c.execute("SELECT base_runner FROM burst_guests WHERE bot='ops'").fetchone()[0] == base2["runner_id"]
        assert worktree_waits._computer(c, "ops")["id"] == base2["runner_id"]  # a new task checkout is made at home
    put(api, SWITCH, {"enabled": False})
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "thread"}, token=burst["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])
    assert placement(store) == (base2["runner_id"], 4)


def hybrid_queue(api, store, busy, free, *, separate=False):
    enable_scaler(api, store)
    on(api, "cpo", "codex", providers.recommended("openai", "codex"))
    assign(api, free, "cpo")
    with store.transaction() as c:
        pid = pools.create(c, "Hybrid", None)["id"]
        other = pools.create(c, "Other", None)["id"] if separate else pid
        for bot, computer, home in (("ops", busy, pid), ("cpo", free, other)):
            pools.update(c, home, {"burst_enabled": 1})
            pools.add(c, home, computer["runner_id"], "human:ana")
            pools.set_bot(c, bot, home, "human:ana")
        if separate:
            c.execute("INSERT INTO cloud_machine_pools VALUES('_burst:1',?)", (other,))
        BS.write(c, "cpo", models_preset.on_gateway(BS.read(c, "cpo")))
        c.execute("UPDATE bot_config SET repo='acme/cpo' WHERE bot='cpo'")
    saturate_base(api, store, busy)
    report = heartbeat(api, free, runtime="pi")["readiness"]["bots"]["ops"]
    heartbeat(api, free, runtime="pi", bots={"cpo": report})
    post(api, "chat/cpo", {"text": "Work at home"})
    queue(api)
    return pid


def test_hybrid_overflow_skips_a_free_home_and_cancels_when_capacity_returns(api, fleet, scaler):
    store, base, burst = fleet
    manager, hq, clock = scaler
    local = runner(api, label="Local")
    pid = hybrid_queue(api, store, base, local)
    with store.read() as c:
        assert compute_pool.bases(c)[0]["id"] == local["runner_id"]
    assert get(api, PREP, token=burst["token"])[0]["bot"] == "ops"
    worker = next(iter(hq.machines))
    with store.transaction() as c:
        cloud_machines.save(c, "_burst:1", state="stopped")
    hq._machine(worker, state="stopped")
    manager.sync(hq, clock[0])
    hq.calls.clear()
    manager.scale_burst(hq, clock[0])
    assert manager.burst_waiting
    base_turns(store, base, 2)
    clock[0] += cloud_machines.BURST_WAIT
    manager.scale_burst(hq, clock[0])
    assert not hq.calls and manager.burst_waiting is None
    base_turns(store, base, 1)
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_WAIT
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["start"]
    with store.read() as c:
        assert c.execute("SELECT pool_id FROM cloud_machine_pools WHERE bot='_burst:1'").fetchone()[0] == pid
    assert claim(api, local, "cpo")


def test_a_free_worker_in_another_pool_does_not_hide_local_overflow(api, fleet, scaler):
    store, base, burst = fleet
    manager, hq, clock = scaler
    local = runner(api, label="Local")
    assign(api, local, "ops", generation=1)
    pid = hybrid_queue(api, store, local, base, separate=True)
    assert get(api, PREP, token=burst["token"])[0]["bot"] == "cpo"
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_WAIT - 1
    manager.scale_burst(hq, clock[0])
    assert not hq.calls
    clock[0] += 1
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["create"]
    with store.read() as c:
        assert c.execute("SELECT pool_id FROM cloud_machine_pools WHERE bot='_burst:2'").fetchone()[0] == pid
    assert placement(store)[0] == local["runner_id"]


def test_local_recovery_at_the_launch_recheck_resets_the_wait(api, fleet, scaler, monkeypatch):
    store, base, _ = fleet
    manager, hq, clock = scaler
    local = runner(api, label="Local")
    assign(api, local, "ops", generation=1)
    hybrid_queue(api, store, local, base, separate=True)
    manager.scale_burst(hq, clock[0])
    clock[0] += cloud_machines.BURST_WAIT
    manager.sync(hq, clock[0])
    original = manager.burst_launchable

    def recovered(c, workers, job, at):
        # The local limit rose between discovery and the final decision.
        c.execute("UPDATE runners SET turns_at_once=2 WHERE id=?", (local["runner_id"],))
        return original(c, workers, job, at)

    with monkeypatch.context() as patch:
        patch.setattr(manager, "burst_launchable", recovered)
        manager.scale_burst(hq, clock[0])
    assert not hq.actions()
    base_turns(store, local, 1)
    clock[0] += 1
    manager.scale_burst(hq, clock[0])
    assert not hq.actions()
    clock[0] += cloud_machines.BURST_WAIT
    manager.sync(hq, clock[0])
    manager.scale_burst(hq, clock[0])
    assert hq.actions() == ["create"]
