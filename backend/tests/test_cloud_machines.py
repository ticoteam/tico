"""Cloud machines (backend/cloud_machines.py): on a Tico Cloud company a bot with no computer runs on a cloud machine,
the company's shared one or, for a developer or the Video Owner, its own. A machine is made on first work with a
one-time enrollment code and bound to the bots set to run there only; it is started for work, kept with a heartbeat,
paused (stopped) after its Pause after minutes idle (30 unless a person sets another) unless Always on (the shared one
once every member is idle), never started out of credit, and retried with backoff when HQ refuses. A size change applies at the next start. A stopped
machine whose computer is behind this server's release is started once to update, then stops as usual. Off cloud
nothing changes. HQ is a fake client and the clock is a fake one."""

import json
import contextlib
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from backend import cloud_access, cloud_machines as CM, performance, placement, readiness
from backend import cloud_machines_manager, cloud_machines_views
from backend.cloud_machine_health import file_card as file_health_card
from backend.store import H, Problem
from backend.tests.helpers.api import assign, get, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.cloud_access import signals
from backend.tests.helpers.performance import sample
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import OTHER, TOKEN, add, codex_file, company, on, pick
from backend.tests.helpers.member_bots import agent_ops  # noqa: F401 - fixture for settings confirmation
from backend import model_subscriptions as MS
from backend.auth import Identity
from backend.names import SUPPORT_ACTOR
from backend.execution import bot_claimable
from backend.settings_admin import repository_present
from backend import bot_settings as BS
from backend.tests.helpers.cloud_machines import (
    FakeHQ,
    SIZES,
    adopt,
    claim_on,
    cloud,
    employee,
    enrolled,
    events,
    facts,
    idle,
    machine_row,
    pausing,
    shared_enrolled,
    stopped_when_idle,
    work,
)


def test_a_comanager_can_choose_a_first_cloud_placement_with_the_owners_default_pool(cloud):
    from backend import agent_subscriptions

    setup(cloud.api)
    add(cloud.api)
    with cloud.api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET bot_owners=? WHERE bot='ops'", (json.dumps(["cara"]),))
        agent_subscriptions.seed_owner_pool(c, "ops", "ana", "human:ana", H.now())
        before = CM.row(c, "ops") or {}
    target = "own" if before.get("placement") != "own" else "shared"
    post(cloud.api, "bots/ops/cloud-machine", {"mode": "cloud", "placement": target}, "cara-test")
    assert get(cloud.api, "bots/ops/subscriptions")["subscriptions"]["claude"]["person"] == "human:ana"


def test_decide_wakes_for_work_and_creates_on_first_use():
    assert CM.decide(machine_row(), facts(), 1000, 300) == (None, None)
    assert CM.decide(machine_row(), facts(want="job:a"), 1000, 300) == ("start", None)
    assert CM.decide(machine_row(machine_id=None, state="none"), facts(want="job:a"), 1000, 300) == ("create", None)
    assert CM.decide(machine_row(state="deleted"), facts(want="move:ops"), 1000, 300) == ("create", None)
    assert CM.decide(machine_row(always_on=1), facts(), 1000, 300) == ("start", None)
    # Not active, or moved to another computer: a machine that is on stops, one that is off stays off.
    assert CM.decide(machine_row(state="running"), facts(active=False, want="job:a"), 1000, 300) == ("stop", None)


def test_an_offline_own_machine_restarts_only_after_fifteen_minutes_of_runnable_work():
    # HQ's start leaves a live machine as it is, so the restart is a stop; the work's wake then starts it.
    current = machine_row(state="running", active_at=1000, heartbeat_at=1000)
    HOUR = 3600  # a pause longer than the wait, so its idle stop is not the stop seen here
    waiting = facts(want="job:a", want_at=1000, last_seen=1000)
    assert CM.decide(current, waiting, 1899, HOUR)[0] != "stop"
    assert CM.decide(current, waiting, 1900, HOUR) == ("stop", None)
    assert CM.decide(current, facts(want="job:a", want_at=1000, last_seen=1000, turns=True), 1900, HOUR)[0] != "stop"
    assert CM.decide(current, facts(want="job:a", want_at=1000, last_seen=1000, updating=True), 1900, HOUR)[0] != "stop"
    assert (
        CM.decide(current, facts(want="watcher:ops:daily:done", want_at=1000, last_seen=1000), 1900, HOUR)[0] != "stop"
    )
    assert (
        CM.decide(
            machine_row(bot=CM.SHARED, placement="shared", state="running", active_at=1000, heartbeat_at=1000),
            waiting,
            1900,
            HOUR,
        )[0]
        != "stop"
    )
    assert not CM.offline_restart_ready({**current, "state": "stopping"}, waiting, 1900)
    assert not CM.offline_restart_ready({**current, "state": "stopped"}, waiting, 1900)
    assert not CM.offline_restart_ready({**current, "placement": "shared"}, waiting, 1900)
    assert not CM.offline_restart_ready({**current, "size": "large", "machine_size": "small"}, waiting, 1900)
    assert not CM.offline_restart_ready({**current, "stop_until": 1901}, waiting, 1900)


def test_an_offline_restart_never_loops():
    current = machine_row(state="running", active_at=0, heartbeat_at=0)
    gap = CM.OFFLINE_RESTART_GAP
    # Restarted at 1000 and never heard from since: no second restart, however long the work waits.
    never_back = facts(want="job:a", want_at=0, last_seen=900, restarted_at=1000)
    assert not CM.offline_restart_ready(current, never_back, 1000 + 10 * gap)
    # Back at 1100, silent again: not again within the gap, once after it.
    flapping = facts(want="job:a", want_at=0, last_seen=1100, restarted_at=1000)
    assert not CM.offline_restart_ready(current, flapping, 1000 + gap - 1)
    assert CM.offline_restart_ready(current, flapping, 1000 + gap)
    assert CM.decide(machine_row(), facts(active=False, want="job:a"), 1000, 300) == (None, None)
    # A drain lets the turn out finish on it first.
    assert CM.decide(machine_row(state="running"), facts(active=False, turns=True), 1000, 300) == ("heartbeat", None)


def test_deletion_fences_only_the_old_id_and_never_sends_it_start_stop_or_heartbeat():
    old = machine_row(state="running", deleting=True, wake_key="job:a", woke_at=900)
    assert CM.decide(old, facts(want="job:a"), 1000, 300) == ("create", None)
    assert CM.decide(old, facts(active=False), 1000, 300) == (None, None)
    assert CM.decide(old, facts(frozen=True, want="job:a"), 1000, 300) == (None, "out_of_credit")


def test_decide_idle_stop_after_the_pause_heartbeat_and_always_on():
    on = machine_row(state="running", active_at=1000, heartbeat_at=1000)
    assert CM.decide(on, facts(), 1059, 300) == (None, None)
    assert CM.decide(on, facts(), 1060, 300) == ("heartbeat", None)
    assert CM.decide(on, facts(), 1299, 300) == ("heartbeat", None)
    assert CM.decide(on, facts(), 1300, 300) == ("stop", None)  # exactly the pause
    # Activity since the start moves the idle clock; a turn out never stops it; Always on never idles.
    assert CM.decide(on, facts(activity=1200), 1300, 300) == ("heartbeat", None)
    assert CM.decide(on, facts(activity=1200), 1500, 300) == ("stop", None)
    assert CM.decide(on, facts(turns=True), 9999, 300) == ("heartbeat", None)
    assert CM.decide({**on, "always_on": 1}, facts(), 9999, 300) == ("heartbeat", None)


def test_decide_frozen_backoff_and_the_stuck_guard():
    assert CM.decide(machine_row(), facts(want="job:a", frozen=True), 1000, 300) == (None, "out_of_credit")
    assert CM.decide(machine_row(state="running"), facts(frozen=True), 1000, 300) == ("stop", "out_of_credit")
    waiting = machine_row(next_try_at=1100, problem="out_of_credit")
    assert CM.decide(waiting, facts(want="job:a"), 1050, 300) == (None, None)
    assert CM.decide(waiting, facts(want="job:a", retry_now=True), 1050, 300) == ("start", None)
    assert CM.decide(waiting, facts(want="job:a"), 1100, 300) == ("start", None)
    # Woken once for this job and nothing ran: not again for it; new activity or new work wakes it.
    woke = machine_row(wake_key="job:a", woke_at=1000)
    assert CM.decide(woke, facts(want="job:a", activity=900), 2000, 300) == (None, "stuck")
    assert CM.decide(woke, facts(want="job:a", activity=1500), 2000, 300) == ("start", None)
    assert CM.decide(woke, facts(want="job:b", activity=900), 2000, 300) == ("start", None)


def test_decide_counts_a_pending_want_as_activity():
    """Work queued after the machine went quiet, that its runner has not claimed yet, holds the idle stop: stopping now
    would only pay to start it again. Work its runner never takes still stops it, idle_s after it was queued."""
    on = machine_row(state="running", active_at=1000, heartbeat_at=1000)
    assert CM.decide(on, facts(want="job:b", want_at=1290), 1300, 300) == ("heartbeat", None)
    assert CM.decide(on, facts(want="job:b", want_at=1290), 1589, 300) == ("heartbeat", None)
    assert CM.decide(on, facts(want="job:b", want_at=1290), 1590, 300) == ("stop", None)


def test_decide_gives_a_machine_being_made_until_its_code_expires_then_makes_it_again():
    booting = machine_row(state="running", runner_id=None, active_at=1000, heartbeat_at=1000, enroll_by=1960)
    # Booting: never idle-stopped, even with nothing to do, while its code can still enroll it.
    assert CM.decide(booting, facts(), 1959, 300) == ("heartbeat", None)
    assert CM.decide({**booting, "heartbeat_at": 1950}, facts(), 1959, 300) == (None, None)
    # Its code expired unused: deleted, whatever its state, and made again for the next want.
    assert CM.decide(booting, facts(), 1960, 300) == ("delete", None)
    assert CM.decide({**booting, "state": "stopped"}, facts(want="job:a"), 1960, 300) == ("delete", None)
    assert CM.decide({**booting, "state": "deleted"}, facts(want="job:a"), 1960, 300) == ("create", None)
    # Enrolled (0) or never made (None): no deadline.
    assert CM.decide({**booting, "enroll_by": 0}, facts(), 1960, 300) == ("stop", None)
    # A refusal's wait holds the delete too; out of credit stops it first.
    assert CM.decide({**booting, "next_try_at": 2000}, facts(), 1960, 300) == (None, None)
    assert CM.decide(booting, facts(frozen=True), 1960, 300) == ("stop", "out_of_credit")
    # Machines made in a row that never enrolled: nothing more is made until a person looks.
    gone = machine_row(machine_id=None, runner_id=None, state="deleted", enroll_by=None)
    assert CM.decide({**gone, "enroll_fails": CM.ENROLL_TRIES - 1}, facts(want="job:a"), 2000, 300) == ("create", None)
    assert CM.decide({**gone, "enroll_fails": CM.ENROLL_TRIES}, facts(want="job:a"), 2000, 300) == (None, "no_enroll")
    assert CM.decide({**gone, "enroll_fails": CM.ENROLL_TRIES}, facts(), 2000, 300) == (None, None)


def test_decide_makes_a_failed_machine_again_and_never_starts_it():
    # HQ marked it failed: its create never got a computer. A want makes a new one, as for a deleted one.
    failed = machine_row(state="failed", enroll_by=None)
    assert CM.decide(failed, facts(want="job:a"), 2000, 300) == ("create", None)
    assert CM.decide({**failed, "state": "deleted"}, facts(want="job:a"), 2000, 300) == ("create", None)
    assert CM.decide(failed, facts(), 2000, 300) == (None, None)
    # Its code's deadline passing is not a delete at HQ: it is made again.
    assert CM.decide({**failed, "enroll_by": 1960}, facts(want="job:a"), 1960, 300) == ("create", None)
    # Its last machines never enrolled: nothing more is made until a person looks.
    assert CM.decide({**failed, "enroll_fails": CM.ENROLL_TRIES}, facts(want="job:a"), 2000, 300) == (None, "no_enroll")


def test_decide_wakes_a_stopped_machine_once_per_server_release_to_update():
    behind = facts(update="update:0.5.21")
    assert CM.decide(machine_row(), behind, 1000, 300) == ("start", None)
    assert CM.decide(machine_row(), facts(update="update:0.5.21", frozen=True), 1000, 300) == (None, "out_of_credit")
    # Woken for this release and its runner never reported it: not again for it, and nothing is flagged stuck.
    woke = machine_row(wake_key="update:0.5.21", woke_at=1000)
    assert CM.decide(woke, behind, 2000, 300) == (None, None)
    assert CM.decide(woke, facts(update="update:0.5.22"), 2000, 300) == ("start", None)
    assert CM.decide(woke, facts(want="job:a"), 2000, 300) == ("start", None)
    # Work comes first: an update only stands in when there is none, or its wake is spent.
    assert CM.wake_for(machine_row(), facts(want="job:a", update="update:0.5.21")) == ("job:a", False)


def test_decide_lets_an_update_stand_in_for_work_whose_wake_is_spent_once():
    # Woken for a job its old runner could not take: the server's newer release wakes it once to update, and the
    # wake names the job, so neither wakes it again while nothing runs.
    stuck = machine_row(wake_key="job:a", woke_at=1000)
    behind = facts(want="job:a", update="update:0.5.21")
    assert CM.decide(stuck, facts(want="job:a"), 2000, 300) == (None, "stuck")
    assert CM.wake_for(stuck, behind) == ("update:0.5.21 job:a", False)
    assert CM.decide(stuck, behind, 2000, 300) == ("start", None)
    spent = machine_row(wake_key="update:0.5.21 job:a", woke_at=2000)
    assert CM.decide(spent, behind, 3000, 300) == (None, "stuck")
    assert CM.decide(spent, facts(want="job:a"), 3000, 300) == (None, "stuck")
    assert CM.decide(spent, facts(want="job:b", update="update:0.5.21"), 3000, 300) == ("start", None)
    assert CM.decide(spent, facts(want="job:a", update="update:0.5.22"), 3000, 300) == ("start", None)
    assert CM.decide(spent, behind | {"activity": 2500}, 3000, 300) == ("start", None)


def test_the_pause_is_pause_minutes_or_30_and_only_whole_minutes_from_5_to_1440_are_stored():
    assert CM.PAUSE_MINUTES == 30
    assert CM.pause_after(machine_row()) == 1800
    assert CM.pause_after(machine_row(pause_minutes=5)) == 300
    assert CM.pause_after(machine_row(pause_minutes=1440)) == 86400
    assert CM.machine_view(None)["pause_minutes"] == 30
    for ok in (5, 30, 1440):
        assert CM.checked_pause(ok) == ok
    for bad in (None, 4, 1441, 0, -5, 2.5, "30", True):
        with pytest.raises(Problem):
            CM.checked_pause(bad)


# ----------------------------------------------------------------------------- the manager, against a fake HQ
def test_off_cloud_nothing_changes(api):  # noqa: F811
    store, fake = api.app.state.store, FakeHQ()
    manager = CM.Manager(store, store.settings, api.app.state.execution, client=fake)
    r = runner(api)
    with store.transaction() as c:
        assert placement.auto_place(c, api.app.state.execution, "ops")["runner_id"] == r["runner_id"]
        assert CM.row(c, "ops") is None
    manager.tick()
    assert fake.calls == []
    assert get(api, "cloud-machines") == {"offered": False, "sizes": [], "caps": {}, "shared": None}
    assert employee(api)["cloud_machine"] is None
    post(api, "bots/ops/cloud-machine", {"size": "large"}, expected=409)


def test_first_work_creates_the_machine_and_its_runner_is_that_bots_only(cloud):
    assert adopt(cloud)["mode"] == "cloud"
    assert cloud.tick() == []  # no work, no machine
    work(cloud)
    assert cloud.tick() == ["create"]
    _, key, size, code, hub = cloud.hq.calls[-1]
    assert (key, size, hub) == ("ops", "default", cloud.store.settings.runner_url) and len(code) > 30
    assert cloud.row()["state"] == "starting" and cloud.row()["machine_id"] == "m1"
    # The machine enrolls with that code: a computer named after the bot, closed to others, the bot assigned to it.
    enrolled = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    with cloud.store.read() as c:
        computer = dict(c.execute("SELECT * FROM runners_with_state WHERE id=?", (enrolled["runner_id"],)).fetchone())
        placed = c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()["runner_id"]
        others = placement.candidates(c, cloud.api.app.state.auth, "cpo")
    assert computer["label"] == "ops (cloud)" and not computer["accepts_member_bots"]
    assert placed == enrolled["runner_id"] and cloud.row()["runner_id"] == enrolled["runner_id"]
    assert enrolled["runner_id"] not in {r["id"] for r in others}
    # A retried enroll (lost answer) gets the same computer back, whatever label the machine sends.
    again = post(cloud.api, "runners/enroll", {"code": code, "label": "other", "platform": "linux"})
    assert again["runner_id"] == enrolled["runner_id"]
    computers = {m["id"]: m for m in get(cloud.api, "operations")["computers"]}
    assert computers[enrolled["runner_id"]]["cloud_machine"]["bot"] == "ops"
    shown = employee(cloud.api)["cloud_machine"]
    assert shown["mode"] == "cloud" and shown["state"] == "running"


@pytest.mark.parametrize("state", ["stopping", "stopped"])
def test_live_runner_contact_preserves_a_cloud_machines_stop_state(cloud, state):
    computer = enrolled(cloud)
    with cloud.store.transaction() as c:
        CM.save(c, "ops", state=state)
    ready(cloud.api, computer, ["ops"])
    assert cloud.row()["state"] == state
    assert employee(cloud.api)["cloud_machine"]["state"] == state
    shown = next(m for m in get(cloud.api, "operations")["computers"] if m["id"] == computer["runner_id"])
    assert shown["cloud_machine"]["state"] == state


def test_heartbeat_then_idle_stop_at_break_even_then_wake_with_a_resize(cloud):
    enrolled(cloud)
    cloud.hq.calls.clear()
    cloud.manager.synced = None
    cloud.tick()  # learns the sizes: the pause is 300 s here
    assert cloud.hq.actions() == []
    assert cloud.tick(60) == ["heartbeat"]
    assert cloud.tick(10) == ["heartbeat"]  # once a minute, not every look
    with cloud.store.transaction() as c:  # the queued chat is not why it stays on
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    cloud.hq.calls.clear()
    cloud.at[0] = cloud.row()["active_at"] + 299
    cloud.tick()
    assert cloud.hq.actions() == ["heartbeat"]
    cloud.tick(1)
    assert cloud.hq.actions() == ["heartbeat", "stop"] and cloud.row()["state"] == "stopped"
    assert cloud.tick(600) == ["heartbeat", "stop"]  # idle and stopped: nothing
    # A size chosen now waits for the next start, which sends it.
    post(cloud.api, "bots/ops/cloud-machine", {"size": "large"})
    assert cloud.row()["size"] == "large" and cloud.row()["machine_size"] == "default"
    work(cloud, text="Another thing")
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"]
    assert cloud.hq.calls[-1] == ("start", "m1", "large") and cloud.row()["machine_size"] == "large"
    cloud.hq.calls.clear()
    cloud.tick(10)
    assert cloud.hq.actions() == []  # running now: no second start


def test_the_default_pause_is_30_minutes_of_idle_and_not_before(cloud, monkeypatch):
    monkeypatch.setattr(CM, "PAUSE_MINUTES", 30)  # this test is of the real default, not the fixture's
    enrolled(cloud)
    cloud.hq.calls.clear()
    cloud.manager.synced = None
    cloud.tick()
    with cloud.store.transaction() as c:  # the queued chat is not why it stays on
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    cloud.at[0] = cloud.row()["active_at"] + 1799
    cloud.tick()
    assert "stop" not in cloud.hq.actions()
    cloud.tick(1)
    assert cloud.hq.actions()[-1] == "stop" and cloud.row()["state"] == "stopped"


def test_a_custom_pause_is_the_idle_time_the_machine_stops_after(cloud):
    enrolled(cloud)
    post(cloud.api, "bots/ops/cloud-machine", {"pause_minutes": 45})
    cloud.hq.calls.clear()
    cloud.manager.synced = None
    cloud.tick()
    with cloud.store.transaction() as c:  # the queued chat is not why it stays on
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    cloud.at[0] = cloud.row()["active_at"] + 2699
    cloud.tick()
    assert "stop" not in cloud.hq.actions()
    cloud.tick(1)
    assert cloud.hq.actions()[-1] == "stop" and cloud.row()["state"] == "stopped"


def test_work_its_machine_never_takes_does_not_start_it_again_but_new_work_does(cloud):
    enrolled(cloud)
    cloud.tick(400)  # the chat was never claimed there: idle, stopped
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.tick(600) == [] and cloud.row()["problem"] == "stuck"
    work(cloud, text="Another thing")
    assert cloud.tick(10) == ["start"] and cloud.row()["problem"] == ""


@pytest.mark.parametrize("stop_state", ["stopping", "stopped"])
def test_a_stop_still_listed_as_running_keeps_its_idle_clock_and_wake_guard(cloud, monkeypatch, stop_state):
    enrolled(cloud)
    before = cloud.row()
    cloud.hq.machines["m1"]["state"] = "running"
    stop = cloud.hq.stop

    def delayed(machine_id):
        cloud.hq.calls.append(("stop", machine_id))
        return {**cloud.hq.machines[machine_id], "state": stop_state}

    monkeypatch.setattr(cloud.hq, "stop", delayed)
    cloud.hq.calls.clear()
    cloud.at[0] = before["active_at"] + 400  # past both the start and the queued job's idle window
    assert cloud.tick() == ["stop"] and cloud.row()["state"] == stop_state
    monkeypatch.setattr(cloud.hq, "stop", stop)
    cloud.manager.synced = None  # HQ's next list still says running while the stop lands
    assert cloud.tick(10) == ["stop", "stop"] and cloud.row()["state"] == "stopped"
    after = cloud.row()
    assert (after["active_at"], after["wake_key"], after["woke_at"]) == (
        before["active_at"],
        before["wake_key"],
        before["woke_at"],
    )
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.tick(600) == []  # its old work has already spent its wake


def test_work_queued_as_it_goes_quiet_keeps_it_on_for_the_runner_to_take(cloud):
    enrolled(cloud)
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    start = cloud.row()["active_at"]
    cloud.at[0] = start + 290
    work(cloud, text="Another thing")  # queued (real clock) just before the idle stop
    queued = cloud.at[0]
    with cloud.store.transaction() as c:  # the hub's clock is the fake one's
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops' AND state='queued'", (stamp(cloud),))
    cloud.hq.calls.clear()
    cloud.at[0] = start + 300
    cloud.tick()
    cloud.at[0] = queued + 299
    cloud.tick()
    assert "stop" not in cloud.hq.actions() and cloud.row()["problem"] == ""
    cloud.at[0] = queued + 300  # never claimed: it stops after all
    cloud.tick()
    assert cloud.hq.actions()[-1] == "stop"


def test_a_machine_that_never_enrolls_is_made_again_with_a_fresh_code_three_times_at_most(cloud):
    adopt(cloud)
    work(cloud)
    deadline = CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE
    codes = []
    for attempt in range(CM.ENROLL_TRIES):
        cloud.hq.calls.clear()
        assert cloud.tick(10) == ["create"]
        codes.append(cloud.hq.calls[-1][3])
        made = cloud.row()["machine_id"]
        assert cloud.row()["enroll_by"] == cloud.at[0] + deadline
        # It boots for longer than its pause: never idle-stopped meanwhile.
        cloud.tick(deadline - 1)
        assert "stop" not in cloud.hq.actions() and "delete" not in cloud.hq.actions()
        cloud.tick(1)
        assert cloud.hq.actions()[-1] == "delete" and ("delete", made) in cloud.hq.calls
        assert cloud.row()["state"] == "deleted" and cloud.row()["enroll_fails"] == attempt + 1
    assert len(set(codes)) == CM.ENROLL_TRIES
    assert [e["target"] for e in events(cloud, "cloud_machine.deleted")] == ["ops"] * CM.ENROLL_TRIES
    # Three in a row never enrolled: nothing more is made for this work or new work, and people see why.
    cloud.hq.calls.clear()
    work(cloud, text="Another thing")
    assert cloud.tick(10) == [] and cloud.tick(600) == [] and cloud.row()["problem"] == "no_enroll"
    with cloud.store.read() as c:
        assert CM.waiting(c, "ops") == "its cloud machine never connected to this server"
        assert "ops" in CM.health(c, cloud.store.settings)["summary"]
    # Settings cannot reopen the retry loop. Only an explicit replacement tries again.
    post(cloud.api, "bots/ops/cloud-machine", {"size": "large"})
    assert cloud.row()["enroll_fails"] == CM.ENROLL_TRIES and cloud.tick(10) == []
    assert cloud.row()["problem"] == "no_enroll"
    response = cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers())
    assert response.status_code == 200, response.text
    assert cloud.row()["problem"] == "" and cloud.tick(10) == ["create"]
    post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert cloud.row()["enroll_by"] == 0 and cloud.row()["enroll_fails"] == 0 and cloud.row()["runner_id"]


def test_the_new_machine_waits_for_hq_to_finish_deleting_the_one_that_never_enrolled(cloud):
    adopt(cloud)
    work(cloud)
    assert cloud.tick(10) == ["create"]
    pending = []
    cloud.hq.delete = lambda machine_id: (cloud.hq.calls.append(("delete", machine_id)), pending.append(machine_id))
    cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)
    assert cloud.hq.actions()[-1] == "delete" and pending == ["m1"]
    cloud.hq.machines["m1"]["pending"] = "delete"
    # HQ keeps m1 live until boat confirms. A create can ask for a fresh id but cannot take m1 back.
    cloud.hq.calls.clear()
    cloud.manager.synced = None
    assert cloud.tick(10) == ["create"]
    assert cloud.row()["machine_id"] == "m1" and cloud.row()["state"] == "deleted" and not cloud.row()["enroll_by"]
    assert cloud.tick(5) == ["create"]
    cloud.hq.machines["m1"]["state"] = "deleted"  # boat confirmed
    cloud.manager.synced = None
    assert cloud.tick(10) == ["create", "create"]
    assert cloud.row()["machine_id"] == "m2" and cloud.row()["enroll_by"] == cloud.at[0] + (
        CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE
    )


def test_a_create_whose_answer_was_lost_is_not_taken_for_a_machine_that_never_enrolled(cloud):
    adopt(cloud)
    work(cloud)
    made = cloud.hq.create

    def lost(*args):
        made(*args)  # HQ made it; the answer never came back
        raise CM.Refused("unreachable")

    cloud.hq.create = lost
    assert cloud.tick(10) == ["create"] and cloud.row()["machine_id"] is None
    first = cloud.hq.calls[-1][3]
    del cloud.hq.create
    post(cloud.api, "runners/enroll", {"code": first, "label": "boat-vm", "platform": "linux"})
    assert cloud.row()["enroll_by"] == 0
    # HQ's list is read before any retry and gives the machine back: it is enrolled, so no deadline and no second create.
    assert cloud.tick(15) == ["create"]
    assert cloud.row()["machine_id"] == "m1" and cloud.row()["enroll_by"] == 0 and cloud.row()["problem"] == ""
    assert cloud.row()["active_at"]  # its idle time counts from now, not from the old work
    cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE + 10)
    assert "delete" not in cloud.hq.actions()


def test_a_refused_list_leaves_one_event_per_change_and_cloud_being_off_leaves_none(cloud):
    def events():
        with cloud.store.read() as c:
            return [json.loads(r["detail"]) for r in c.execute("SELECT detail FROM events WHERE action=?", (kind,))]

    kind = "cloud_machine.list_refused"
    cloud.hq.list = lambda: (_ for _ in ()).throw(CM.Refused("boat_error", 502))
    for _ in range(2):
        cloud.manager.sync(cloud.hq, cloud.at[0])
    assert events() == [{"code": "boat_error", "status": 502}]
    cloud.hq.list = lambda: (_ for _ in ()).throw(CM.Refused("not_configured", 503))
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert len(events()) == 1


def test_a_machine_hq_marked_failed_is_made_again_not_started(cloud):
    adopt(cloud)
    work(cloud)
    made = cloud.hq.create

    def failed(*args):
        made(*args)  # HQ made it; boat never gave it a computer
        cloud.hq.machines["m1"]["state"] = "failed"
        raise CM.Refused("boat_error", 502)

    cloud.hq.create = failed
    assert cloud.tick(10) == ["create"] and cloud.row()["machine_id"] is None
    del cloud.hq.create
    # HQ's list says it failed: the row keeps its id and state, and the next want makes a new one, never a start.
    cloud.manager.synced = None
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert cloud.row()["machine_id"] == "m1" and cloud.row()["state"] == "failed"
    assert cloud.row()["enroll_fails"] == 1  # counted once, not at every list
    cloud.manager.synced = None
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert cloud.row()["enroll_fails"] == 1
    cloud.hq.calls.clear()
    assert cloud.tick(20) == ["create"]
    assert cloud.hq.calls[-1][0] == "create" and cloud.row()["machine_id"] == "m2"
    assert cloud.row()["state"] == "starting" and cloud.row()["problem"] == ""
    post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert cloud.row()["enroll_by"] == 0 and cloud.row()["runner_id"] and cloud.row()["enroll_fails"] == 0


