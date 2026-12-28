"""Grow storage automatically (backend/cloud_machines.py): a running cloud machine whose disk is nearly full moves to the
next size with more disk, on by default, never past the largest size or the company's CPU cap; a size chosen while it
runs (grown or a person's) drains it, so its runner takes no new turn, and once no turn is out it stops and starts
again at that size. A turn is never cut. Live case: the shared machine ran out of disk (0.2 GB free), dropped, and 29
running turns expired. HQ is a fake client (backend/tests/test_cloud_machines.py) offering HQ's sizes with disk."""

import math

import pytest

from backend import cloud_machines as CM, performance
from backend.store import H
from backend.tests.helpers import cloud_machines as TCM
from backend.tests.helpers.api import headers, post, ready  # noqa: F401
from backend.tests.helpers.health import health_of
from backend.tests.helpers.cloud_machines import (  # noqa: F401
    claim_on,
    cloud,
    enrolled,
    events,
    facts,
    machine_row,
    work,
    write_transactions,
)

GB = 1024**3
OFFERED = [
    {
        "name": name,
        "cpu": cpu,
        "memory_gb": cpu * 2,
        "disk_gb": disk,
        "usd_per_hour": 0.05 * cpu,
        "start_usd": 0.04,
        "idle_stop_s": 300,
    }
    for name, cpu, disk in (("small", 2, 51), ("default", 4, 51), ("large", 8, 111), ("xlarge", 16, 251))
]


def disk(free_gb, total_gb=51):
    return {"free_bytes": int(free_gb * GB), "total_bytes": int(total_gb * GB)}


# ----------------------------------------------------------------------------- the plan, pure
def test_a_nearly_full_disk_plans_the_next_size_with_more_disk_up_to_the_largest_and_the_cpu_cap():
    assert not CM.low_disk(disk(20)) and not CM.low_disk(None) and not CM.low_disk({"free_bytes": 0, "total_bytes": 0})
    assert CM.low_disk(disk(9)) and CM.low_disk(disk(0.2))
    assert CM.low_disk(disk(15, 111)) and not CM.low_disk(disk(40, 111))  # under 15% even with over 10 GB free
    running = machine_row(state="running")
    target, why, full = CM.grow_plan(running, disk(0.2), OFFERED, {}, 0)
    assert (target, why, full) == ("large", None, 100)
    # small has no more disk than default: it goes straight to the next size that has.
    assert (
        CM.grow_plan(machine_row(state="running", size="small", machine_size="small"), disk(1), OFFERED, {}, 0)[0]
        == "large"
    )
    # Never by itself into a size Tico does not recommend: at Large it says what to do instead.
    large = machine_row(state="running", size="large", machine_size="large")
    assert CM.grow_plan(large, disk(5, 111), OFFERED, {}, 0) == (None, "Disk 95% full at Large. Free space on it", 95)
    assert CM.grow_plan(large, disk(5, 111), OFFERED, {}, 0, shared=True)[1] == (
        "Disk 95% full at Large. Add another shared Base or move its busiest bots"
    )
    # A machine already above Large (a person's choice) still grows into a bigger listed size.
    bigger = [*OFFERED, {**OFFERED[-1], "name": "huge", "cpu": 32, "disk_gb": 501}]
    xl = machine_row(state="running", size="xlarge", machine_size="xlarge")
    assert CM.grow_plan(xl, disk(5, 251), bigger, {}, 0)[0] == "huge"
    # Room on the disk, or a size already waiting for the restart: nothing to plan.
    assert CM.grow_plan(running, disk(30), OFFERED, {}, 0) == (None, None, None)
    assert CM.grow_plan(machine_row(state="running", size="large"), disk(0.2), OFFERED, {}, 0) == (None, None, None)
    # The largest, past the CPU cap, or a size HQ already refused: no size, a reason.
    top = CM.grow_plan(machine_row(state="running", size="xlarge", machine_size="xlarge"), disk(2, 251), OFFERED, {}, 0)
    assert top[0] is None and top[1]
    capped = CM.grow_plan(running, disk(0.2), OFFERED, {"max_cpu": 16}, 12)
    assert capped[0] is None and capped[1]
    assert CM.grow_plan(running, disk(0.2), OFFERED, {"max_cpu": 16}, 8)[0] == "large"
    refused = CM.grow_plan(machine_row(state="running", grow_refused_size="large"), disk(0.2), OFFERED, {}, 0)
    assert refused[0] is None and refused[1]
    # HQ's sizes without disk: nothing to grow to.
    assert CM.bigger([{k: v for k, v in s.items() if k != "disk_gb"} for s in OFFERED], "default") is None


