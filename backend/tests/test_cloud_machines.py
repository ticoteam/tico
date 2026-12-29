"""Cloud machines (backend/cloud_machines.py): on a Tico Cloud company a bot with no computer runs on a cloud machine,
the company's shared one or, for a developer or the Video Owner, its own. A machine is made on first work with a
one-time enrollment code and bound to the bots set to run there only; it is started for work, kept with a heartbeat,
paused (stopped) after its Pause after minutes idle (30 unless a person sets another) unless Always on (the shared one
once every member is idle), never started out of credit, and retried with backoff when HQ refuses. A size change applies at the next start. A stopped
machine whose computer is behind this server's release is started once to update, then stops as usual. Off cloud
nothing changes. Replacing and deleting a machine is in test_cloud_machines_replace.py, and the shared machine and
what runs on it in test_cloud_machines_shared.py. HQ is a fake client and the clock is a fake one."""

import json
import re
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from backend import cloud_access, cloud_machines as CM, placement
from backend.cloud_machine_health import file_card as file_health_card
from backend.cloud_machines_manager import HqCalls
from backend.store import H, Problem
from backend.tests.app_snapshots import restore_new
from backend.tests.helpers.api import assign, get, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.cloud_access import signals
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import add, on
from backend.tests.helpers.cloud_machines import (
    FakeHQ,
    SIZES,
    adopt,
    cloud,
    cloud_store,
    employee,
    enroll_made,
    enrolled,
    events,
    facts,
    idle,
    machine_row,
    pausing,
    shared_enrolled,
    stopped_when_idle,
    work,
    stamp,
    placed,
    reported,
    draining,
)


def test_a_comanager_can_choose_a_first_cloud_placement_with_the_owners_default_pool(cloud):
    setup(cloud.api)
    add(cloud.api)  # the owner's first plan starts Ops on the owner's pool (backend/first_payer.py)
    with cloud.api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET bot_owners=? WHERE bot='ops'", (json.dumps(["cara"]),))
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
    assert not CM.restart_ready({**current, "state": "stopping"}, waiting, 1900)
    assert not CM.restart_ready({**current, "state": "stopped"}, waiting, 1900)
    assert not CM.restart_ready({**current, "placement": "shared"}, waiting, 1900)
    assert not CM.restart_ready({**current, "size": "large", "machine_size": "small"}, waiting, 1900)
    assert not CM.restart_ready({**current, "stop_until": 1901}, waiting, 1900)


def test_an_offline_restart_never_loops():
    current = machine_row(state="running", active_at=0, heartbeat_at=0)
    gap = CM.OFFLINE_RESTART_GAP
    # Restarted at 1000 and never heard from since: no second restart, however long the work waits.
    never_back = facts(want="job:a", want_at=0, last_seen=900, restarted_at=1000)
    assert not CM.restart_ready(current, never_back, 1000 + 10 * gap)
    # Back at 1100, silent again without a turn started there: another restart would bring back no more.
    never_ran = facts(want="job:a", want_at=0, last_seen=1100, restarted_at=1000)
    assert not CM.restart_ready(current, never_ran, 1000 + 10 * gap)
    assert CM.decide(current, never_ran, 1000 + 10 * gap, 20 * gap) == ("heartbeat", None)
    assert CM.decide({**current, "heartbeat_at": 1000 + 10 * gap}, never_ran, 1000 + 10 * gap, 20 * gap) == (
        None,
        CM.WEDGED,
    )
    # A turn started there since: not again within the gap, once after it.
    flapping = facts(want="job:a", want_at=0, last_seen=1100, restarted_at=1000, ran_since=True)
    assert not CM.restart_ready(current, flapping, 1000 + gap - 1)
    assert CM.restart_ready(current, flapping, 1000 + gap)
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
    assert get(api, "cloud-machines") == {
        "offered": False,
        "sizes": [],
        "caps": {},
        "shared": None,
        "cluster": None,
        "hybrid": {"mode": "standalone", "reason": "", "billing_url": None, "linked": False},
    }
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
        others = placement.candidates(c, "cpo")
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


def test_live_runner_contact_preserves_a_cloud_machines_stop_state(cloud):
    computer = enrolled(cloud)
    for state in ("stopping", "stopped"):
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