def test_a_boat_that_keeps_failing_stops_being_asked(cloud):
    adopt(cloud)
    work(cloud)
    made = cloud.hq.create

    def failed(*args):
        machine = made(*args)
        cloud.hq.machines[machine["id"]]["state"] = "failed"
        raise CM.Refused("boat_error", 502)

    cloud.hq.create = failed
    for _ in range(40):  # ordinary looks, 10 s apart: HQ is listed before each retry
        cloud.tick(10)
    assert cloud.hq.actions().count("create") == CM.ENROLL_TRIES  # then it waits for a person
    assert cloud.row()["problem"] == "no_enroll" and cloud.row()["enroll_fails"] == CM.ENROLL_TRIES


def test_an_hq_outage_never_uses_up_the_tries(cloud):
    adopt(cloud)
    work(cloud)
    made = cloud.hq.create

    def unreachable(*args):
        raise CM.Refused("unreachable", 0)

    cloud.hq.create = unreachable
    for _ in range(CM.ENROLL_TRIES + 2):
        cloud.tick(CM.BACKOFF_MAX)
    assert cloud.row()["enroll_fails"] == 0 and cloud.row()["problem"] != "no_enroll"
    cloud.hq.create = made
    cloud.hq.calls.clear()
    assert cloud.tick(CM.BACKOFF_MAX) == ["create"] and cloud.row()["machine_id"]


def test_shared_create_busy_backs_off_until_a_machine_can_enroll(cloud, monkeypatch):
    adopt(cloud, place="shared")
    work(cloud)
    create = cloud.hq.create
    tries = CM.ENROLL_TRIES + 1

    def busy(*args):
        machine = create(*args)
        if cloud.hq.n <= tries:
            cloud.hq.machines[machine["id"]].update(state="failed", last_error="busy")
            raise CM.Refused("busy", 503)
        return machine

    monkeypatch.setattr(cloud.hq, "create", busy)
    for attempt in range(tries):
        assert cloud.tick() == ["create"] * (attempt + 1)
        delay = CM.BACKOFF * 2**attempt
        retry_at = cloud.at[0] + delay
        cloud.tick(delay - 1)
        failed = cloud.row(CM.SHARED)
        assert failed["state"] == "failed" and failed["problem"] == "hq:busy"
        assert failed["enroll_fails"] == 0 and failed["next_try_at"] == retry_at
        assert len(cloud.hq.actions()) == attempt + 1
        cloud.at[0] += 1

    assert cloud.tick() == ["create"] * (tries + 1)
    computer = post(
        cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"}
    )
    enrolled = cloud.row(CM.SHARED)
    assert enrolled["runner_id"] == computer["runner_id"]
    assert enrolled["enroll_fails"] == 0 and enrolled["problem"] == ""


@pytest.mark.parametrize("already_counted", [False, True])
def test_a_listed_temporary_failure_backs_off_without_extending_on_each_list(cloud, already_counted):
    adopt(cloud)
    work(cloud)
    assert cloud.tick() == ["create"]
    machine_id = cloud.row()["machine_id"]
    code = "removing" if already_counted else "version_conflict"
    cloud.hq.machines[machine_id].update(state="failed", last_error=code)
    if already_counted:
        with cloud.store.transaction() as c:
            CM.save(c, "ops", state="failed", last_error=code, problem="no_enroll", enroll_fails=CM.ENROLL_TRIES)
            c.execute("INSERT INTO cloud_machine_enrollment_failures(machine_id,bot) VALUES(?,?)", (machine_id, "ops"))
    expected_count = CM.ENROLL_TRIES - 1 if already_counted else 0
    assert cloud.tick(CM.SYNC) == ["create"]
    failed = cloud.row()
    assert failed["state"] == "failed" and failed["problem"] == "hq:" + code
    assert failed["enroll_fails"] == expected_count
    assert failed["next_try_at"] == cloud.at[0] + CM.BACKOFF
    cloud.manager.synced = None
    assert cloud.tick(CM.BACKOFF - 1) == ["create"]
    assert cloud.row()["next_try_at"] == failed["next_try_at"]
    assert cloud.tick(1) == ["create", "create"]
    assert cloud.row()["machine_id"] != machine_id and cloud.row()["enroll_fails"] == expected_count


def test_a_failed_machine_that_enrolled_does_not_use_the_replacements_retry_budget(cloud):
    runner_id = shared_enrolled(cloud, "ops")
    machine_id = cloud.row(CM.SHARED)["machine_id"]
    cloud.hq.machines[machine_id].update(state="failed", last_error="not_ready")
    assert cloud.tick(CM.SYNC) == ["create", "create"]
    fresh = cloud.row(CM.SHARED)
    assert fresh["machine_id"] != machine_id and fresh["enroll_fails"] == 0
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (runner_id,)).fetchone()[0]


def test_heartbeat_not_running_relists_and_resumes_the_same_shared_machine(cloud, monkeypatch):
    runner_id = shared_enrolled(cloud, "ops")
    pausing(cloud)
    machine_id = cloud.row(CM.SHARED)["machine_id"]
    idle(cloud)
    assert cloud.tick(CM.PAUSE_MINUTES * 60)[-1] == "stop"
    post(cloud.api, "cloud-machines/shared", {"always_on": True})
    assert cloud.tick()[-1] == "start"
    heartbeat = cloud.hq.heartbeat

    def stopped(mid):
        cloud.hq.machines[mid]["state"] = "stopped"
        return heartbeat(mid)

    monkeypatch.setattr(cloud.hq, "heartbeat", stopped)
    cloud.hq.fail["heartbeat"] = [CM.Refused("not_running", 409)]
    assert cloud.tick(CM.HEARTBEAT)[-1] == "heartbeat"
    assert cloud.tick(CM.BACKOFF - 1)[-1] == "heartbeat"
    assert cloud.row(CM.SHARED)["state"] == "stopped"
    assert cloud.tick(1)[-1] == "start"
    current = cloud.row(CM.SHARED)
    assert current["machine_id"] == machine_id and current["runner_id"] == runner_id
    assert cloud.hq.actions().count("create") == 1
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (runner_id,)).fetchone()[0] is None


def test_a_made_machine_boat_then_fails_is_made_again_for_the_same_work(cloud):
    adopt(cloud)
    work(cloud)
    assert cloud.tick(10) == ["create"] and cloud.row()["wake_key"]  # woken for this work
    first = cloud.row()["machine_id"]
    cloud.hq.machines[first]["state"] = "failed"  # boat never gave it a computer
    cloud.manager.synced = None
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert cloud.row()["state"] == "failed" and cloud.row()["enroll_fails"] == 1 and not cloud.row()["wake_key"]
    cloud.hq.calls.clear()
    assert cloud.tick(20) == ["create"] and cloud.row()["machine_id"] != first


def test_a_failure_already_counted_is_never_counted_again(cloud):
    adopt(cloud)
    work(cloud)
    assert cloud.tick(10) == ["create"]
    mine = cloud.row()["machine_id"]
    # Even if HQ listed an old failed machine beside this row's own deleted one under the same key, the row keeps its own.
    cloud.hq.machines["old"] = dict(cloud.hq.machines[mine], id="old", state="failed")
    cloud.hq.machines[mine]["state"] = "deleted"
    with cloud.store.transaction() as c:
        CM.save(c, cloud.row()["bot"], state="deleted", enroll_fails=2)
    cloud.manager.synced = None
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert cloud.row()["machine_id"] == mine and cloud.row()["enroll_fails"] == 2


def test_a_row_failed_before_this_release_is_not_stuck_on_its_old_wake(cloud):
    adopt(cloud)
    work(cloud)
    assert cloud.tick(10) == ["create"]
    first = cloud.row()["machine_id"]
    cloud.hq.machines[first]["state"] = "failed"
    with cloud.store.transaction() as c:  # as the old sync left it: failed, wake guard kept
        CM.save(c, cloud.row()["bot"], state="failed", enroll_by=None)
    assert cloud.row()["wake_key"]
    cloud.hq.calls.clear()
    assert cloud.tick(20) == ["create"] and cloud.row()["machine_id"] != first


def test_an_ambiguous_create_waits_for_hq_within_its_hold_then_counts_listed_failures(cloud):
    adopt(cloud)
    work(cloud)
    made, listed = cloud.hq.create, cloud.hq.list

    def failed(*args):
        machine = made(*args)
        cloud.hq.machines[machine["id"]]["state"] = "failed"
        raise CM.Refused("boat_error", 502)

    def down():
        raise CM.Refused("unreachable", 0)

    cloud.hq.create, cloud.hq.list = failed, down
    for _ in range(12):
        cloud.tick(CM.TICK)
    assert cloud.hq.actions().count("create") == 1  # HQ's list has not answered within the bounded hold
    cloud.hq.list = listed
    for _ in range(40):
        cloud.tick(CM.BACKOFF_MAX)
    assert cloud.hq.actions().count("create") == CM.ENROLL_TRIES


def test_a_look_that_raises_is_named_on_its_row_until_the_next_create_goes_out(cloud, monkeypatch):
    adopt(cloud)
    work(cloud)
    real_mint = CM.mint

    def unowned(c, key, owner=None):
        raise Problem("operator", "Nobody on the roster to own this cloud machine's computer", 409)

    monkeypatch.setattr(CM, "mint", unowned)
    assert cloud.tick(10) == []  # the look raised before HQ was asked
    assert cloud.row()["problem"] == "error:operator" and cloud.row()["problem_at"]
    assert employee(cloud.api)["cloud_machine"]["problem"] == "Couldn't be made or started (operator): trying again"
    with cloud.store.read() as c:
        assert "couldn't be made or started (operator)" in CM.waiting(c, "ops")
    monkeypatch.setattr(CM, "mint", real_mint)
    assert cloud.tick(10) == ["create"] and cloud.row()["problem"] == ""


def test_a_look_that_raises_with_nothing_to_do_is_cleared_by_the_next_clean_look(cloud, monkeypatch):
    adopt(cloud)  # no work: no machine is wanted
    real_facts = CM.facts

    def broken(*args):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(CM, "facts", broken)
    assert cloud.tick(10) == [] and cloud.row()["problem"] == "error:RuntimeError"
    monkeypatch.setattr(CM, "facts", real_facts)
    assert cloud.tick(10) == [] and cloud.row()["problem"] == ""


def test_a_create_waiting_on_a_refused_list_says_so_on_its_row_and_goes_out_once_listed(cloud):
    adopt(cloud)
    work(cloud)
    cloud.hq.fail["create"] = [CM.Refused("boat_error", 502)]  # refused once: the create after it waits on HQ's list
    assert cloud.tick(10) == ["create"] and cloud.row()["problem"] == "hq:boat_error"
    adopt(cloud, "cpo")
    work(cloud, "cpo")
    listed = cloud.hq.list

    def down():
        raise CM.Refused("unreachable", 0)

    cloud.hq.list = down
    cloud.hq.calls.clear()
    assert cloud.tick(CM.BACKOFF) == [] and cloud.row("cpo")["problem"] == "hq:unreachable"
    cloud.hq.list = listed
    assert cloud.tick(CM.BACKOFF_MAX) == ["create", "create"] and cloud.row("cpo")["problem"] == ""


def test_a_create_hq_answers_as_failed_counts_too(cloud):
    adopt(cloud)
    work(cloud)
    made = cloud.hq.create

    def failed(*args):
        machine = made(*args)
        cloud.hq.machines[machine["id"]]["state"] = "failed"
        return dict(cloud.hq.machines[machine["id"]])

    cloud.hq.create = failed
    for _ in range(40):
        cloud.tick(CM.BACKOFF_MAX)
    assert cloud.hq.actions().count("create") == CM.ENROLL_TRIES and cloud.row()["problem"] == "no_enroll"


def test_always_on_starts_with_no_work_and_never_idles(cloud):
    enrolled(cloud)
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    cloud.tick(400)
    assert cloud.row()["state"] == "stopped"
    post(cloud.api, "bots/ops/cloud-machine", {"always_on": True})
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"]
    for _ in range(5):
        cloud.tick(600)
    assert set(cloud.hq.actions()[1:]) == {"heartbeat"}


def test_a_frequent_watcher_keeps_it_on_and_a_due_one_wakes_it(cloud):
    r = enrolled(cloud)
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")

    def ran(seconds_ago, every):
        when = H.shift(H.now(), seconds=-seconds_ago + (cloud.at[0] - time.time()))
        with cloud.store.transaction() as c:
            c.execute(
                "INSERT INTO watcher_runs(bot,name,runner_id,started_at,finished_at,exit_code,every) "
                "VALUES('ops','mail',?,?,?,0,?) ON CONFLICT(bot,name) DO UPDATE SET finished_at=excluded.finished_at",
                (r["runner_id"], when, when, every),
            )

    for _ in range(4):  # every two minutes: never idle for 300 s
        cloud.at[0] += 120
        ran(0, 120)
        cloud.tick()
    assert "stop" not in cloud.hq.actions()
    # A run that falls due and is never taken counts from when it fell due (120 s after the last), like queued work.
    cloud.tick(419)
    assert cloud.hq.actions()[-1] == "heartbeat"
    cloud.tick(1)
    assert cloud.hq.actions()[-1] == "stop"
    # Its next run is due and the machine is off: it starts for it.
    cloud.hq.calls.clear()
    ran(3600, 1800)
    assert cloud.tick(10) == ["start"]


def test_out_of_credit_starts_nothing_until_open_again(cloud):
    enrolled(cloud)
    cloud.tick(400)
    assert cloud.row()["state"] == "stopped"
    cloud_access.apply(cloud.store, cloud_access.parse(signals("frozen", "out_of_credit")))
    work(cloud, text="More")
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.row()["problem"] == "out_of_credit"
    with cloud.store.read() as c:
        assert CM.waiting(c, "ops").startswith("out of credit")
    # HQ says 402 even though this server thought it open: the same, asked again only once HQ says open.
    cloud_access.apply(cloud.store, cloud_access.parse(signals("open")))
    cloud.hq.fail["start"] = [CM.Refused("frozen", 402)]
    assert cloud.tick(10) == ["start"] and cloud.row()["problem"] == "out_of_credit"
    assert cloud.tick(10) == ["start"]  # waits out FROZEN_RETRY
    cloud_access.apply(cloud.store, cloud_access.parse(signals("open")))
    assert cloud.tick(10) == ["start", "start"] and cloud.row()["problem"] == ""


def test_hq_errors_back_off_with_one_event_and_a_wait_note(cloud):
    enrolled(cloud)
    cloud.tick(400)
    work(cloud, text="More")
    refused = CM.Refused("http_429", 429)
    cloud.hq.fail["start"] = [refused, refused, refused]
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"]
    assert cloud.row()["problem"] == "hq:http_429" and cloud.row()["failures"] == 1
    with cloud.store.read() as c:
        assert "didn't start" in CM.waiting(c, "ops")
    assert cloud.tick(10) == ["start"]  # inside 15 s: no call
    assert cloud.tick(6) == ["start", "start"]  # 15 s, then 30 s
    assert cloud.tick(20) == ["start", "start"]
    assert cloud.tick(11) == ["start", "start", "start"]
    assert len(events(cloud, "cloud_machine.refused")) == 1  # one per streak, not per retry
    assert cloud.tick(60) == ["start"] * 4
    assert cloud.row()["failures"] == 0 and cloud.row()["problem"] == ""


def test_a_refused_stop_backs_off_after_the_last_bot_is_drained(cloud):
    enrolled(cloud)
    idle(cloud)
    draining(cloud, "ops", 1)
    cloud.hq.fail["stop"] = [CM.Refused("unreachable"), CM.Refused("unreachable")]
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["stop"]
    assert cloud.tick(10) == ["stop"]  # inside the first 15-second backoff
    assert cloud.tick(5) == ["stop", "stop"]
    assert cloud.tick(29) == ["stop", "stop"]  # the second refusal waits 30 seconds
    assert cloud.tick(1) == ["stop", "stop", "stop"]
    assert cloud.row()["state"] == "stopped" and cloud.row()["failures"] == 0


def test_a_resume_right_after_a_stop_retries_soon_without_counting_a_failure(cloud):
    enrolled(cloud)
    cloud.tick(400)
    work(cloud, text="More")
    cloud.hq.fail["start"] = [CM.Refused("sandbox_stopping", 409)]
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"]
    assert cloud.row()["failures"] == 0 and cloud.row()["problem"] == ""
    assert cloud.tick(5) == ["start", "start"] and cloud.row()["state"] == "starting"


def silent_with_waiting_work(cloud):
    """An enrolled own machine still running at HQ, silent for 30 minutes, with a fresh runnable job.

    Both times are on the manager's clock (`cloud.at[0]`), which starts at the real time and then moves only by ticks.
    A job's created_at and a heartbeat are stamped with the real time, which has moved on by however long setup took:
    on a slow runner over a second, so OFFLINE_RESTART_DELAY + 1 after the post was not yet the delay after it."""
    computer = enrolled(cloud)
    idle(cloud)
    work(cloud, text="Please run after the machine restarts.")
    with cloud.store.transaction() as c:
        CM.save(c, "ops", state="running")
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops' AND state='queued'", (CM.stamp(cloud.at[0]),))
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (CM.stamp(cloud.at[0] - 30 * 60), computer["runner_id"]),
        )
    cloud.hq.machines["m1"]["state"] = "running"
    cloud.hq.calls.clear()
    return computer


def test_an_offline_own_machine_is_restarted_and_recorded_without_a_person_card(cloud):
    computer = silent_with_waiting_work(cloud)
    # HQ's start leaves a running machine as it is: the restart stops it, and the waiting work starts it again.
    assert cloud.tick(CM.OFFLINE_RESTART_DELAY + 1) == ["stop"]
    assert cloud.row()["state"] == "stopped" and cloud.row()["problem"] == CM.OFFLINE_RESTARTING
    stopped = events(cloud, "cloud_machine.stopped")[-1]
    assert json.loads(stopped["detail"])["reason"] == CM.OFFLINE_REASON
    assert cloud.tick(1) == ["stop", "start"]
    assert cloud.hq.machines["m1"]["state"] == "starting"
    assert CM.machine_view(cloud.row())["restarting"] is True
    reported(cloud, computer)
    assert cloud.row()["problem"] == ""
    # Silent again at once: not restarted again within the hour.
    with cloud.store.transaction() as c:
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (H.now(), computer["runner_id"]))
    cloud.hq.machines["m1"]["state"] = "running"
    cloud.hq.calls.clear()
    cloud.tick(CM.OFFLINE_RESTART_DELAY + 1)
    restarts = [e for e in events(cloud, "cloud_machine.stopped") if CM.OFFLINE_REASON in (e["detail"] or "")]
    assert len(restarts) == 1
    with cloud.store.read() as c:
        active, want, _, _ = CM.bot_want(c, cloud.store.settings, "ops", computer["runner_id"], cloud.at[0])
        assert active and want.startswith("job:")
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM tasks WHERE title LIKE 'Health: Check %cloud machine' LIMIT 1").fetchone()


def with_agent_ops(cloud):
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('botops','botops','Agent Ops','active')")


def machine_cards(cloud):
    with cloud.store.read() as c:
        return [
            {**dict(r), "body": H.task_words(c, r["id"])}  # what Tico gave Agent Ops: its instructions
            for r in c.execute("SELECT id,title,owner_id,status FROM tasks WHERE title LIKE 'Check %cloud machine'")
        ]


@pytest.mark.parametrize(("code", "status"), [("starts_full", 429), ("cpu_cap", 409)])
def test_a_refused_offline_restart_files_one_agent_ops_task_and_keeps_the_existing_retry(cloud, code, status):
    with_agent_ops(cloud)
    silent_with_waiting_work(cloud)
    cloud.hq.fail["start"] = [CM.Refused(code, status), CM.Refused(code, status)]
    assert cloud.tick(CM.OFFLINE_RESTART_DELAY + 1) == ["stop"]
    assert cloud.tick(1) == ["stop", "start"]
    current = cloud.row()
    assert current["machine_id"] == "m1" and current["problem"] == "hq:" + code
    assert current["next_try_at"] == cloud.at[0] + CM.BACKOFF
    cards = machine_cards(cloud)
    assert len(cards) == 1
    card = cards[0]
    assert card["owner_id"] == H.bot_actor(H.FLEET_MAINTAINER)
    assert "ops" in card["body"] and code in card["body"] and "will not replace the machine" in card["body"]
    assert "Replace the machine, or check it." in card["body"]
    assert "keeper" not in (card["title"] + card["body"]).lower()
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM tasks WHERE owner_id LIKE 'human:%' LIMIT 1").fetchone()
    cloud.hq.calls.clear()
    assert cloud.tick(14) == []
    # The retry is refused again: still one open task.
    assert cloud.tick(CM.BACKOFF) == ["start"]
    assert len(machine_cards(cloud)) == 1


def test_the_refused_restart_task_is_one_open_per_bot_and_only_with_agent_ops(cloud):
    adopt(cloud)
    with cloud.store.transaction() as c:
        assert file_health_card(c, "ops", "starts_full", cloud.at[0]) is None  # no Agent Ops: nothing filed
    assert machine_cards(cloud) == []
    with_agent_ops(cloud)
    with cloud.store.transaction() as c:
        first = file_health_card(c, "ops", "starts_full", cloud.at[0])
        assert first and file_health_card(c, "ops", "cpu_cap", cloud.at[0]) is None
    assert len(machine_cards(cloud)) == 1
    with cloud.store.transaction() as c:
        H.task_done(c, H.TICO_ACTOR, first, "Machine replaced.")
        assert file_health_card(c, "ops", "cpu_cap", cloud.at[0])  # closed: the next refusal files a new one


def restarted(cloud):
    """An offline restart under way: stopped for it, then started by the work's wake. Returns the computer."""
    computer = silent_with_waiting_work(cloud)
    assert cloud.tick(CM.OFFLINE_RESTART_DELAY + 1) == ["stop"]
    assert cloud.tick(1) == ["stop", "start"]
    assert cloud.row()["problem"] == CM.OFFLINE_RESTARTING
    return computer


def person_reach(cloud):
    with cloud.store.read() as c:
        return (
            c.execute("SELECT count(*) FROM tasks WHERE owner_id LIKE 'human:%'").fetchone()[0],
            c.execute("SELECT count(*) FROM message_deliveries WHERE recipient LIKE 'human:%'").fetchone()[0],
        )


def test_a_restart_that_never_checks_in_fails_once_to_agent_ops_and_does_not_loop(cloud):
    with_agent_ops(cloud)
    restarted(cloud)
    before = person_reach(cloud)
    for _ in range(CM.OFFLINE_RESTART_DELAY // 60 - 1):  # past the 5-minute pause these tests set: not idle yet
        cloud.tick(60)
    cloud.tick(58)  # one second short of the stop's deadline
    assert cloud.row()["state"] == "starting" and cloud.row()["problem"] == CM.OFFLINE_RESTARTING
    assert machine_cards(cloud) == []
    cloud.tick(1)
    assert cloud.row()["problem"] == "" and CM.machine_view(cloud.row())["restarting"] is False
    (card,) = machine_cards(cloud)
    assert card["owner_id"] == H.bot_actor(H.FLEET_MAINTAINER) and card["status"] == "open"
    assert "ops" in card["body"] and "did not come back" in card["body"] and "refused" not in card["body"]
    assert len(events(cloud, "cloud_machine.restart_failed")) == 1
    assert person_reach(cloud) == before  # nobody is told
    # Still silent with work waiting, for hours: no second restart and no second task.
    for _ in range(4):
        cloud.tick(CM.OFFLINE_RESTART_GAP)
    restarts = [e for e in events(cloud, "cloud_machine.stopped") if CM.OFFLINE_REASON in (e["detail"] or "")]
    assert len(restarts) == 1
    assert len(machine_cards(cloud)) == 1 and len(events(cloud, "cloud_machine.restart_failed")) == 1
    assert person_reach(cloud) == before


def test_a_restart_checked_in_before_its_deadline_files_nothing(cloud):
    with_agent_ops(cloud)
    computer = restarted(cloud)
    cloud.tick(CM.OFFLINE_RESTART_DELAY - 2)
    reported(cloud, computer)
    assert cloud.row()["problem"] == ""
    cloud.tick(CM.OFFLINE_RESTART_DELAY)
    assert machine_cards(cloud) == [] and events(cloud, "cloud_machine.restart_failed") == []


def test_a_failed_restart_that_checks_in_later_can_be_restarted_again_after_the_hour(cloud):
    with_agent_ops(cloud)
    computer = restarted(cloud)
    cloud.tick(CM.OFFLINE_RESTART_DELAY)
    assert len(machine_cards(cloud)) == 1
    reported(cloud, computer)  # back after all: the next silence is a fresh one
    assert cloud.row()["problem"] == ""
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), minutes=5), computer["runner_id"]),
        )
        CM.save(c, "ops", state="running")
    cloud.hq.machines["m1"]["state"] = "running"
    cloud.hq.calls.clear()
    cloud.tick(CM.OFFLINE_RESTART_GAP)
    assert "stop" in cloud.hq.actions() and cloud.row()["problem"] == CM.OFFLINE_RESTARTING


def test_a_same_choice_reposted_keeps_the_start_refusal_and_its_wake_guard(cloud):
    enrolled(cloud)
    cloud.tick(400)
    work(cloud, text="More")
    cloud.hq.fail["start"] = [CM.Refused("starts_full", 429)]
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"] and cloud.row()["problem"] == "hq:starts_full" and cloud.row()["wake_key"]
    refused = cloud.row()
    # Re-posting the choice a bot already has (a script reading the view it returns) changes none of it.
    for body in ({"mode": "cloud"}, {"mode": "cloud", "placement": "own"}):
        post(cloud.api, "bots/ops/cloud-machine", body)
        assert employee(cloud.api)["cloud_machine"]["problem"] == "Didn't start (starts_full): trying again"
        after = cloud.row()
        assert (after["problem"], after["problem_at"], after["wake_key"], after["mode"], after["placement"]) == (
            refused["problem"],
            refused["problem_at"],
            refused["wake_key"],
            "cloud",
            "own",
        )


def test_a_same_choice_reposted_does_not_wake_a_machine_whose_work_already_stuck(cloud):
    enrolled(cloud)
    cloud.tick(400)  # the chat was never claimed there: idle, stopped
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.tick(600) == [] and cloud.row()["problem"] == "stuck"
    post(cloud.api, "bots/ops/cloud-machine", {"mode": "cloud"})
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.tick(600) == [] and cloud.row()["problem"] == "stuck"


def test_a_real_change_of_placement_still_clears_the_refusal_and_its_wake_guard(cloud):
    enrolled(cloud)
    cloud.tick(400)
    work(cloud, text="More")
    cloud.hq.fail["start"] = [CM.Refused("starts_full", 429)]
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"] and cloud.row()["problem"] == "hq:starts_full" and cloud.row()["wake_key"]
    idle(cloud)
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "shared"})
    assert cloud.row()["placement"] == "shared" and cloud.row()["problem"] == "" and cloud.row()["wake_key"] is None
    with cloud.store.transaction() as c:  # a refusal and a wake guard on its row, moving back
        CM.save(c, "ops", problem="hq:starts_full", problem_at=H.now(), wake_key="job:old")
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    assert cloud.row()["placement"] == "own" and cloud.row()["problem"] == "" and cloud.row()["wake_key"] is None


def test_a_machine_hq_no_longer_has_is_made_again_and_replaces_the_old_computer(cloud):
    first = enrolled(cloud)
    first_code = cloud.hq.calls[-1][3]
    cloud.tick(400)
    work(cloud, text="More")
    cloud.hq.fail["start"] = [CM.Refused("not_found", 404)]
    cloud.hq.machines["m1"]["state"] = "deleted"
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"] and cloud.row()["machine_id"] == "m1" and cloud.row()["state"] == "deleted"
    assert cloud.tick(10) == ["start", "create"]
    assert cloud.row()["runner_id"] is None and cloud.row()["enroll_by"] > cloud.at[0]
    assert cloud.api.post("/api/v2/runners/enroll", json={"code": first_code, "label": "boat-vm"}).status_code == 401
    code = cloud.hq.calls[-1][3]
    second = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    with cloud.store.read() as c:
        old = c.execute("SELECT revoked_at FROM runners WHERE id=?", (first["runner_id"],)).fetchone()
        placed = c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()["runner_id"]
    assert old["revoked_at"] and placed == second["runner_id"]


def test_moving_to_another_computer_stops_it_and_the_machine_can_then_be_deleted(cloud):
    enrolled(cloud)
    other = runner(cloud.api, label="Office Mac")
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
        generation = c.execute("SELECT generation FROM assignments WHERE bot='ops'").fetchone()["generation"]
    post(cloud.api, "bots/ops/cloud-machine", {"size": "small"}, expected=200)
    delete = cloud.api.delete("/api/v2/bots/ops/cloud-machine", headers=headers())
    assert delete.status_code == 409  # still runs there
    assign(cloud.api, other, "ops", generation)
    assert cloud.row()["mode"] == "computer"
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["stop"]
    work(cloud, text="More")
    assert cloud.tick(10) == ["stop"]  # its work goes to the other computer
    pending = []  # HQ keeps m1 live until boat confirms
    cloud.hq.delete = lambda machine_id: (cloud.hq.calls.append(("delete", machine_id)), pending.append(machine_id))
    delete = cloud.api.delete("/api/v2/bots/ops/cloud-machine", headers=headers())
    assert delete.status_code == 200, delete.text
    assert pending == ["m1"]
    cloud.hq.machines["m1"]["pending"] = "delete"
    assert cloud.row() == {
        **cloud.row(),
        "mode": "computer",
        "placement": "own",
        "machine_id": "m1",
        "state": "deleted",
        "runner_id": None,
    }
    assert employee(cloud.api)["cloud_machine"]["state"] == "deleted"
    assert cloud.api.delete("/api/v2/bots/ops/cloud-machine", headers=headers()).status_code == 404
    assert pending == ["m1"]
    # Choosing its own machine again makes a new one at its next work: not the doomed m1 HQ still answers with.
    post(cloud.api, "bots/ops/cloud-machine", {"mode": "cloud"})
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["create"] and cloud.row()["machine_id"] == "m1" and cloud.row()["state"] == "deleted"
    cloud.hq.machines["m1"]["state"] = "deleted"  # boat confirmed
    cloud.manager.synced = None
    assert cloud.tick(CM.BACKOFF) == ["create", "create"] and cloud.row()["machine_id"] == "m2"