def test_a_running_machine_with_another_size_stops_only_once_no_turn_is_out_always_on_too():
    pending = machine_row(state="running", size="large", heartbeat_at=990, active_at=999)
    assert CM.resizing(pending) and not CM.resizing(machine_row(state="running"))
    assert not CM.resizing(machine_row(size="large"))  # stopped: the next start sends it
    assert CM.decide(pending, facts(), 1000, 300) == ("stop", None)  # not idle yet, but drained
    assert CM.decide({**pending, "always_on": 1}, facts(), 1000, 300) == ("stop", None)
    assert CM.decide(pending, facts(turns=True), 1000, 300) == (None, None)
    assert CM.decide(pending, facts(turns=True), 1100, 300) == ("heartbeat", None)  # kept on, never cut
    assert CM.decide(pending, facts(updating=True), 1000, 300) == (None, None)
    assert CM.decide({**machine_row(state="running", always_on=1, heartbeat_at=990)}, facts(), 1000, 300) == (
        None,
        None,
    )


# ----------------------------------------------------------------------------- the manager, with HQ's sizes
@pytest.fixture
def grow(cloud, monkeypatch):  # noqa: F811
    """`cloud` with HQ offering its real sizes (disk included) and caps; `grow.full(free_gb)` posts the runner's disk."""
    caps = {"machines": 10}
    monkeypatch.setattr(TCM, "SIZES", OFFERED)
    listed = cloud.hq.list
    monkeypatch.setattr(cloud.hq, "list", lambda: {**listed(), "caps": caps})
    cloud.caps = caps
    cloud.manager.synced = None
    cloud.tick()

    def full(free_gb, total_gb=51, rid=None, at=None):
        """The runner's one-minute disk point at `at` (the clock now, rounded up: taken after anything this tick did)."""
        rid = rid or cloud.row()["runner_id"]
        at = math.ceil(cloud.at[0]) if at is None else at
        with cloud.store.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO perf_points(runner_id,span,created_at,n,cpu,cpu_max,disk_free,disk_total) "
                "VALUES(?,?,?,1,10,10,?,?)",
                (rid, performance.MINUTE, at, int(free_gb * GB), int(total_gb * GB)),
            )

    cloud.full = full
    return cloud