class SlowHQ:
    """Holds HQ's answer to each call named in `held` (("list",), ("heartbeat", "m1")), once, until `release`."""

    def __init__(self, cloud, monkeypatch, *held):
        self.held, self.asked, self.open = set(held), [], threading.Event()
        self.cloud = cloud
        for action in ("list", "heartbeat", "stop"):
            monkeypatch.setattr(cloud.hq, action, self.slow(action, getattr(cloud.hq, action)))
        # A look goes on without an answer this late: a real HQ_PATIENCE, only shorter.
        monkeypatch.setattr(CM, "HQ_PATIENCE", 0.2)

    def slow(self, action, answer):
        def ask(*args):
            found = answer(*args)
            if (action, *args) in self.held:
                self.held.remove((action, *args))
                self.asked.append((action, *args))
                assert self.open.wait(30)
            return found

        return ask

    def release(self):
        self.open.set()
        assert self.cloud.manager.calls.settle(30)


def two_machines(cloud):
    """ops and finance each on an own machine that runs, with nothing to wait for but its next renewal."""
    for bot in ("ops", "finance"):
        enrolled(cloud, bot)
    with cloud.store.transaction() as c:
        c.execute("UPDATE cloud_machines SET state='running',pause_minutes=1440 WHERE bot IN ('ops','finance')")
    for machine in cloud.hq.machines.values():
        machine["state"] = "running"
    cloud.tick(CM.SYNC)
    cloud.hq.calls.clear()
    return cloud.row("ops")["machine_id"], cloud.row("finance")["machine_id"]


def test_slow_hq_sync_or_step_does_not_block_sibling_heartbeat(cloud, monkeypatch):
    slow, sibling = two_machines(cloud)
    hq = SlowHQ(cloud, monkeypatch, ("list",), ("heartbeat", slow))
    renewed = []
    for _ in range(3):  # HQ holds its list and one machine's renewal across three renewals of the other
        cloud.tick(CM.HEARTBEAT)
        out = cloud.manager.calls
        assert out.busy({"list"}) and out.busy({slow})  # HQ has answered neither, and the look is over
        cloud.at[0] += 15  # an HQ call's whole WAIT goes by
        with cloud.store.transaction():
            pass  # both calls are still out, and neither holds the write lock
        renewed.append(cloud.row("finance")["heartbeat_at"])
        assert renewed[-1] == cloud.at[0] - 15  # on the clock as HQ was asked, whatever the list took
    assert len(set(renewed)) == 3
    assert sorted(hq.asked) == [("heartbeat", slow), ("list",)]
    calls = [call for call in cloud.hq.calls if call[0] in ("list", "heartbeat")]
    assert calls.count(("list",)) == calls.count(("heartbeat", slow)) == 1  # never a second call for either
    assert calls.count(("heartbeat", sibling)) == 3
    hq.release()
    cloud.tick(CM.HEARTBEAT)
    assert cloud.row("ops")["heartbeat_at"] == cloud.at[0] and cloud.manager.synced == cloud.at[0]


def test_a_list_hq_read_before_a_stop_does_not_undo_it(cloud, monkeypatch):
    """The list says the machine runs; it was stopped while the list was on its way."""
    stopped, _ = two_machines(cloud)
    hq = SlowHQ(cloud, monkeypatch, ("list",))
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled'")
        CM.save(c, "ops", pause_minutes=5)
    cloud.tick(CM.SYNC + 600)
    assert hq.asked == [("list",)] and ("stop", stopped) in cloud.hq.calls
    assert cloud.row("ops")["state"] == "stopped"
    hq.release()
    assert cloud.row("ops")["state"] == "stopped"
    cloud.tick(CM.SYNC)  # the next list is newer than the stop, and is taken
    assert cloud.row("ops")["state"] == "stopped" and cloud.row("finance")["state"] == "running"


def test_slow_calls_leave_places_for_renewals_and_stops_and_no_machine_has_two():
    calls, go = HqCalls(), threading.Event()
    for n in range(CM.HQ_SLOW_CALLS):
        assert calls.start({f"made{n}"}, lambda: go.wait(30))
    assert calls.start({"one more"}, go.wait) is None  # creates, starts, deletions and the list wait here
    for n in range(CM.HQ_CALLS - CM.HQ_SLOW_CALLS):
        assert calls.start({f"on{n}", f"m{n}"}, lambda: go.wait(30), keeps=True)
    assert calls.start({"on"}, go.wait, keeps=True) is None and calls.busy({"m0"}) and not calls.busy({"on"})
    go.set()
    assert calls.settle(30) and calls.start({"on0"}, lambda: go.wait(30), keeps=True)
    assert calls.settle(30)