def test_replace_own_machine_keeps_choices_revokes_and_enrolls_a_fresh_machine_with_the_plan(cloud):
    sid = plan_company(cloud, "ops")
    pick(cloud.api, "ops", "claude", sid)
    old = own_computer(cloud, token="ben-test")
    change_as(cloud, "ops", "ben-test", size="large", always_on=True, pause_minutes=45)
    before = cloud.row()
    url = "/api/v2/bots/ops/cloud-machine/replace"
    retry = headers("ben-test")
    cloud.hq.calls.clear()
    replaced = cloud.api.post(url, headers=retry)
    assert replaced.status_code == 200, replaced.text
    current = cloud.row()
    assert {key: current[key] for key in ("mode", "placement", "size", "always_on", "pause_minutes")} == {
        "mode": "cloud",
        "placement": "own",
        "size": "large",
        "always_on": 1,
        "pause_minutes": 45,
    }
    assert (current["machine_id"], current["state"], current["runner_id"], current["changed_by"]) == (
        before["machine_id"],
        "deleted",
        None,
        "human:ben",
    )
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (old["runner_id"],)).fetchone()["revoked_at"]
    assert cloud.api.post(url, headers=retry).json() == replaced.json()
    assert cloud.hq.calls == [("delete", before["machine_id"])]
    new = enroll_made(cloud, "ops")
    assert cloud.row()["machine_id"] != before["machine_id"]
    assert placed(cloud)["ops"] == new["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops", "claude")["subscription_id"] == sid
    assert not given(cloud, new["runner_id"])
    sign_in_report(cloud, new, "missing")
    assert can_run(cloud, "ops", new["runner_id"]) is True
    # A lost response retried after the next machine starts must never delete that new machine.
    assert cloud.api.post(url, headers=retry).json() == replaced.json()
    assert [call for call in cloud.hq.calls if call[0] == "delete"] == [("delete", before["machine_id"])]


def test_replace_requires_own_cloud_mode_and_permission_to_manage_the_bot(cloud):
    url = "/api/v2/bots/ops/cloud-machine/replace"
    computer = enrolled(cloud)
    assert cloud.api.post(url, headers=headers("cara-test")).status_code == 403
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "shared"})
    shared = cloud.api.post(url, headers=headers())
    assert shared.status_code == 409 and "/api/v2/cloud-machines/shared" in shared.json()["error"]["detail"]
    with cloud.store.transaction() as c:
        CM.save(c, "ops", mode="computer")
    assert cloud.api.post(url, headers=headers()).status_code == 409
    assert cloud.api.post("/api/v2/bots/finance/cloud-machine/replace", headers=headers()).status_code == 409
    assert not [call for call in cloud.hq.calls if call[0] == "delete"]
    with cloud.store.read() as c:
        assert not c.execute("SELECT revoked_at FROM runners WHERE id=?", (computer["runner_id"],)).fetchone()[0]


def test_an_unused_own_machine_can_be_deleted_while_the_bot_runs_elsewhere(cloud):
    old = enrolled(cloud)
    other = runner(cloud.api)
    idle(cloud)
    assign(cloud.api, other, "ops", generation(cloud, "ops"))
    ready(cloud.api, other, ["ops"])
    work(cloud)
    assert claim_on(cloud, other, "ops")["attempt"]
    response = cloud.api.delete("/api/v2/bots/ops/cloud-machine", headers=headers())
    assert response.status_code == 200, response.text
    assert cloud.row()["state"] == "deleted" and cloud.row()["mode"] == "computer"
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (old["runner_id"],)).fetchone()[0]
        assert not c.execute("SELECT revoked_at FROM runners WHERE id=?", (other["runner_id"],)).fetchone()[0]


@pytest.mark.parametrize("state", ["leased", "running"])
def test_replace_waits_for_the_current_turn(cloud, state):
    computer = enrolled(cloud)
    ready(cloud.api, computer, ["ops"])
    attempt = claim_on(cloud, computer, "ops")["attempt"]
    assert attempt
    with cloud.store.transaction() as c:
        c.execute("UPDATE attempts SET state=? WHERE id=?", (state, attempt["id"]))
    before = cloud.row()
    result = cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers())
    assert result.status_code == 409 and result.json()["error"]["detail"] == "Wait for the current turn to finish"
    assert cloud.row() == before
    assert not [call for call in cloud.hq.calls if call[0] == "delete"]


def test_replace_holds_claims_during_hq_and_releases_only_after_hq_reports_no_pending_delete(cloud, monkeypatch):
    computer = enrolled(cloud)
    ready(cloud.api, computer, ["ops"])
    answers = []

    def refused(machine_id):
        cloud.manager.sync(cloud.hq, cloud.at[0])
        answers.append(claim_on(cloud, computer, "ops"))
        cloud.manager.step(cloud.hq, "ops", cloud.at[0])  # the manager cannot start or stop a reserved machine
        assert leased(cloud, computer["runner_id"]) == []
        raise CM.Refused("forbidden", 403)

    monkeypatch.setattr(cloud.hq, "delete", refused)
    url = "/api/v2/bots/ops/cloud-machine/replace"
    retry = headers()
    assert cloud.api.post(url, headers=retry).status_code == 502
    assert answers[0]["attempt"] is None and "stopping" in answers[0]["paused"]
    assert cloud.row()["deleting"]
    monkeypatch.setattr(cloud.hq, "delete", lambda mid: cloud.hq.calls.append(("delete", mid)))
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert not cloud.row()["deleting"]
    assert cloud.api.post(url, headers=retry).status_code == 200
    assert len(answers) == 1


def deletion_target(cloud, kind, enroll=True):
    """Each route that uses the one machine deletion path, with a made machine and its first enrollment code."""
    key = CM.SHARED if kind == "shared" else "ops"
    adopt(cloud, "ops", "shared" if kind == "shared" else "own")
    work(cloud)
    cloud.tick()
    code = cloud.hq.calls[-1][3]
    computer = (
        post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"}) if enroll else None
    )
    if computer:
        ready(cloud.api, computer, ["ops"])
    if kind == "unused":
        assign(cloud.api, runner(cloud.api), "ops", generation(cloud, "ops") if computer else 0)
    url = "/api/v2/cloud-machines/shared" if kind == "shared" else "/api/v2/bots/ops/cloud-machine"
    if kind == "replace":
        url += "/replace"
    return SimpleNamespace(
        key=key, method="POST" if kind == "replace" else "DELETE", url=url, computer=computer, code=code
    )


def delete_target(cloud, target, retry=None):
    return cloud.api.request(target.method, target.url, headers=retry or headers("ben-test"))


@pytest.mark.parametrize("kind", ["replace", "shared", "unused", "never_enrolled"])
def test_an_oversized_list_cannot_block_a_fresh_machine_or_cleanup_of_its_old_id(cloud, monkeypatch, kind):
    target = deletion_target(cloud, "replace" if kind == "never_enrolled" else kind, enroll=kind != "never_enrolled")
    old_id = cloud.row(target.key)["machine_id"]
    if kind == "never_enrolled":
        cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)
    else:
        assert delete_target(cloud, target).status_code == 200
    if kind == "unused":
        post(cloud.api, "bots/ops/cloud-machine", {"mode": "cloud"})
    assert cloud.row(target.key)["deleting"]

    # Exercise the real list byte cap while the accepted DELETE and fresh create remain separate.
    monkeypatch.setattr(
        CM, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, content=b" " * (CM.ANSWER_CAP + 1)))
    )
    unreadable = CM.HQ("test-key", "https://gateway.acme.example/v1/gateway")
    monkeypatch.setattr(cloud.hq, "list", unreadable.list)
    # A restart must neither lose the old fence nor require another successful full list.
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)
    cloud.at[0] += CM.TICK
    manager.tick()
    assert manager.list_refused == "oversized"
    assert cloud.row(target.key)["machine_id"] not in (None, old_id)
    code = next(call[3] for call in reversed(cloud.hq.calls) if call[0] == "create")
    new = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    ready(cloud.api, new, ["ops"])
    assert claim_on(cloud, new, "ops")["attempt"]
    with cloud.store.read() as c:
        assert CM.deleting(c, old_id)
        assert not CM.held(c, new["runner_id"])
        if target.computer:
            assert CM.held(c, target.computer["runner_id"])

    # Cleanup must find an intent after its bot row has moved to a new id. Its codes and runner survive settlement.
    cloud.at[0] += CM.SYNC
    manager.tick()
    assert manager.list_refused == "oversized"
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM cloud_machine_deletions").fetchone()
        assert not c.execute("SELECT revoked_at FROM runners WHERE id=?", (new["runner_id"],)).fetchone()[0]
    assert post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm"})["runner_id"] == new["runner_id"]


def test_deletion_cleanup_is_bounded_and_continues_without_sizes_or_a_readable_list(cloud, monkeypatch):
    monkeypatch.setattr(CM, "DELETION_BATCH", 2)
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (CM.SIZES_KEY,))
        for n in range(5):
            mid = f"old-{n}"
            CM.intend_delete(c, {"bot": "ops", "machine_id": mid, "runner_id": None})
            cloud.hq.machines[mid] = {"id": mid, "key": f"ops:superseded:{n}", "state": "deleted"}
    cloud.hq.fail["list"] = CM.Refused("unreachable")
    cloud.manager.synced = None
    for left in (3, 1, 0):
        cloud.tick(CM.TICK)
        with cloud.store.read() as c:
            assert c.execute("SELECT count(*) FROM cloud_machine_deletions").fetchone()[0] == left


@pytest.mark.parametrize("old_settles", [False, True])
def test_a_fresh_machine_can_enroll_after_its_create_reply_is_lost_while_the_old_id_stays_fenced(
    cloud, monkeypatch, old_settles
):
    target = deletion_target(cloud, "replace")
    old_id = cloud.row()["machine_id"]
    with cloud.store.transaction() as c:
        old_code = CM.mint(c, "ops")
    cloud.hq.fail["delete"] = CM.Refused("unreachable")
    assert delete_target(cloud, target).status_code == 502
    cloud.hq.machines[old_id].update(key="ops:superseded:old", pending="delete")
    cloud.hq.fail["list"] = CM.Refused("oversized")
    create = cloud.hq.create

    def lost(*args):
        create(*args)
        raise CM.Refused("unreachable")

    monkeypatch.setattr(cloud.hq, "create", lost)
    cloud.tick(CM.TICK)
    code = next(call[3] for call in reversed(cloud.hq.calls) if call[0] == "create")
    assert cloud.api.post("/api/v2/runners/enroll", json={"code": old_code, "label": "boat-vm"}).status_code == 401
    fresh = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    with cloud.store.read() as c:
        assert CM.held(c, fresh["runner_id"])  # create's new id has not been received yet
    if old_settles:
        cloud.hq.machines[old_id]["state"] = "deleted"
        cloud.hq.fail["delete"] = CM.Refused("not_found", 404)
    monkeypatch.setattr(cloud.hq, "create", create)
    cloud.tick(CM.BACKOFF)
    assert cloud.row()["machine_id"] != old_id
    assert cloud.row()["runner_id"] == fresh["runner_id"] and cloud.row()["enroll_by"] == 0
    cloud.tick(CM.TICK)  # bind the enrollment that beat the create reply
    ready(cloud.api, fresh, ["ops"])
    assert claim_on(cloud, fresh, "ops")["attempt"]
    assert post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm"})["runner_id"] == fresh["runner_id"]
    with cloud.store.read() as c:
        assert bool(CM.held(c, target.computer["runner_id"])) == (not old_settles)
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (target.computer["runner_id"],)).fetchone()[0]
        assert not CM.held(c, fresh["runner_id"])


def lost_replacement(cloud, monkeypatch, kind="replace"):
    """HQ makes a fresh id after an uncertain delete, but the server never receives its create reply."""
    target = deletion_target(cloud, kind)
    old_id = cloud.row(target.key)["machine_id"]
    cloud.hq.fail["delete"] = CM.Refused("unreachable")
    assert delete_target(cloud, target).status_code == 502
    cloud.hq.machines[old_id].update(key=f"{target.key}:superseded:{old_id}", pending="delete")
    create = cloud.hq.create

    def lost(*args):
        create(*args)
        raise CM.Refused("unreachable")

    with monkeypatch.context() as pending:
        pending.setattr(cloud.hq, "create", lost)
        cloud.tick(CM.TICK)
    fresh_id = next(mid for mid in cloud.hq.machines if mid != old_id)
    code = next(call[3] for call in reversed(cloud.hq.calls) if call[0] == "create")
    with cloud.store.read() as c:
        expires = c.execute("SELECT expires_at FROM enrollments WHERE code_hash=?", (CM.digest(code),)).fetchone()[0]
    assert cloud.row(target.key)["machine_id"] == old_id
    return target, old_id, fresh_id, code, CM.epoch(expires) + CM.ENROLL_GRACE


@pytest.mark.parametrize("kind", ["replace", "shared"])
@pytest.mark.parametrize("old_settles", [False, True])
def test_sync_adopts_a_lost_create_with_its_own_deadline_and_codes(cloud, monkeypatch, kind, old_settles):
    target, old_id, fresh_id, code, deadline = lost_replacement(cloud, monkeypatch, kind)
    if old_settles:
        cloud.hq.machines[old_id]["state"] = "deleted"
    # A restart has only the saved codes to recover the fresh attempt's deadline, not the old row's deadline.
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)
    manager.sync(cloud.hq, cloud.at[0])
    current = cloud.row(target.key)
    assert (current["machine_id"], current["state"], current["runner_id"]) == (fresh_id, "starting", None)
    assert current["enroll_by"] == deadline > cloud.at[0]
    assert current["problem"] == "" and current["wake_key"]
    with cloud.store.read() as c:
        assert CM.deleting(c, old_id) == (not old_settles)
        assert [r[0] for r in c.execute("SELECT code_hash FROM cloud_machine_codes WHERE bot=?", (target.key,))] == [
            CM.digest(code)
        ]
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (target.computer["runner_id"],)).fetchone()[0]
    # Old-id settlement after adoption must leave all of the new id's data intact too.
    cloud.hq.machines[old_id]["state"] = "deleted"
    manager.sync(cloud.hq, cloud.at[0])
    fields = ("machine_id", "state", "runner_id", "enroll_by", "wake_key", "woke_at", "problem")
    assert {k: cloud.row(target.key)[k] for k in fields} == {k: current[k] for k in fields}
    assert cloud.api.post("/api/v2/runners/enroll", json={"code": target.code, "label": "boat-vm"}).status_code == 401
    fresh = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    assert cloud.row(target.key)["enroll_by"] == 0
    ready(cloud.api, fresh, ["ops"])
    assert claim_on(cloud, fresh, "ops")["attempt"]
    assert cloud.hq.actions().count("create") == 2  # the original machine and its lost fresh reply


@pytest.mark.parametrize("expire_before_sync", [False, True])
def test_a_lost_replacement_code_expires_into_a_fresh_machine_instead_of_staying_stuck(
    cloud, monkeypatch, expire_before_sync
):
    target, old_id, fresh_id, code, deadline = lost_replacement(cloud, monkeypatch)
    cloud.hq.machines[old_id]["state"] = "deleted"
    cloud.hq.fail.pop("delete")
    if expire_before_sync:
        cloud.at[0] = deadline + 1
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert cloud.row()["machine_id"] == fresh_id and cloud.row()["enroll_by"] == deadline
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)
    if not expire_before_sync:
        cloud.at[0] = deadline - 1
        manager.tick()
        assert cloud.row()["machine_id"] == fresh_id and cloud.row()["state"] in CM.ON
        assert ("stop", fresh_id) not in cloud.hq.calls and ("delete", fresh_id) not in cloud.hq.calls
        cloud.at[0] = deadline
    manager.tick()
    assert ("delete", fresh_id) in cloud.hq.calls
    assert cloud.row()["state"] == "deleted" and cloud.row()["enroll_fails"] == 1
    assert cloud.api.post("/api/v2/runners/enroll", json={"code": code, "label": "boat-vm"}).status_code == 401
    cloud.at[0] += CM.TICK
    manager.tick()
    retry = cloud.row()
    new_code = next(call[3] for call in reversed(cloud.hq.calls) if call[0] == "create")
    assert retry["machine_id"] not in (old_id, fresh_id) and new_code not in (target.code, code)
    assert retry["enroll_by"] > cloud.at[0] and retry["problem"] == ""
    fresh = post(cloud.api, "runners/enroll", {"code": new_code, "label": "boat-vm", "platform": "linux"})
    ready(cloud.api, fresh, ["ops"])
    assert claim_on(cloud, fresh, "ops")["attempt"]


@pytest.mark.parametrize("kind", ["auto", "replace", "shared"])
@pytest.mark.parametrize("recovery", ["adopt_first", "settle_first", "lost_create", "failed_create"])
def test_enrollment_has_a_hard_machine_cap_despite_lost_replies_and_unreadable_lists(
    cloud, monkeypatch, kind, recovery
):
    target = deletion_target(cloud, "replace" if kind == "auto" else kind, enroll=kind != "auto")
    if kind != "auto":
        assert delete_target(cloud, target).status_code == 200
    old_id = cloud.row(target.key)["machine_id"]
    create, delete, listed = cloud.hq.create, cloud.hq.delete, cloud.hq.list
    reads = [0]

    def lost_delete(mid):
        # The accounting transaction must have committed before HQ sees the expired attempt's DELETE.
        if mid != old_id or kind == "auto":
            with cloud.store.read() as c:
                assert (
                    c.execute(
                        "SELECT bot FROM cloud_machine_enrollment_failures WHERE machine_id=?", (mid,)
                    ).fetchone()[0]
                    == target.key
                )
        if recovery != "settle_first" and cloud.hq.machines[mid]["state"] == "deleted":
            raise CM.Refused("unreachable")
        delete(mid)
        raise CM.Refused("unreachable")

    def made(*args):
        machine = create(*args)
        assert cloud.hq.n <= CM.ENROLL_TRIES + 1
        if recovery == "failed_create":
            cloud.hq.machines[machine["id"]]["state"] = "failed"
        if recovery in ("lost_create", "failed_create"):
            raise CM.Refused("unreachable")
        return machine

    def unreliable_list():
        reads[0] += 1
        if reads[0] % 4:
            raise CM.Refused("oversized" if reads[0] % 2 else "unreachable")
        answer = listed()
        if recovery != "settle_first":
            answer["machines"] = [m for m in answer["machines"] if ":superseded:" not in m["key"]]
        return answer

    monkeypatch.setattr(cloud.hq, "delete", lost_delete)
    monkeypatch.setattr(cloud.hq, "create", made)
    monkeypatch.setattr(cloud.hq, "list", unreliable_list)
    # Restart on every look; expire known machines while allowing a readable list within an unknown create's hold.
    for _ in range(24):
        manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)
        cloud.at[0] = max(cloud.at[0] + CM.TICK, cloud.row(target.key)["enroll_by"] or 0)
        manager.tick()
        assert cloud.hq.n <= CM.ENROLL_TRIES + 1
    current = cloud.row(target.key)
    assert cloud.hq.n == CM.ENROLL_TRIES + (kind != "auto")
    assert current["enroll_fails"] == CM.ENROLL_TRIES and current["problem"] == "no_enroll"
    with cloud.store.read() as c:
        failed_ids = {
            r[0]
            for r in c.execute("SELECT machine_id FROM cloud_machine_enrollment_failures WHERE bot=?", (target.key,))
        }
        assert failed_ids == set(cloud.hq.machines) - ({old_id} if kind != "auto" else set())
        assert CM.waiting(c, "ops") == "its cloud machine never connected to this server"
        assert "ops" in CM.health(c, cloud.store.settings)["summary"]


def test_expiry_is_counted_before_delete_and_old_settlement_cannot_spend_it_again(cloud, monkeypatch):
    adopt(cloud)
    work(cloud)
    cloud.tick()
    first = cloud.row()["machine_id"]
    delete = cloud.hq.delete

    def lost(mid):
        assert cloud.row()["enroll_fails"] == 1
        with cloud.store.read() as c:
            assert c.execute("SELECT machine_id FROM cloud_machine_enrollment_failures").fetchone()[0] == first
        delete(mid)
        raise CM.Refused("unreachable")

    monkeypatch.setattr(cloud.hq, "delete", lost)
    cloud.hq.fail["list"] = CM.Refused("oversized")
    cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)
    assert cloud.row()["enroll_fails"] == 1 and cloud.row()["deleting"]
    cloud.tick(CM.TICK)
    assert cloud.row()["machine_id"] != first and cloud.row()["enroll_fails"] == 1
    fresh = cloud.row()
    cloud.tick(CM.SYNC)
    assert cloud.row()["machine_id"] == fresh["machine_id"] and cloud.row()["enroll_fails"] == 1
    with cloud.store.read() as c:
        assert not CM.deleting(c, first)
        assert c.execute("SELECT count(*) FROM cloud_machine_enrollment_failures").fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["replace", "shared"])
@pytest.mark.parametrize("recover", ["backoff", "replace"])
def test_a_429_create_with_an_oversized_list_recovers_and_keeps_old_id_fences(cloud, monkeypatch, kind, recover):
    target = deletion_target(cloud, kind)
    old_id = cloud.row(target.key)["machine_id"]
    assert delete_target(cloud, target).status_code == 200
    creates = []

    def answer(request):
        if request.method == "GET":
            return httpx.Response(200, content=b" " * (CM.ANSWER_CAP + 1))
        if request.method == "DELETE":
            return httpx.Response(200, json={"ok": True})
        assert request.method == "POST" and request.url.path.endswith("/machines")
        creates.append(json.loads(request.content))
        if len(creates) == 1:
            return httpx.Response(429, json={"error": "starts_full"})
        return httpx.Response(200, json=cloud.hq.create(**creates[-1]))

    monkeypatch.setattr(CM, "TRANSPORT", httpx.MockTransport(answer))
    hq = CM.HQ("test-key", "https://gateway.acme.example/v1/gateway")
    monkeypatch.setattr(cloud.manager, "client", hq)
    cloud.tick(CM.TICK)
    refused = cloud.row(target.key)
    assert cloud.manager.list_refused == "oversized"
    assert refused["create_asked_at"] is None and refused["problem"] == "hq:starts_full"
    assert refused["next_try_at"] == cloud.at[0] + CM.BACKOFF
    cloud.tick(CM.BACKOFF - 1)
    assert len(creates) == 1  # the refusal still backs off without a readable list
    if recover == "replace":
        # An upgrade can still have the marker the refused create left on an older server.
        with cloud.store.transaction() as c:
            CM.save(c, target.key, create_asked_at=cloud.at[0])
        assert delete_target(cloud, target).status_code == 200
        assert cloud.row(target.key)["create_asked_at"] is None
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=hq)
    cloud.at[0] += 1
    manager.tick()
    fresh = cloud.row(target.key)
    assert len(creates) == 2 and fresh["machine_id"] != old_id and fresh["create_asked_at"] is None
    code = creates[-1]["enroll_token"]
    computer = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    ready(cloud.api, computer, ["ops"])
    assert claim_on(cloud, computer, "ops")["attempt"]
    with cloud.store.read() as c:
        assert CM.deleting(c, old_id) and CM.held(c, target.computer["runner_id"])
        assert not CM.held(c, computer["runner_id"])


@pytest.mark.parametrize("kind", ["replace", "shared"])
@pytest.mark.parametrize(
    "recover,refusal",
    [
        ("list", CM.Refused("unreachable")),
        ("timeout", CM.Refused("http_503", 503)),
        ("timeout", CM.Refused("http_408", 408)),
        ("replace", CM.Refused("unreachable")),
    ],
)
def test_an_ambiguous_create_has_bounded_recovery_across_restarts(cloud, monkeypatch, kind, recover, refusal):
    target = deletion_target(cloud, kind)
    old_id = cloud.row(target.key)["machine_id"]
    assert delete_target(cloud, target).status_code == 200

    def accepted(mid):  # HQ takes the delete but does not settle it: the intent stays until a later reply does
        cloud.hq.calls.append(("delete", mid))
        return {"ok": True}

    monkeypatch.setattr(cloud.hq, "delete", accepted)
    cloud.hq.fail["create"] = [refusal]
    cloud.hq.fail["list"] = CM.Refused("oversized")
    cloud.tick(CM.TICK)
    asked = cloud.row(target.key)["create_asked_at"]
    assert asked == cloud.at[0]
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)
    cloud.at[0] = asked + CM.BACKOFF
    manager.tick()
    assert cloud.hq.actions().count("create") == 2 and cloud.row(target.key)["create_asked_at"] == asked
    assert cloud.row(target.key)["problem"] == "hq:oversized"
    if recover == "replace":
        assert delete_target(cloud, target).status_code == 200
        assert cloud.row(target.key)["create_asked_at"] is None
    elif recover == "list":
        cloud.hq.fail.pop("list")
        cloud.manager.synced = None
    else:
        cloud.at[0] = asked + CM.CREATE_HOLD - 1
        manager.tick()
        assert cloud.hq.actions().count("create") == 2 and cloud.row(target.key)["create_asked_at"] == asked
        cloud.at[0] += 1
    # The original manager also retains its process-wide hold; explicit recovery and the deadline release it too.
    cloud.manager.tick()
    assert cloud.hq.actions().count("create") == 3
    assert cloud.row(target.key)["machine_id"] != old_id and cloud.row(target.key)["create_asked_at"] is None
    if recover != "list":
        with cloud.store.read() as c:
            assert CM.deleting(c, old_id)


def test_an_ambiguous_first_create_retries_at_the_deadline_without_a_readable_list(cloud, monkeypatch):
    adopt(cloud)
    work(cloud)
    cloud.hq.fail["create"] = [CM.Refused("http_503", 503)]
    cloud.hq.fail["list"] = CM.Refused("oversized")
    cloud.tick()
    current = cloud.row()
    asked = current["create_asked_at"]
    with cloud.store.read() as c:
        assert CM.others_cpu(c, CM.SHARED) == next(s["cpu"] for s in SIZES if s["name"] == current["size"])
    cloud.tick(CM.CREATE_HOLD - 1)
    assert cloud.hq.actions().count("create") == 1 and cloud.row()["create_asked_at"] == asked
    cloud.tick(1)
    assert cloud.hq.actions().count("create") == 2 and cloud.row()["create_asked_at"] is None
    assert cloud.row()["machine_id"] and cloud.row()["enroll_by"]


def test_shared_settings_and_member_moves_keep_the_failure_limit_until_explicit_replacement(cloud):
    adopt(cloud, place="shared")
    work(cloud)
    for _ in range(CM.ENROLL_TRIES):
        cloud.tick(CM.TICK)
        cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)
    cloud.tick(CM.SYNC)
    assert cloud.row(CM.SHARED)["enroll_fails"] == CM.ENROLL_TRIES
    post(cloud.api, "cloud-machines/shared", {"size": "large"})
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "shared"})
    cloud.tick(CM.TICK)
    assert cloud.hq.n == CM.ENROLL_TRIES and cloud.row(CM.SHARED)["problem"] == "no_enroll"
    waiting = health_of(cloud)["waiting"]
    assert waiting["status"] == "bad" and "Shared cloud machine" in waiting["summary"]
    response = cloud.api.delete("/api/v2/cloud-machines/shared", headers=headers())
    assert response.status_code == 200, response.text
    assert cloud.row(CM.SHARED)["enroll_fails"] == 0
    cloud.tick(CM.TICK)
    assert cloud.hq.n == CM.ENROLL_TRIES + 1