def test_a_full_disk_grows_the_machine_once_its_turn_finishes_and_the_turn_is_never_cut(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    attempt = claim_on(grow, computer, "ops")["attempt"]
    assert attempt and grow.row()["state"] == "running"
    grow.full(0.2)
    grow.hq.calls.clear()
    grow.tick(1)
    assert grow.row()["size"] == "large" and grow.row()["machine_size"] == "default"
    assert [e["action"] for e in events(grow, "cloud_machine.grew")] == ["cloud_machine.grew"]
    assert "stop" not in grow.hq.actions()
    # Draining: new work waits, and the turn out keeps it on however long it takes.
    work(grow, text="Another thing")
    held = claim_on(grow, computer, "ops")
    assert held["attempt"] is None and held["paused"] == CM.RESIZE_HELD
    for _ in range(5):
        grow.tick(120)
    assert "stop" not in grow.hq.actions()
    assert grow.row()["drain_started_at"]
    with grow.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed',finished_at=? WHERE id=?", (H.now(), attempt["id"]))
    grow.hq.calls.clear()
    grow.tick(1)
    assert grow.hq.actions() == ["stop"] and grow.row()["state"] == "stopped"
    assert grow.row()["drain_started_at"] is None
    grow.tick(1)  # the queued work starts it again, at the new size
    assert grow.hq.calls[-1] == ("start", "m1", "large")
    after = grow.row()
    assert after["machine_size"] == "large" and after["size"] == "large" and after["grow_note"] == ""
    # Started at the new size: the old disk reading no longer moves it.
    grow.hq.calls.clear()
    grow.tick(1)
    assert "stop" not in grow.hq.actions() and grow.row()["size"] == "large"


def test_grow_storage_off_keeps_the_size(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    post(grow.api, "bots/ops/cloud-machine", {"grow_storage": False})
    grow.full(0.2)
    grow.tick(1)
    assert grow.row()["size"] == "default" and not events(grow, "cloud_machine.grew")
    # Opting out of paid growth still respects the disk reserve.
    assert "disk" in claim_on(grow, computer, "ops")["paused"]
    # The company turning it off holds for every own machine that has not chosen.
    post(grow.api, "bots/ops/cloud-machine", {"grow_storage": True})
    post(grow.api, "cloud-machines/shared", {"grow_storage": False})
    assert grow.row()["grow_storage"] == 1
    grow.tick(1)
    assert grow.row()["size"] == "large"


def test_off_by_the_company_an_own_machine_that_never_chose_stays_at_its_size(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    post(grow.api, "cloud-machines/shared", {"grow_storage": False})
    grow.full(0.2)
    grow.tick(1)
    assert grow.row()["size"] == "default"


def test_xlarge_is_offered_but_not_recommended_and_says_why_with_hqs_prices():
    real = [{**s, "usd_per_hour": price} for s, price in zip(OFFERED, (0.0225, 0.045, 0.09, 0.25), strict=True)]
    listed = CM.with_advice(real)
    assert [s["recommended"] for s in listed] == [True, True, True, False]
    assert [s["name"] for s in listed if "note" in s] == ["xlarge"]
    assert listed[-1]["note"] == (
        "Costs about as much as three Large machines ($0.25/h vs $0.09/h). "
        "For more room, give busy bots their own Large machine."
    )
    # HQ's prices change without a release: under one and a half Large prices it never counts "1 Large machines".
    cheap = CM.with_advice([*real[:3], {**real[3], "usd_per_hour": 0.12}])
    assert cheap[-1]["note"].startswith("Costs more than a Large machine ($0.12/h vs $0.09/h).")
    # Before HQ lists CPUs, or without Large in the list, nothing is marked.
    assert all(s["recommended"] for s in CM.with_advice([{"name": "xlarge"}, {"name": "default"}]))


def test_at_large_a_full_disk_is_not_grown_to_xlarge_and_says_what_to_do(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:
        CM.save(c, "ops", size="large", machine_size="large")
    grow.hq.machines["m1"]["size"] = "large"
    grow.full(5, 111)
    grow.hq.calls.clear()
    grow.tick(1)
    row = grow.row()
    assert row["size"] == "large" and row["problem"] == "disk_full"
    assert row["grow_note"] == "Disk 95% full at Large. Free space on it"
    assert "stop" not in grow.hq.actions()


def test_a_full_disk_already_said_takes_the_writer_only_when_that_changes(grow, monkeypatch):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:
        CM.save(c, "ops", size="large", machine_size="large")
    grow.hq.machines["m1"]["size"] = "large"
    opened = write_transactions(grow.store, monkeypatch)

    def look(free_gb):
        grow.at[0] += 60
        grow.full(free_gb, 111)
        opened.clear()
        row = grow.manager.grow("ops", grow.row(), math.ceil(grow.at[0]))
        return len(opened), row["problem"], row["grow_note"]

    assert look(5) == (1, "disk_full", "Disk 95% full at Large. Free space on it")
    assert look(5) == look(5) == (0, "disk_full", "Disk 95% full at Large. Free space on it")
    assert look(2) == (1, "disk_full", "Disk 98% full at Large. Free space on it")
    assert look(90) == (1, "", "")


def test_at_the_largest_size_it_is_a_problem_on_health_not_a_resize(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:
        CM.save(c, "ops", size="xlarge", machine_size="xlarge")
    grow.hq.machines["m1"]["size"] = "xlarge"
    grow.full(2, 251)
    grow.hq.calls.clear()
    grow.tick(1)
    grow.tick(1)
    row = grow.row()
    assert row["size"] == "xlarge" and row["problem"] == "disk_full" and row["grow_note"]
    assert len(events(grow, "cloud_machine.grow_blocked")) == 1
    assert "stop" not in grow.hq.actions()
    assert "disk" in claim_on(grow, computer, "ops")["paused"]
    with grow.store.read() as c:
        found = CM.health(c, grow.store.settings)
        assert found and found["status"] == "warn" and row["grow_note"] in found["summary"]
    grow.full(100, 251)  # space freed: the problem clears
    grow.tick(1)
    assert grow.row()["problem"] == ""
    assert claim_on(grow, computer, "ops").get("paused") is None


def test_over_the_cpu_cap_it_does_not_grow(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    grow.caps["max_cpu"] = 4
    grow.manager.synced = None
    grow.tick()
    grow.full(0.2)
    grow.tick(1)
    assert grow.row()["size"] == "default" and grow.row()["problem"] == "disk_full"


def test_a_size_hq_refuses_at_the_restart_goes_back_and_is_not_grown_to_again(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:  # the first chat is done: nothing out
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    grow.full(0.2)
    grow.tick(1)
    assert grow.row()["size"] == "large"
    grow.tick(1)
    assert grow.row()["state"] == "stopped"
    grow.hq.fail["start"] = [CM.Refused("cpu_cap", 409)]  # once
    work(grow, text="Another thing")
    grow.tick(1)
    row = grow.row()
    assert row["size"] == "default" and row["grow_refused_size"] == "large" and row["next_try_at"] is None
    grow.hq.calls.clear()
    grow.tick(1)  # starts again at its own size, not at the refused one
    assert grow.hq.calls[-1] == ("start", "m1", None)
    grow.tick(1)
    grow.full(0.2)
    grow.tick(1)
    assert grow.row()["size"] == "default" and grow.row()["problem"] == "disk_full"
    view = post(grow.api, "bots/ops/cloud-machine", {"always_on": True})["cloud_machine"]
    assert view["grow_note"] and "cpu_cap" not in view["grow_note"]
    # HQ's CPU cap may pass: an hour on (Always on keeps it running meanwhile), it is asked again.
    grow.tick(CM.GROW_RETRY)
    grow.full(0.2)
    grow.tick(1)
    assert grow.row()["size"] == "large"


def test_a_size_a_person_chooses_while_it_runs_waits_for_the_turn_then_restarts_at_it(grow):
    """The live shared machine said size large, ran at default and never idled: a running machine now applies it."""
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    attempt = claim_on(grow, computer, "ops")["attempt"]
    post(grow.api, "bots/ops/cloud-machine", {"size": "large"})
    assert grow.row()["state"] == "running" and CM.resizing(grow.row())
    grow.hq.calls.clear()
    grow.tick(60)
    assert "stop" not in grow.hq.actions()
    with grow.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed',finished_at=? WHERE id=?", (H.now(), attempt["id"]))
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    grow.tick(1)
    assert grow.hq.actions()[-1] == "stop"
    work(grow, text="Another thing")
    grow.tick(1)
    assert grow.hq.calls[-1] == ("start", "m1", "large")


def test_the_settings_default_to_growing_and_the_routes_take_the_switch(grow):
    listed = grow.api.get("/api/v2/cloud-machines", headers=headers()).json()
    assert listed["shared"]["grow_storage"] is True
    assert [s["disk_gb"] for s in listed["sizes"]] == [51, 51, 111, 251]
    assert post(grow.api, "cloud-machines/shared", {"grow_storage": False})["shared"]["grow_storage"] is False
    assert grow.api.get("/api/v2/cloud-machines", headers=headers()).json()["shared"]["grow_storage"] is False
    TCM.adopt(grow)
    answer = post(grow.api, "bots/ops/cloud-machine", {"grow_storage": True})["cloud_machine"]
    assert answer["grow_storage"] is True


def test_agents_read_which_sizes_are_recommended_and_setting_xlarge_works_with_the_note(grow):
    listed = grow.api.get("/api/v2/cloud-machines", headers=headers()).json()["sizes"]
    assert [(s["name"], s["recommended"]) for s in listed][-2:] == [("large", True), ("xlarge", False)]
    note = listed[-1]["note"]
    assert note.startswith("Costs about as much as two Large machines")
    answer = post(grow.api, "cloud-machines/shared", {"size": "xlarge"})
    assert answer["shared"]["size"] == "xlarge" and answer["note"] == note
    assert "note" not in post(grow.api, "cloud-machines/shared", {"size": "large"})
    TCM.adopt(grow)
    answer = post(grow.api, "bots/ops/cloud-machine", {"size": "xlarge"})
    assert answer["cloud_machine"]["size"] == "xlarge" and answer["note"] == note


def test_the_disk_read_is_the_runners_newest_minute_and_only_a_fresh_one(grow):
    computer = enrolled(grow)
    rid = computer["runner_id"]
    grow.full(0.5)
    with grow.store.read() as c:
        assert performance.latest_disks(c, [rid], grow.at[0])[rid]["free_bytes"] == int(0.5 * GB)
        assert performance.latest_disks(c, [rid], grow.at[0] + performance.DISK_FRESH_S + 60) == {}


def test_a_reading_from_before_the_restart_does_not_grow_it_again(grow):
    """The reviewer's case: the low reading lands on the tick that stops it, and the restart at Large comes a second
    later. That reading is of the old disk: it neither grows Large to XLarge nor warns on Health."""
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    grow.full(0.2)
    grow.hq.calls.clear()
    grow.tick(1)  # grows and, with nothing out, stops on the same look
    assert grow.row()["size"] == "large" and grow.hq.actions() == ["stop"]
    work(grow, text="Another thing")
    grow.tick(1)
    assert grow.hq.calls[-1] == ("start", "m1", "large")
    for _ in range(3):
        grow.tick(1)
    assert grow.row()["size"] == "large" and grow.hq.actions().count("stop") == 1
    assert len(events(grow, "cloud_machine.grew")) == 1
    _, checks = health_of(grow.api, headers())
    assert "disk:" + computer["runner_id"] not in checks
    # A reading after the start that still shows the old 51 GB disk: not resized, said so, and no second grow.
    grow.full(0.2)
    grow.tick(1)
    row = grow.row()
    assert row["size"] == "large" and row["problem"] == "disk_full" and "not resized" in row["grow_note"]


def test_hq_starting_it_at_another_size_keeps_that_size_without_another_drain(grow, monkeypatch):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    start = grow.hq.start
    monkeypatch.setattr(grow.hq, "start", lambda machine_id, size=None: start(machine_id, None))
    grow.full(0.2)
    grow.tick(1)
    work(grow, text="Another thing")
    grow.tick(1)
    row = grow.row()
    assert row["machine_size"] == "default" and row["size"] == "default" and row["grow_refused_size"] == "large"
    grow.hq.calls.clear()
    grow.tick(1)
    grow.full(0.2)
    grow.tick(1)
    assert "stop" not in grow.hq.actions() and grow.row()["problem"] == "disk_full"


def test_a_stop_refused_during_the_drain_is_on_health_and_gives_up_after_three(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    grow.hq.fail["stop"] = [CM.Refused("conflict", 409) for _ in range(3)]
    grow.full(0.2)
    grow.tick(1)
    assert grow.row()["size"] == "large" and grow.row()["grow_note"] == CM.STOP_REFUSED
    with grow.store.read() as c:
        assert "Stop refused" in CM.health(c, grow.store.settings)["summary"]
    assert claim_on(grow, computer, "ops")["paused"] == CM.RESIZE_HELD
    for _ in range(2):
        grow.tick(CM.BACKOFF_MAX)
    row = grow.row()
    assert grow.hq.actions().count("stop") == 3 and row["size"] == "default" and row["grow_refused_size"] == "large"
    assert not CM.resizing(row) and row["drain_started_at"] is None
    assert claim_on(grow, computer, "ops").get("paused") is None


def test_a_smaller_disk_is_refused_and_the_same_choice_again_keeps_a_refusal(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    with grow.store.transaction() as c:
        CM.save(c, "ops", size="large", machine_size="large", grow_refused_size="xlarge")
    grow.hq.machines["m1"]["size"] = "large"
    shrink = grow.api.post("/api/v2/bots/ops/cloud-machine", json={"size": "default"}, headers=headers())
    assert shrink.status_code == 422 and shrink.json()["error"]["code"] == "too_small"
    assert grow.row()["size"] == "large"
    post(grow.api, "bots/ops/cloud-machine", {"size": "large"})  # the same size again
    post(grow.api, "bots/ops/cloud-machine", {"grow_storage": True})
    post(grow.api, "bots/ops/cloud-machine", {"grow_storage": True})  # and the same switch again
    with grow.store.transaction() as c:
        CM.save(c, "ops", grow_refused_size="xlarge")
    post(grow.api, "bots/ops/cloud-machine", {"grow_storage": True})
    assert grow.row()["grow_refused_size"] == "xlarge"
    post(grow.api, "bots/ops/cloud-machine", {"size": "xlarge"})  # a real change clears it
    assert grow.row()["grow_refused_size"] is None
    # The shared machine refuses a shrink the same way.
    with grow.store.transaction() as c:
        CM.ensure_shared(c)
        CM.save(c, CM.SHARED, size="large", machine_size="large", state="stopped", machine_id="m9")
    refused = grow.api.post("/api/v2/cloud-machines/shared", json={"size": "small"}, headers=headers())
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "too_small"


def test_health_says_nothing_of_a_stopped_machines_disk(grow):
    computer = enrolled(grow)
    ready(grow.api, computer, ["ops"])
    rid = computer["runner_id"]
    post(grow.api, "bots/ops/cloud-machine", {"grow_storage": False})
    grow.full(1)
    _, checks = health_of(grow.api, headers())
    assert "disk:" + rid in checks  # running and full: said
    with grow.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops'")
    grow.at[0] = grow.row()["active_at"] + 300
    grow.tick()
    assert grow.row()["state"] == "stopped"
    grow.full(1)
    _, checks = health_of(grow.api, headers())
    assert "disk:" + rid not in checks