def test_a_call_whose_thread_cannot_start_keeps_no_place(monkeypatch):
    calls = HqCalls()

    def refuse(thread):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", refuse)
        with pytest.raises(RuntimeError):
            calls.start({"list"}, lambda: None)
    assert not calls.busy({"list"}) and calls.start({"list"}, lambda: None)
    assert calls.settle(30)


def test_an_hq_answer_after_the_store_closed_writes_nothing_and_ends_quietly(cloud, monkeypatch, caplog):
    slow, _ = two_machines(cloud)
    cloud.hq.machines[slow]["cost_month_usd"] = 41.0
    hq = SlowHQ(cloud, monkeypatch, ("list",), ("heartbeat", slow))
    cloud.tick(CM.SYNC)
    assert sorted(hq.asked) == [("heartbeat", slow), ("list",)]
    before = cloud.row("ops")
    cloud.store.close()
    caplog.clear()
    hq.release()
    assert cloud.row("ops") == before and before["cost_month_usd"] != 41.0  # read by a later run of the store
    assert [r.getMessage() for r in caplog.records if r.name == CM.log.name] == []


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


def test_a_refused_list_leaves_one_event_per_change_and_cloud_being_off_leaves_none(cloud_store):
    def events():
        with cloud_store.store.read() as c:
            return [json.loads(r["detail"]) for r in c.execute("SELECT detail FROM events WHERE action=?", (kind,))]

    kind = "cloud_machine.list_refused"
    cloud_store.hq.list = lambda: (_ for _ in ()).throw(CM.Refused("boat_error", 502))
    for _ in range(2):
        cloud_store.manager.sync(cloud_store.hq, cloud_store.at[0])
    assert events() == [{"code": "boat_error", "status": 502}]
    cloud_store.hq.list = lambda: (_ for _ in ()).throw(CM.Refused("not_configured", 503))
    cloud_store.manager.sync(cloud_store.hq, cloud_store.at[0])
    assert len(events()) == 1


def test_a_list_takes_the_writer_only_for_what_it_changes(cloud, monkeypatch):
    enrolled(cloud)
    adopt(cloud, "finance")
    with cloud.store.transaction() as c:  # one that failed, listed so for good
        CM.save(c, "finance", machine_id="m-finance", state="starting", size="large")
    cloud.hq.machines["m-finance"] = {**cloud.hq.machines["m1"], "id": "m-finance", "key": "finance", "state": "failed"}
    writes, real = [], cloud.store.transaction
    monkeypatch.setattr(cloud.store, "transaction", lambda *a, **k: writes.append(1) or real(*a, **k))

    def sync():
        """How many writes HQ's list took, a minute on."""
        writes.clear()
        cloud.at[0] += 60
        listed = cloud.manager.sync(cloud.hq, cloud.at[0])
        assert cloud.manager.inventory["ops"]["id"] == "m1" and cloud.manager.inventory_at == cloud.at[0]
        assert listed["machines"]
        return len(writes)

    def changed(**fields):
        with real() as c:
            CM.save(c, "ops", **fields)

    assert sync() == 1 and cloud.row("finance")["enroll_fails"] == 1
    assert sync() == 0 and sync() == 0
    for told in ({"state": "stopped"}, {"cost_month_usd": 1.5}, {"last_error": "boat_error"}, {"starts_month": 9}):
        cloud.hq.machines["m1"].update(told)
        assert sync() == 1
        assert {k: cloud.row()[k] for k in told} == told
        assert sync() == 0
    changed(create_asked_at=cloud.at[0])
    assert sync() == 1 and cloud.row()["create_asked_at"] is None
    changed(problem="hq:boat_error", problem_at=H.now(), failures=0)
    assert sync() == 1 and cloud.row()["problem"] == ""
    cloud.hq.caps = {"machines": 11}
    assert sync() == 1
    with cloud.store.read() as c:
        assert CM.listed_caps(c) == {"machines": 11}
    assert sync() == 0
    offered = []
    monkeypatch.setattr(cloud.manager, "on_offered", lambda c: offered.append(len(writes)))
    with real() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (CM.SIZES_KEY,))
    assert sync() == 1 and offered == [1], "placed once, in the write"
    with real() as c:
        CM.intend_delete(c, CM.row(c, "ops"))
        c.execute("UPDATE cloud_machine_deletions SET next_try_at=?", (cloud.at[0] + 9999,))
    cloud.hq.machines["m1"]["pending"] = "delete"
    assert sync() == 0
    cloud.hq.machines["m1"].update(state="deleted", pending=None)
    assert sync() == 1 and cloud.row()["state"] == "deleted"
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM cloud_machine_deletions").fetchone()
    assert sync() == 0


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