@pytest.mark.parametrize("kind", ["replace", "shared"])
def test_explicit_replacement_recovers_from_the_limit_while_old_ids_stay_fenced(cloud, monkeypatch, kind):
    target = deletion_target(cloud, kind, enroll=False)
    seen, settled = [], set()

    def answer(request):
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            if request.url.path.endswith("/machines"):
                return httpx.Response(200, content=b" " * (CM.ANSWER_CAP + 1))
            return httpx.Response(404)  # HQ has no per-id GET
        if request.method == "DELETE":
            mid = request.url.path.rsplit("/", 1)[-1]
            if mid in settled:
                return httpx.Response(404, json={"error": "not found"})
            cloud.hq.machines[mid]["state"] = "deleted"  # boat is gone but HQ still returns an acceptance
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/heartbeat"):
            return httpx.Response(200, json={"ttl_s": 300})
        assert request.method == "POST" and request.url.path.endswith("/machines")
        return httpx.Response(200, json=cloud.hq.create(**json.loads(request.content)))

    monkeypatch.setattr(CM, "TRANSPORT", httpx.MockTransport(answer))
    hq = CM.HQ("test-key", "https://gateway.acme.example/v1/gateway")
    monkeypatch.setattr(cloud.manager, "client", hq)
    for n in range(CM.ENROLL_TRIES):
        cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)
        assert cloud.row(target.key)["enroll_fails"] == n + 1
        cloud.tick(CM.TICK)
    assert cloud.hq.n == CM.ENROLL_TRIES
    assert cloud.row(target.key)["problem"] == "no_enroll" and cloud.row(target.key)["deleting"]
    with cloud.store.read() as c:
        fences = [dict(r) for r in c.execute("SELECT * FROM cloud_machine_deletions ORDER BY machine_id")]
    assert len(fences) == CM.ENROLL_TRIES

    before = len(seen)
    retry = headers("ben-test")
    response = delete_target(cloud, target, retry)
    assert response.status_code == 200, response.text
    assert delete_target(cloud, target, retry).json() == response.json()
    assert cloud.row(target.key)["enroll_fails"] == 0 and cloud.row(target.key)["problem"] == ""
    assert len(seen) == before  # an explicit retry cannot rush the old DELETE clocks
    with cloud.store.read() as c:
        assert [dict(r) for r in c.execute("SELECT * FROM cloud_machine_deletions ORDER BY machine_id")] == fences

    # Restart with an unreadable list: the durable fences must still permit a fresh id and real work.
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=hq)
    cloud.at[0] += CM.TICK
    manager.tick()
    old_ids = {r["machine_id"] for r in fences}
    assert cloud.row(target.key)["machine_id"] not in old_ids
    code = next(call[3] for call in reversed(cloud.hq.calls) if call[0] == "create")
    fresh = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    ready(cloud.api, fresh, ["ops"])
    assert claim_on(cloud, fresh, "ops")["attempt"]
    with cloud.store.read() as c:
        assert {r[0] for r in c.execute("SELECT machine_id FROM cloud_machine_deletions")} == old_ids
        assert not CM.held(c, fresh["runner_id"])
        assert CM.health(c, cloud.store.settings) is None

    old_id = fences[0]["machine_id"]
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE cloud_machine_deletions SET created_at=? WHERE machine_id=?",
            (CM.now() - CM.DELETION_WARN - 1, old_id),
        )
        c.execute("DELETE FROM registry_metadata WHERE key=?", (CM.SIZES_KEY,))
    health = health_of(cloud)["waiting"]
    assert health["status"] in ("warn", "bad") and old_id in health["summary"] and target.key in health["summary"]
    assert "24 hours" in health["summary"]
    settled.add(old_id)
    cloud.at[0] += CM.BACKOFF_MAX
    manager.tick()
    with cloud.store.read() as c:
        assert {r[0] for r in c.execute("SELECT machine_id FROM cloud_machine_deletions")} == old_ids - {old_id}
        assert not c.execute("SELECT revoked_at FROM runners WHERE id=?", (fresh["runner_id"],)).fetchone()[0]
        assert CM.health(c, cloud.store.settings) is None
    assert all(method != "GET" or path.endswith("/machines") for method, path in seen)


@pytest.mark.parametrize("kind", ["replace", "shared"])
@pytest.mark.parametrize("state", ["leased", "running"])
def test_explicit_replacement_with_a_fenced_id_still_waits_for_a_turn(cloud, kind, state):
    target = deletion_target(cloud, kind)
    attempt = claim_on(cloud, target.computer, "ops")["attempt"]
    assert attempt
    with cloud.store.transaction() as c:
        c.execute("UPDATE attempts SET state=? WHERE id=?", (state, attempt["id"]))
        CM.intend_delete(c, CM.row(c, target.key))
    before = cloud.row(target.key)
    response = delete_target(cloud, target)
    assert response.status_code == 409 and response.json()["error"]["code"] == "busy"
    assert cloud.row(target.key) == before


def test_an_unenrolled_machine_already_stuck_without_a_deadline_can_recover(cloud):
    adopt(cloud)
    work(cloud)
    cloud.tick()
    current = cloud.row()
    cloud.hq.machines[current["machine_id"]]["state"] = "stopped"
    with cloud.store.transaction() as c:
        CM.save(c, "ops", state="stopped", enroll_by=None, problem="stuck")
    cloud.at[0] = current["enroll_by"] + 1
    assert cloud.manager.step(cloud.hq, "ops", cloud.at[0]) == "delete"
    cloud.tick(CM.TICK)
    assert cloud.row()["machine_id"] != current["machine_id"] and cloud.row()["problem"] == ""
    code = next(call[3] for call in reversed(cloud.hq.calls) if call[0] == "create")
    fresh = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    assert cloud.row()["runner_id"] == fresh["runner_id"] and cloud.row()["enroll_by"] == 0


@pytest.mark.parametrize("settled", [False, "404", "not_found", "deleted"])
def test_delete_retries_without_a_per_id_read_and_only_its_settlement_clears_intent(cloud, monkeypatch, settled):
    target = deletion_target(cloud, "replace")
    old_id = cloud.row()["machine_id"]
    assert delete_target(cloud, target).status_code == 200
    cloud.hq.fail["list"] = CM.Refused("oversized")

    def answer(mid):  # HQ's reply to a delete: final (state deleted) or only accepted
        cloud.hq.calls.append(("delete", mid))
        return {"id": mid, "state": "deleted"} if settled == "deleted" else {"ok": True}

    if settled == "404":
        cloud.hq.fail["delete"] = CM.Refused("http_404", 404)
    elif settled == "not_found":
        cloud.hq.fail["delete"] = CM.Refused("not_found", 400)
    else:
        monkeypatch.setattr(cloud.hq, "delete", answer)
    cloud.hq.calls.clear()
    cloud.at[0] += CM.SYNC
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert [c for c in cloud.hq.calls if c[0] == "delete"] == [("delete", old_id)]
    with cloud.store.read() as c:
        assert CM.deleting(c, old_id) == (not settled)


@pytest.mark.parametrize("kind", ["replace", "never_enrolled"])
def test_a_first_delete_that_reports_deleted_removes_its_intent(cloud, monkeypatch, kind):
    target = deletion_target(cloud, "replace", enroll=kind != "never_enrolled")
    delete = cloud.hq.delete

    def settled(mid):
        delete(mid)
        return {"id": mid, "state": "deleted"}

    monkeypatch.setattr(cloud.hq, "delete", settled)
    if kind == "never_enrolled":
        cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)
    else:
        assert delete_target(cloud, target).status_code == 200
    assert cloud.row()["state"] == "deleted"
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM cloud_machine_deletions").fetchone()


@pytest.mark.parametrize("kind", ["replace", "shared", "unused"])
@pytest.mark.parametrize(
    "action,refused",
    [
        ("start", None),
        ("start", CM.Refused("forbidden", 403)),
        ("start", CM.Refused("unreachable")),
        ("stop", None),
        ("stop", CM.Refused("forbidden", 403)),
        ("stop", CM.Refused("unreachable")),
    ],
)
def test_deletion_waits_for_an_inflight_manager_action_and_its_completion_write(
    cloud, monkeypatch, kind, action, refused
):
    target = deletion_target(cloud, "replace" if kind == "unused" else kind)
    if target.key == CM.SHARED:
        pausing(cloud)
    if kind == "unused":
        target.method, target.url = "DELETE", "/api/v2/bots/ops/cloud-machine"
    machine_id = cloud.row(target.key)["machine_id"]
    if action == "start":
        idle(cloud)
        work(cloud, text="Resume for the next task.")
        cloud.hq.machines[machine_id]["state"] = "stopped"
        with cloud.store.transaction() as c:
            CM.save(c, target.key, state="stopped")
    else:
        idle(cloud)
        cloud.at[0] = cloud.row(target.key)["active_at"] + 300
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    lock = cloud.manager.lock

    class ObservedLock:
        def acquire(self, blocking=True):
            return lock.acquire(blocking=blocking)

        def release(self):
            lock.release()

        def __enter__(self):
            waiting.set()  # the delete reached the lock while HQ still has the action
            lock.acquire()
            return self

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(cloud.manager, "lock", ObservedLock())
    original = getattr(cloud.hq, action)

    def pending(*args):
        entered.set()
        assert release.wait(10), "the test did not release HQ's action"
        if refused:
            raise refused
        return original(*args)

    monkeypatch.setattr(cloud.hq, action, pending)
    paused = []
    delete = cloud.hq.delete

    def deleting(mid):
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        assert not acquired  # deletion owns the same lock as the manager's look
        paused.append(cloud.row(target.key)["problem"])
        with cloud.store.read() as c:
            assert CM.held(c, target.computer["runner_id"])
        cloud.manager.tick()  # a concurrent look cannot finish over this reservation
        return delete(mid)

    monkeypatch.setattr(cloud.hq, "delete", deleting)
    with ThreadPoolExecutor(max_workers=2) as pool:
        look = pool.submit(cloud.manager.tick)
        try:
            assert entered.wait(10), "the manager never asked HQ"
            if kind == "unused":
                assign(cloud.api, runner(cloud.api), "ops", generation(cloud, "ops"))
            removal = pool.submit(delete_target, cloud, target)
            assert waiting.wait(10), "the delete did not serialize with the manager"
            assert not removal.done() and cloud.row(target.key)["problem"] != "replacing"
        finally:
            release.set()
        look.result(timeout=10)
        response = removal.result(timeout=10)
    if kind == "unused" and action == "stop" and refused and CM.stopped_unknown(refused):
        assert response.status_code == 409 and paused == []  # ordinary deletion still honors the stop reservation
    else:
        # Explicit recovery waits for the in-flight request, then proceeds despite an unanswered stop's hold.
        assert response.status_code == 200, response.text
        assert paused == ["replacing"]
        assert cloud.row(target.key)["state"] == "deleted" and cloud.row(target.key)["runner_id"] is None


@pytest.mark.parametrize("kind", ["replace", "shared", "unused"])
@pytest.mark.parametrize(
    "refused",
    [
        CM.Refused("unreachable"),
        CM.Refused("bad_answer"),
        CM.Refused("http_503", 503),
        CM.Refused("frozen", 402),
        CM.Refused("sandbox_stopping", 409),
        CM.Refused("forbidden", 403),
        CM.Refused("starts_full", 429),
    ],
)
def test_an_ambiguous_delete_holds_claims_until_hq_can_be_read_even_after_restart(cloud, monkeypatch, kind, refused):
    target = deletion_target(cloud, kind)
    before = cloud.row(target.key)

    def unanswered(mid):
        cloud.at[0] += 30
        raise refused  # HQ may already have accepted the deletion

    monkeypatch.setattr(cloud.hq, "delete", unanswered)
    assert delete_target(cloud, target).status_code == 502
    current = cloud.row(target.key)
    assert current["stop_until"] == cloud.at[0] + CM.STOP_HOLD and current["problem"] == "delete_unknown"
    assert current["runner_id"] == before["runner_id"] and current["machine_id"] == before["machine_id"]
    assert cloud.manager.synced is None
    # A restarted manager must still honor the stored hold if HQ's list cannot be read past its time limit.
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)

    def unreadable():
        raise CM.Refused("unreachable")

    monkeypatch.setattr(cloud.hq, "list", unreadable)
    cloud.at[0] += CM.STOP_HOLD + 1
    cloud.hq.calls.clear()
    manager.tick()
    assert cloud.hq.actions() == ([] if kind == "unused" else ["create"])
    with cloud.store.read() as c:
        assert CM.held(c, target.computer["runner_id"])
    if kind != "unused":
        answer = claim_on(cloud, target.computer, "ops")
        assert answer["attempt"] is None and "stopping" in answer["paused"]


@pytest.mark.parametrize("kind", ["replace", "shared", "unused"])
@pytest.mark.parametrize(
    "state,retry,settlement",
    [
        ("running", None, "deleted"),
        ("running", CM.Refused("http_503", 503), "not_found"),
        ("running", CM.Refused("starts_full", 429), "canceled"),
        ("running", CM.Refused("forbidden", 403), "canceled"),
        ("stopping", CM.Refused("sandbox_stopping", 409), "deleted"),
        ("stopped", CM.Refused("frozen", 402), "deleted"),
        ("failed", None, "deleted"),
        ("legacy", None, "deleted"),
        ("missing", None, "not_found"),
        ("running", None, "canceled"),
    ],
)
def test_an_ambiguous_delete_keeps_its_intent_until_hq_settles(cloud, monkeypatch, kind, state, retry, settlement):
    target = deletion_target(cloud, kind)
    machine_id = cloud.row(target.key)["machine_id"]
    with cloud.store.transaction() as c:
        unused_code = CM.mint(c, target.key, "ana" if kind == "shared" else None)
    cloud.hq.fail["delete"] = CM.Refused("unreachable")
    assert delete_target(cloud, target).status_code == 502
    # HQ can keep its old state while boat deletion is pending or retrying.
    if state == "missing":
        cloud.hq.machines.pop(machine_id)
    else:
        cloud.hq.machines[machine_id]["state"] = "running" if state == "legacy" else state
        if state == "legacy":
            cloud.hq.machines[machine_id].pop("pending")
        else:
            cloud.hq.machines[machine_id]["pending"] = "delete"

    def pending(mid):
        assert mid == machine_id
        cloud.hq.calls.append(("delete", mid))
        cloud.hq._check("delete")

    monkeypatch.setattr(cloud.hq, "delete", pending)
    cloud.hq.fail["delete"] = retry
    cloud.hq.calls.clear()
    cloud.at[0] += CM.BACKOFF
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert cloud.hq.calls[0] == ("list",)
    assert cloud.hq.actions() == ["delete"]
    cloud.at[0] += CM.FROZEN_RETRY + 1 if retry and retry.status == 402 else CM.STOP_HOLD + 1
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert cloud.hq.actions() == ["delete", "delete"]  # reconciliation acts on the exact old id
    assert cloud.row(target.key)["problem"] == "delete_unknown"
    with cloud.store.read() as c:
        assert CM.held(c, target.computer["runner_id"])
        assert not c.execute("SELECT revoked_at FROM runners WHERE id=?", (target.computer["runner_id"],)).fetchone()[0]
    if kind != "unused":
        answer = claim_on(cloud, target.computer, "ops")
        assert answer["attempt"] is None and "stopping" in answer["paused"]

    if settlement == "deleted":
        cloud.hq.machines[machine_id]["state"] = "deleted"
    elif settlement == "not_found":
        cloud.hq.fail["delete"] = CM.Refused("not_found", 404)
        cloud.at[0] += CM.BACKOFF_MAX  # allow the retry's backoff before the final 404
    else:
        cloud.hq.machines[machine_id]["pending"] = None
    cloud.manager.sync(cloud.hq, cloud.at[0])
    current = cloud.row(target.key)
    assert current["problem"] == "" and current["stop_until"] is None
    with cloud.store.read() as c:
        revoked = c.execute("SELECT revoked_at FROM runners WHERE id=?", (target.computer["runner_id"],)).fetchone()[0]
        assert bool(revoked) == (settlement != "canceled")
        assert not CM.held(c, target.computer["runner_id"])
    if settlement == "canceled":
        assert current["state"] == "running" and current["runner_id"] == target.computer["runner_id"]
        again = post(cloud.api, "runners/enroll", {"code": target.code, "label": "boat-vm"})
        assert again["runner_id"] == target.computer["runner_id"]
        if kind != "unused":
            assert claim_on(cloud, target.computer, "ops")["attempt"]
    else:
        assert current["state"] == "deleted" and current["runner_id"] is None
        with cloud.store.read() as c:
            assert not c.execute("SELECT 1 FROM cloud_machine_codes WHERE bot=?", (target.key,)).fetchone()
        for code in (target.code, unused_code):
            again = cloud.api.post("/api/v2/runners/enroll", json={"code": code, "label": "boat-vm"})
            assert again.status_code == 401
        answer = cloud.api.post("/api/v2/jobs/claim", json={"bot": "ops"}, headers=headers(target.computer["token"]))
        assert answer.status_code == 401


@pytest.mark.parametrize("kind", ["replace", "shared", "unused"])
@pytest.mark.parametrize(
    "refused", [CM.Refused("forbidden", 403), CM.Refused("machine_busy", 409), CM.Refused("starts_full", 429)]
)
def test_a_first_delete_4xx_holds_until_hq_reports_no_pending_delete(cloud, kind, refused):
    target = deletion_target(cloud, kind)
    before = cloud.row(target.key)
    cloud.hq.fail["delete"] = refused
    assert delete_target(cloud, target).status_code == 502
    with cloud.store.read() as c:
        assert CM.held(c, target.computer["runner_id"])
    assert cloud.row(target.key)["machine_id"] == before["machine_id"]
    cloud.manager.sync(cloud.hq, cloud.at[0])  # HQ explicitly reports pending=None
    with cloud.store.read() as c:
        assert CM.held(c, target.computer["runner_id"]) == ""
    again = post(cloud.api, "runners/enroll", {"code": target.code, "label": "boat-vm"})
    assert again["runner_id"] == target.computer["runner_id"]


@pytest.mark.parametrize("move", ["shared", "computer"])
def test_an_unanswered_replacement_survives_moving_away_and_back_until_a_new_machine_is_made(cloud, move):
    target = deletion_target(cloud, "replace")
    old_id = cloud.row()["machine_id"]
    cloud.hq.fail["delete"] = CM.Refused("unreachable")
    assert delete_target(cloud, target).status_code == 502
    cloud.hq.machines[old_id].update(pending="delete", state="running", key="ops:superseded:old")
    if move == "shared":
        post(cloud.api, "bots/ops/cloud-machine", {"placement": "shared"})
        post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    else:
        assign(cloud.api, runner(cloud.api), "ops", generation(cloud, "ops"))
        post(cloud.api, "bots/ops/cloud-machine", {"mode": "cloud"})
    assert cloud.row()["deleting"] and cloud.row()["problem"] == "delete_unknown"
    # Even losing the displayed problem cannot erase machine identity or permit a turn on its runner.
    with cloud.store.transaction() as c:
        CM.save(c, "ops", problem="")
    manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)
    cloud.hq.fail["delete"] = CM.Refused("starts_full", 429)
    cloud.hq.calls.clear()
    cloud.at[0] += CM.STOP_HOLD + 1
    manager.tick()
    assert cloud.hq.actions() == ["delete", "create"]
    assert ("delete", old_id) in cloud.hq.calls
    assert cloud.row()["machine_id"] != old_id
    new = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert placed(cloud)["ops"] == new["runner_id"] != target.computer["runner_id"]
    ready(cloud.api, new, ["ops"])
    assert claim_on(cloud, new, "ops")["attempt"]
    with cloud.store.read() as c:
        assert CM.held(c, target.computer["runner_id"])
        assert not CM.held(c, new["runner_id"])
    # A manager restart or forced list cannot bypass the retry clock.
    manager.sync(cloud.hq, cloud.at[0])
    assert cloud.hq.actions() == ["delete", "create"]
    cloud.at[0] += CM.BACKOFF * 2
    manager.sync(cloud.hq, cloud.at[0])
    assert cloud.hq.actions() == ["delete", "create", "delete"]
    cloud.hq.machines[old_id]["state"] = "deleted"
    manager.sync(cloud.hq, cloud.at[0])
    assert cloud.row()["runner_id"] == new["runner_id"]
    with cloud.store.read() as c:
        assert not CM.deleting(c, old_id)
        assert not c.execute("SELECT revoked_at FROM runners WHERE id=?", (new["runner_id"],)).fetchone()[0]


def test_delete_retries_back_off_across_lists_and_restarts_until_hq_cancels(cloud):
    target = deletion_target(cloud, "replace")
    machine_id = cloud.row()["machine_id"]
    cloud.hq.machines[machine_id]["pending"] = "delete"
    cloud.hq.fail["delete"] = CM.Refused("unreachable")
    assert delete_target(cloud, target).status_code == 502
    cloud.hq.calls.clear()
    for failures, refused in enumerate([CM.Refused("starts_full", 429), CM.Refused("http_503", 503)], start=1):
        manager = CM.Manager(cloud.store, cloud.store.settings, cloud.api.app.state.execution, client=cloud.hq)
        cloud.hq.fail["delete"] = refused
        manager.sync(cloud.hq, cloud.at[0])
        assert len(cloud.hq.actions()) == failures - 1
        cloud.at[0] += CM.BACKOFF * 2 ** (failures - 1)
        manager.sync(cloud.hq, cloud.at[0])
        assert len(cloud.hq.actions()) == failures
        with cloud.store.read() as c:
            assert CM.held(c, target.computer["runner_id"])
    cloud.hq.machines[machine_id]["pending"] = None
    manager.sync(cloud.hq, cloud.at[0])
    assert len(cloud.hq.actions()) == 2
    with cloud.store.read() as c:
        assert not CM.held(c, target.computer["runner_id"])
    assert claim_on(cloud, target.computer, "ops")["attempt"]


@pytest.mark.parametrize("kind", ["replace", "shared", "unused"])
@pytest.mark.parametrize("when", ["during_hq", "before_commit", "during_unknown"])
@pytest.mark.parametrize("enroll_first", [False, True])
def test_deletion_revokes_the_final_runner_and_every_machine_code(cloud, monkeypatch, kind, when, enroll_first):
    target = deletion_target(cloud, kind, enroll=enroll_first)
    with cloud.store.transaction() as c:
        code = CM.mint(c, target.key, "ana" if kind == "shared" else None)
        unused_code = CM.mint(c, target.key, "ana" if kind == "shared" else None)
    computers = []

    def enrolling():
        computer = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
        computers.append(computer)
        assert cloud.row(target.key)["runner_id"] == computer["runner_id"]
        with cloud.store.read() as c:
            assert CM.held(c, computer["runner_id"])

    if when != "before_commit":
        delete = cloud.hq.delete

        def deleting(mid):
            enrolling()
            result = delete(mid)
            if when == "during_unknown":
                raise CM.Refused("unreachable")
            return result

        monkeypatch.setattr(cloud.hq, "delete", deleting)
    else:
        mutate = cloud.store.mutate

        def writing(identity, operation, *args, **kwargs):
            if operation == target.url:
                enrolling()  # HQ answered, but the final write lock has not been taken
            return mutate(identity, operation, *args, **kwargs)

        monkeypatch.setattr(cloud.store, "mutate", writing)
    response = delete_target(cloud, target)
    assert response.status_code == (502 if when == "during_unknown" else 200), response.text
    if when == "during_unknown":
        cloud.manager.sync(cloud.hq, cloud.at[0])  # the final write comes from the later HQ list
    assert len(computers) == 1
    with cloud.store.read() as c:
        for computer in computers + ([target.computer] if enroll_first else []):
            assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (computer["runner_id"],)).fetchone()[0]
        assert not c.execute("SELECT 1 FROM cloud_machine_codes WHERE bot=?", (target.key,)).fetchone()
    assert cloud.row(target.key)["state"] == "deleted" and cloud.row(target.key)["runner_id"] is None
    for stale_code in (target.code, code, unused_code):
        response = cloud.api.post("/api/v2/runners/enroll", json={"code": stale_code, "label": "boat-vm"})
        assert response.status_code == 401, response.text
    response = cloud.api.post("/api/v2/jobs/claim", json={"bot": "ops"}, headers=headers(computers[0]["token"]))
    assert response.status_code == 401, response.text


def test_a_bot_manager_can_replace_without_losing_the_admins_plan_placement(cloud):
    sid = plan_company(cloud, "ops")
    pick(cloud.api, "ops", "claude", sid)
    own_computer(cloud, token="ben-test")
    with cloud.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    response = cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers("cara-test"))
    assert response.status_code == 200, response.text
    assert cloud.row()["changed_by"] == "human:ben"
    new = enroll_made(cloud, "ops")
    assert payer(cloud, "ops", "claude")["subscription_id"] == sid
    assert not given(cloud, new["runner_id"])


def test_replace_through_agent_ops_waits_for_the_persons_confirmation(cloud, agent_ops):
    from backend.tests.helpers.member_bots import turn
    from backend.tests.helpers.settings_assistant import mcp

    enrolled(cloud)
    attempt = turn(cloud.api, agent_ops, "ana-test", "Replace ops's cloud machine")
    failed, card = mcp(
        cloud.api,
        "tico_settings_set",
        {"key": "bot.cloud_machine.replace", "bot": "ops", "value": {}, "on_behalf_of": "turn"},
        attempt["token"],
    )
    assert not failed and card.get("needs_confirm"), card
    assert not [call for call in cloud.hq.calls if call[0] == "delete"]
    action = card["action"]["id"]
    post(cloud.api, f"assistant/actions/{action}/confirm", {}, token=attempt["token"], expected=403)
    done = post(cloud.api, f"assistant/actions/{action}/confirm", {})["action"]
    assert done["status"] == "done", done
    assert cloud.row()["state"] == "deleted"
    assert len([call for call in cloud.hq.calls if call[0] == "delete"]) == 1


def test_nothing_defaults_to_a_machine_before_hq_lists_sizes(api, monkeypatch):  # noqa: F811
    store = api.app.state.store
    cloud_access.apply(store, cloud_access.parse(signals("open")))
    fake = FakeHQ()
    fake.list = lambda: (_ for _ in ()).throw(CM.Refused("not_found", 404))
    monkeypatch.setattr(api.app.state.cloud_machines, "client", fake)
    r = runner(api)
    api.app.state.cloud_machines.tick()
    with store.transaction() as c:
        assert not CM.offered(c, store.settings)
        assert placement.auto_place(c, api.app.state.execution, "ops")["runner_id"] == r["runner_id"]
    assert get(api, "cloud-machines")["offered"] is False and employee(api)["cloud_machine"] is None


def test_hq_saying_machines_are_not_configured_hides_the_option_again(cloud):
    cloud.tick(CM.SYNC)  # the list the fixture made: offered
    with cloud.store.read() as c:
        assert CM.offered(c, cloud.store.settings)
    cloud.hq.list = lambda: (_ for _ in ()).throw(CM.Refused("not_configured", 503))
    cloud.tick(CM.SYNC)
    with cloud.store.read() as c:
        assert not CM.offered(c, cloud.store.settings)
    assert get(cloud.api, "cloud-machines")["offered"] is False
    del cloud.hq.list  # HQ answers again: the sizes come back
    cloud.tick(CM.SYNC)
    with cloud.store.read() as c:
        assert CM.offered(c, cloud.store.settings)


def test_sizes_and_choices_are_checked(cloud):
    adopt(cloud)
    cloud.tick()
    shown = get(cloud.api, "cloud-machines")
    assert shown["offered"] and [s["name"] for s in shown["sizes"]] == ["small", "default", "large", "xlarge"]
    post(cloud.api, "bots/ops/cloud-machine", {"size": "huge"}, expected=422)
    post(cloud.api, "bots/ops/cloud-machine", {"mode": "computer"}, expected=422)
    post(cloud.api, "bots/ops/cloud-machine", {"size": "large"}, token="cara-test", expected=403)


def test_pause_after_takes_whole_minutes_from_5_to_1440_and_null_leaves_it(cloud):
    adopt(cloud)
    cloud.tick()
    for bad in (4, 1441, 2.5):
        post(cloud.api, "bots/ops/cloud-machine", {"pause_minutes": bad}, expected=422)
    assert post(cloud.api, "bots/ops/cloud-machine", {"pause_minutes": 1440})["cloud_machine"]["pause_minutes"] == 1440
    assert post(cloud.api, "bots/ops/cloud-machine", {"size": "large"})["cloud_machine"]["pause_minutes"] == 1440
    assert post(cloud.api, "bots/ops/cloud-machine", {"pause_minutes": None})["cloud_machine"]["pause_minutes"] == 1440
    assert post(cloud.api, "bots/ops/cloud-machine", {"pause_minutes": 30})["cloud_machine"]["pause_minutes"] == 30
    with cloud.store.read() as c:
        assert CM.row(c, "ops")["pause_minutes"] == 30


def test_the_shared_machines_pause_is_the_companys_and_checked(cloud):
    adopt(cloud, "ops", "shared")
    post(cloud.api, "cloud-machines/shared", {"pause_minutes": 45}, token="cara-test", expected=403)
    post(cloud.api, "cloud-machines/shared", {"pause_minutes": 4}, token="ben-test", expected=422)
    assert (
        post(cloud.api, "cloud-machines/shared", {"pause_minutes": 45}, token="ben-test")["shared"]["pause_minutes"]
        == 45
    )
    assert (
        post(cloud.api, "cloud-machines/shared", {"always_on": True}, token="ben-test")["shared"]["pause_minutes"] == 45
    )
    assert (
        post(cloud.api, "cloud-machines/shared", {"pause_minutes": None}, token="ben-test")["shared"]["pause_minutes"]
        == 45
    )


# ----------------------------------------------------------------------------- the shared machine
def stamp(cloud, ago=0):
    """The fake clock's now (less `ago` seconds) as the hub's ISO time."""
    return H.shift(H.now(), seconds=cloud.at[0] - time.time() - ago)


def placed(cloud):
    with cloud.store.read() as c:
        return {r["bot"]: r["runner_id"] for r in c.execute("SELECT bot,runner_id FROM assignments")}


def test_every_new_bot_defaults_to_the_shared_machine_and_a_person_switches_it(cloud):
    execution = cloud.api.app.state.execution
    with cloud.store.transaction() as c:
        # A Builder by name and a bot made from the Video Owner's template run on Base too: heavy turns spill onto
        # the company's overflow computers (compute_pool), not a machine per bot.
        c.execute("UPDATE bots SET display_name='Builder (Claude)' WHERE id='assistant'")
        BS.update(c, 'finance', {'template': 'video-owner'})
        # A row someone already set to its own machine keeps it.
        c.execute(
            "INSERT INTO cloud_machines(bot,placement,changed_by,updated_at) VALUES('cpo','own','human:ana',?)",
            (H.now(),),
        )
        for bot in ("ops", "assistant", "finance", "cpo"):
            assert placement.auto_place(c, execution, bot) is None
    assert [cloud.row(bot)["placement"] for bot in ("ops", "assistant", "finance", "cpo")] == [
        "shared",
        "shared",
        "shared",
        "own",
    ]
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    assert cloud.row("ops")["placement"] == "own"
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "big"}, expected=422)
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "shared"}, token="cara-test", expected=403)
    with cloud.store.read() as c:
        assert CM.members(c) == ["assistant", "finance"]


def test_the_shared_machine_is_made_large_and_always_on(cloud):
    adopt(cloud, "ops", "shared")
    assert cloud.row(CM.SHARED)["always_on"] and cloud.row(CM.SHARED)["size"] == "large"
    assert cloud.tick() == ["create"]  # no work yet: Base is up before the first turn, and stays up
    _, key, size, _, _ = cloud.hq.calls[-1]
    assert (key, size) == (CM.SHARED, "large")


def test_one_shared_machine_wakes_for_any_member_and_hosts_them_all(cloud):
    adopt(cloud, "ops", "shared")
    adopt(cloud, "finance", "shared")
    pausing(cloud)
    assert cloud.tick() == []  # no work, no machine
    work(cloud, "finance")
    assert cloud.tick() == ["create"]
    _, key, size, code, _ = cloud.hq.calls[-1]
    assert (key, size) == (CM.SHARED, "large") and cloud.row(CM.SHARED)["state"] == "starting"
    assert cloud.row("ops")["machine_id"] is None and cloud.row("finance")["machine_id"] is None
    # Its computer is the company's, open to members' bots, and every member is assigned to it.
    rid = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})["runner_id"]
    with cloud.store.read() as c:
        computer = dict(c.execute("SELECT * FROM runners_with_state WHERE id=?", (rid,)).fetchone())
        offered = {r["id"] for r in placement.candidates(c, cloud.api.app.state.auth, "cpo")}
    assert (
        computer["label"] == "Shared cloud machine"
        and computer["accepts_member_bots"]
        and computer["owner_id"] == "ana"
    )
    assert placed(cloud) == {"ops": rid, "finance": rid} and rid not in offered
    assert {m["id"]: m for m in get(cloud.api, "operations")["computers"]}[rid]["cloud_machine"] == {
        "bot": None,
        "shared": True,
        "size": "large",
        "state": "running",
    }
    assert employee(cloud.api, "ops")["cloud_machine"] == {
        **employee(cloud.api, "ops")["cloud_machine"],
        "mode": "cloud",
        "placement": "shared",
        "state": "running",
    }
    assert get(cloud.api, "cloud-machines")["shared"]["bots"] == ["finance", "ops"]
    # A bot joining while it is up is assigned there at the next look; nothing is started or made for it.
    adopt(cloud, "assistant", "shared")
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and placed(cloud)["assistant"] == rid
    # Idle, it stops; another member's new work starts it again.
    idle(cloud)
    cloud.tick(400)
    assert cloud.hq.actions()[-1] == "stop" and cloud.row(CM.SHARED)["state"] == "stopped"
    cloud.hq.calls.clear()
    work(cloud, "ops")
    assert cloud.tick(10) == ["start"]


def test_the_shared_machine_idles_only_once_every_member_is_idle(cloud):
    rid = shared_enrolled(cloud, "ops", "finance")
    pausing(cloud)
    idle(cloud)
    cloud.manager.synced = None
    cloud.tick()  # learns the sizes: the pause is 300 s here
    start = cloud.row(CM.SHARED)["active_at"]
    cloud.at[0] = start + 200
    with cloud.store.transaction() as c:  # finance's watcher ran there; ops did nothing
        c.execute(
            "INSERT INTO watcher_runs(bot,name,runner_id,started_at,finished_at,exit_code,every) "
            "VALUES('finance','mail',?,?,?,0,3600)",
            (rid, stamp(cloud), stamp(cloud)),
        )
    cloud.hq.calls.clear()
    cloud.at[0] = start + 300
    cloud.tick()
    cloud.at[0] = start + 499
    cloud.tick()
    assert "stop" not in cloud.hq.actions()
    cloud.at[0] = start + 500
    cloud.tick()
    assert cloud.hq.actions()[-1] == "stop"


def test_the_shared_machine_pauses_after_the_companys_pause(cloud):
    shared_enrolled(cloud, "ops", "finance")
    pausing(cloud)
    post(cloud.api, "cloud-machines/shared", {"pause_minutes": 45})
    idle(cloud)
    cloud.manager.synced = None
    cloud.tick()  # learns the sizes
    start = cloud.row(CM.SHARED)["active_at"]
    cloud.at[0] = start + 2699
    cloud.tick()
    assert "stop" not in cloud.hq.actions()
    cloud.at[0] = start + 2700
    cloud.tick()
    assert cloud.hq.actions()[-1] == "stop"


def test_switching_own_and_shared_moves_the_bot_and_stops_the_machine_it_left(cloud):
    own = enrolled(cloud)["runner_id"]  # ops on its own machine m1
    idle(cloud)
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "shared"})
    cloud.hq.calls.clear()
    # The shared machine is made for the bot waiting to move there; its own, with no bot of its own left, stops.
    assert sorted(cloud.tick(10)) == ["create", "stop"]
    assert ("stop", "m1") in cloud.hq.calls
    code = next(call[3] for call in cloud.hq.calls if call[0] == "create")
    rid = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})["runner_id"]
    assert placed(cloud)["ops"] == rid and cloud.row()["mode"] == "cloud" and cloud.row()["placement"] == "shared"
    # Its own machine can go now that it runs elsewhere.
    delete = cloud.api.delete("/api/v2/bots/ops/cloud-machine", headers=headers())
    assert delete.status_code == 200, delete.text
    assert (
        cloud.row()["state"] == "deleted" and cloud.row()["runner_id"] is None and cloud.row()["placement"] == "shared"
    )
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (own,)).fetchone()["revoked_at"]
    # Back to its own: a new one is made for the move, and the shared one, with no member left, stops.
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    cloud.hq.calls.clear()
    assert sorted(cloud.tick(10)) == ["create", "stop"]
    create = next(call for call in cloud.hq.calls if call[0] == "create")
    assert create[1] == "ops" and ("stop", cloud.row(CM.SHARED)["machine_id"]) in cloud.hq.calls
    again = post(cloud.api, "runners/enroll", {"code": create[3], "label": "boat-vm", "platform": "linux"})
    assert placed(cloud)["ops"] == again["runner_id"] and cloud.row()["placement"] == "own"


def test_a_lasting_refusal_to_move_is_said_to_the_person_and_nothing_moves(cloud, monkeypatch):
    own = enrolled(cloud)  # ops on its own machine
    shared = shared_enrolled(cloud, "finance")  # the shared machine has a computer
    idle(cloud)
    monkeypatch.setattr("backend.execution.stranded", lambda *args: "ticoteam/bot-ops is not on GitHub yet")
    refused = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers(), json={"placement": "shared"})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "repository_unpublished", refused.text
    # Nothing half-applied: still its own machine, still on its own computer.
    assert cloud.row()["placement"] == "own" and cloud.row()["mode"] == "cloud"
    assert placed(cloud)["ops"] == own["runner_id"] and shared != own["runner_id"]


def report_repo(api, m, bot, **fields):
    """The computer's report on the bot's checkout (`published`: whether GitHub has its history, as the runner says)."""
    return post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {"schema_version": 1, "runtimes": {}, "bots": {bot: {"ready": True, **fields}}},
        },
        token=m["token"],
    )


def test_a_move_to_a_cloud_machine_not_made_yet_is_refused_before_one_is_billed(cloud):
    m = runner(cloud.api)  # ops on an ordinary computer, its history only there
    assign(cloud.api, m, "ops")
    report_repo(cloud.api, m, "ops", published=False)
    refused = cloud.api.post(
        "/api/v2/bots/ops/cloud-machine", headers=headers(), json={"mode": "cloud", "placement": "own"}
    )
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "repository_unpublished", refused.text
    assert "a new cloud machine could not fetch it" in refused.json()["error"]["detail"]
    assert not any(call[0] in ("create", "start") for call in cloud.hq.calls)  # no machine made, nothing billed
    assert (cloud.row() or {}).get("mode", "computer") == "computer"  # the choice was rolled back
    assert placed(cloud)["ops"] == m["runner_id"]


@pytest.mark.parametrize("fields", [{"published": True}, {}])
def test_a_move_to_a_cloud_machine_not_made_yet_is_allowed_when_the_history_is_on_github_or_unreported(cloud, fields):
    m = runner(cloud.api)
    assign(cloud.api, m, "ops")
    report_repo(cloud.api, m, "ops", **fields)
    change_as(cloud, "ops", mode="cloud", placement="own")
    assert cloud.row()["mode"] == "cloud" and cloud.row()["placement"] == "own"
    assert placed(cloud)["ops"] == m["runner_id"]  # it moves when its machine is made


def test_a_look_never_refuses_a_move_to_an_unmade_machine(cloud):
    m = runner(cloud.api)
    assign(cloud.api, m, "ops")
    report_repo(cloud.api, m, "ops", published=False)
    with cloud.store.transaction() as c:
        assert CM.bind(c, cloud.api.app.state.execution, "ops") is False  # no lasting choice: no raise


def test_a_turn_still_out_on_the_old_computer_is_asked_again_at_a_look(cloud):
    own = enrolled(cloud)  # ops on its own machine, with its work claimed there
    ready(cloud.api, own, ["ops"])
    assert leased(cloud, own["runner_id"]) == [] and claim_on(cloud, own, "ops")
    assert leased(cloud, own["runner_id"]) == ["ops"]
    shared = shared_enrolled(cloud, "finance")
    out = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers(), json={"placement": "shared"})
    assert out.status_code == 200, out.text
    assert cloud.row()["placement"] == "shared" and placed(cloud)["ops"] == own["runner_id"]
    with cloud.store.transaction() as c:  # its turn ends; the next look moves it
        c.execute("UPDATE attempts SET lease_until=0 WHERE bot_id='ops'")
    cloud.tick()
    assert placed(cloud)["ops"] == shared


def shared_computer(cloud, bot="ops"):
    """`bot` on the shared machine, made for its work and enrolled; returns the computer as enrolled (with its token)."""
    adopt(cloud, bot, "shared")
    work(cloud, bot)
    assert cloud.tick()[-1] == "create" and cloud.hq.calls[-1][1] == CM.SHARED
    return post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})


def test_a_busy_bot_moving_to_its_own_machine_takes_no_new_turn_on_the_old_one_and_moves_when_they_end(cloud):
    shared = shared_computer(cloud)
    ready(cloud.api, shared, ["ops"])
    assert claim_on(cloud, shared, "ops") and leased(cloud, shared["runner_id"]) == ["ops"]
    work(cloud, text="And the next thing")  # more work keeps coming: the bot is never idle on its own
    out = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers(), json={"placement": "own"})
    assert out.status_code == 200, out.text
    assert cloud.tick()[-1] == "create" and cloud.hq.calls[-1][1] == "ops"
    own = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert placed(cloud)["ops"] == shared["runner_id"]  # its turn is still out there
    with cloud.store.transaction() as c:  # its turn ends
        c.execute("UPDATE attempts SET lease_until=0 WHERE bot_id='ops'")
        cloud.api.app.state.execution.expire(c)
    # Before the next look, the old computer asks for its next turn, as a busy bot's always does first. Waiting to
    # move, it starts nothing new there, so the move cannot wait for ever.
    claim_on(cloud, shared, "ops")
    assert leased(cloud, shared["runner_id"]) == []
    cloud.tick()  # the next look moves it, with no drain of anyone's
    assert placed(cloud)["ops"] == own["runner_id"] and not cloud.row()["move_drain"]
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM bot_control WHERE bot='ops' AND draining=1").fetchone()
    ready(cloud.api, own, ["ops"])
    assert claim_on(cloud, own, "ops") and leased(cloud, own["runner_id"]) == ["ops"]


def test_a_move_refused_for_good_lets_the_bot_take_turns_where_it_is_again(cloud, monkeypatch):
    shared = shared_computer(cloud)
    ready(cloud.api, shared, ["ops"])
    assert claim_on(cloud, shared, "ops")
    work(cloud, text="And the next thing")
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    cloud.tick()
    post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert cloud.row()["move_drain"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=0 WHERE bot_id='ops'")
    monkeypatch.setattr("backend.execution.stranded", lambda *args: "ticoteam/bot-ops is not on GitHub yet")
    cloud.tick()
    assert placed(cloud)["ops"] == shared["runner_id"] and not cloud.row()["move_drain"]
    assert claim_on(cloud, shared, "ops") and leased(cloud, shared["runner_id"]) == ["ops"]


def test_a_move_drain_left_when_the_new_machines_computer_goes_away_is_lifted_at_the_next_look(cloud):
    shared = shared_computer(cloud)
    ready(cloud.api, shared, ["ops"])
    assert claim_on(cloud, shared, "ops")
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    cloud.tick()
    post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert cloud.row()["move_drain"]
    with cloud.store.transaction() as c:  # its turn ends, and the new machine's computer is gone before the next look
        c.execute("UPDATE attempts SET lease_until=0 WHERE bot_id='ops'")
        cloud.api.app.state.execution.expire(c)
        CM.save(c, "ops", runner_id=None)
    work(cloud, text="And the next thing")
    cloud.tick()
    # Nothing to move to: the drain is lifted, and nothing holds the bot's claim for a move any more.
    assert not cloud.row()["move_drain"] and placed(cloud)["ops"] == shared["runner_id"]
    with cloud.store.read() as c:
        assert bot_claimable(c, cloud.store.settings, shared["runner_id"], "ops")[0] != "moving"


def control(cloud, action, bot="ops"):
    with cloud.store.read() as c:
        revision = c.execute("SELECT revision FROM bot_config WHERE bot=?", (bot,)).fetchone()["revision"]
    return cloud.api.post(
        f"/api/v2/bots/{bot}/control", headers=headers(), json={"action": action, "expected_revision": revision}
    )


def test_a_drained_bot_moved_to_a_machine_that_has_not_reported_its_repository_resumes(cloud):
    shared_computer(cloud)
    idle(cloud)
    assert control(cloud, "drain").status_code == 200
    post(cloud.api, "bots/ops/cloud-machine", {"placement": "own"})
    # Drained, its move still makes its machine: a pending move is work that can run.
    assert cloud.tick()[-1] == "create" and cloud.hq.calls[-1][1] == "ops"
    own = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert placed(cloud)["ops"] == own["runner_id"]
    with cloud.store.read() as c:
        assert not repository_present(c, "ops")  # the new computer has not said yet
    resumed = control(cloud, "resume")
    assert resumed.status_code == 200, resumed.text
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM bot_control WHERE bot='ops' AND draining=1").fetchone()


def test_resuming_a_drained_active_bot_skips_the_repository_check_and_leaves_it_undrained(cloud):
    enrolled(cloud)  # on its new machine, which has not reported the bot's repository yet
    assert control(cloud, "drain").status_code == 200
    resumed = control(cloud, "resume")
    assert resumed.status_code == 200, resumed.text
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM bot_control WHERE bot='ops' AND draining=1").fetchone()


def test_always_on_starts_a_stopped_own_machine_even_while_its_bot_is_drained(cloud):
    enrolled(cloud)
    idle(cloud)
    cloud.tick(400)
    assert cloud.row()["state"] == "stopped"
    assert control(cloud, "drain").status_code == 200
    post(cloud.api, "bots/ops/cloud-machine", {"always_on": True})
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"]


def test_a_drained_bots_waiting_turn_still_starts_its_stopped_machine(cloud):
    enrolled(cloud)
    idle(cloud)
    cloud.tick(400)
    assert cloud.row()["state"] == "stopped"
    assert control(cloud, "drain").status_code == 200
    cloud.hq.calls.clear()
    assert cloud.tick(10) == []  # nothing waits: a drained bot's machine stays stopped
    work(cloud, text="Waiting for the resume")
    assert cloud.tick(10) == ["start"]


def test_a_turn_that_waited_through_a_drain_still_starts_the_machine_after_the_resume(cloud):
    enrolled(cloud)
    idle(cloud)
    cloud.tick(400)
    assert control(cloud, "drain").status_code == 200
    work(cloud, text="Waiting for the resume")
    cloud.hq.calls.clear()
    # Drained: started for the waiting turn, idles out with nothing it may run, and stops. Not stuck: nothing could run.
    assert cloud.tick(10) == ["start"]
    cloud.tick(400)
    cloud.tick(10)
    assert cloud.row()["state"] == "stopped" and cloud.row()["problem"] != "stuck"
    assert control(cloud, "resume").status_code == 200
    cloud.hq.calls.clear()
    # The wake spent while drained is not the one the resume needs.
    assert cloud.tick(10) == ["start"]


def test_a_size_or_always_on_change_on_a_bot_awaiting_its_move_is_saved_and_says_nothing(cloud, monkeypatch):
    own = enrolled(cloud)
    shared_enrolled(cloud, "finance")
    idle(cloud)
    monkeypatch.setattr("backend.execution.stranded", lambda *args: "ticoteam/bot-ops is not on GitHub yet")
    refused = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers(), json={"placement": "shared"})
    assert refused.status_code == 409, refused.text
    kept = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers(), json={"always_on": True})
    assert kept.status_code == 200, kept.text
    assert cloud.row()["always_on"] and cloud.row()["placement"] == "own"
    assert placed(cloud)["ops"] == own["runner_id"]


def test_a_removing_computer_keeps_the_choice_and_the_move_waits_for_a_look(cloud, monkeypatch):
    own = enrolled(cloud)
    shared = shared_enrolled(cloud, "finance")
    idle(cloud)

    def busy_removing(*args, **kwargs):
        raise Problem("removing", "ops is being removed from the computer it is on")

    execution = cloud.api.app.state.execution
    real_assign = execution.assign
    monkeypatch.setattr(execution, "assign", busy_removing)
    out = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers(), json={"placement": "shared"})
    assert out.status_code == 200, out.text
    assert cloud.row()["placement"] == "shared" and placed(cloud)["ops"] == own["runner_id"]
    monkeypatch.setattr(execution, "assign", real_assign)
    cloud.tick()
    assert placed(cloud)["ops"] == shared


def test_a_member_moved_to_a_computer_leaves_and_the_last_one_out_stops_it(cloud):
    shared_enrolled(cloud, "ops", "finance")
    other = runner(cloud.api, label="Office Mac")
    idle(cloud)
    generations = {}
    with cloud.store.read() as c:
        generations = {r["bot"]: r["generation"] for r in c.execute("SELECT bot,generation FROM assignments")}
    assign(cloud.api, other, "ops", generations["ops"])
    assert cloud.row()["mode"] == "computer" and cloud.row()["placement"] == "shared"
    cloud.hq.calls.clear()
    assert "stop" not in cloud.tick(10)  # finance is still on it, and not idle yet
    assert get(cloud.api, "cloud-machines")["shared"]["bots"] == ["finance"]
    assign(cloud.api, other, "finance", generations["finance"])
    assert cloud.tick(10)[-1] == "stop"
    work(cloud, "ops")
    assert cloud.tick(10).count("start") == 0  # its work goes to the other computer


def test_the_shared_machines_size_and_always_on_are_the_companys(cloud):
    adopt(cloud, "ops", "shared")
    post(cloud.api, "cloud-machines/shared", {"size": "large"}, token="cara-test", expected=403)
    post(cloud.api, "cloud-machines/shared", {"size": "huge"}, expected=422)
    assert post(cloud.api, "cloud-machines/shared", {"size": "large"}, token="ben-test")["shared"]["size"] == "large"
    # A refusal on its first start is every member's wait note and Health's.
    post(cloud.api, "cloud-machines/shared", {"always_on": True})
    cloud.hq.fail["create"] = [CM.Refused("unreachable")]
    assert cloud.tick(10) == ["create"] and cloud.hq.calls[-1][1:3] == (CM.SHARED, "large")
    with cloud.store.read() as c:
        assert "didn't start" in CM.waiting(c, "ops") and "ops" in CM.health(c, cloud.store.settings)["summary"]
    assert cloud.tick(20) == ["create", "create"] and cloud.row(CM.SHARED)["state"] == "starting"
    for _ in range(3):
        cloud.tick(600)
    assert "stop" not in cloud.hq.actions()  # Always on never idles


def test_another_bots_own_machine_is_never_a_computer_to_assign_and_the_shared_one_is(cloud):
    own = enrolled(cloud)  # ops's own machine
    with cloud.store.transaction() as c:
        CM.ensure_shared(c)
        CM.save(c, CM.SHARED, machine_id="m9", state="running")
        code = CM.mint(c, CM.SHARED, "ana")
    shared = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    # An owner (who passes every other check) still cannot put finance on ops's own machine.
    refused = cloud.api.post(
        "/api/v2/bots/finance/assignment",
        headers=headers(),
        json={"runner_id": own["runner_id"], "expected_generation": 0},
    )
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "cloud_machine", refused.text
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM assignments WHERE bot='finance'").fetchone()
    # The shared machine's computer takes any bot: choosing it is choosing the shared cloud machine.
    assign(cloud.api, shared, "finance")
    assert cloud.row("finance")["mode"] == "cloud" and cloud.row("finance")["placement"] == "shared"
    with cloud.store.read() as c:
        assert CM.members(c) == ["finance"]
    # Its own bot still goes back on it.
    with cloud.store.read() as c:
        generation = c.execute("SELECT generation FROM assignments WHERE bot='ops'").fetchone()["generation"]
    assign(cloud.api, shared, "ops", generation)
    assert cloud.row()["placement"] == "shared"
    assign(cloud.api, own, "ops", generation + 1)
    assert cloud.row()["placement"] == "own"


# ----------------------------------------------------------------------------- a company plan on a new computer
def plan_company(cloud, *bots, saved=True):
    """A Tico Cloud company (no Gateway choice) with these bots running Claude, and a Claude plan saved unless not."""
    setup(cloud.api)
    company(cloud.api)
    for bot in bots:
        on(cloud.api, bot, "claude", "claude-sonnet-5-5")
    return add(cloud.api)["id"] if saved else None


def change_as(cloud, bot, token="ana-test", **body):
    """A person's choice for the bot's cloud machine, through the real route (the row's changed_by is that person)."""
    return post(cloud.api, f"bots/{bot}/cloud-machine", body, token=token)


def enroll_made(cloud, key):
    """The machine HQ was just asked to make for `key` enrolls with its code; returns the computer's enrollment answer."""
    assert cloud.tick()[-1] == "create" and cloud.hq.calls[-1][1] == key
    return post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})


def own_computer(cloud, bot="ops", token="ana-test"):
    """The bot's own cloud machine made for its work and enrolled; returns the computer's enrollment answer."""
    change_as(cloud, bot, token, mode="cloud", placement="own")
    work(cloud, bot)
    return enroll_made(cloud, bot)


def shared_for(cloud, bot, token="ana-test"):
    """The bot on the shared cloud machine, which is made for its work and enrolled (the first member's)."""
    change_as(cloud, bot, token, mode="cloud", placement="shared")
    work(cloud, bot)
    return enroll_made(cloud, CM.SHARED)


def task_on(api, bot, model, harness):
    """The bot's task model: a model on `harness` (its runtime), beside its own model."""
    with api.app.state.store.transaction() as c:
        config = BS.read(c, bot)
        config["task_model"] = {"model": model, "harness": harness, "runtime": harness}
        BS.write(c, bot, config)


def given(cloud, runner_id):
    with cloud.store.read() as c:
        return {
            r["runtime"]: r["subscription_id"]
            for r in c.execute(
                "SELECT runtime,subscription_id FROM computer_subscriptions WHERE runner_id=?", (runner_id,)
            )
        }


def payer(cloud, bot, runtime="claude"):
    return get(cloud.api, f"bots/{bot}/subscriptions")["subscriptions"].get(runtime)


def sign_in_report(cloud, computer, authenticated):
    """The computer's first report: Claude signed in as `authenticated` (a takes-subscriptions runner)."""
    return post(
        cloud.api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "linux",
            "capabilities": ["model_subscriptions_v1", "attempt_credentials_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {"claude": {"installed": True, "authenticated": authenticated}},
                "bots": {},
            },
        },
        token=computer["token"],
    )


def can_run(cloud, bot, runner_id):
    with cloud.store.read() as c:
        return readiness.can_run(c, bot, "claude", runner=runner_id)["can_run"]


def test_a_new_own_machine_runs_the_agents_paid_by_without_a_local_login(cloud):
    sid = plan_company(cloud, "ops")
    pick(cloud.api, "ops", "claude", sid)
    computer = own_computer(cloud)
    assert not given(cloud, computer["runner_id"])
    sign_in_report(cloud, computer, "missing")
    assert can_run(cloud, "ops", computer["runner_id"]) is True


def test_agents_on_shared_and_own_machines_keep_independent_exact_picks(cloud):
    first = plan_company(cloud, "cpo", "ops")
    pick(cloud.api, "cpo", "claude", first)
    shared = shared_for(cloud, "cpo")
    newer = add(cloud.api, secret=OTHER, name="Newer Max")["id"]
    pick(cloud.api, "ops", "claude", newer)
    own = own_computer(cloud)
    assert payer(cloud, "cpo")["subscription_id"] == first
    assert payer(cloud, "ops")["subscription_id"] == newer
    assert not given(cloud, shared["runner_id"]) and not given(cloud, own["runner_id"])


def test_adding_a_provider_preserves_an_exact_pick_and_an_unset_local_login(cloud):
    plan_company(cloud, "ops", "inbox", saved=False)
    signed = own_computer(cloud, "inbox")
    sign_in_report(cloud, signed, "ready")
    sid = add(cloud.api)["id"]
    pick(cloud.api, "ops", "claude", sid)
    own_computer(cloud, "ops")
    add(cloud.api, secret=OTHER, name="Newer Max")
    assert payer(cloud, "ops")["subscription_id"] == sid
    assert not payer(cloud, "inbox") and can_run(cloud, "inbox", signed["runner_id"])


def test_an_agent_on_cloud_waits_for_an_empty_or_disconnected_pool(cloud):
    plan_company(cloud, "ops", saved=False)
    pick(cloud.api, "ops", "claude", person="ana")
    computer = own_computer(cloud)
    sign_in_report(cloud, computer, "missing")
    assert can_run(cloud, "ops", computer["runner_id"]) is False
    sid = add(cloud.api, secret=OTHER, name="Pool Max")["id"]
    assert can_run(cloud, "ops", computer["runner_id"]) is True
    with cloud.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (sid,))
    assert can_run(cloud, "ops", computer["runner_id"]) is False


def test_a_bot_put_on_an_ordinary_computer_gets_no_plan(cloud):
    plan_company(cloud, "ops")
    mac = runner(cloud.api, label="Test Mac")
    assign(cloud.api, mac, "ops")
    assert given(cloud, mac["runner_id"]) == {}
    assert events(cloud, "subscription.given") == []