def test_a_listed_temporary_failure_backs_off_without_extending_on_each_list(cloud):
    adopt(cloud)
    work(cloud)
    assert cloud.tick() == ["create"]
    machine_id = cloud.row()["machine_id"]
    code = "version_conflict"
    cloud.hq.machines[machine_id].update(state="failed", last_error=code)
    expected_count = 0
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


@pytest.mark.parametrize("enroll", [False, True])
def test_setup_held_work_does_not_wake_a_dedicated_machine(cloud, enroll):
    if enroll:
        enrolled(cloud)
        stopped_when_idle(cloud)
    else:
        adopt(cloud)
    work(cloud)
    with cloud.store.transaction() as c:
        # Simulate work queued before the bot was moved back to onboarding.
        c.execute("UPDATE bot_config SET onboarding_state='needs_setup' WHERE bot='ops'")
        c.execute(
            "UPDATE messages SET sender_id='keeper' WHERE id IN (SELECT message_id FROM jobs WHERE state='queued')"
        )
    for _ in range(3):
        assert not cloud.tick(600)
    # A person's chat is allowed during onboarding and can still start the machine.
    work(cloud, text="Can you tell me what setup you need?")
    assert cloud.tick()[-1] == ("start" if enroll else "create")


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
    """Agent Ops, set to run on the company's own computer: its cards ask for no shared Base."""
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('botops','botops','Agent Ops','active')")
        c.execute("INSERT INTO cloud_machines(bot,mode) VALUES('botops','computer')")


def machine_cards(cloud):
    with cloud.store.read() as c:
        return [
            {**dict(r), "body": H.task_words(c, r["id"])}  # what Tico gave Agent Ops: its instructions
            for r in c.execute("SELECT id,title,owner_id,status FROM tasks WHERE title LIKE 'Check %cloud machine'")
        ]


def test_a_replacement_machine_has_a_restart_of_its_own(cloud, monkeypatch):
    with_agent_ops(cloud)
    monkeypatch.setattr(H, "now", lambda: CM.stamp(cloud.at[0]))
    computer = silent_with_waiting_work(cloud)
    with cloud.store.transaction() as c:
        CM.save(c, "ops", pause_minutes=1440)  # neither machine pauses for being idle
    assert cloud.tick(CM.OFFLINE_RESTART_DELAY + 1) == ["stop"]
    cloud.tick(1)
    cloud.at[0] += 1
    reported(cloud, computer)
    cloud.hq.machines["m1"]["state"] = "running"
    for _ in range(3):  # silent again with no turn started: m1's one restart is spent
        cloud.tick(CM.OFFLINE_RESTART_DELAY)
        cloud.tick()  # the look before renewed it, and this one has nothing to send
    assert cloud.row()["problem"] == CM.WEDGED and cloud.hq.actions().count("stop") == 1
    (card,) = machine_cards(cloud)
    assert "stopped checking in again" in card["body"] and "memory or load" not in card["body"]

    replaced = cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers())
    assert replaced.status_code == 200, replaced.text
    reported(cloud, enroll_made(cloud, "ops"))
    cloud.hq.machines["m2"]["state"] = "running"
    cloud.hq.calls.clear()
    for _ in range(3):  # m2 goes silent too, with the work still waiting
        cloud.tick(CM.OFFLINE_RESTART_DELAY)
    assert cloud.row()["machine_id"] == "m2" and ("stop", "m2") in cloud.hq.calls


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