def test_a_member_move_keeps_every_agents_pick(cloud):
    # Plans run on any computer (Nov 23): a move never clears Paid by; who may set a pick is checked when it is set.
    sid = plan_company(cloud, "cpo", "ops")
    pick(cloud.api, "cpo", "claude", sid)
    pick(cloud.api, "ops", "claude", sid)
    shared = shared_for(cloud, "cpo")["runner_id"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    change_as(cloud, "ops", "cara-test", mode="cloud", placement="shared")
    assert placed(cloud)["ops"] == shared
    assert payer(cloud, "ops")["subscription_id"] == sid and payer(cloud, "cpo")["subscription_id"] == sid
    change_as(cloud, "ops", "cara-test", mode="cloud", placement="own")
    work(cloud, "ops")
    computer = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == computer["runner_id"] and payer(cloud, "ops")["subscription_id"] == sid


def test_an_admin_move_preserves_the_agents_pick_without_giving_the_machine_a_plan(cloud):
    sid = plan_company(cloud, "ops")
    pick(cloud.api, "ops", "claude", sid)
    computer = own_computer(cloud, "ops", token="ben-test")
    assert payer(cloud, "ops")["subscription_id"] == sid
    assert not given(cloud, computer["runner_id"])


def test_a_bot_that_chose_its_machine_gets_no_plan(cloud):
    plan_company(cloud, "ops")
    change_as(cloud, "ops", mode="cloud", placement="own")
    with cloud.store.transaction() as c:
        c.execute("UPDATE cloud_machines SET changed_by='bot:cpo' WHERE bot='ops'")
    work(cloud, "ops")
    assert given(cloud, enroll_made(cloud, "ops")["runner_id"]) == {}


def test_a_cloud_size_change_and_new_member_do_not_restore_a_cleared_pick(cloud):
    sid = plan_company(cloud, "cpo", "finance")
    pick(cloud.api, "cpo", "claude", sid)
    shared = shared_for(cloud, "cpo")["runner_id"]
    pick(cloud.api, "cpo", "claude")
    change_as(cloud, "cpo", size="large")
    change_as(cloud, "finance", mode="cloud", placement="shared")
    assert placed(cloud)["finance"] == shared
    assert payer(cloud, "cpo") is None and payer(cloud, "finance") is None


def test_a_cloud_agent_can_run_its_codex_task_model_with_its_separate_pick(cloud):
    sid = plan_company(cloud, "ops")
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"]
    task_on(cloud.api, "ops", "gpt-6.2-sol", "codex")
    pick(cloud.api, "ops", "claude", sid)
    pick(cloud.api, "ops", "codex", csid)
    computer = own_computer(cloud, "ops")
    codex_heartbeat(cloud, computer)
    with cloud.store.read() as c:
        assert readiness.can_run(c, "ops", "codex", model="gpt-6.2-sol")["can_run"]
    assert payer(cloud, "ops")["subscription_id"] == sid
    assert payer(cloud, "ops", "codex")["subscription_id"] == csid


def test_cloud_replacement_keeps_both_an_exact_pick_and_a_pool_pick(cloud):
    plan_company(cloud, "ops")
    on(cloud.api, "ops", "codex", "gpt-6.2-sol")
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"]
    pick(cloud.api, "ops", "claude", person="ana")
    pick(cloud.api, "ops", "codex", csid)
    old = own_computer(cloud)
    replaced = cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers())
    assert replaced.status_code == 200, replaced.text
    new = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == new["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"
    assert payer(cloud, "ops", "codex")["subscription_id"] == csid
    assert not given(cloud, new["runner_id"])


def test_a_provider_deleted_during_replacement_does_not_return(cloud):
    sid = plan_company(cloud, "ops")
    pick(cloud.api, "ops", "claude", sid)
    old = own_computer(cloud)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    assert cloud.api.delete(f"/api/v2/model-subscriptions/{sid}?confirm=true", headers=headers()).status_code == 200
    new = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == new["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops") is None


def test_a_cloud_move_preserves_both_agents_picks_when_another_agent_stays_behind(cloud):
    sid = plan_company(cloud, "ops")
    laptop = runner(cloud.api, label="Office Mac")
    assign(cloud.api, laptop, "ops")
    assign(cloud.api, laptop, "cpo")
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"]
    pick(cloud.api, "ops", "claude", sid)
    pick(cloud.api, "cpo", "codex", csid)
    computer = own_computer(cloud)
    assert placed(cloud)["ops"] == computer["runner_id"] and placed(cloud)["cpo"] == laptop["runner_id"]
    assert payer(cloud, "ops")["subscription_id"] == sid
    assert payer(cloud, "cpo", "codex")["subscription_id"] == csid


def generation(cloud, bot):
    with cloud.store.read() as c:
        return c.execute("SELECT generation FROM assignments WHERE bot=?", (bot,)).fetchone()["generation"]


def test_a_same_computer_reassignment_by_a_member_or_support_after_a_plan_is_removed_gives_nothing(cloud):
    sid = plan_company(cloud, "ops")
    computer = own_computer(cloud, "ops", token="ben-test")  # an admin chose the machine, and its plan was given
    pick(cloud.api, "ops", "claude", sid)
    pick(cloud.api, "ops", "claude")
    with cloud.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    idle(cloud)
    assign(cloud.api, computer, "ops", generation(cloud, "ops"), operator="cara-test")
    assert payer(cloud, "ops") is None
    # Support's session is checked by the route; assign itself is what decides, so it is called with support's identity.
    before = generation(cloud, "ops")
    with cloud.store.transaction() as c:
        cloud.api.app.state.execution.assign(
            c,
            Identity(SUPPORT_ACTOR, "owner", support="full"),
            "ops",
            SimpleNamespace(runner_id=computer["runner_id"], expected_generation=before),
        )
    assert generation(cloud, "ops") == before + 1 and placed(cloud)["ops"] == computer["runner_id"]
    assert payer(cloud, "ops") is None


def test_a_member_moving_its_bot_off_and_back_through_the_assignment_route_gives_no_plan(cloud):
    plan_company(cloud, "ops")
    own = own_computer(cloud, "ops", token="ben-test")  # an admin chose the machine, and it had the plan
    pick(cloud.api, "ops", "claude")
    other = runner(cloud.api, label="Office Mac")
    with cloud.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (other["runner_id"],))
    idle(cloud)
    assign(cloud.api, other, "ops", generation(cloud, "ops"), operator="cara-test")
    assert placed(cloud)["ops"] == other["runner_id"] and given(cloud, other["runner_id"]) == {}
    assign(cloud.api, own, "ops", generation(cloud, "ops"), operator="cara-test")
    assert placed(cloud)["ops"] == own["runner_id"] and given(cloud, own["runner_id"]) == {}


def test_direct_assignment_and_cloud_choice_both_preserve_an_unset_payer(cloud):
    plan_company(cloud, "ops")
    own = own_computer(cloud, "ops", token="ben-test")
    pick(cloud.api, "ops", "claude")
    other = runner(cloud.api, label="Office Mac")
    idle(cloud)
    assign(cloud.api, other, "ops", generation(cloud, "ops"), operator="ben-test")
    assign(cloud.api, own, "ops", generation(cloud, "ops"), operator="ben-test")
    assert given(cloud, own["runner_id"]) == {}  # assignment, even an admin's, gives no plan
    assign(cloud.api, other, "ops", generation(cloud, "ops"), operator="ben-test")
    chose = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers("ben-test"), json={"mode": "cloud"})
    assert chose.status_code == 200, chose.text
    assert placed(cloud)["ops"] == own["runner_id"] and payer(cloud, "ops") is None


def test_two_agents_keep_distinct_picks_when_the_shared_machine_enrolls(cloud):
    sid = plan_company(cloud, "ops", "finance")
    other = add(cloud.api, secret=OTHER, name="Finance Max")["id"]
    for bot, plan in (("ops", sid), ("finance", other)):
        pick(cloud.api, bot, "claude", plan)
        change_as(cloud, bot, mode="cloud", placement="shared")
    work(cloud, "ops")
    made = enroll_made(cloud, CM.SHARED)
    assert placed(cloud)["ops"] == placed(cloud)["finance"] == made["runner_id"]
    assert payer(cloud, "ops")["subscription_id"] == sid
    assert payer(cloud, "finance")["subscription_id"] == other
    assert not given(cloud, made["runner_id"])


def test_a_look_never_gives_a_plan_back_after_a_bots_assignment_goes(cloud):
    plan_company(cloud, "ops")
    own = own_computer(cloud, "ops", token="ben-test")
    pick(cloud.api, "ops", "claude")
    idle(cloud)
    with cloud.store.transaction() as c:  # archiving a bot drops its assignment, keeps its row
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    cloud.tick()
    assert placed(cloud)["ops"] == own["runner_id"] and given(cloud, own["runner_id"]) == {}


def test_a_plan_added_after_placement_joins_selected_pools_on_shared_and_own_cloud(cloud):
    plan_company(cloud, "cpo", "ops", saved=False)
    shared = shared_for(cloud, "cpo")
    own = own_computer(cloud, "ops")
    for bot in ("cpo", "ops"):
        pick(cloud.api, bot, "claude", person="ana")
    for box in (shared, own):
        sign_in_report(cloud, box, "missing")
    assert can_run(cloud, "cpo", shared["runner_id"]) is False
    assert can_run(cloud, "ops", own["runner_id"]) is False
    add(cloud.api)
    assert can_run(cloud, "cpo", shared["runner_id"]) is True
    assert can_run(cloud, "ops", own["runner_id"]) is True


def test_connect_on_shared_cloud_saves_a_provider_without_assigning_it_to_the_machine(cloud):
    setup(cloud.api)
    company(cloud.api)
    computer, token = _shared_up(cloud)
    login = _connect(cloud)
    sent = post(cloud.api, f"runner-logins/{login['id']}/subscription", {"value": TOKEN}, token=token)
    assert sent["state"] == "done"
    [sub] = get(cloud.api, "model-subscriptions")["subscriptions"]
    assert sub["owner_id"] == "human:ana" and not sub["agents"]
    assert not given(cloud, computer)


def test_pool_addition_only_unblocks_the_agent_that_selected_the_pool(cloud):
    first = plan_company(cloud, "cpo", "ops", "inbox")
    shared = shared_for(cloud, "cpo")
    pick(cloud.api, "cpo", "claude", first)
    signed = own_computer(cloud, "ops")
    sign_in_report(cloud, signed, "ready")
    refused = own_computer(cloud, "inbox")
    sign_in_report(cloud, refused, "rejected")
    pick(cloud.api, "inbox", "claude", person="ben")
    assert can_run(cloud, "inbox", refused["runner_id"]) is False
    add(cloud.api, secret=OTHER, name="Ben Max", token="ben-test")
    assert can_run(cloud, "inbox", refused["runner_id"]) is True
    assert payer(cloud, "cpo")["subscription_id"] == first and not given(cloud, shared["runner_id"])
    assert payer(cloud, "ops") is None and can_run(cloud, "ops", signed["runner_id"])


def test_a_setup_finished_before_hq_listed_sizes_goes_on_cloud_machines_when_it_does(api, monkeypatch):  # noqa: F811
    store = api.app.state.store
    cloud_access.apply(store, cloud_access.parse(signals("open")))
    fake = FakeHQ()
    listing = fake.list
    fake.list = lambda: (_ for _ in ()).throw(CM.Refused("unreachable"))
    manager = api.app.state.cloud_machines
    monkeypatch.setattr(manager, "client", fake)
    with store.transaction() as c:  # a bootstrap bot setup left planned, with no computer
        c.execute("UPDATE bots SET state='planned' WHERE slug='assistant'")
        BS.update(c, 'assistant', {'materialize': True})
        c.execute("UPDATE bots SET state='archived' WHERE slug='doc-updater'")
    manager.tick()
    with store.read() as c:
        assert not CM.offered(c, store.settings) and CM.rows(c) == {}
    fake.list = listing
    manager.synced = None
    manager.tick()  # HQ answers: the finished setup is placed now
    with store.read() as c:
        adopted = set(CM.rows(c)) - {CM.SHARED}
        state = c.execute("SELECT state FROM bots WHERE slug='assistant'").fetchone()["state"]
    assert adopted == {"assistant", "ops", "cpo", "product-design", "finance", "inbox"} and state == "active"
    assert employee(api)["cloud_machine"]["mode"] == "cloud"
    # Later syncs leave a person's choices alone: a bot moved to a computer stays there.
    r = runner(api)
    assign(api, r, "ops")
    manager.tick()
    manager.synced = None
    manager.tick()
    with store.read() as c:
        assert CM.row(c, "ops")["mode"] == "computer"


# ----------------------------------------------------------------------------- the HTTP client
def test_the_client_speaks_the_contract(monkeypatch):
    seen = []

    def answer(request):
        seen.append(
            (request.method, str(request.url), json.loads(request.content or b"null"), request.headers["authorization"])
        )
        path = request.url.path
        if path.endswith("/m1/start"):
            return httpx.Response(402, json={"error": "frozen"})
        if path.endswith("/m2/start"):
            return httpx.Response(409, json={"error": {"code": "sandbox_stopping", "message": "x"}})
        if path.endswith("/heartbeat"):
            return httpx.Response(200, json={"ttl_s": 300})
        if path.endswith("/m3/stop"):
            return httpx.Response(401, json={"error": "key_revoked"})
        if request.method == "DELETE" and path.endswith("/m2"):
            return httpx.Response(400, json={"error": "not found"})
        if request.method == "DELETE":
            return httpx.Response(200, json={"state": "deleted"})
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "machines": [
                        {
                            "id": "m1",
                            "key": "ops",
                            "size": "default",
                            "state": "running",
                            "cost_month_usd": 0.42,
                            "starts_month": 3,
                            "pending": "delete",
                        },
                        {"id": "odd"},
                    ],
                    "sizes": SIZES + [{"name": "bad", "idle_stop_s": 1.5}],
                    "caps": {"n": 3},
                },
            )
        return httpx.Response(200, json={"id": "m9", "key": "ops", "size": "small", "state": "starting"})

    monkeypatch.setattr(CM, "TRANSPORT", httpx.MockTransport(answer))
    hq = CM.HQ("tgw-synthetic-fixture-key-0042", "https://gateway.acme.example/v1/gateway")
    listed = hq.list()
    assert [m["id"] for m in listed["machines"]] == ["m1"] and listed["machines"][0]["cost_month_usd"] == 0.42
    assert listed["machines"][0]["pending"] == "delete"
    assert len(listed["sizes"]) == 4 and listed["caps"] == {"n": 3}
    assert hq.delete("m1") == {"state": "deleted"}
    with pytest.raises(CM.Refused) as missing:
        hq.delete("m2")
    assert CM.deletion_settled(None, "m2", missing.value)
    assert hq.create("ops", "small", "code", "https://hub.acme.example")["id"] == "m9"
    assert seen[-1][:3] == (
        "POST",
        "https://gateway.acme.example/v1/gateway/machines",
        {"key": "ops", "size": "small", "enroll_token": "code", "hub_url": "https://hub.acme.example"},
    )
    assert seen[-1][3] == "Bearer tgw-synthetic-fixture-key-0042"
    with pytest.raises(CM.Refused) as refused:
        hq.start("m1")
    assert (refused.value.status, refused.value.code) == (402, "frozen") and seen[-1][2] == {}
    with pytest.raises(CM.Refused) as refused:
        hq.start("m2", "large")
    assert (refused.value.status, refused.value.code) == (409, "sandbox_stopping") and seen[-1][2] == {"size": "large"}
    assert hq.heartbeat("m1") == 300
    with pytest.raises(CM.Refused) as refused:
        hq.stop("m3")
    assert refused.value.code == "key_refused"


# ----------------------------------------------------------------------------- the stop's fence against the claim
def leased(cloud, rid):
    with cloud.store.read() as c:
        return [
            r["bot_id"]
            for r in c.execute(
                "SELECT bot_id FROM attempts WHERE runner_id=? AND state IN ('leased','running')", (rid,)
            )
        ]


def going_idle(cloud, key, computer, bots):
    """The machine's runner ready for its bots, nothing queued, and the clock at its idle stop: `decide` says stop."""
    ready(cloud.api, computer, bots)
    idle(cloud)
    cloud.manager.synced = None
    cloud.tick()  # learns the sizes: the pause is 300 s here
    cloud.at[0] = cloud.row(key)["active_at"] + 300
    cloud.hq.calls.clear()


def test_a_claim_after_the_stop_is_reserved_gets_nothing_from_any_member_until_it_starts_again(cloud, monkeypatch):
    """The reviewer's probe, stop first: decide idle, reserve, then a member's claim (the real route) before HQ's
    answer. The claim is refused with a pause, so no turn is leased when the stop goes out; after the stop, HQ's
    stopped keeps refusing it; once started again its runner takes the work."""
    rid = shared_enrolled(cloud, "ops", "finance")
    pausing(cloud)
    # The same code again is the same runner (a boot that lost the answer): here, its token.
    computer = post(
        cloud.api,
        "runners/enroll",
        {"code": next(c[3] for c in cloud.hq.calls if c[0] == "create"), "label": "boat-vm", "platform": "linux"},
    )
    assert computer["runner_id"] == rid
    going_idle(cloud, CM.SHARED, computer, ["ops", "finance"])
    answers, stop = [], cloud.hq.stop

    def stopping(machine_id):
        work(cloud, "finance")  # new work, and its runner asks for it at once
        answers.append(claim_on(cloud, computer, "finance"))
        assert leased(cloud, rid) == []  # nothing is out when HQ is told to stop
        return stop(machine_id)

    monkeypatch.setattr(cloud.hq, "stop", stopping)
    cloud.tick()
    assert cloud.hq.actions() == ["stop"] and len(answers) == 1
    assert answers[0]["attempt"] is None and "stopping" in answers[0]["paused"]
    assert cloud.row(CM.SHARED)["state"] == "stopped" and cloud.row(CM.SHARED)["stop_until"] is None
    assert claim_on(cloud, computer, "finance")["attempt"] is None  # stopped: still nothing
    monkeypatch.setattr(cloud.hq, "stop", stop)
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"]  # finance's new work wakes it
    assert claim_on(cloud, computer, "finance")["attempt"]["bot"] == "finance"


def test_a_claim_between_decide_and_the_stop_wins_and_no_stop_is_sent(cloud, monkeypatch):
    """The reviewer's probe, claim first: decide idle on its snapshot, then work is queued and leased through the real
    claim before the stop is reserved. The reservation sees the turn out and sends nothing; the machine is kept."""
    computer = enrolled(cloud)
    going_idle(cloud, "ops", computer, ["ops"])
    decide, raced = CM.decide, []

    def racing(current, found, at, idle_s):
        action = decide(current, found, at, idle_s)
        if action[0] == "stop" and not raced:  # between the snapshot's decide and the stop
            raced.append(True)
            work(cloud)
            raced.append(claim_on(cloud, computer, "ops"))
        return action

    monkeypatch.setattr(CM, "decide", racing)
    cloud.tick()
    assert raced[1]["attempt"]["bot"] == "ops" and leased(cloud, computer["runner_id"]) == ["ops"]
    assert "stop" not in cloud.hq.actions() and cloud.row()["stop_until"] is None
    monkeypatch.setattr(CM, "decide", decide)
    assert "stop" not in cloud.tick(600)  # a turn out never stops it


def test_a_reservation_whose_server_died_lapses_and_its_work_goes_out(cloud):
    computer = enrolled(cloud)
    going_idle(cloud, "ops", computer, ["ops"])
    with cloud.store.transaction() as c:  # reserved, then the process died before HQ was asked
        assert CM.reserve(c, cloud.store.settings, "ops", "stop", cloud.row()["machine_id"])
    work(cloud)
    assert claim_on(cloud, computer, "ops")["attempt"] is None
    cloud.at[0] += CM.STOP_HOLD
    assert claim_on(cloud, computer, "ops")["attempt"]["bot"] == "ops"
    # The next look keeps it on for that turn rather than stopping it under the turn.
    assert "stop" not in cloud.tick(600)


def test_hq_refusing_the_stop_lets_the_claim_go_on_at_once_and_backs_off(cloud):
    computer = enrolled(cloud)
    going_idle(cloud, "ops", computer, ["ops"])
    cloud.hq.fail["stop"] = CM.Refused("forbidden", 403)  # HQ said it did not stop it
    cloud.tick()
    assert cloud.hq.actions() == ["stop"] and cloud.row()["stop_until"] is None
    assert cloud.row()["failures"] == 1 and cloud.row()["next_try_at"] == cloud.at[0] + CM.BACKOFF
    work(cloud)
    assert claim_on(cloud, computer, "ops")["attempt"]["bot"] == "ops"


@pytest.mark.parametrize(
    "refused",
    [
        CM.Refused("unreachable"),
        CM.Refused("bad_answer"),
        CM.Refused("http_502", 502),
        CM.Refused("sandbox_stopping", 409),
    ],
)
def test_a_stop_whose_outcome_is_unknown_keeps_the_fence_until_hqs_list_says(cloud, refused):
    """A timeout, an answer this server could not read, HQ's own failure or "already stopping" do not say the
    machine is still up: the reservation holds on from now, and the next look asks HQ's list. Stopping there, the
    state holds the claim; running there, the reservation lapses and the claim goes on."""
    computer = enrolled(cloud)
    going_idle(cloud, "ops", computer, ["ops"])
    cloud.hq.fail["stop"] = refused
    stop = cloud.hq.stop

    def slow(machine_id):
        cloud.at[0] += 30  # the call took a while before it gave up
        return stop(machine_id)

    cloud.hq.stop = slow
    cloud.tick()
    assert cloud.hq.actions() == ["stop"] and cloud.row()["stop_until"] == cloud.at[0] + CM.STOP_HOLD
    work(cloud)
    assert claim_on(cloud, computer, "ops")["attempt"] is None
    assert cloud.manager.synced is None  # the next look lists first
    cloud.hq.machines["m1"]["state"] = "stopping"  # HQ did stop it
    cloud.hq.fail["start"] = CM.Refused("sandbox_stopping", 409)  # as HQ answers a resume meanwhile
    cloud.hq.calls.clear()
    cloud.tick(1)
    assert cloud.hq.calls[0] == ("list",) and cloud.row()["state"] == "stopping"
    cloud.at[0] += CM.STOP_HOLD
    assert claim_on(cloud, computer, "ops")["attempt"] is None  # past the reservation, HQ's stopping holds it
    cloud.hq.machines["m1"]["state"] = "running"  # had it not, its list says running
    cloud.manager.sync(cloud.hq, cloud.at[0])
    assert claim_on(cloud, computer, "ops")["attempt"]["bot"] == "ops"


def test_a_slow_look_still_reserves_the_stop_for_its_full_hold(cloud, monkeypatch):
    """The look's clock is read before HQ's list and the other machines' calls: if they take longer than STOP_HOLD,
    a reservation timed from it would be over before it was written. It is timed from the clock under the lock."""
    computer = enrolled(cloud)
    going_idle(cloud, "ops", computer, ["ops"])
    listed, stop, answers = cloud.hq.list, cloud.hq.stop, []

    def slow_list():
        cloud.at[0] += CM.STOP_HOLD + 60  # HQ's list, or the machines before this one, took long
        return listed()

    def stopping(machine_id):
        work(cloud, text="Another thing")
        answers.append(claim_on(cloud, computer, "ops"))
        assert leased(cloud, computer["runner_id"]) == []
        return stop(machine_id)

    monkeypatch.setattr(cloud.hq, "list", slow_list)
    monkeypatch.setattr(cloud.hq, "stop", stopping)
    cloud.manager.synced = None
    cloud.tick()
    assert cloud.hq.actions() == ["stop"] and answers[0]["attempt"] is None


# ----------------------------------------------------------------------------- waking a computer behind the server
def reported(cloud, computer, release="", update=None, target=""):
    """The computer's heartbeat as its runner sends it: its release (none when blank) and how its self-update stands."""
    body = {"version": "test", "platform": "test", "release": release, "kind": "linux"}
    if update:
        body["update"] = {"state": update, "target": target}
    return post(cloud.api, "runners/heartbeat", body, token=computer["token"])


def draining(cloud, bot, value):
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO bot_control(bot,draining) VALUES(?,?) ON CONFLICT(bot) DO UPDATE SET "
            "draining=excluded.draining",
            (bot, value),
        )