@pytest.mark.parametrize(("code", "status"), [("unreachable", 0), ("busy", 409)])
def test_a_restart_whose_stop_did_not_happen_is_not_one(cloud, code, status):
    """HQ refuses the stop, or never answers and still runs the machine: it stops saying Restarting and is tried again,
    with none of its once-until-a-turn-starts spent."""
    silent_with_waiting_work(cloud)
    cloud.hq.fail["stop"] = [CM.Refused(code, status)]
    assert cloud.tick(CM.OFFLINE_RESTART_DELAY + 1) == ["stop"]
    unanswered = code == "unreachable"
    assert cloud.row()["problem"] == (CM.OFFLINE_RESTARTING if unanswered else "")
    with cloud.store.read() as c:
        assert bool(CM.held(c, cloud.row()["runner_id"])) == unanswered  # it may be stopping: no claim meanwhile
    cloud.hq.calls.clear()
    assert cloud.tick(CM.STOP_HOLD + CM.BACKOFF) == ["stop"]
    assert cloud.row()["problem"] == CM.OFFLINE_RESTARTING and cloud.row()["state"] == "stopped"
    assert cloud.tick(1) == ["stop", "start"]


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
    with cloud.store.transaction() as c:  # and a turn has started there since the restart
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,finished_at) "
            "VALUES('ran','ops',?,'completed',?,?,?)",
            (computer["runner_id"], *[stamp(cloud)] * 3),
        )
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
    assert "providers" not in listed  # an older HQ: nothing here offers another provider
    hq.create("ops", "small", "code", "https://hub.acme.example", provider="agent37", runtime="gvisor")
    assert (seen[-1][2]["provider"], seen[-1][2]["runtime"]) == ("agent37", "gvisor")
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


# ----------------------------------------------------------------------------- waking a computer behind the server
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


def test_a_stopped_machine_is_not_woken_for_a_release_its_computer_is_not_behind(cloud, monkeypatch):
    """The same release, a newer one, a dev or blank one, a development server, and a computer pinned or blocked
    short of this release: none is behind, so nothing wakes."""
    computer = enrolled(cloud)
    cases = [
        ("0.5.21", "0.5.21", None),
        ("0.5.21", "0.5.22", None),
        ("0.5.21", "dev", None),
        ("0.5.21", "", None),
        ("", "0.5.20", None),
        ("0.5.21", "0.5.20", "pinned"),
        ("0.5.21", "0.5.20", "blocked"),
    ]
    for server, release, update in cases:
        monkeypatch.setenv("TICO_VERSION", server)
        reported(cloud, computer, release, update=update)
        with cloud.store.read() as c:
            assert not CM.runner_behind(c, computer["runner_id"]), (server, release, update)
    stopped_when_idle(cloud)
    assert cloud.tick(600) == [] and cloud.row()["state"] == "stopped" and cloud.row()["problem"] == ""


def test_a_blocked_update_wakes_nothing_for_its_release_but_once_for_a_newer_one(cloud, monkeypatch):
    """A block (say, changed files in the checkout) can clear by itself; the release after it gets its one wake."""
    monkeypatch.setenv("TICO_VERSION", "0.5.23")
    computer = enrolled(cloud)
    reported(cloud, computer, "0.5.21", update="blocked", target="0.5.23")
    stopped_when_idle(cloud)
    assert cloud.tick(600) == [] and cloud.row()["state"] == "stopped" and cloud.row()["problem"] == ""
    monkeypatch.setenv("TICO_VERSION", "0.5.30")
    assert cloud.tick(10) == ["start"] and cloud.row()["wake_key"] == "update:0.5.30"


def test_an_update_that_failed_for_this_release_wakes_nothing_until_a_newer_one(cloud, monkeypatch):
    """Its runner waits hours before it tries the same release again: a wake now would spend this release's one. A
    rolled-back update reads the same as a failed one."""
    update = "rolled_back"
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


def test_a_runners_machine_is_found_by_its_index_not_a_scan(tmp_path, api_database):
    """Each claim and check-in looks up the runner's cloud machine (claim_status, held, checked_in): a scan of every bot's
    row per call was millions a day on a large company."""
    if api_database is not None:  # the worker's migrated schema, not a migration of its own
        restore_new(api_database, tmp_path / "hub.sqlite")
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


def test_claim_status_finds_a_pending_deletion_by_index_lookups_only(tmp_path, api_database):
    """Each claim asks whether a deletion waits on the runner's machine: the LEFT JOIN with an OR scanned every deletion
    and built a temporary index on cloud_machines(machine_id) per claim (TIDY, Dec 1). Both ways a deletion names the
    runner still hold the claim."""
    if api_database is not None:  # the worker's migrated schema, not a migration of its own
        restore_new(api_database, tmp_path / "hub.sqlite")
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


def test_facts_queries_pin_runner_indexes_even_after_analyze(tmp_path, api_database):
    """ANALYZE on many attempts per runner must not flip facts() onto attempts_bot_* indexes."""
    if api_database is not None:
        restore_new(api_database, tmp_path / "hub.sqlite")
    c = H.connect(tmp_path / "hub.sqlite")
    try:
        now = H.now()
        c.execute("INSERT OR IGNORE INTO humans(id,name,email) VALUES('ana','Ana','ana@acme.example')")
        for rid in ("runner-1", "runner-2"):
            c.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES(?,?,'ana',?,?)",
                (rid, rid, "hash-" + rid, now),
            )
        # Seed skewed multi-bot, multi-runner rows so ANALYZE has realistic cardinality stats.
        rows = []
        for i in range(60):
            rid = "runner-1" if i % 2 == 0 else "runner-2"
            bot = f"bot-{i % 4}"
            finished = H.shift(now, seconds=-i * 10) if i >= 4 else None
            state = "running" if finished is None else "completed"
            rows.append(
                (
                    f"att-{i}",
                    bot,
                    rid,
                    state,
                    H.shift(now, seconds=-i * 10 - 5),
                    H.shift(now, seconds=-i * 10 - 2),
                    finished,
                )
            )
        c.executemany(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,finished_at) VALUES(?,?,?,?,?,?,?)",
            rows,
        )
        c.execute(
            "INSERT INTO watcher_runs(bot,name,runner_id,started_at,finished_at,exit_code,every) "
            "VALUES('bot-0','w1','runner-1',?,?,0,60)",
            (now, now),
        )
        c.commit()
        bots_json = json.dumps(["bot-0", "bot-1", "bot-2"])

        def check_plans():
            turns_plan = " | ".join(
                r[3] for r in c.execute("EXPLAIN QUERY PLAN " + CM.FACTS_TURNS_SQL, ("runner-1", bots_json))
            )
            fin_plan = " | ".join(
                r[3] for r in c.execute("EXPLAIN QUERY PLAN " + CM.FACTS_LATEST_FINISHED_SQL, ("runner-1", bots_json))
            )
            open_plan = " | ".join(
                r[3] for r in c.execute("EXPLAIN QUERY PLAN " + CM.FACTS_LATEST_OPEN_SQL, ("runner-1", bots_json))
            )
            watcher_plan = " | ".join(
                r[3] for r in c.execute("EXPLAIN QUERY PLAN " + CM.FACTS_WATCHER_SQL, ("runner-1", bots_json))
            )
            assert "attempts_runner_state" in turns_plan and "attempts_bot" not in turns_plan, turns_plan
            assert "attempts_runner_finished" in fin_plan and "attempts_bot" not in fin_plan, fin_plan
            assert "attempts_runner_finished" in open_plan and "attempts_bot" not in open_plan, open_plan
            assert "SCAN watcher_runs" not in watcher_plan, watcher_plan

        check_plans()
        c.execute("ANALYZE")
        c.commit()
        check_plans()
    finally:
        c.close()