def test_a_stopped_machine_behind_its_server_starts_once_to_update_then_idles(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.20")
    stopped_when_idle(cloud)
    assert cloud.tick(10) == ["start"] and cloud.hq.calls[-1] == ("start", "m1", None)
    assert cloud.row()["wake_key"] == "update:0.5.21"
    cloud.hq.calls.clear()
    cloud.at[0] = cloud.row()["active_at"] + 300  # woken for the update, and its runner never reports it
    cloud.tick()
    assert cloud.hq.actions() == ["stop"]
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.tick(600) == [] and cloud.row()["problem"] == ""
    monkeypatch.setenv("TICO_VERSION", "0.5.22")  # a new server release is a new wake
    assert cloud.tick(10) == ["start"]


@pytest.mark.parametrize("wake", ["work", "update"])
def test_a_resume_whose_answer_was_lost_gets_its_idle_window_and_spends_its_wake(cloud, monkeypatch, wake):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.20" if wake == "update" else "0.5.21")
    stopped_when_idle(cloud)
    if wake == "work":
        work(cloud, text="More work after the idle stop")
    start = cloud.hq.start

    def lost(*args):
        assert cloud.row()["start_asked_at"] == cloud.at[0]  # durable before the call, including a hub restart
        start(*args)
        raise CM.Refused("unreachable")

    monkeypatch.setattr(cloud.hq, "start", lost)
    assert cloud.tick(10) == ["start"] and cloud.row()["problem"] == "hq:unreachable"
    asked = cloud.row()["start_asked_at"]
    before = cloud.row()["wake_key"]
    cloud.hq.machines["m1"]["pending"] = "start"
    assert cloud.tick(10) == ["start"]  # HQ has only reserved the start
    assert cloud.row()["start_asked_at"] == asked and cloud.row()["wake_key"] == before
    cloud.hq.machines["m1"].update(state="running", pending=None)
    cloud.manager.synced = None
    assert cloud.tick(10) == ["start"]  # HQ sees the resume: no immediate idle stop
    current = cloud.row()
    assert current["active_at"] == cloud.at[0] == current["woke_at"]
    assert current["wake_key"].startswith("job:" if wake == "work" else "update:")
    assert current["start_asked_at"] is None
    assert current["problem"] == "" and current["failures"] == 0 and current["next_try_at"] is None
    cloud.tick(299)
    assert "stop" not in cloud.hq.actions()  # later lists do not move the idle clock again
    assert cloud.tick(1)[-1] == "stop"
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.tick(600) == []  # no start/stop billing loop for the same wake


def test_a_lost_update_start_that_finishes_before_the_list_keeps_a_spent_job_wake(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.21")
    assert cloud.tick(400)[-1] == "stop"  # the job was never taken: its wake is spent
    spent = cloud.row()
    assert spent["wake_key"].startswith("job:")
    monkeypatch.setenv("TICO_VERSION", "0.5.22")
    start = cloud.hq.start

    def lost(*args):
        start(*args)
        raise CM.Refused("unreachable")

    monkeypatch.setattr(cloud.hq, "start", lost)
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["start"] and cloud.row()["problem"] == "hq:unreachable"
    reported(cloud, computer, "0.5.22")  # the update finished before HQ's next list
    with cloud.store.read() as c:
        current = CM.row(c, "ops")
        assert CM.wake_for(current, CM.facts(c, cloud.store.settings, current, cloud.at[0])) == (None, True)
    cloud.manager.synced = None
    cloud.hq.machines["m1"]["state"] = "running"
    assert cloud.tick(10) == ["start"]
    current = cloud.row()
    assert (current["wake_key"], current["woke_at"]) == (spent["wake_key"], spent["woke_at"])
    assert current["active_at"] == cloud.at[0] and current["problem"] == ""
    assert cloud.tick(300)[-1] == "stop"
    cloud.hq.calls.clear()
    assert cloud.tick(10) == [] and cloud.tick(600) == [] and cloud.row()["problem"] == "stuck"


@pytest.mark.parametrize("action", ["create", "start"])
def test_paid_reservation_rechecks_demand(cloud, action):
    if action == "start":
        enrolled(cloud)
        stopped_when_idle(cloud)
    else:
        adopt(cloud)
    work(cloud, text="Needs a paid wake")
    current = cloud.row()
    with cloud.store.read() as c:
        demand = CM.facts(c, cloud.store.settings, current, cloud.at[0])
        assert CM.decide(current, demand, cloud.at[0], CM.pause_after(current))[0] == action
    idle(cloud)
    cloud.hq.calls.clear()
    cloud.manager.act(cloud.hq, current, action, demand, cloud.at[0])
    assert not cloud.hq.actions()
    assert cloud.row()[f"{action}_asked_at"] is None


@pytest.mark.parametrize("hq_list", ["missing", "unreadable"])
def test_an_unanswered_start_reserves_its_requested_size_until_the_deadline(cloud, monkeypatch, hq_list):
    enrolled(cloud)
    stopped_when_idle(cloud)
    work(cloud, text="Needs a resume")
    with cloud.store.transaction() as c:
        CM.save(c, "ops", size="large")
    cloud.hq.fail["start"] = [CM.Refused("http_408", 408)]
    assert cloud.tick(10) == ["start"]
    assert cloud.hq.calls[-1] == ("start", "m1", "large")
    current = cloud.row()
    asked = current["start_asked_at"]
    assert asked == cloud.at[0]
    with cloud.store.transaction() as c:
        CM.save(c, "ops", size=current["machine_size"])
    with cloud.store.read() as c:
        assert CM.others_cpu(c, CM.SHARED) == next(s["cpu"] for s in SIZES if s["name"] == "large")
    assert cloud.tick(10) == ["start"]  # a stopped report before the deadline leaves the reservation alone
    if hq_list == "unreadable":
        cloud.hq.fail["list"] = CM.Refused("unreachable")
    else:
        listed = cloud.hq.list
        monkeypatch.setattr(cloud.hq, "list", lambda: {**listed(), "machines": []})
    restarted = CM.Manager(cloud.store, cloud.store.settings, cloud.manager.execution, client=cloud.hq)
    cloud.at[0] = asked + CM.START_HOLD - 1
    restarted.tick()
    assert cloud.hq.actions() == ["start"]
    assert cloud.row()["start_asked_at"] == asked
    cloud.at[0] += 1
    with cloud.store.read() as c:
        assert CM.others_cpu(c, CM.SHARED) == 0
    restarted.tick()
    assert cloud.hq.actions() == ["start", "start"]
    assert cloud.hq.calls[-1] == ("start", "m1", None)
    assert cloud.row()["start_asked_at"] is None


@pytest.mark.parametrize(
    "server, release", [("0.5.21", "0.5.21"), ("0.5.21", "0.5.22"), ("0.5.21", "dev"), ("0.5.21", ""), ("", "0.5.20")]
)
def test_a_stopped_machine_is_not_woken_for_a_release_its_computer_is_not_behind(cloud, monkeypatch, server, release):
    """The same release, a newer one, a dev or blank one, and a development server: nothing wakes."""
    monkeypatch.setenv("TICO_VERSION", server)
    computer = enrolled(cloud)
    reported(cloud, computer, release)
    stopped_when_idle(cloud)
    assert cloud.tick(600) == [] and cloud.row()["state"] == "stopped" and cloud.row()["problem"] == ""


@pytest.mark.parametrize("update", ["pinned", "blocked"])
def test_a_computer_that_will_not_follow_the_server_is_not_woken_to_update(cloud, monkeypatch, update):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.20", update=update)
    stopped_when_idle(cloud)
    assert cloud.tick(600) == [] and cloud.row()["state"] == "stopped"


def test_a_blocked_update_wakes_nothing_for_its_release_but_once_for_a_newer_one(cloud, monkeypatch):
    """A block (say, changed files in the checkout) can clear by itself; the release after it gets its one wake."""
    monkeypatch.setenv("TICO_VERSION", "0.5.23")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.21", update="blocked", target="0.5.23")
    stopped_when_idle(cloud)
    assert cloud.tick(600) == [] and cloud.row()["state"] == "stopped" and cloud.row()["problem"] == ""
    monkeypatch.setenv("TICO_VERSION", "0.5.30")
    assert cloud.tick(10) == ["start"] and cloud.row()["wake_key"] == "update:0.5.30"


@pytest.mark.parametrize("update", ["failed", "rolled_back"])
def test_an_update_that_failed_for_this_release_wakes_nothing_until_a_newer_one(cloud, monkeypatch, update):
    """Its runner waits hours before it tries the same release again: a wake now would spend this release's one."""
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.20", update=update, target="0.5.21")
    stopped_when_idle(cloud)
    assert cloud.tick(600) == [] and cloud.row()["state"] == "stopped" and cloud.row()["problem"] == ""
    monkeypatch.setenv("TICO_VERSION", "0.5.22")
    assert cloud.tick(10) == ["start"] and cloud.row()["wake_key"] == "update:0.5.22"


def test_out_of_credit_starts_nothing_to_update_until_open_again(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.20")
    stopped_when_idle(cloud)
    cloud_access.apply(cloud.store, cloud_access.parse(signals("frozen", "out_of_credit")))
    assert cloud.tick(10) == [] and cloud.row()["problem"] == "out_of_credit"
    cloud_access.apply(cloud.store, cloud_access.parse(signals("open")))
    assert cloud.tick(10) == ["start"]


def test_a_shared_machine_behind_its_server_wakes_for_an_active_member_only(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    for bot in ("ops", "finance"):
        adopt(cloud, bot, "shared")
    pausing(cloud)
    work(cloud, "ops")
    assert cloud.tick() == ["create"]
    computer = post(
        cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"}
    )
    reported(cloud, computer, "0.5.20")
    draining(cloud, "finance", 1)  # paused: ops alone is active
    stopped_when_idle(cloud, CM.SHARED)
    assert cloud.tick(10) == ["start"]
    cloud.hq.calls.clear()
    draining(cloud, "ops", 1)  # now no member is active: it stops and stays stopped
    cloud.tick(10)
    assert cloud.hq.actions() == ["stop"]
    cloud.hq.calls.clear()
    assert cloud.tick(600) == [] and cloud.row(CM.SHARED)["state"] == "stopped"


def test_a_runner_still_updating_keeps_its_machine_up_past_the_idle_time(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    idle(cloud)
    reported(cloud, computer, "0.5.20", update="updating")
    cloud.hq.calls.clear()
    cloud.at[0] = cloud.row()["active_at"] + 300
    cloud.tick()
    assert cloud.hq.actions() == ["heartbeat"]  # its update is under way: not stopped mid-update
    cloud.at[0] = cloud.row()["active_at"] + CM.UPDATE_STALE + 60  # no report since: a dead runner's last word
    cloud.tick()
    assert cloud.hq.actions()[-1] == "stop"


def test_decide_holds_every_stop_but_out_of_credit_while_its_runner_is_updating():
    """Paused, drained, moved or no bot left: the machine stops, but not under an update still under way."""
    on = machine_row(state="running", active_at=1000, heartbeat_at=1000)
    assert CM.decide(on, facts(active=False), 1100, 300) == ("stop", None)
    assert CM.decide(on, facts(active=False, updating=True), 1100, 300) == ("heartbeat", None)
    assert CM.decide({**on, "heartbeat_at": 1090}, facts(active=False, updating=True), 1100, 300) == (None, None)
    # Out of credit HQ stops it itself: holding it would only spend credit there is none of.
    assert CM.decide(on, facts(frozen=True, updating=True), 1100, 300) == ("stop", "out_of_credit")


def test_a_drained_bot_does_not_get_its_machine_stopped_mid_update(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    idle(cloud)
    reported(cloud, computer, "0.5.20", update="updating")
    draining(cloud, "ops", 1)
    cloud.hq.calls.clear()
    cloud.tick(60)
    assert cloud.hq.actions() == ["heartbeat"]  # drained, but its runner is mid-update
    cloud.at[0] += CM.UPDATE_STALE  # no report since: a dead runner's last word
    cloud.tick()
    assert cloud.hq.actions()[-1] == "stop"


def ran_since(cloud, release, at):
    """This server first ran `release` at `at` (epoch seconds), as releases.record_start writes it at startup."""
    from datetime import datetime, timezone

    since = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata VALUES(?,?)",
            (
                "release-history",
                json.dumps(
                    [{"version": "0.5.20", "since": "2026-01-01T00:00:00Z"}, {"version": release, "since": since}]
                ),
            ),
        )


def test_update_wakes_are_spread_per_computer_and_release_and_never_reshuffled():
    offsets = {CM.spread(f"r{i}", "0.5.21") for i in range(200)}
    assert all(0 <= o < CM.UPDATE_SPREAD_S for o in offsets) and len(offsets) > 100
    assert CM.spread("r1", "0.5.21") == CM.spread("r1", "0.5.21")  # a restart moves nothing
    assert any(CM.spread(f"r{i}", "0.5.21") != CM.spread(f"r{i}", "0.5.22") for i in range(5))


def test_an_update_wake_waits_for_its_spread_after_the_release_and_work_does_not(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.20")
    stopped_when_idle(cloud)
    cloud.at[0] = float(int(cloud.at[0]))
    offset = CM.spread(computer["runner_id"], "0.5.21")
    ran_since(cloud, "0.5.21", cloud.at[0] - offset + 30)  # its update wake is due 30 seconds from now
    assert cloud.tick(10) == [] and cloud.tick(10) == []
    assert cloud.tick(15) == ["start"] and cloud.row()["wake_key"] == "update:0.5.21"
    # Work during the spread wakes it at once, as ever; its runner updates once up (it follows this server).
    stopped_when_idle(cloud)
    ran_since(cloud, "0.5.22", cloud.at[0] - CM.spread(computer["runner_id"], "0.5.22") + 300)
    monkeypatch.setenv("TICO_VERSION", "0.5.22")
    assert cloud.tick(10) == []
    work(cloud)
    assert cloud.tick(10) == ["start"] and cloud.row()["wake_key"].startswith("job:")


def test_owners_and_admins_delete_a_broken_shared_machine_and_the_next_work_makes_a_new_one(cloud):
    old = shared_enrolled(cloud, "ops", "finance")
    post(cloud.api, "cloud-machines/shared", {"size": "large"}, token="ben-test")
    machine = cloud.row(CM.SHARED)["machine_id"]
    url = "/api/v2/cloud-machines/shared"
    assert cloud.api.delete(url, headers=headers("cara-test")).status_code == 403
    cloud.hq.fail["delete"] = [CM.Refused("forbidden", 403)]
    assert cloud.api.delete(url, headers=headers("ben-test")).status_code == 502
    assert cloud.row(CM.SHARED)["machine_id"] == machine
    cloud.manager.sync(cloud.hq, cloud.at[0])  # HQ confirms the delete is not pending
    pending = []  # HQ keeps it live until boat confirms
    cloud.hq.delete = lambda machine_id: (cloud.hq.calls.append(("delete", machine_id)), pending.append(machine_id))
    retry = headers("ben-test")
    delete = cloud.api.delete(url, headers=retry)
    assert delete.status_code == 200, delete.text
    assert pending == [machine]
    cloud.hq.machines[machine]["pending"] = "delete"
    shared = cloud.row(CM.SHARED)
    assert (shared["machine_id"], shared["runner_id"], shared["state"], shared["size"]) == (
        machine,
        None,
        "deleted",
        "large",
    )
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (old,)).fetchone()["revoked_at"]
    view = get(cloud.api, "cloud-machines")["shared"]
    assert view["bots"] == ["finance", "ops"] and view["state"] == "deleted" and view["runner_id"] is None
    assert cloud.api.delete(url, headers=retry).json() == delete.json()
    assert (
        cloud.api.delete(url, headers=headers("ben-test")).status_code == 200
    )  # explicit recovery keeps the old fence
    assert pending == [machine]
    # A member's next work asks for a fresh machine; the doomed id HQ still returns is refused.
    cloud.hq.calls.clear()
    work(cloud, "finance")
    assert cloud.tick(10) == ["create"] and cloud.row(CM.SHARED)["machine_id"] == machine
    assert cloud.row(CM.SHARED)["state"] == "deleted" and not cloud.row(CM.SHARED)["enroll_by"]
    cloud.hq.machines[machine]["state"] = "deleted"  # boat confirmed
    cloud.hq.calls.clear()
    cloud.manager.synced = None
    assert cloud.tick(CM.BACKOFF) == ["create"] and cloud.hq.calls[-1][1:3] == (CM.SHARED, "large")
    assert cloud.row(CM.SHARED)["machine_id"] not in (None, machine)
    new = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})[
        "runner_id"
    ]
    assert placed(cloud)["ops"] == new and placed(cloud)["finance"] == new


def test_decide_stops_a_paused_machine_out_of_credit_whatever_its_runner_does():
    on = machine_row(state="running", active_at=1000, heartbeat_at=1000)
    for busy in ({"updating": True}, {"turns": True}, {}):
        assert CM.decide(on, facts(active=False, frozen=True, **busy), 1100, 300) == ("stop", "out_of_credit")
    assert CM.decide(machine_row(), facts(active=False, frozen=True), 1100, 300) == (None, "out_of_credit")


def codex_heartbeat(cloud, computer):
    """The computer reports Claude and Codex installed and neither signed in: a throwaway machine nobody signs in to."""
    post(
        cloud.api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "linux",
            "capabilities": ["model_subscriptions_v1", "attempt_credentials_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {
                    "claude": {"installed": True, "authenticated": "missing"},
                    "codex": {"installed": True, "authenticated": "missing"},
                },
                "bots": {},
            },
        },
        token=computer["token"],
    )


def test_a_codex_agents_pick_follows_it_onto_running_shared_cloud(cloud):
    plan_company(cloud, "cpo")
    shared = shared_for(cloud, "cpo", token="ben-test")
    codex_heartbeat(cloud, shared)
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"]
    on(cloud.api, "ops", "codex", "gpt-6.2-sol")
    box = runner(cloud.api, label="Box")
    assign(cloud.api, box, "ops")
    pick(cloud.api, "ops", "codex", csid)
    idle(cloud)
    change_as(cloud, "ops", "ben-test", mode="cloud", placement="shared")
    assert placed(cloud)["ops"] == shared["runner_id"]
    assert payer(cloud, "ops", "codex")["subscription_id"] == csid
    assert not given(cloud, shared["runner_id"])


def health_of(cloud):
    body = cloud.api.get("/api/v2/health", headers=headers("ana-test")).json()
    return {check["id"]: check for check in body["checks"]}


def issue_kinds(cloud):
    return {i["kind"] for i in cloud.api.get("/api/v2/health/issues", headers=headers("ana-test")).json()["issues"]}


def test_paid_by_and_computer_sign_in_remain_independent_on_shared_cloud(cloud):
    sid = plan_company(cloud, "cpo")
    shared = shared_for(cloud, "cpo")
    codex_heartbeat(cloud, shared)
    pick(cloud.api, "cpo", "claude", sid)
    assert can_run(cloud, "cpo", shared["runner_id"]) is True
    from backend import getting_started, runner_online

    with cloud.store.read() as c:
        online = runner_online.online_rows(c)
        assert getting_started._signed_in_runtime(online, {"claude"}, c) == ""
        assert getting_started._login_target(online, {"claude"}, c)["runner_id"] == shared["runner_id"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (sid,))
    assert "paid_by_wait" in health_of(cloud)


def test_a_cloud_machine_stopped_when_idle_is_not_offline_on_health(cloud):
    plan_company(cloud, "cpo")
    shared = shared_for(cloud, "cpo")
    hour_ago = H.shift(H.now(), hours=-1)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (hour_ago, shared["runner_id"]))
    work(cloud, "cpo")  # work waits for it: it starts for that, it is not silent
    checks = health_of(cloud)
    assert checks["computers"]["status"] == "ok" and "stopped until work comes" in checks["computers"]["summary"]
    assert not [k for k in checks if k.startswith("runner_load:")]
    assert "computer_offline" not in issue_kinds(cloud)
    with cloud.store.read() as c:
        from backend import health

        assert health.silent_computers(c) == []
    with cloud.store.transaction() as c:  # a machine with a problem is offline as before
        CM.save(c, CM.SHARED, problem="out_of_credit")
    assert health_of(cloud)["computers"]["summary"] == "Every computer is offline."
    assert "computer_offline" in issue_kinds(cloud)


def test_a_cloud_machine_left_empty_is_resting_after_its_bot_moves_to_a_computer(cloud):
    computer = enrolled(cloud)
    other = runner(cloud.api, label="Office computer")
    reported(cloud, other)  # enrollment alone does not make a computer online
    idle(cloud)
    assign(cloud.api, other, "ops", 1)
    cloud.hq.calls.clear()
    assert cloud.tick(10) == ["stop"] and cloud.row()["mode"] == "computer"
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), hours=-1), computer["runner_id"]),
        )
    data = get(cloud.api, "health")
    old = next(r for r in data["computers"] if r["id"] == computer["runner_id"])
    assert old["resting"] and not old["online"]
    assert next(r for r in data["checks"] if r["id"] == "computers")["status"] == "ok"
    assert "computer_offline" not in issue_kinds(cloud)


def test_a_failed_cloud_update_wake_is_on_health_even_without_queued_work(cloud, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.5.21")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.20")
    stopped_when_idle(cloud)
    cloud.hq.fail["start"] = [CM.Refused("http_502", 502)]
    assert cloud.tick(10) == ["start"]
    waiting = health_of(cloud)["waiting"]
    assert waiting["status"] == "warn" and "http_502" in waiting["summary"] and "ops" in waiting["summary"]
    draining(cloud, "ops", 1)  # a paused bot no longer wants the failed machine
    assert health_of(cloud)["waiting"]["status"] == "ok"
    draining(cloud, "ops", 0)
    assert cloud.tick(CM.BACKOFF) == ["start"]
    assert cloud.tick(CM.START_HOLD) == ["start", "start"]  # HQ confirms the machine stayed stopped
    assert health_of(cloud)["waiting"]["status"] == "ok"  # the successful retry clears the warning


def test_an_offline_laptop_and_a_failed_cloud_create_are_both_on_health(cloud):
    laptop = runner(cloud.api, label="Office laptop")
    ready(cloud.api, laptop, ["cpo"])
    assign(cloud.api, laptop, "cpo")
    work(cloud, "cpo")
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), hours=-1), laptop["runner_id"]),
        )
    adopt(cloud)
    work(cloud)
    cloud.hq.fail["create"] = [CM.Refused("http_502", 502)]
    assert cloud.tick(10) == ["create"]
    check = health_of(cloud)["waiting"]
    assert check["status"] == "bad"  # the cloud warning cannot lower the offline outage
    assert "cpo" in check["summary"] and "ops" in check["summary"] and "http_502" in check["summary"]


def test_a_list_that_breaks_outside_hq_still_lets_the_looks_run_and_says_why(cloud):
    adopt(cloud)
    work(cloud)
    cloud.hq.fail["create"] = [CM.Refused("boat_error", 502)]  # refused once: the next create waits on HQ's list
    assert cloud.tick(10) == ["create"]
    adopt(cloud, "cpo")
    work(cloud, "cpo")
    listed = cloud.hq.list

    def broken():
        raise ValueError("bad page")

    cloud.hq.list = broken
    cloud.hq.calls.clear()
    assert cloud.tick(CM.BACKOFF) == [] and cloud.row("cpo")["problem"] == "hq:ValueError"
    cloud.hq.list = listed
    assert "create" in cloud.tick(CM.BACKOFF_MAX) and cloud.row("cpo")["problem"] == ""


def test_a_failing_look_never_hides_a_named_problem_and_a_listed_outage_clears_without_a_create(cloud):
    adopt(cloud)
    with cloud.store.transaction() as c:
        CM.save(c, "ops", problem="out_of_credit", problem_at=H.now())
    cloud.manager.failed("ops", RuntimeError("blip"))
    assert cloud.row()["problem"] == "out_of_credit"  # its credit retry keys on it
    with cloud.store.transaction() as c:
        CM.save(c, "ops", problem="hq:unreachable", problem_at=H.now())  # said while a create waited on the list
    cloud.manager.synced = None  # (this server has no memory of the outage: a restart)
    assert cloud.tick(10) == [] and cloud.row()["problem"] == ""  # the list is back; no work, nothing made


def _beat(cloud, token):
    """The shared machine's runner checks in, able to run a plan's sign-in."""
    tools = {name: {"installed": True, "authenticated": "missing"} for name in ("claude", "codex")}
    body = {
        "version": "test",
        "platform": "linux",
        "capabilities": ["model_subscriptions_v1", "model_sign_out_v1", "model_connect_v1"],
    }
    post(cloud.api, "runners/heartbeat", {**body, "readiness": {"schema_version": 1, "runtimes": tools}}, token=token)


def _quiet(cloud, runner_id):
    """Its runner has not checked in for a while, as on a stopped machine."""
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (H.shift(H.now(), minutes=-6), runner_id)
        )


def _connect(cloud, expected=200):
    return post(cloud.api, "model-subscriptions/connect", {"kind": "claude_token"}, expected=expected)


def _shared_up(cloud):
    """The shared machine made for a sign-in and enrolled: (its computer's id, its token)."""
    assert _connect(cloud)["waking"] is True
    assert cloud.tick() == ["create"] and cloud.hq.calls[-1][1] == CM.SHARED
    up = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    _beat(cloud, up["token"])
    return up["runner_id"], up["token"]


def test_a_sign_in_makes_the_shared_machine_when_the_company_has_none_and_runs_once_it_is_up(cloud):
    setup(cloud.api)
    company(cloud.api)
    asked = _connect(cloud)
    assert (asked["id"], asked["waking"], asked["name"]) == ("", True, "Ana's Claude plan")
    assert cloud.tick() == ["create"] and cloud.hq.calls[-1][1] == CM.SHARED
    assert _connect(cloud)["waking"] is True  # still on its way: no second machine
    assert cloud.tick(10) == ["create"]
    up = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    _beat(cloud, up["token"])
    login = _connect(cloud)
    assert login["id"] and login["waking"] is False and login["runner_id"] == up["runner_id"]
    assert login["name"] == asked["name"]
    assert [row["id"] for row in get(cloud.api, "runner-logins", up["token"])["logins"]] == [login["id"]]
    sent = post(cloud.api, f"runner-logins/{login['id']}/subscription", {"value": TOKEN}, token=up["token"])
    assert sent["state"] == "done"
    [saved] = get(cloud.api, "model-subscriptions")["subscriptions"]
    assert saved["name"] == asked["name"]


def test_a_sign_in_starts_the_stopped_shared_machine_and_holds_it_on_until_it_ends(cloud):
    setup(cloud.api)
    company(cloud.api)
    computer, token = _shared_up(cloud)
    # Nobody finished that sign-in: the want lapses, and the machine pauses when idle.
    cloud.hq.calls.clear()
    assert cloud.tick(300)[-1] == "stop" and cloud.row(CM.SHARED)["state"] == "stopped"
    _quiet(cloud, computer)
    cloud.hq.calls.clear()
    assert cloud.tick(60) == []
    # A person signs in again: it starts, and the sign-in is queued once its runner is back.
    assert _connect(cloud)["waking"] is True
    assert cloud.tick() == ["start"]
    _beat(cloud, token)
    login = _connect(cloud)
    assert login["id"] and login["runner_id"] == computer
    # Long past its pause, with the person still at the provider's page: it stays on.
    cloud.hq.calls.clear()
    assert "stop" not in cloud.tick(400)
    # Canceled: the hold goes at once, and the machine pauses at its next look.
    post(cloud.api, f"computers/{computer}/logins/{login['id']}/cancel", {})
    assert cloud.tick(10)[-1] == "stop" and cloud.row(CM.SHARED)["state"] == "stopped"
    # Neither the ended sign-in nor the want it came from wakes it again.
    _quiet(cloud, computer)
    cloud.hq.calls.clear()
    assert cloud.tick(60) == [] and cloud.tick(600) == []


def test_a_failed_sign_in_lets_the_machine_pause_and_out_of_credit_starts_nothing(cloud):
    setup(cloud.api)
    company(cloud.api)
    computer, token = _shared_up(cloud)
    login = _connect(cloud)
    cloud.hq.calls.clear()
    assert "stop" not in cloud.tick(600)
    post(cloud.api, f"runner-logins/{login['id']}/report", {"state": "failed", "message": "It stopped"}, token=token)
    assert cloud.tick(10)[-1] == "stop"
    # Out of credit: a sign-in starts no machine, and the page is told there is no computer.
    _quiet(cloud, computer)
    cloud_access.apply(cloud.store, cloud_access.parse(signals("frozen")))
    cloud.hq.calls.clear()
    assert _connect(cloud, expected=409)["error"]["code"] == "offline"
    assert "start" not in cloud.tick(10)


def test_a_machine_made_again_keeps_a_persons_plans_when_its_bot_left_the_old_computer_meanwhile(cloud):

    setup(cloud.api)
    company(cloud.api)
    on(cloud.api, "ops", "codex", "gpt-6.2-sol")
    add(cloud.api)
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"]
    old = own_computer(cloud)
    pick(cloud.api, "ops", "claude", person="ana")
    pick(cloud.api, "ops", "codex", csid)
    codex_heartbeat(cloud, old)
    first = cloud.row()["machine_id"]
    stopped_when_idle(cloud)
    work(cloud, text="More")
    cloud.hq.fail["start"] = [CM.Refused("not_found", 404)]
    cloud.hq.machines[first]["state"] = "deleted"
    for _ in range(4):
        cloud.tick(10)
        if cloud.row()["machine_id"] != first:
            break
    assert cloud.row()["machine_id"] != first and cloud.hq.calls[-1][0] == "create"
    assert cloud.row()["runner_id"] is None  # made again: adopt() saved the new attempt with no runner yet
    with cloud.store.transaction() as c:  # meanwhile the bot left the revoked computer (moved, or placed elsewhere)
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    new = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert placed(cloud)["ops"] == new["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"
    assert payer(cloud, "ops", "codex")["subscription_id"] == csid


def test_a_replaced_machine_keeps_a_persons_plans_when_its_bot_left_the_old_computer_meanwhile(cloud):
    # The same through a Replace: deleted() clears the row's computer before the new one enrolls.
    setup(cloud.api)
    company(cloud.api)
    on(cloud.api, "ops", "codex", "gpt-6.2-sol")
    add(cloud.api)
    own_computer(cloud)
    pick(cloud.api, "ops", "claude", person="ana")
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    new = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == new["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"


def test_a_replaced_machine_keeps_its_overloads_and_points_through_a_clean_up_before_the_new_one_signs_in(cloud):
    """Tico Team, 18 Nov: the Shared cloud machine was made again and its overnight overload left Health seven hours
    after it ended instead of 24. The old computer's history moves to the new one, and the hourly clean-up that runs
    while the new machine boots does not delete it first."""
    setup(cloud.api)
    company(cloud.api)
    old = own_computer(cloud)
    start = (int(time.time()) // 60 - 30) * 60
    busy = [sample(start + 60 * i, cpu=97.0, procs=[("cargo", 400.0)]) for i in range(10)]
    post(cloud.api, "runners/performance", {"samples": [*busy, sample(start + 600)]}, token=old["token"])
    was = get(cloud.api, f"computers/{old['runner_id']}/performance?hours=168")
    assert len(was["overloads"]) == 1 and was["overloads"][0]["ended_at"] == start + 600
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (old["runner_id"],)).fetchone()[0]
    performance.sweep(cloud.store)  # the hourly clean-up, while the new machine is still on its way
    new = enroll_made(cloud, "ops")
    now = get(cloud.api, f"computers/{new['runner_id']}/performance?hours=168")
    assert now["overloads"] == was["overloads"]
    assert now["points"] == was["points"] and now["busiest"]["processes"] == was["busiest"]["processes"]
    assert now["summary"].startswith("Overloaded once")
    load = next(x for x in get(cloud.api, "health")["checks"] if x["id"] == "performance:" + new["runner_id"])
    assert "was overloaded" in load["summary"]


def test_a_machine_deleted_for_good_leaves_the_agents_pool_pick(cloud):

    setup(cloud.api)
    company(cloud.api)
    on(cloud.api, "ops", "codex", "gpt-6.2-sol")
    add(cloud.api)
    old = own_computer(cloud)
    pick(cloud.api, "ops", "claude", person="ana")
    first = cloud.row()["machine_id"]
    laptop = runner(cloud.api, label="Office Mac")
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
        moved = c.execute("SELECT generation FROM assignments WHERE bot='ops'").fetchone()["generation"]
    assign(cloud.api, laptop, "ops", moved)
    assert cloud.api.delete("/api/v2/bots/ops/cloud-machine", headers=headers()).status_code == 200
    cloud.hq.machines[first]["state"] = "deleted"
    with cloud.store.read() as c:
        assert not CM.were(c, "ops")
    change_as(cloud, "ops", mode="cloud", placement="own")
    work(cloud, "ops")
    cloud.manager.synced = None
    for _ in range(4):
        cloud.tick(CM.BACKOFF)
        if cloud.row()["machine_id"] != first:
            break
    assert cloud.hq.calls[-1][0] == "create" and cloud.row()["machine_id"] != first
    new = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert new["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"
    assert not given(cloud, new["runner_id"])


def person_on_own(cloud, with_codex=False):
    setup(cloud.api)
    company(cloud.api)
    on(cloud.api, "ops", "codex", "gpt-6.2-sol")
    sid = add(cloud.api)["id"]
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"] if with_codex else None
    old = own_computer(cloud)
    pick(cloud.api, "ops", "claude", person="ana")
    return old, sid, csid


def test_replace_then_first_new_machine_never_enrolls_still_keeps_person_plan(cloud):
    # QA of #2178: the never-enrolled cleanup is part of the same replacement, so it keeps the old computer.
    old, _, _ = person_on_own(cloud)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    assert cloud.tick()[-1] == "create"
    first_new = cloud.row()["machine_id"]
    cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)  # the first new machine never enrolls
    cloud.hq.machines[first_new]["state"] = "deleted"
    cloud.manager.synced = None
    for _ in range(6):
        if cloud.row()["machine_id"] != first_new and cloud.hq.calls[-1][0] == "create":
            break
        cloud.tick(CM.BACKOFF)
    assert cloud.hq.calls[-1][0] == "create" and cloud.row()["machine_id"] != first_new
    new = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert new["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"


def test_made_again_after_hq_failed_an_enrolled_machine_keeps_person_plan(cloud):
    # adopt() itself revokes the row's enrolled computer (HQ lists the machine failed, a new one is created)
    old, _, _ = person_on_own(cloud)
    first = cloud.row()["machine_id"]
    cloud.tick(400)
    work(cloud, text="More")
    cloud.hq.machines[first]["state"] = "failed"
    cloud.manager.synced = None
    for _ in range(6):
        cloud.tick(20)
        if cloud.row()["machine_id"] != first:
            break
    assert cloud.row()["machine_id"] != first and cloud.hq.calls[-1][0] == "create"
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    new = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert placed(cloud)["ops"] == new["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"


def test_plan_removed_from_the_replacement_does_not_return_at_the_next_replace(cloud):
    person_on_own(cloud)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    second = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == second["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"
    pick(cloud.api, "ops", "claude")
    cloud.tick(400)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    third = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == third["runner_id"] and payer(cloud, "ops") is None


def test_removed_company_plan_not_carried_through_the_kept_record(cloud):
    _, _, csid = person_on_own(cloud, with_codex=True)
    pick(cloud.api, "ops", "codex", csid)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    assert cloud.api.delete(f"/api/v2/model-subscriptions/{csid}?confirm=true", headers=headers()).status_code == 200
    new = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == new["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"
    assert payer(cloud, "ops", "codex") is None and placed(cloud)["ops"] == new["runner_id"]


def test_removing_an_unenrolled_replacement_leaves_the_agents_pool_pick(cloud):
    old, _, _ = person_on_own(cloud)
    laptop = runner(cloud.api, label="Office Mac")
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    assert cloud.tick()[-1] == "create"  # the replacement is made but has not enrolled yet
    with cloud.store.read() as c:
        assert CM.were(c, "ops") == [old["runner_id"]]
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
        moved = c.execute("SELECT generation FROM assignments WHERE bot='ops'").fetchone()["generation"]
    assign(cloud.api, laptop, "ops", moved)
    gone = cloud.api.delete("/api/v2/bots/ops/cloud-machine", headers=headers())
    assert gone.status_code == 200
    with cloud.store.read() as c:
        assert not CM.were(c, "ops")
    for mid in list(cloud.hq.machines):
        cloud.hq.machines[mid]["state"] = "deleted"
    change_as(cloud, "ops", mode="cloud", placement="own")
    work(cloud, "ops")
    cloud.manager.synced = None
    before = len([x for x in cloud.hq.calls if x[0] == "create"])
    for _ in range(6):
        cloud.tick(CM.BACKOFF)
        if len([x for x in cloud.hq.calls if x[0] == "create"]) > before:
            break
    code = [x for x in cloud.hq.calls if x[0] == "create"][-1][3]
    new = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    assert payer(cloud, "ops")["person"] == "human:ana"
    assert not given(cloud, new["runner_id"])


def test_cloud_health_leaves_out_a_machine_whose_computer_has_a_stuck_update(cloud):
    """Check health hands its stuck updates to the cloud line too: such a machine is its update_stuck finding's alone."""
    computer = enrolled(cloud)
    store = cloud.api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE cloud_machines SET problem='hq:http_502' WHERE runner_id=?", (computer["runner_id"],))
        c.execute(  # and an old deletion fence of its own
            "INSERT INTO cloud_machine_deletions(machine_id,bot,runner_id,created_at) VALUES('m-old','ops',?,?)",
            (computer["runner_id"], CM.now() - CM.DELETION_WARN - 60),
        )
        assert "deletion" in CM.health(c, store.settings)["summary"]
        assert CM.health(c, store.settings, skip={computer["runner_id"]}) is None


def test_choosing_its_own_machine_again_after_its_computer_was_revoked_is_not_refused(cloud):
    """#3587: a bot's own machine row kept the runner_id of a computer revoked since (the bot meanwhile on the shared
    machine). Choosing its own machine again bound it to that computer, and the assignment said Computer is not
    registered (404). Now the choice is saved, the bot stays where it is, and that machine is replaced by a new one."""
    shared = shared_for(cloud, "cpo")["runner_id"]
    old = own_computer(cloud, "ops")["runner_id"]
    change_as(cloud, "ops", mode="cloud", placement="shared")
    assert placed(cloud)["ops"] == shared
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), old))
    assert cloud.row("ops")["runner_id"] == old
    change_as(cloud, "ops", mode="cloud", placement="own", size="large")
    current = cloud.row("ops")
    assert current["placement"] == "own" and current["size"] == "large"
    assert placed(cloud)["ops"] == shared
    # That machine can never check in again: it is deleted, and a new one is made at the size chosen for the bot. The
    # next tick lists HQ's machines first (the old one live, not pending deletion): that keeps the unsent DELETE.
    assert ticked(cloud, CM.SYNC) == ["delete", "create"] and cloud.hq.calls[-1][1] == "ops"
    fresh = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    cloud.tick()
    assert cloud.row("ops")["machine_size"] == "large" and fresh["runner_id"] != old
    assert placed(cloud)["ops"] == fresh["runner_id"]


def test_a_revoked_own_machine_with_a_turn_still_out_is_not_deleted_until_the_turn_ends(cloud):
    """#3587 review: the old machine's disk holds a turn's work while that turn is out on it. Choosing the bot's own
    machine again saves the choice but deletes nothing until the turn has ended."""
    shared_for(cloud, "cpo")
    computer = own_computer(cloud, "ops")
    old, old_machine = computer["runner_id"], cloud.row("ops")["machine_id"]
    ready(cloud.api, computer, ["ops"])
    assert claim_on(cloud, computer, "ops") and leased(cloud, old) == ["ops"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), old))
    change_as(cloud, "ops", mode="cloud", placement="own", size="large")
    assert cloud.row("ops")["size"] == "large"
    assert "delete" not in ticked(cloud, CM.SYNC)
    assert not cloud.row("ops")["deleting"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=0 WHERE bot_id='ops'")
        cloud.api.app.state.execution.expire(c)
    # The next look marks the old machine for deletion and makes the new one; the sweep after sends the DELETE.
    assert ticked(cloud, CM.SYNC) == ["create"] and cloud.hq.calls[-1][1] == "ops" and cloud.row("ops")["deleting"]
    assert ticked(cloud, 1) == ["delete"] and cloud.hq.machines[old_machine]["state"] == "deleted"


def test_a_revoked_own_machine_whose_history_is_not_on_github_is_kept(cloud):
    """#3587 review: the old machine's disk is the only copy of history its computer last reported as not on GitHub.
    Choosing the bot's own machine again saves the choice and deletes nothing."""
    shared = shared_for(cloud, "cpo")["runner_id"]
    computer = own_computer(cloud, "ops")
    old_machine = cloud.row("ops")["machine_id"]
    change_as(cloud, "ops", mode="cloud", placement="shared")
    assert placed(cloud)["ops"] == shared
    report_repo(cloud.api, computer, "ops", published=False)
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), computer["runner_id"]))
    change_as(cloud, "ops", mode="cloud", placement="own", size="large")
    assert cloud.row("ops")["size"] == "large" and placed(cloud)["ops"] == shared
    assert "delete" not in ticked(cloud, CM.SYNC) + ticked(cloud, CM.SYNC)
    assert cloud.hq.machines[old_machine]["state"] != "deleted" and not cloud.row("ops")["deleting"]