def test_facts_activity_and_turns_parity_across_multiple_bots_and_runners(cloud):
    """Per-machine batched facts() matches per-bot semantics for finished, unfinished, watcher, and other-runner rows."""
    store = cloud.api.app.state.store
    settings = store.settings
    rid = shared_enrolled(cloud, "ops")
    now = H.now()
    t_old = H.shift(now, seconds=-500)
    t_finished = H.shift(now, seconds=-200)
    t_open_started = H.shift(now, seconds=-100)
    t_open_created = H.shift(now, seconds=-300)
    t_watcher = H.shift(now, seconds=-50)
    t_other_runner = H.shift(now, seconds=-10)

    with store.transaction() as c:
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('runner-other','Other','ana','h-other',?)",
            (now,),
        )
        for slug in ("bot-a", "bot-b", "bot-c"):
            c.execute(
                "INSERT OR IGNORE INTO bots(id,slug,display_name,state,created_at) VALUES(?,?,?,'active',?)",
                (slug, slug, slug, now),
            )
            c.execute("INSERT OR IGNORE INTO bot_config(bot,owner_id) VALUES(?,'ana')", (slug,))
            c.execute(
                "INSERT OR REPLACE INTO cloud_machines(bot,mode,placement,state) VALUES(?,'cloud','shared','none')",
                (slug,),
            )
            c.execute(
                "INSERT OR REPLACE INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'human:ana')",
                (slug, rid, now),
            )

        # Other runner has a newer running turn and newer finished attempt: must be ignored for `rid`.
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,finished_at) "
            "VALUES('att-other','bot-a','runner-other','running',?,?,NULL)",
            (t_other_runner, t_other_runner),
        )
        # Finished attempt on rid for bot-a.
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,finished_at) "
            "VALUES('att-fin','bot-a',?,'completed',?,?,?)",
            (rid, t_old, t_old, t_finished),
        )
        current = CM.row(c, CM.SHARED)

    with store.read_transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)
        try:
            f1 = CM.facts(c, settings, current, time.time())
        finally:
            c.set_trace_callback(None)
    assert f1["turns"] is False
    assert f1["activity"] == pytest.approx(CM.epoch(t_finished))
    # Bounded per-machine queries regardless of bot count (3+ bots -> 1 query each on attempts/watcher_runs).
    assert len([q for q in seen if "FROM attempts" in q]) == 3, seen
    assert len([q for q in seen if "SELECT max(finished_at) FROM watcher_runs" in q]) == 1, seen

    # Add an unfinished attempt (finished_at IS NULL) with started_at newer than t_finished, and a leased turn.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,finished_at) "
            "VALUES('att-open','bot-b',?,'leased',?,?,NULL)",
            (rid, t_open_created, t_open_started),
        )
    with store.read_transaction() as c:
        f2 = CM.facts(c, settings, current, time.time())
    assert f2["turns"] is True
    assert f2["activity"] == pytest.approx(CM.epoch(t_open_started))

    # Add an even newer watcher_runs row on rid for bot-c.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO watcher_runs(bot,name,runner_id,started_at,finished_at,exit_code,every) "
            "VALUES('bot-c','w1',?,?,?,0,60)",
            (rid, t_watcher, t_watcher),
        )
    with store.read_transaction() as c:
        f3 = CM.facts(c, settings, current, time.time())
    assert f3["turns"] is True
    assert f3["activity"] == pytest.approx(CM.epoch(t_watcher))

    # Unfinished attempt with started_at IS NULL falls back to created_at.
    t_created_newest = H.shift(now, seconds=-5)
    with store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,finished_at) "
            "VALUES('att-created-only','bot-c',?,'failed',?,NULL,NULL)",
            (rid, t_created_newest),
        )
    with store.read_transaction() as c:
        f4 = CM.facts(c, settings, current, time.time())
    assert f4["activity"] == pytest.approx(CM.epoch(t_created_newest))


def test_manager_tick_uses_read_transactions_for_multi_read_blocks(cloud):
    """Manager.step/grow reuse snapshot read_cache instead of repeating ROW_SQL/sizes/cloud-access queries."""
    store = cloud.api.app.state.store
    shared_enrolled(cloud, "ops")
    # Prime sync so tick runs the regular offered + step + grow path.
    cloud.manager.tick()

    queries = []
    real_read_tx = store.read_transaction
    read_tx_entered = []

    class _TracedTx:
        def __init__(self):
            self._cm = real_read_tx()

        def __enter__(self):
            c = self._cm.__enter__()
            read_tx_entered.append(1)
            c.set_trace_callback(queries.append)
            self._c = c
            return c

        def __exit__(self, *exc):
            self._c.set_trace_callback(None)
            return self._cm.__exit__(*exc)

    cloud.manager.store.read_transaction = _TracedTx
    try:
        cloud.manager.tick()
    finally:
        cloud.manager.store.read_transaction = real_read_tx

    # _tick offered/wanted + step(unplaced, facts) + grow + scale_burst all ran inside read_transaction().
    assert len(read_tx_entered) >= 3
    # Inside grow(), sizes + listed_caps + others_cpu share a single cloud-machine-sizes metadata lookup.
    sizes_reads = [q for q in queries if "registry_metadata" in q and CM.SIZES_KEY in q]
    # At most one sizes read per read_transaction (offered + grow), never 3 inside grow() alone.
    assert len(sizes_reads) <= len(read_tx_entered), sizes_reads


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


def test_only_shared_and_numbered_bases_from_2_are_shared_keys():
    assert CM.shared_key(CM.SHARED) and CM.shared_key("_shared:2") and CM.shared_key("_shared:12")
    for key in ("_shared:1", "_shared:0", "_shared:02", "_shared:", "_shared:x", "_shared:２", "_burst:1", "ops"):
        assert not CM.shared_key(key), key
    assert (
        CM.base_keys(0) == []
        and CM.base_keys(1) == [CM.SHARED]
        and CM.base_keys(3) == [CM.SHARED, "_shared:2", "_shared:3"]
    )
    assert all(CM.shared_key(key) for key in CM.base_keys(4))
    assert CM.base_label(CM.SHARED) == "Shared cloud machine"
    assert CM.base_label("_shared:2") == "Shared cloud machine 2"


def test_a_bot_homed_on_base_2_is_hosted_waits_and_shows_there_and_base_1_takes_it_back(api):  # noqa: F811
    # A bot put on a numbered Base's computer is homed on that Base (`base`), never on Base 1 or another bot's machine;
    # put back on Base 1's it is a NULL base again, which is every bot's home before numbered Bases.
    store = api.app.state.store
    base1, base2, own = (runner(api, label=label) for label in ("Base 1", "Base 2", "Own"))
    with store.transaction() as c:
        CM.ensure_shared(c)
        CM.ensure_shared(c, "_shared:2")
        with pytest.raises(ValueError):
            CM.ensure_shared(c, "_burst:1")
        CM.save(c, CM.SHARED, runner_id=base1["runner_id"], state="running")
        CM.save(c, "_shared:2", runner_id=base2["runner_id"], state="starting")
        # An overflow computer's row keeps the column default placement 'shared': it is no Base's member.
        c.execute("INSERT INTO cloud_machines(bot,size) VALUES('_burst:1','large')")
        c.execute(
            "INSERT INTO cloud_machines(bot,mode,placement,runner_id,state) VALUES('cpo','cloud','own',?,'running')",
            (own["runner_id"],),
        )
        CM.check_host(c, "ops", base2["runner_id"])
        with pytest.raises(Problem):
            CM.check_host(c, "ops", own["runner_id"])

    assign(api, base2, "ops")
    with store.read() as c:
        assert (CM.row(c, "ops")["placement"], CM.row(c, "ops")["base"]) == ("shared", "_shared:2")
        assert CM.home(c, "ops")["bot"] == "_shared:2"
        assert CM.members(c, "_shared:2") == CM.hosted(c, "_shared:2") == ["ops"] == CM.members(c)
        assert CM.hosted(c, CM.SHARED) == CM.members(c, CM.SHARED) == []
        assert "_burst:1" not in CM.homes(c)
        assert CM.states(c, ["ops"]) == {"ops": "waking"}  # Base 2 is starting; Base 1 is up
        assert CM.label_for(c, "_shared:2") == "Shared cloud machine 2"
    assert CM.opens("_shared:2") and CM.opens(CM.SHARED) and not CM.opens("_burst:1") and not CM.opens("ops")
    computers = {m["id"]: m for m in get(api, "operations")["computers"]}
    assert {k: computers[base2["runner_id"]]["cloud_machine"][k] for k in ("shared", "bot")} == {
        "shared": True,
        "bot": None,
    }

    assign(api, base1, "ops", generation=1)
    with store.read() as c:
        assert (CM.row(c, "ops")["placement"], CM.row(c, "ops")["base"]) == ("shared", None)
        assert CM.home(c, "ops")["bot"] == CM.SHARED
        assert CM.hosted(c, CM.SHARED) == ["ops"] and CM.hosted(c, "_shared:2") == []
        assert CM.states(c, ["ops"]) == {}