def test_a_revoked_own_machine_is_replaced_while_its_bots_return_from_a_burst_computer_is_pending(cloud):
    """#3587 review: a bot whose return from a burst computer is pending was never bound again, so its own machine
    with a revoked computer was neither deleted nor replaced."""
    shared = shared_for(cloud, "cpo")["runner_id"]
    computer = own_computer(cloud, "ops")
    change_as(cloud, "ops", mode="cloud", placement="shared")
    assert placed(cloud)["ops"] == shared
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), computer["runner_id"]))
        CM.save(c, "ops", placement="own")
        generation = c.execute("SELECT generation FROM assignments WHERE bot='ops'").fetchone()[0]
        c.execute(
            "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
            ("ops", shared, generation, shared, "settled"),
        )
    assert ticked(cloud, CM.SYNC) == ["create"] and cloud.hq.calls[-1][1] == "ops" and cloud.row("ops")["deleting"]
    assert ticked(cloud, 1) == ["delete"]


def test_a_burst_return_goes_to_the_replacement_when_its_base_computer_was_revoked(cloud):
    """#3587 review: with no shared machine, a burst guest returns to the computer it left (`base_runner`). When that
    was its own machine's computer, revoked since, the return goes to the machine that replaced it."""
    computer = own_computer(cloud, "ops")
    old = computer["runner_id"]
    burst = runner(cloud.api, label="Burst")
    with cloud.store.transaction() as c:
        assert not CM.row(c, CM.SHARED)
        generation = c.execute(
            "UPDATE assignments SET runner_id=?,generation=generation+1 WHERE bot='ops' RETURNING generation",
            (burst["runner_id"],),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
            ("ops", burst["runner_id"], generation, old, "settled"),
        )
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), old))
    assert ticked(cloud, CM.SYNC) == ["create"] and cloud.hq.calls[-1][1] == "ops"
    code = cloud.hq.calls[-1][3]
    assert ticked(cloud, 1) == ["delete"]
    fresh = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    cloud.tick(CM.SYNC)  # HQ's list puts the new machine on the bot's row
    cloud.tick(CM.SYNC)  # the next look returns the bot from the burst computer to it
    assert sorted(m["state"] for m in cloud.hq.machines.values()) == ["deleted", "starting"]  # one replacement
    assert placed(cloud)["ops"] == fresh["runner_id"]
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM burst_guests WHERE bot='ops'").fetchone()


def test_a_burst_return_never_goes_to_an_own_machine_being_deleted(cloud):
    """#3587 review: the own-machine fallback skips a machine with a pending deletion. The guest stays on the burst
    computer (its return still pending) rather than land on a computer HQ is about to remove."""
    from backend import compute_pool

    computer = own_computer(cloud, "ops")
    gone = runner(cloud.api, label="Gone")
    burst = runner(cloud.api, label="Burst")
    with cloud.store.transaction() as c:
        assert not CM.row(c, CM.SHARED)
        generation = c.execute(
            "UPDATE assignments SET runner_id=?,generation=generation+1 WHERE bot='ops' RETURNING generation",
            (burst["runner_id"],),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
            ("ops", burst["runner_id"], generation, gone["runner_id"], "settled"),
        )
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), gone["runner_id"]))
        CM.intend_delete(c, CM.row(c, "ops"), "manual")
        assert not compute_pool.return_guests(c, burst["runner_id"])
        assert c.execute("SELECT 1 FROM burst_guests WHERE bot='ops'").fetchone()
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == burst["runner_id"]
        c.execute("DELETE FROM cloud_machine_deletions")  # the same machine, not being deleted: the return lands
        assert compute_pool.return_guests(c, burst["runner_id"])
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == computer["runner_id"]


def guest_on_burst(c, burst, base):
    """Puts ops on computer `burst` as a settled guest whose home was `base`; returns `burst`."""
    generation = c.execute(
        "UPDATE assignments SET runner_id=?,generation=generation+1 WHERE bot='ops' RETURNING generation",
        (burst,),
    ).fetchone()[0]
    c.execute(
        "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
        ("ops", burst, generation, base, "settled"),
    )
    return burst


def test_a_burst_return_skips_a_shared_machine_whose_computer_is_gone(cloud):
    """#3587 review: a shared machine row whose computer is revoked is no home; the guest goes back to its own
    computer instead of staying on the burst computer."""
    from backend import compute_pool

    computer = own_computer(cloud, "ops")
    dead = runner(cloud.api, label="Dead shared")
    on = runner(cloud.api, label="Burst")["runner_id"]
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO cloud_machines(bot,mode,placement,machine_id,runner_id,state) VALUES(?,?,?,?,?,?)",
            (CM.SHARED, "cloud", "shared", "m-shared", dead["runner_id"], "running"),
        )
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), dead["runner_id"]))
        burst = guest_on_burst(c, on, computer["runner_id"])
        assert compute_pool.return_guests(c, burst)
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == computer["runner_id"]


def test_a_burst_return_never_goes_to_a_base_computer_being_deleted(cloud):
    """#3587 review: the computer the guest left is no home while its machine has a pending deletion (an HQ refusal
    can leave the intent with the computer still enrolled)."""
    from backend import compute_pool

    computer = own_computer(cloud, "ops")
    on = runner(cloud.api, label="Burst")["runner_id"]
    with cloud.store.transaction() as c:
        assert not CM.row(c, CM.SHARED)
        burst = guest_on_burst(c, on, computer["runner_id"])
        CM.intend_delete(c, CM.row(c, "ops"), "manual")
        assert not compute_pool.return_guests(c, burst)
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == burst


def ticked(cloud, seconds):
    """HQ's calls from this one tick (`cloud.tick` returns every call so far), heartbeats left out."""
    before = len(cloud.hq.actions())
    return [a for a in cloud.tick(seconds)[before:] if a != "heartbeat"]


def test_a_shared_machine_made_again_moves_its_open_checkouts_to_the_new_computer_and_closes_finished_ones(cloud):
    """Task #3448: on 18 Nov the shared machine came back on a fresh disk and 45 checkouts stayed on the retired
    computer. Now each open one is queued again on the new computer, restored from its task branch or wip/ copy."""
    from backend import worktrees as W

    old = shared_enrolled(cloud, "ops", "finance")
    last = {"checkout_state": "ready", "last_commit": "c" * 40, "pushed": "a" * 40, "ahead": 2, "backed_up": "c" * 40}
    links = {}
    with cloud.store.transaction() as c:
        for name, bot, status in (("ops", "ops", "open"), ("finance", "finance", "open"), ("done", "ops", "done")):
            tid = H.task_create(c, "human:ana", f"Work of {name}", "Details.", f"bot:{bot}", lint=False)["id"]
            if status == "done":
                H.task_done(c, "human:ana", tid, "Finished.", H.task(c, tid)["version"])
            links[name] = f"link-{name}"
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,repo,branch,computer_id,path,"
                "updated_at,detail) VALUES(?,?,'worktree',?,'Acme/product','present',?,?,'Acme/product',?,?,?,?,?)",
                (
                    links[name],
                    tid,
                    "worktree:" + links[name],
                    f"bot:{bot}",
                    H.now(),
                    f"tico/{tid[:8]}-work",
                    old,
                    f"tasks/{tid[:8]}/acme__product",
                    H.now(),
                    json.dumps({**last, "owner": f"bot:{bot}"}),
                ),
            )
    machine_id = cloud.row(CM.SHARED)["machine_id"]
    cloud.hq.machines[machine_id].update(state="failed", last_error="not_ready")
    assert cloud.tick(CM.SYNC) == ["create", "create"]
    new = post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})
    assert new["runner_id"] != old
    with cloud.store.read() as c:
        rows = {r["id"]: dict(r) for r in c.execute("SELECT * FROM task_links WHERE kind='worktree'")}
        for name in ("ops", "finance"):
            row, detail = rows[links[name]], json.loads(rows[links[name]]["detail"])
            assert (row["computer_id"], row["state"], detail["checkout_state"]) == (
                new["runner_id"],
                "pending",
                "queued",
            )
            assert detail["recovery"]["published_head"] == "a" * 40
            assert detail["retired_worktree"]["ahead"] == 2 and detail["retired_worktree"]["computer_id"] == old
            assert detail["retired_worktree"]["backed_up"] == "c" * 40 and "backed_up" not in detail
        # A finished task's checkout is closed, not restored; its last report stays as history.
        done = rows[links["done"]]
        detail = json.loads(done["detail"])
        assert done["state"] == "removed" and done["computer_id"] == old
        assert (detail["last_commit"], detail["ahead"], detail["removed_by"]) == ("c" * 40, 2, "replacement")
        assert "2 unpushed commits" in detail["release_reason"]
        # Nothing is left on the retired computer for Health to list.
        assert not [r for r in W.statuses(c, rows.values()) if r["state"] == "retired"]
    assert events(cloud, "cloud_machine.checkouts_moved")[0]["target"] == CM.SHARED
    moved = json.loads(events(cloud, "cloud_machine.checkouts_moved")[0]["detail"])
    assert (moved["moved"], moved["closed"]) == (2, 1)


def test_a_burst_return_never_goes_to_a_shared_computer_being_deleted(cloud):
    """#3767: removing the shared machine records its deletion before HQ answers, so a refusal can leave the intent
    with the shared computer still enrolled. A guest coming back from a burst computer then goes home to the computer
    it left, never to the shared computer about to be deleted."""
    from backend import compute_pool

    computer = own_computer(cloud, "ops")["runner_id"]
    shared = runner(cloud.api, label="Shared")["runner_id"]
    burst = runner(cloud.api, label="Burst")["runner_id"]
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO cloud_machines(bot,mode,placement,machine_id,runner_id,state) VALUES(?,?,?,?,?,?)",
            (CM.SHARED, "cloud", "shared", "m-shared", shared, "running"),
        )
        CM.intend_delete(c, CM.row(c, CM.SHARED), "manual")
        guest_on_burst(c, burst, computer)
        assert compute_pool.return_guests(c, burst)
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == computer


def test_a_burst_return_waits_when_the_computer_it_left_is_the_shared_one_being_deleted(cloud):
    """#3767: a guest that left the shared computer is not sent back to it while its deletion is pending; it waits
    on the burst computer."""
    from backend import compute_pool

    shared = shared_for(cloud, "ops")["runner_id"]
    burst = runner(cloud.api, label="Burst")["runner_id"]
    with cloud.store.transaction() as c:
        CM.intend_delete(c, CM.row(c, CM.SHARED), "manual")
        guest_on_burst(c, burst, shared)
        assert not compute_pool.return_guests(c, burst)
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == burst
        # HQ refused for good: the shared computer stays, so the waiting guest now returns to it.
        c.execute("DELETE FROM cloud_machine_deletions")
        assert compute_pool.return_guests(c, burst)
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == shared


def _resize_to_large_and_wake(cloud):
    """A stopped own machine at `default`, its size set to `large`, with work waiting: the next look starts it."""
    enrolled(cloud)
    cloud.manager.synced = None
    cloud.tick()
    stopped_when_idle(cloud)
    post(cloud.api, "bots/ops/cloud-machine", {"size": "large"})
    assert (cloud.row()["size"], cloud.row()["machine_size"]) == ("large", "default")
    work(cloud, text="Another thing")
    cloud.hq.calls.clear()


def _person_picks(cloud, size):
    with cloud.store.transaction() as c:
        CM.save(c, "ops", size=size)


def test_a_size_chosen_while_hq_starts_at_another_size_is_kept(cloud, monkeypatch):
    # HQ answers the start at the old size; a person chose another size while HQ answered. The start keeps the
    # machine's real size, but must not put its rollback (back to `default`, `large` refused) over the person's pick.
    _resize_to_large_and_wake(cloud)
    real = cloud.hq.start

    def start(machine_id, size=None, **options):
        _person_picks(cloud, "xlarge")
        return real(machine_id, None, **options)  # started at the size it had

    monkeypatch.setattr(cloud.hq, "start", start)
    assert cloud.tick(10) == ["start"]
    row = cloud.row()
    assert (row["size"], row["machine_size"], row["grow_refused_size"]) == ("xlarge", "default", None)


def test_a_size_chosen_while_hq_refuses_the_size_is_kept(cloud, monkeypatch):
    # HQ refuses the start's size; a person chose another size while HQ answered. The refusal must not put the
    # machine's old size back over the person's pick.
    _resize_to_large_and_wake(cloud)
    real = cloud.hq.start

    def start(machine_id, size=None, **options):
        _person_picks(cloud, "xlarge")
        raise CM.Refused("cpu_cap", 409)

    monkeypatch.setattr(cloud.hq, "start", start)
    assert real is not None
    cloud.tick(10)
    assert ("start", "m1", "large") not in cloud.hq.calls  # the wrapper took the call
    row = cloud.row()
    assert (row["size"], row["grow_refused_size"]) == ("xlarge", None)


def test_a_refusal_for_a_machine_replaced_while_hq_answered_changes_nothing(cloud, monkeypatch):
    # The machine was replaced (a new id) while HQ refused the old one's start: the refusal is about a machine the row
    # no longer holds, so the new machine's row is left as it is.
    _resize_to_large_and_wake(cloud)

    def start(machine_id, size=None, **options):
        with cloud.store.transaction() as c:
            CM.save(c, "ops", machine_id="m9")
        raise CM.Refused("cpu_cap", 409)

    monkeypatch.setattr(cloud.hq, "start", start)
    cloud.tick(10)
    row = cloud.row()
    assert (row["machine_id"], row["size"], row["problem"], row["grow_refused_size"]) == ("m9", "large", "", None)


def test_a_not_found_for_a_machine_replaced_while_hq_answered_leaves_the_new_one(cloud, monkeypatch):
    # HQ says it does not know the old machine; meanwhile the slot holds a new one. Only the old one is gone.
    _resize_to_large_and_wake(cloud)
    before = cloud.row()

    def start(machine_id, size=None, **options):
        with cloud.store.transaction() as c:
            CM.save(c, "ops", machine_id="m9")
        raise CM.Refused("not_found", 404)

    monkeypatch.setattr(cloud.hq, "start", start)
    cloud.tick(10)
    row = cloud.row()
    assert (row["machine_id"], row["runner_id"]) == ("m9", before["runner_id"])
    with cloud.store.read() as c:
        revoked = c.execute("SELECT revoked_at FROM runners WHERE id=?", (before["runner_id"],)).fetchone()[0]
    assert revoked is None


def test_a_heartbeat_for_a_machine_replaced_while_hq_answered_changes_nothing(cloud, monkeypatch):
    # The old machine's heartbeat answers after the slot took a new one in a retry: its lease and its "all well"
    # belong to the old machine, so the new one's retry state stays.
    enrolled(cloud)
    current = {**cloud.row()}

    def heartbeat(machine_id):
        with cloud.store.transaction() as c:
            CM.save(c, "ops", machine_id="m9", failures=2, next_try_at=cloud.at[0] + 60, heartbeat_at=None)
        return 300

    monkeypatch.setattr(cloud.hq, "heartbeat", heartbeat)
    cloud.manager.act(cloud.hq, current, "heartbeat", {}, cloud.at[0])
    row = cloud.row()
    assert (row["machine_id"], row["failures"], row["next_try_at"], row["heartbeat_at"]) == (
        "m9",
        2,
        cloud.at[0] + 60,
        None,
    )


def test_an_unanswered_delete_of_a_replaced_machine_marks_only_the_old_one(cloud, monkeypatch):
    # The delete's answer is unknown, so its retry is kept for the old machine; the slot, which holds a new
    # machine by then, is not marked with the old one's problem.
    enrolled(cloud)
    current = {**cloud.row()}

    def delete(machine_id):
        with cloud.store.transaction() as c:
            CM.save(c, "ops", machine_id="m9")
        raise CM.Refused("unreachable")

    monkeypatch.setattr(cloud.hq, "delete", delete)
    with cloud.store.transaction() as c:
        CM.intend_delete(c, current, "never_enrolled")
    cloud.manager.act(cloud.hq, current, "delete", {}, cloud.at[0], reserved=True)
    row = cloud.row()
    assert (row["machine_id"], row["problem"]) == ("m9", "")
    with cloud.store.read() as c:
        kept = c.execute("SELECT machine_id,failures FROM cloud_machine_deletions").fetchall()
    assert [tuple(r) for r in kept] == [(current["machine_id"], 1)]


def test_a_refused_create_leaves_a_machine_adopted_while_hq_answered(cloud, monkeypatch):
    # The create is refused, but the slot took a machine meanwhile: the refusal's problem and backoff are about the
    # create, not about the machine the slot now holds.
    adopt(cloud)
    work(cloud)

    def create(*args, **options):
        with cloud.store.transaction() as c:
            CM.save(c, "ops", machine_id="m9")
        raise CM.Refused("busy", 503)

    monkeypatch.setattr(cloud.hq, "create", create)
    cloud.tick()
    row = cloud.row()
    assert (row["machine_id"], row["problem"], row["failures"], row["next_try_at"]) == ("m9", "", 0, None)


def test_an_offline_restart_whose_computer_checks_in_during_the_start_stays_running(cloud, monkeypatch):
    # The start half of an offline restart: the computer checks in while HQ answers the start, which clears
    # "restarting". The start's answer must not put "restarting" back on a machine that is up.
    computer = silent_with_waiting_work(cloud)
    assert cloud.tick(CM.OFFLINE_RESTART_DELAY + 1) == ["stop"]
    assert cloud.row()["problem"] == CM.OFFLINE_RESTARTING
    real = cloud.hq.start

    def start(machine_id, size=None, **options):
        answer = real(machine_id, size, **options)
        reported(cloud, computer)  # the runner's heartbeat lands while HQ's answer is on its way
        assert cloud.row()["problem"] == ""
        return answer

    monkeypatch.setattr(cloud.hq, "start", start)
    assert cloud.tick(1) == ["stop", "start"]
    row = cloud.row()
    assert (row["problem"], row["problem_at"], row["state"]) == ("", None, "running")
    assert CM.machine_view(row)["restarting"] is False


def test_a_runners_machine_is_found_by_its_index_not_a_scan(tmp_path):
    """Each claim and check-in looks up the runner's cloud machine (claim_status, held, checked_in): a scan of every bot's
    row per call was millions a day on a large company."""
    c = H.connect(tmp_path / "hub.sqlite")
    try:
        for sql in (
            "SELECT bot FROM cloud_machines WHERE runner_id=?",
            "SELECT 1 FROM cloud_machines WHERE runner_id=? AND next_try_at IS NOT NULL",
        ):
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("runner-1",))]
            assert any("USING INDEX cloud_machines_runner" in p for p in plan), plan
    finally:
        c.close()


def test_claim_status_finds_a_pending_deletion_by_index_lookups_only(tmp_path):
    """Each claim asks whether a deletion waits on the runner's machine: the LEFT JOIN with an OR scanned every deletion
    and built a temporary index on cloud_machines(machine_id) per claim (TIDY, Dec 1). Both ways a deletion names the
    runner still hold the claim."""
    c = H.connect(tmp_path / "hub.sqlite")
    try:
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + CM.CLAIM_DELETION_SQL, ("runner-1", "runner-1"))]
        assert not [p for p in plan if p.startswith("SCAN") or "AUTOMATIC" in p], plan
        c.execute("INSERT INTO cloud_machines(bot,machine_id,runner_id,state) VALUES('a','m-a','runner-a','running')")
        c.execute("INSERT INTO cloud_machines(bot,machine_id,runner_id,state) VALUES('b','m-b','runner-b','running')")
        c.execute("INSERT INTO cloud_machines(bot,machine_id,runner_id,state) VALUES('d','m-d','runner-d','running')")
        # A deletion naming its runner (the machine row has moved on), and one found through the runner's machine.
        c.execute("INSERT INTO cloud_machine_deletions(machine_id,bot,runner_id) VALUES('m-gone','a','runner-a')")
        c.execute("INSERT INTO cloud_machine_deletions(machine_id,bot,runner_id) VALUES('m-b','b',NULL)")
        stopping = "This cloud machine is stopping. Its bots' work waits for it to start again."
        assert CM.claim_status(c, "runner-a")[0] == stopping
        assert CM.claim_status(c, "runner-b")[0] == stopping
        assert CM.claim_status(c, "runner-d")[0] == ""
        assert CM.claim_status(c, "runner-none")[0] == ""
    finally:
        c.close()


def test_a_manager_failure_is_logged_as_cloud_machines(caplog):
    # The record itself, not `CM.log`'s name: a manager that built its own logger would log as cloud_machines_manager.
    class Store:
        def transaction(self):
            raise RuntimeError("the database is gone")

    assert CM.Manager is cloud_machines_manager.Manager
    manager = CM.Manager(Store(), SimpleNamespace(demo=False, rehearsal=False), None)
    with caplog.at_level("ERROR"):
        manager.failed("builder", RuntimeError("a look failed"))
    assert [(record.name, record.args) for record in caplog.records] == [("backend.cloud_machines", ("builder",))]


def test_a_patch_of_cloud_machines_problems_reaches_the_problem_words(monkeypatch):
    # PROBLEMS stays in cloud_machines.py (it names OFFLINE_RESTARTING at load); the views read it there.
    assert CM.problem_words is cloud_machines_views.problem_words
    assert CM.problem_words("stuck") == CM.PROBLEMS["stuck"]
    monkeypatch.setattr(CM, "PROBLEMS", {"stuck": "patched"})
    assert CM.problem_words("stuck") == "patched"


def test_a_patch_of_an_import_on_cloud_machines_reaches_the_manager(monkeypatch):
    # burst_state reads compute_pool through cloud_machines, as it did when it was cloud_machines' own.
    current = {"start_asked_at": None, "create_asked_at": None, "drain_started_at": None}
    running = {"state": "running", "pending": None}
    monkeypatch.setattr(CM, "compute_pool", SimpleNamespace(autoscale=lambda c: False))
    assert CM.Manager.burst_state(None, current, running, 50, {}) == {"drain_started_at": 50}
    monkeypatch.setattr(CM, "compute_pool", SimpleNamespace(autoscale=lambda c: True))
    assert CM.Manager.burst_state(None, current, running, 50, {}) == {}
    stopping = {"state": "running", "pending": "stop"}
    assert CM.Manager.burst_state(None, current, stopping, 50, {}) == {"state": "stopping"}


def test_a_patch_of_cloud_machines_now_reaches_the_health(monkeypatch):
    # health asks for deletions older than DELETION_WARN by cloud_machines' clock; off a cloud company with none, it
    # says nothing.
    asked = []

    def execute(sql, args=()):
        asked.append(args)
        return SimpleNamespace(fetchall=lambda: [])

    assert CM.health is cloud_machines_views.health
    monkeypatch.setattr(CM, "now", lambda: 1_000_000.0)
    monkeypatch.setattr(CM, "offered", lambda c, settings=None: None)
    assert CM.health(SimpleNamespace(execute=execute), skip=frozenset({"r-2", "r-1"})) is None
    assert asked == [(1_000_000.0 - CM.DELETION_WARN, '["r-1", "r-2"]')]


@pytest.mark.parametrize(
    ("unplaced", "drain", "calls"),
    [
        (True, None, ["unplaced", "bind", "row"]),  # unplaced: bound at once, the row not read first
        (False, {"move_drain": 1}, ["unplaced", "row", "bind", "row"]),  # a drain for a move is bound again
        (False, None, ["unplaced", "row", "row"]),
    ],
)
def test_a_bot_row_is_read_for_its_move_drain_only_when_unplaced_says_no(monkeypatch, unplaced, drain, calls):
    # step's look at a bot's own row: unplaced() reads the machine itself, so the row is read again only as the
    # fallback. The last read ends the look (no row).
    seen = []
    reads = iter([None] if unplaced else [drain, None])
    monkeypatch.setattr(CM, "burst_key", lambda key: False)
    monkeypatch.setattr(CM, "unplaced", lambda c, key: seen.append("unplaced") or unplaced)
    monkeypatch.setattr(CM, "bind", lambda c, execution, key: seen.append("bind"))
    monkeypatch.setattr(CM, "row", lambda c, key: seen.append("row") or next(reads))

    class Store:
        def read(self):
            return contextlib.nullcontext(None)

        transaction = read

    manager = CM.Manager(Store(), SimpleNamespace(demo=False, rehearsal=False), None)
    assert manager.step(None, "builder", 100.0) is None
    assert seen == calls


def test_health_names_a_deletion_left_over_24_hours(monkeypatch):
    # A views-only change selects this file, not test_cloud_machines.py: the overdue-deletion summary runs here too.
    old = [
        {"machine_id": "m-1", "bot": CM.SHARED, "slug": None, "total": 2},
        {"machine_id": "m-2", "bot": "b-1", "slug": "ada", "total": 2},
    ]

    class Rows(list):
        def fetchall(self):
            return list(self)

    def execute(sql, args=()):
        return Rows(old if "cloud_machine_deletions" in sql else [])

    monkeypatch.setattr(CM, "offered", lambda c, settings=None: None)
    monkeypatch.setattr(CM, "homes", lambda c: {})
    monkeypatch.setattr(CM, "rows", lambda c: {})
    found = CM.health(SimpleNamespace(execute=execute))
    assert found is not None and found["status"] == "warn"
    assert re.findall(r"\bm-\d\b", found["summary"]) == ["m-1", "m-2"]
    assert found["summary"].startswith("2 ")
