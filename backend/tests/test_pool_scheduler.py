"""Named Pool scheduling with real assignments, a fake clock and no external machines."""

from types import SimpleNamespace

import pytest

from backend import bot_settings as BS
from backend import cloud_machines as CM
from backend import cloud_machines_autoscale as scale
from backend import cloud_machines_bases as bases
from backend import cloud_machines_pressure as pressure
from backend import (
    built_on,
    compute_jobs,
    compute_pool,
    computers,
    health,
    inbox_isolation,
    migrations,
    placement,
    providers,
    start_places,
    views,
    views_machines,
)
from backend import hubdb_pools as pools
from backend import pool_scheduler as scheduler
from backend.auth import Identity
from backend.execution_machines import can_run
from backend.store import H, Problem, encode
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner
from backend.tests.helpers.cloud_machines import SIZES, adopt, cloud, enroll_made, own_computer, work
from backend.tests.helpers.cloud_machines_shared import balance, base_computer, on_base
from backend.tests.helpers.cloud_machines_shared import wanted as writes
from backend.tests.helpers.compute_pool import PREP, SWITCH, heartbeat, machine, prepare, saturate_base
from backend.tests.helpers.model_subscriptions import on
from backend.tests.helpers.pools import GB, add, away, host, pool, report, sample, where


def sleeping(cloud, pid):
    r = add(cloud.api, pid, paid=base_computer(cloud, CM.SHARED, 75, hq=True))
    away(cloud.api, r, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
    cloud.hq.machines["m-_shared"]["state"] = "stopped"
    return r


def test_byo_first_and_wakeable_fallback(cloud):
    api = cloud.api
    pid = pool(api)
    byo = add(api, pid)
    paid = sleeping(cloud, pid)
    assert post(api, "bots/ops/place", {"pool": pid})["computer"] == "BYO"
    assert where(api) == byo["runner_id"]
    report(api, byo, 5)
    with cloud.store.transaction() as c:
        pools.set_bot(c, "finance", pid, "human:ana")
        assert placement.auto_place(c, cloud.execution, "finance")["runner_id"] == paid["runner_id"]
    report(api, byo, 70, installed=False)
    with cloud.store.read() as c:
        assert [m["id"] for m in scheduler.options(c, pid, "ops")] == [paid["runner_id"]]
    report(api, byo, 70)
    with cloud.store.transaction() as c:
        pools.remove(c, pid, byo["runner_id"])
        assert scheduler.options(c, pid, "ops")[0]["id"] == paid["runner_id"]


def test_a_computer_whose_tools_wait_to_update_still_takes_agents(cloud):
    api = cloud.api
    pid = pool(api)
    byo = add(api, pid)
    report(api, byo, 70, state="updating")
    with cloud.store.read() as c:
        assert [m["id"] for m in scheduler.options(c, pid, "ops")] == [byo["runner_id"]]
    report(api, byo, 70, installed=False, state="installing")
    with cloud.store.read() as c:
        assert scheduler.options(c, pid, "ops") == []


def test_offline_only_evacuates_published_claimable_work(cloud):
    api = cloud.api
    pid = pool(api)
    byo = add(api, pid)
    paid = sleeping(cloud, pid)
    host(api, pid, byo, "ops", "finance")
    report(api, byo, 75, "ops")
    work(cloud, "ops")
    work(cloud, "finance")
    with cloud.store.transaction() as c:
        c.execute(
            """UPDATE runner_states SET readiness=json_set(readiness,'$.bots.finance.published',json('false'))
            WHERE runner_id=?""",
            (byo["runner_id"],),
        )
    away(api, byo, 590)
    balance(cloud)
    assert where(api) == byo["runner_id"]
    away(api, byo, 610)
    balance(cloud)
    assert where(api) == paid["runner_id"]
    assert where(api, "finance") == byo["runner_id"]
    cloud.tick()
    assert "start" in cloud.hq.actions()


def slow_disk(api, r):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET performance='on' WHERE id=?", (r["runner_id"],))
        c.execute("UPDATE runner_states SET memory_hold=4 WHERE runner_id=?", (r["runner_id"],))


def test_a_busy_disk_takes_no_agent_back_from_a_running_machine_only_from_a_sleeping_one(cloud):
    api = cloud.api
    pid = pool(api)
    paid = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70))
    byo = add(api, pid)
    host(api, pid, paid, "ops")
    report(api, paid, 70, "ops")
    slow_disk(api, byo)
    balance(cloud)
    assert where(api) == paid["runner_id"]
    away(api, paid, 3600)
    balance(cloud)
    assert where(api) == byo["runner_id"]


def worked(cloud, *bots):
    """Two hours of turns for each, over long enough ago that none is still warm where it ran."""
    with cloud.store.transaction() as c:
        c.executemany(
            "INSERT INTO attempts(id,bot_id,state,created_at,started_at,finished_at) VALUES(?1,?1,'completed',?2,?2,?3)",
            [(b, CM.stamp(cloud.at[0] - 9000), CM.stamp(cloud.at[0] - 1800)) for b in bots],
        )


def gentle(cloud, *bots):
    """Where these agents are after one look that may move one gently."""
    with cloud.store.transaction() as c:
        scheduler.balance(c, cloud.execution, cloud.at[0], {"gentle"}, True)
    return [where(cloud.api, bot) for bot in bots]


def test_work_spreads_onto_a_rented_computer_that_never_pauses_and_stays_there(cloud):
    api = cloud.api
    pid = pool(api)
    own = add(api, pid)
    rented = add(api, pid, 95, base_computer(cloud, CM.SHARED, 95))
    a, b = own["runner_id"], rented["runner_id"]
    host(api, pid, own, "ops", "finance")
    worked(cloud, "ops", "finance")

    def both_report():
        report(api, own, 70, "ops", "finance")
        report(api, rented, 95, "ops", "finance")

    def first_choice():
        with cloud.store.read() as c:
            return scheduler.options(c, pid, "cpo")[0]["id"]

    both_report()
    assert first_choice() == a and gentle(cloud, "ops", "finance") == [a, a], "One that can pause costs more when used"
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, always_on=1)
        c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (b,))
    assert gentle(cloud, "ops", "finance") == [a, a], "A full computer takes no one"
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=NULL WHERE id=?", (b,))
    assert first_choice() == b
    spread = gentle(cloud, "ops", "finance")
    assert sorted(spread) == sorted([a, b])
    with cloud.store.transaction() as c:  # the moved agent's week of rest is over
        c.execute("DELETE FROM registry_metadata WHERE key GLOB ?", (bases.SETTLED_KEY + "*",))
    both_report()
    assert gentle(cloud, "ops", "finance") == spread, "Nothing calls an agent back from a computer that costs the same"
    away(api, rented, 130)
    assert gentle(cloud, "ops", "finance") == spread, "A restart is no reason to leave"


def test_uneven_load_moves_an_agent_every_half_hour_until_it_is_even(cloud):
    api = cloud.api
    pid = pool(api)
    own = add(api, pid)
    rented = add(api, pid, 95, base_computer(cloud, CM.SHARED, 95))
    bots = ["ops", "finance", "cpo"]
    host(api, pid, own, *bots)
    worked(cloud, *bots)
    with cloud.store.transaction() as c:
        # So much that moving it only makes the other computer the busy one: the two small ones go.
        c.execute("UPDATE attempts SET started_at=? WHERE bot_id='cpo'", (CM.stamp(cloud.at[0] - 4 * 7200),))
        CM.save(c, CM.SHARED, always_on=1)

    def moved(free=95):
        report(api, own, 70, *bots)
        report(api, rented, free, *bots)
        return gentle(cloud, *bots).count(rented["runner_id"])

    def half_an_hour_later():
        with cloud.store.transaction() as c:
            CM.put_meta(c, bases.GENTLE_KEY + own["runner_id"], str(cloud.at[0] - bases.EVEN_GAP))
        return moved()

    assert moved(free=17) == 0, "One short of room takes none"
    assert [moved(), moved()] == [1, 1]
    assert [half_an_hour_later(), half_an_hour_later()] == [2, 2], "The large one stays: it evens nothing"


def test_an_agent_the_pool_keeper_moved_is_not_sent_back_to_even_the_load(cloud):
    api = cloud.api
    pid = pool(api)
    own = add(api, pid)
    rented = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70))
    host(api, pid, own, "ops")
    host(api, pid, own, "finance")
    report(api, own, 70, "ops")
    worked(cloud, "ops", "finance")
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, always_on=1)
        CM.put_meta(c, scheduler.GUIDED_KEY + "ops", str(cloud.at[0] - scheduler.GUIDED_REST))
    assert gentle(cloud, "ops") == [own["runner_id"]]
    with cloud.store.transaction() as c:
        CM.put_meta(c, scheduler.GUIDED_KEY + "ops", str(cloud.at[0] - bases.SETTLED_FOR))
    assert gentle(cloud, "ops") == [rented["runner_id"]]


def test_owned_computers_are_evened_only_after_turns_waited(cloud):
    api = cloud.api
    pid = pool(api)
    own = add(api, pid)
    add(api, pid)
    host(api, pid, own, "ops", "finance")
    report(api, own, 70, "ops", "finance")
    worked(cloud, "ops", "finance")
    assert gentle(cloud, "ops", "finance") == [own["runner_id"]] * 2


def test_reclaim_paces_clones_and_skips_recent_moves(cloud):
    api = cloud.api
    pid = pool(api)
    paid = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70))
    byo = add(api, pid)
    host(api, pid, paid, "ops", "finance", "cpo")
    report(api, paid, 70, "ops", "finance", "cpo")
    with cloud.store.transaction() as c:
        bases.settle(c, "cpo", cloud.at[0])
    balance(cloud)
    assert where(api, "finance") == byo["runner_id"]
    cloud.at[0] += 1799
    balance(cloud)
    assert where(api) == paid["runner_id"]
    cloud.at[0] += 1
    balance(cloud)
    assert where(api) == byo["runner_id"]
    assert where(api, "cpo") == paid["runner_id"]


def test_drain_preserves_runner_and_standalone_bots(cloud):
    api = cloud.api
    pid = pool(api)
    src = add(api, pid)
    dst = add(api, pid, 40)
    add(api, pool(api, "Dev"), 95)
    host(api, pid, src, "ops")
    assign(api, src, "finance")
    report(api, src, 50, "ops", "finance")
    with cloud.store.transaction() as c:
        assert pools.remove(c, pid, src["runner_id"])["draining"]
        assert not placement.candidates(c, "cpo")
        scheduler.balance(c, cloud.execution, cloud.at[0], (), True, drain_only=True)
    balance(cloud)
    assert where(api) == dst["runner_id"] and where(api, "finance") == src["runner_id"]
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM compute_pool_members WHERE runner_id=?", (src["runner_id"],)).fetchone()
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (src["runner_id"],)).fetchone()[0] is None
    assert "delete" not in cloud.hq.actions()


def test_self_hosted_disk_and_gentle_moves(api):
    pid = pool(api)
    src = add(api, pid, 8)
    dst = add(api, pid, 80)
    host(api, pid, src, "ops", "finance")
    report(api, src, 8, "ops", "finance")
    manager = api.app.state.cloud_machines
    with api.app.state.store.read() as c:
        assert not CM.cloud_company(c, manager.settings)
    manager.tick()
    manager.tick()
    assert where(api, "finance") == dst["runner_id"] and where(api) == src["runner_id"]
    report(api, src, 28, "ops")
    manager.looked.clear()
    manager.tick()
    assert where(api) == dst["runner_id"]
    with api.app.state.store.read() as c:
        assert pressure.since(c, pid) is not None and not CM.rows(c)


def test_scale_to_zero_with_room_on_byo(cloud):
    api = cloud.api
    pid = pool(api, tico_machines_mode="auto", tico_machines_count=1)
    paid = add(api, pid, 90, base_computer(cloud, CM.SHARED, 90))
    byo = add(api, pid, 85)
    host(api, pid, byo, "ops")
    with cloud.store.transaction() as c:
        pressure.begin(c, cloud.at[0] - 4 * 86400, pid)
    balance(cloud)
    with cloud.store.read() as c:
        assert pools.find(c, pid)["tico_machines_count"] == 0
        assert CM.row(c, CM.SHARED)["deleting"]
        assert paid["runner_id"] != where(api)


def job(cloud, pid, **needs):
    """A person's compute job in this Pool that finds no room at first."""
    made = post(cloud.api, "compute/jobs", {"command": "make", "pool": pid, **needs}, token="ana-test")
    assert made["state"] == "queued" and made["reason"]
    return made["id"]


def waited(cloud, *jobs, minutes=20):
    with cloud.store.transaction() as c:
        since = H.shift(H.now(), seconds=-60 * minutes)
        c.executemany("UPDATE compute_jobs SET short_at=? WHERE id=?", [(since, found) for found in jobs])


def look(cloud, pid):
    with cloud.store.transaction() as c:
        compute_jobs.place(c, pid)


def takes_jobs(cloud, r, *, free, cpu=5):
    """Computer `r` runs jobs, with 16 GB of memory and `free` GB of its disk left."""
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET capabilities=? WHERE runner_id=?",
            (encode([compute_jobs.CAPABILITY]), r["runner_id"]),
        )
    sample(cloud.api, r, free_disk=free, cpu=cpu, at=cloud.at[0])


def pool_short_of_room(cloud, name="Production", **fields):
    """A Pool of one computer of the company's own, with 40 GB of disk free, where a new machine has 100 GB and 8 GB of
    memory."""
    cloud.hq.sizes = [{**size, "disk_gb": 100} for size in SIZES]
    cloud.tick(3600)
    pid = pool(cloud.api, name, **fields)
    own = add(cloud.api, pid, 40)
    takes_jobs(cloud, own, free=40)
    host(cloud.api, pid, own, "ops", "finance", "cpo")
    report(cloud.api, own, 40, "ops", "finance", "cpo")
    return pid, own


def machines(cloud, pid):
    balance(cloud)
    with cloud.store.read() as c:
        return pools.find(c, pid)["tico_machines_count"]


def test_a_job_no_computer_has_room_for_adds_one_machine(cloud):
    pid, _ = pool_short_of_room(cloud, tico_machines_mode="auto")
    fits = job(cloud, pid, disk_gb=60)
    assert machines(cloud, pid) == 0, "a job that only just started to wait costs nothing"
    waited(cloud, job(cloud, pid, disk_gb=90), job(cloud, pid, disk_gb=60, memory_gb=4))
    assert machines(cloud, pid) == 0, "nor does one that a new machine would have no room for either"
    waited(cloud, fits)
    assert machines(cloud, pid) == 1
    with cloud.store.read() as c:
        change = CM._stored_json(c, pressure.scoped(CM.BASES_CHANGE_KEY, pid))
        assert change["reason"] == "job"
        assert compute_jobs.wants_machine(c, pools.find(c, pid)) is None, "it adds no second one"
    cloud.tick()
    assert "create" in cloud.hq.actions()


def test_a_job_adds_no_machine_while_a_computer_may_yet_take_it_or_the_pool_is_fixed(cloud):
    pid, own = pool_short_of_room(cloud, tico_machines_mode="auto")
    found = job(cloud, pid, disk_gb=60)
    waited(cloud, found)
    takes_jobs(cloud, own, free=90, cpu=95)
    look(cloud, pid)
    assert machines(cloud, pid) == 0, "its CPU is only busy"
    takes_jobs(cloud, own, free=40)
    look(cloud, pid)
    assert machines(cloud, pid) == 0, "it waits for room from now on"
    waited(cloud, found)
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_mode": "off"})
    assert machines(cloud, pid) == 0


def test_a_waiting_job_wakes_one_paused_machine_with_the_room_once(cloud):
    api = cloud.api
    pid, own = pool_short_of_room(cloud)
    paid = sleeping(cloud, pid)
    takes_jobs(cloud, paid, free=75)

    def facts():
        with cloud.store.read() as c:
            current = CM.row(c, CM.SHARED)
            return current, CM.facts(c, cloud.store.settings, current, cloud.at[0])

    large = job(cloud, pid, disk_gb=90)
    assert facts()[1]["wants"] == []
    found = job(cloud, pid, disk_gb=60)
    with cloud.store.read() as c:
        assert c.execute("SELECT short_at FROM compute_jobs WHERE id=?", (found,)).fetchone()[0] is None
    assert [w.split("@")[0] for w in facts()[1]["wants"]] == [CM.COMPUTE_WANT + found]
    cloud.tick()
    assert cloud.hq.actions().count("start") == 1
    current, now = facts()
    paused = {**current, "state": "stopped"}
    assert CM.wake_for(paused, {**now, "activity": cloud.at[0] + 60}) == (None, False), "once, and nothing is stuck"
    with cloud.store.transaction() as c:
        c.execute("UPDATE compute_jobs SET state='running',runner_id=? WHERE id=?", (paid["runner_id"], large))
    assert facts()[1]["turns"], "a running job keeps the machine on as a turn does"
    assert get(api, f"compute/jobs/{found}", token="ana-test")["state"] == "queued"


@pytest.mark.parametrize("first", ["reading", "busy", "nothing"])
def test_a_machine_woken_for_a_job_stays_up_until_it_may_take_it(cloud, first):
    pid, own = pool_short_of_room(cloud, tico_machines_mode="fixed", tico_machines_count=2)
    paid = sleeping(cloud, pid)
    takes_jobs(cloud, paid, free=75)
    second = add(cloud.api, pid, 75, base_computer(cloud, "_shared:2", 75, hq=True))
    takes_jobs(cloud, second, free=75)
    away(cloud.api, second, 7200)
    with cloud.store.transaction() as c:
        CM.save(c, "_shared:2", state="stopped")
    cloud.hq.machines["m-_shared:2"]["state"] = "stopped"
    cloud.tick(7200)
    away(cloud.api, paid, 7200)
    found = job(cloud, pid, disk_gb=60)
    cloud.tick()
    assert cloud.hq.actions().count("start") == 1

    def looks(up=True):
        """What the job's loop and then the machine's make of it: its state, the machine and the places it is promised."""
        away(cloud.api, paid, 0 if up else 7200)
        look(cloud, pid)
        cloud.tick(10)
        with cloud.store.read() as c:
            row = c.execute("SELECT state,woke,actor FROM compute_jobs WHERE id=?", (found,)).fetchone()
            used = compute_jobs.Turns(c, []).running(row["actor"])[0]
        return row["state"], row["woke"], used

    # Still starting, while another computer with the room is only busy.
    takes_jobs(cloud, own, free=90, cpu=95)
    assert looks(up=False) == ("queued", CM.SHARED, 1)
    takes_jobs(cloud, own, free=40)
    # Up, with no reading but the one from before its pause.
    for _ in range(3):
        assert looks() == ("queued", CM.SHARED, 1), "its place there is promised"
    assert "stop" not in cloud.hq.actions()
    if first == "nothing":
        cloud.tick(compute_jobs.BOOT_SECONDS)
        assert looks() == ("queued", "_shared:2", 1), "it had its time, and the next one is tried"
        return
    if first == "busy":
        takes_jobs(cloud, paid, free=75, cpu=95)
        assert looks() == ("queued", CM.SHARED, 1), "a start keeps its CPU busy"
    takes_jobs(cloud, paid, free=75)
    assert looks() == ("running", None, 1)
    assert cloud.hq.actions().count("start") == 1 and "stop" not in cloud.hq.actions()


def test_jobs_sent_together_wake_the_machines_they_need_before_any_is_added(cloud):
    pid, _ = pool_short_of_room(cloud, tico_machines_mode="auto", tico_machines_count=2)
    takes_jobs(cloud, sleeping(cloud, pid), free=75)
    second = add(cloud.api, pid, 75, base_computer(cloud, "_shared:2", 75, hq=True))
    takes_jobs(cloud, second, free=75)
    away(cloud.api, second, 900)
    with cloud.store.transaction() as c:
        CM.save(c, "_shared:2", state="stopped")
    cloud.hq.machines["m-_shared:2"]["state"] = "stopped"

    def woke(found):
        with cloud.store.read() as c:
            return c.execute("SELECT woke FROM compute_jobs WHERE id=?", (found,)).fetchone()[0]

    first = woke(job(cloud, pid, disk_gb=45))
    cloud.tick()
    assert cloud.hq.actions().count("start") == 1
    assert woke(job(cloud, pid, disk_gb=45)) not in (None, first), "the first is promised"
    cloud.tick()
    assert cloud.hq.actions().count("start") == 2
    assert machines(cloud, pid) == 2


def test_a_job_joins_a_machine_that_is_still_starting(cloud):
    pid, _ = pool_short_of_room(cloud)
    paid = sleeping(cloud, pid)
    report(cloud.api, paid, 95)
    away(cloud.api, paid, 900)
    takes_jobs(cloud, paid, free=95)
    for disk_gb, expected in ((45, CM.SHARED), (60, None), (42, CM.SHARED)):
        found = job(cloud, pid, disk_gb=disk_gb, memory_gb=1)
        cloud.tick()
        with cloud.store.read() as c:
            assert c.execute("SELECT woke FROM compute_jobs WHERE id=?", (found,)).fetchone()[0] == expected
    assert cloud.hq.actions().count("start") == 1


def test_a_tico_machine_takes_docker_jobs_before_its_runner_or_image_caps_docker(cloud):
    """The server updates before the runners, and both before the image that gives Docker its limit."""
    pid, own = pool_short_of_room(cloud, tico_machines_mode="auto")
    paid = add(cloud.api, pid, 75, base_computer(cloud, CM.SHARED, 75, hq=True))
    takes_jobs(cloud, paid, free=75)

    def says(r, compute=None):
        doc = {"schema_version": 1, "bots": {}, "container_exec": {"ok": True}, "compute": compute}
        with cloud.store.transaction() as c:
            c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (encode(doc), r["runner_id"]))

    def shown(found):
        look(cloud, pid)
        return get(cloud.api, f"compute/jobs/{found}", token="ana-test")

    def done(found):
        with cloud.store.transaction() as c:
            c.execute("UPDATE compute_jobs SET state='done',ended_at=? WHERE id=?", (H.now(), found))

    says(own)
    first = job(cloud, pid, docker=True)
    assert shown(first)["reason"] == compute_jobs.NO_DOCKER, "a computer of the company's own has to prove its limit"
    # A runner from before this server says nothing of jobs: its Docker's answer is enough on a Tico machine.
    says(paid)
    assert (shown(first)["state"], shown(first)["computer"]) == ("running", CM.SHARED)
    second = post(cloud.api, "compute/jobs", {"command": "make", "pool": pid, "docker": True}, token="ben-test")["id"]
    assert shown(second)["reason"] == "Waiting for Docker on a computer", "one at a time"
    waited(cloud, second)
    with cloud.store.read() as c:
        assert compute_jobs.wants_machine(c, pools.find(c, pid)) == second, "one more like it would take the job"
    # A newer one is taken at its word, with no limit to give.
    done(first)
    says(paid, {"plain": False, "docker": False, "docker_bytes": None})
    assert shown(second)["state"] == "queued"
    with cloud.store.read() as c:
        assert compute_jobs.wants_machine(c, pools.find(c, pid)) is None
    says(paid, {"plain": False, "docker": True, "docker_bytes": None})
    assert shown(second)["state"] == "running"


def test_a_machine_just_told_to_stop_is_given_no_job(cloud):
    pid, _ = pool_short_of_room(cloud)
    paid = add(cloud.api, pid, 75, base_computer(cloud, CM.SHARED, 75, hq=True))
    takes_jobs(cloud, paid, free=75)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, stop_until=cloud.at[0] + CM.STOP_HOLD)
    found = job(cloud, pid, disk_gb=60)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, stop_until=None)
    look(cloud, pid)
    assert get(cloud.api, f"compute/jobs/{found}", token="ana-test")["state"] == "running"


def test_scale_from_byo_only_respects_global_cpu_and_isolates_pressure(cloud):
    api = cloud.api
    with cloud.store.transaction() as c:
        listed = CM._stored_json(c, CM.SIZES_KEY)
        CM._put(c, CM.SIZES_KEY, {**listed, "caps": {"max_cpu": 11}})
    pid = pool(api, tico_machines_mode="auto")
    dev = pool(api, "Dev", tico_machines_mode="auto")
    src = add(api, pid, 4)
    host(api, pid, src, "ops")
    report(api, src, 4, "ops")
    balance(cloud)
    cloud.at[0] += 3 * 3600
    balance(cloud)
    with cloud.store.transaction() as c:
        assert pools.find(c, pid)["tico_machines_count"] == 1
        assert CM.row(c, "ops")["base"] == scheduler.options(c, pid, "ops")[0]["key"]
        pools.update(c, dev, {"tico_machines_min": 1})
    balance(cloud)
    with cloud.store.read() as c:
        assert not scheduler.fleet(c, dev, cloud.at[0])


def test_byo_burst_waits_for_capacity_and_returns_to_same_runner(api, monkeypatch):
    store = api.app.state.store
    pid = pool(api)
    byo = add(api, pid)
    machine(api, "_shared")
    burst = machine(api, "_burst:1")
    on(api, "ops", "codex", providers.recommended("openai", "codex"))
    assign(api, byo, "ops")
    heartbeat(api, byo)
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='acme/ops' WHERE bot='ops'")
    put(api, SWITCH, {"enabled": True})
    post(api, "chat/ops", {"text": "Work"})
    assert get(api, PREP, token=burst["token"]) == []
    with store.transaction() as c:
        pools.set_bot(c, "ops", pid, "human:ana")
        pools.update(c, pid, {"burst_enabled": 0})
    assert get(api, PREP, token=burst["token"]) == []
    with store.transaction() as c:
        pools.update(c, pid, {"burst_enabled": 1})
    prepare(api, burst)
    clock = [CM.now()]
    monkeypatch.setattr(CM, "now", lambda: clock[0])
    monkeypatch.setattr(compute_pool, "_BASE_WAITS", {})
    assert claim(api, burst, "ops") is None
    saturate_base(api, store, byo)
    assert claim(api, burst, "ops") is None
    clock[0] += CM.BURST_WAIT + 1
    dev = pool(api, "Dev")
    api.app.state.cloud_machines.pressure(clock[0])
    with store.read() as c:
        assert pressure.ledger(c, clock[0], pid)[0]["sat"] == 1
        assert not pressure.ledger(c, clock[0], dev)
    attempt = claim(api, burst, "ops")
    assert attempt and where(api) == burst["runner_id"]
    with store.read() as c:
        assert compute_pool.homed_on(c, byo["runner_id"]) == ["ops"]
        reading = pressure.reading(c, True, pid)
        assert reading["peak"] == reading["ovf"] == 1
        assert pressure.reading(c, False, dev)["ovf"] == 0
    put(api, SWITCH, {"enabled": False})
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "thread"}, token=burst["token"])
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, burst["token"])
    assert where(api) == byo["runner_id"]


def test_a_dedicated_machine_is_outside_the_scheduler_even_with_stale_intent(cloud):
    from backend.tests.helpers.cloud_machines import own_computer

    api = cloud.api
    pid = pool(api)
    add(api, pid)
    own = own_computer(cloud)
    report(api, own, 4, "ops")
    with cloud.store.transaction() as c:
        pools.set_bot(c, "ops", pid, "human:ana")
        assert own["runner_id"] not in {r["id"] for r in compute_pool.bases(c)}
        assert compute_pool.job_base(c, {"bot_id": "ops"}) is None
    balance(cloud)
    assert where(api) == own["runner_id"]
    assert not cloud.row("ops")["deleting"]


def test_drain_waits_for_left_behind_worktrees(cloud):
    api = cloud.api
    pid = pool(api)
    src = add(api, pid)
    dst = add(api, pid)
    host(api, pid, src, "ops")
    report(api, src, 60, "ops")
    with cloud.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Work", "Keep checkout", "bot:ops")
        link = H.new_id()
        c.execute(
            """INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,branch,path,detail)
            VALUES(?,?,'worktree','',?,'present','bot:ops',?,'Acme/product','tico/work','tasks/work',?)""",
            (link, task["id"], H.now(), src["runner_id"], encode({"owner": "bot:ops", "checkout_state": "ready"})),
        )
        c.execute("UPDATE jobs SET state='canceled'")
        pools.remove(c, pid, src["runner_id"])
    balance(cloud)
    assert where(api) == dst["runner_id"]
    with cloud.store.transaction() as c:
        assert pools.remove(c, pid, src["runner_id"])["draining"]
        c.execute("SAVEPOINT gone")
        computers.mark_revoked(c, src["runner_id"])
        c.execute("SAVEPOINT rented")
        c.execute("INSERT INTO cloud_machines(bot,runner_id) VALUES('_shared:7',?)", (src["runner_id"],))
        assert pools.remove(c, pid, src["runner_id"])["draining"], "its machine's disk may hold the only copy"
        c.execute("ROLLBACK TO rented")
        assert not pools.remove(c, pid, src["runner_id"])["draining"], "a removed computer has nothing left to save"
        c.execute("ROLLBACK TO gone")
        c.execute("UPDATE task_links SET state='removed' WHERE id=?", (link,))
    balance(cloud)
    with cloud.store.read() as c:
        assert [m["runner_id"] for m in pools.members(c, pid)] == [dst["runner_id"]]


def test_frozen_company_can_place_on_byo_but_cannot_wake_paid_machines(cloud):
    from backend import cloud_access
    from backend.tests.helpers.cloud_access import signals

    api = cloud.api
    pid = pool(api)
    sleeping(cloud, pid)
    byo = add(api, pid)
    cloud_access.apply(cloud.store, cloud_access.parse(signals("frozen")))
    with cloud.store.read() as c:
        assert [m["id"] for m in scheduler.options(c, pid, "ops")] == [byo["runner_id"]]


def test_hundred_bot_wave_avoids_a_low_disk_then_paces_emergency_moves(cloud):
    from collections import Counter

    from backend.tests.helpers.bot_list_reads import add_bots

    api = cloud.api
    pid = pool(api, tico_machines_mode="auto", tico_machines_count=3, tico_machines_min=2)
    homes = [add(api, pid, free, base_computer(cloud, key, free)) for key, free in ((CM.SHARED, 76), ("_shared:2", 81))]
    source = add(api, pid, 12, base_computer(cloud, "_shared:3", 12))
    bots = {f"wave-{i}": {} for i in range(100)}
    add_bots(api, bots)
    host(api, pid, source, "ops", "finance", "cpo")
    report(api, source, 12, "ops", "finance")  # cpo has local-only work
    with cloud.store.transaction() as c:
        placed = Counter()
        for bot in bots:
            pools.set_bot(c, bot, pid, "human:ana")
            placed[placement.auto_place(c, cloud.execution, bot)["runner_id"]] += 1
    assert placed == {h["runner_id"]: 50 for h in homes}
    balance(cloud)
    assert where(api, "finance") in placed
    assert where(api) == source["runner_id"]
    cloud.at[0] += 299
    report(api, source, 5, "ops")
    balance(cloud)
    assert where(api) == source["runner_id"]
    cloud.at[0] += 1
    balance(cloud)
    assert where(api) in placed
    assert where(api) != where(api, "finance")
    report(api, source, 45, "cpo")
    cloud.at[0] += 3600
    balance(cloud)
    assert where(api, "cpo") == source["runner_id"]
    assert not writes(cloud, ())


def test_a_low_disk_yields_to_running_or_sleeping_cloud_capacity(cloud):
    api = cloud.api
    pid = pool(api)
    add(api, pid, 12)
    paid = add(api, pid, 75, base_computer(cloud, CM.SHARED, 75))
    with cloud.store.read() as c:
        assert scheduler.options(c, pid, "ops")[0]["id"] == paid["runner_id"]
    away(api, paid, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
        assert scheduler.options(c, pid, "ops")[0]["id"] == paid["runner_id"]


def test_pool_defers_new_work_on_every_low_machine_and_recovers(api):
    pid = pool(api)
    src = add(api, pid)
    on(api, "ops", "codex", providers.recommended("openai", "codex"))
    host(api, pid, src, "ops")
    body = heartbeat(api, src)
    post(api, "chat/ops", {"text": "Work"})

    def free(gib):
        body["readiness"]["disk"] = {"free_bytes": gib * 1024**3, "total_bytes": 100 * 1024**3}
        post(api, "runners/heartbeat", body, token=src["token"])

    free(4)  # under the 5% claim floor: new turns wait, even for a bot already here
    with api.app.state.store.read() as c:
        assert not scheduler.options(c, pid, "finance")
    answer = post(api, "jobs/claim", {"bot": "ops", "start_places": True}, token=src["token"])
    assert not answer["attempt"] and "disk" in answer["paused"]
    free(12)  # still low for placement (under 15%), but over the claim floor: its bots' turns run
    with api.app.state.store.read() as c:
        assert not scheduler.options(c, pid, "finance")
    assert claim(api, src, "ops") is not None


def test_hybrid_placement_prefers_capacity_then_byo(cloud):
    api = cloud.api
    pid = pool(api)
    local = add(api, pid, 90)
    paid = add(api, pid, 75, base_computer(cloud, CM.SHARED, 75))
    saturate_base(api, cloud.store, local)
    report(api, local, 90, "finance")
    with cloud.store.read() as c:
        assert scheduler.options(c, pid, "ops")[0]["id"] == paid["runner_id"]
    away(api, paid, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
        assert scheduler.options(c, pid, "ops")[0]["id"] == local["runner_id"]
        CM.save(c, CM.SHARED, state="running")
    report(api, paid, 75)
    spare = add(api, pid, 40)
    assert post(api, "bots/ops/place", {"pool": pid})["computer"] == "BYO"
    assert where(api) == spare["runner_id"]
    with cloud.store.transaction() as c:
        # One of three places is taken and one is kept for people: room for one more routine turn.
        c.execute("UPDATE runners SET turns_at_once=3 WHERE id=?", (local["runner_id"],))
        assert scheduler.options(c, pid, "cpo")[0]["id"] == local["runner_id"]


def version(api, r, release="0.6.500", state="idle"):
    body = dict(
        version="test",
        platform="test",
        readiness={"ops": True, "finance": True},
        release=release,
        kind="docker",
        update=dict(state=state, target="0.6.501"),
    )
    if state == "waiting":
        body["update"].update(running=1, handed_back=0)
    post(api, "runners/heartbeat", body, token=r["token"])
    report(api, r, 70, "ops", "finance")


def wanted(api, r):
    return get(api, "runners/desired?kind=docker", token=r["token"])["version"]


def test_planned_update_keeps_one_pool_member_accepting_work(cloud, monkeypatch):
    api = cloud.api
    monkeypatch.setenv("TICO_VERSION", "0.6.500")
    pid = pool(api)
    a, b = add(api, pid), add(api, pid)
    host(api, pid, a, "ops")
    host(api, pid, b, "finance")
    version(api, a)
    version(api, b)
    post(api, "chat/ops", {"text": "Long turn"})
    ready(api, a, ["ops"])
    turn = claim(api, a)
    assert turn
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "long-release"}, a["token"])
    monkeypatch.setenv("TICO_VERSION", "0.6.501")
    version(api, a)
    version(api, b)
    assert wanted(api, a) == "0.6.501"
    assert wanted(api, b) == "0.6.500"
    version(api, a, state="waiting")
    assert post(api, f"attempts/{turn['id']}/renew", {}, a["token"])["lease_until"] > H.now()
    with cloud.store.read() as c:
        assert [r["id"] for r in scheduler.options(c, pid, "ops")] == [b["runner_id"]]
        member = scheduler.fleet(c, pid, cloud.at[0])[a["runner_id"]]
        assert compute_pool.slot_admission(c, cloud.execution, member) is None
        assert compute_pool.slot_admission(c, cloud.execution, member, burst=True) is None
        assert c.execute("SELECT state FROM attempts WHERE id=?", (turn["id"],)).fetchone()[0] in ("leased", "running")
    post(api, "chat/ops", {"text": "No new claim on the updating worker"})
    with cloud.store.read() as c:
        waits = start_places.summary(c, a["runner_id"], cloud.store.settings)["waits"]
        assert any(w.get("code") == "updating" for w in waits)
    assert "paused" in post(api, "jobs/claim", {"start_places": True}, token=a["token"])
    post(api, "chat/finance", {"text": "Independent check"})
    ready(api, b, ["finance"])
    assert claim(api, b)
    post(
        api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "text": "Finished", "last_seq": 0}, a["token"]
    )
    version(api, a, "0.6.501", "updating")
    version(api, b)
    assert wanted(api, b) == "0.6.500"
    version(api, a, "0.6.501")
    version(api, b)
    assert wanted(api, b) == "0.6.501"


def test_busy_pool_member_keeps_claiming_until_quiet_or_the_notice_deadline(cloud, monkeypatch):
    from backend import runner_versions

    api = cloud.api
    monkeypatch.setenv("TICO_VERSION", "0.6.500")
    pid = pool(api)
    busy, spare = add(api, pid), add(api, pid)
    host(api, pid, busy, "ops", "finance")
    version(api, busy)
    version(api, spare)
    post(api, "chat/ops", {"text": "Long turn"})
    ready(api, busy, ["ops", "finance"])
    first = claim(api, busy)
    post(api, f"attempts/{first['id']}/started", {"thread_id": "long"}, busy["token"])
    post(api, "chat/finance", {"text": "A queued review"})
    monkeypatch.setenv("TICO_VERSION", "0.6.501")
    version(api, busy)
    assert wanted(api, busy) == "0.6.500"
    version(api, spare)
    assert wanted(api, spare) == "0.6.501"
    version(api, spare, "0.6.501")
    ready(api, busy, ["ops", "finance"])
    second = claim(api, busy)
    assert second and second["id"] != first["id"]
    version(api, busy)
    assert wanted(api, busy) == "0.6.500"
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_versions SET outdated_since=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-runner_versions.NUDGE_AFTER_S - 1), busy["runner_id"]),
        )
    version(api, busy)
    assert wanted(api, busy) == "0.6.501"

    # An old grant cannot start a new drain on the next release.
    version(api, busy, "0.6.501")
    monkeypatch.setenv("TICO_VERSION", "0.6.502")
    assert wanted(api, busy) == "0.6.501"
    version(api, busy, "0.6.501")
    assert wanted(api, busy) == "0.6.501"
    monkeypatch.setenv("TICO_VERSION", "0.6.530")
    assert wanted(api, busy) == "0.6.530"


def test_requested_restart_still_skips_busy_wait_after_peer_finishes(cloud, monkeypatch):
    api = cloud.api
    monkeypatch.setenv("TICO_VERSION", "0.6.500")
    pid = pool(api)
    busy, peer = add(api, pid), add(api, pid)
    host(api, pid, busy, "ops", "finance")
    version(api, busy)
    version(api, peer)
    post(api, "chat/ops", {"text": "Long turn"})
    ready(api, busy, ["ops", "finance"])
    first = claim(api, busy)
    post(api, f"attempts/{first['id']}/started", {"thread_id": "long"}, busy["token"])
    post(api, "chat/finance", {"text": "A queued review"})
    monkeypatch.setenv("TICO_VERSION", "0.6.501")
    version(api, peer, state="waiting")

    post(api, f"computers/{busy['runner_id']}/restart", {})
    body = dict(version="test", platform="test", release="0.6.500", kind="docker", update={"state": "idle"})
    assert post(api, "runners/heartbeat", body, token=busy["token"])["restart"]
    since = H.now()
    body["restart"] = {"since": since}
    assert not post(api, "runners/heartbeat", body, token=busy["token"]).get("restart")
    assert wanted(api, busy) == "0.6.500"

    version(api, peer, "0.6.501")
    assert not post(api, "runners/heartbeat", body, token=busy["token"]).get("restart")
    assert wanted(api, busy) == "0.6.501"


def test_update_stall_and_compatibility_escape(cloud, monkeypatch):
    api = cloud.api
    monkeypatch.setenv("TICO_VERSION", "0.6.501")
    pid = pool(api)
    a, b = add(api, pid), add(api, pid)
    version(api, a)
    version(api, b)
    assert wanted(api, b) == "0.6.500"
    version(api, a, state="blocked")
    version(api, b)
    assert wanted(api, b) == "0.6.501"
    version(api, a)
    assert wanted(api, a) == "0.6.500"
    monkeypatch.setenv("TICO_VERSION", "0.6.520")
    assert wanted(api, a) == "0.6.520"


def test_restart_grace_survives_offline_and_does_not_stall_forever(cloud, monkeypatch):
    api = cloud.api
    monkeypatch.setenv("TICO_VERSION", "0.6.501")
    pid = pool(api)
    a, b = add(api, pid), add(api, pid)
    version(api, a, state="updating")
    away(api, a, 180)
    version(api, b)
    assert wanted(api, b) == "0.6.500"
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_versions SET reported_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-601), a["runner_id"]),
        )
    away(api, a, 601)
    version(api, b)
    assert wanted(api, b) == "0.6.501"


def test_a_full_owned_machine_counts_only_ready_jobs_in_pool_pressure(cloud):
    api = cloud.api
    pid = pool(api)
    local = add(api, pid)
    host(api, pid, local, "ops")
    saturate_base(api, cloud.store, local)
    post(api, "chat/ops", {"text": "Waiting to review"})
    at = cloud.at[0] + CM.BURST_WAIT + 1
    with cloud.store.transaction() as c:
        assert pressure.queued_at_capacity(c, cloud.at[0], cloud.execution) == set()
        assert pressure.queued_at_capacity(c, at, cloud.execution) == {pid}
        c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (local["runner_id"],))
        assert pressure.queued_at_capacity(c, at, cloud.execution) == set(), "a paused computer is not a full one"
        c.execute("UPDATE runners SET turns_at_once=1 WHERE id=?", (local["runner_id"],))
        c.execute("UPDATE bots SET state='paused' WHERE id='ops'")
        assert pressure.queued_at_capacity(c, at, cloud.execution) == set()


def test_a_base_full_of_routine_work_asks_for_another_and_takes_no_more_of_it(cloud):
    """39 of 40 places: the last is a person's, so queued routine work is Pool pressure, and a person's message, which
    can still start there, is not."""
    api, pid = cloud.api, pool(cloud.api)
    base = add(api, pid)
    host(api, pid, base, "ops")
    saturate_base(api, cloud.store, base)
    message = post(api, "chat/ops", {"text": "Waiting to review"})["id"]
    at = cloud.at[0] + CM.BURST_WAIT + 1
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=40 WHERE id=?", (base["runner_id"],))
        c.executemany(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,lane) VALUES(?,'finance',?,'running',?,?)",
            [(f"full-{n}", base["runner_id"], H.now(), f"task:{n}") for n in range(38)],
        )

        def row():
            return dict(c.execute("SELECT * FROM runners_with_state WHERE id=?", (base["runner_id"],)).fetchone())

        def waiting():
            return pressure.queued_at_capacity(c, at, cloud.execution)

        assert waiting() == set(), "a person's message still has its place"
        assert not scheduler.has_capacity(c, {**row(), "disk": None}, slow_disk=True)
        c.execute("UPDATE messages SET sender_id='bot:finance' WHERE id=?", (message,))
        assert waiting() == {pid}
        c.execute("UPDATE attempts SET state='completed' WHERE id='full-0'")
        assert waiting() == set() and scheduler.has_capacity(c, {**row(), "disk": None}, slow_disk=True)
        c.execute("UPDATE messages SET sender_id='human:ana' WHERE id=?", (message,))
        c.execute("UPDATE attempts SET state='running' WHERE id='full-0'")
        c.execute("UPDATE runners SET turns_at_once=39 WHERE id=?", (base["runner_id"],))
        assert waiting() == {pid}, "none of the hard limit is left for the person either"


def test_disk_floor_rescues_queued_work_on_a_warm_peer_only(cloud):
    api = cloud.api
    pid = pool(api)
    src = add(api, pid, 70, base_computer(cloud, CM.SHARED, 70))
    dst = add(api, pid, 70)
    host(api, pid, src, "ops")
    report(api, src, 10, "ops")
    work(cloud)
    balance(cloud)
    assert where(api) == src["runner_id"]  # A warning alone must not move a live queue.
    report(api, src, 4, "ops")
    report(api, dst, 10)
    balance(cloud)
    assert where(api) == src["runner_id"]
    report(api, dst, 70)
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO assignment_pins(bot) VALUES('ops')")
    balance(cloud)
    assert where(api) == src["runner_id"]
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignment_pins WHERE bot='ops'")
    slow_disk(api, dst)  # Its turn can run on a slow disk, and not at all where it is.
    balance(cloud)
    assert where(api) == dst["runner_id"]
    ready(api, dst, ["ops"])
    assert claim(api, dst, "ops") is not None
    assert claim(api, src, "ops") is None


def member_made(cloud, bot, person="cara"):
    with cloud.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id=?,created_by=? WHERE bot=?", (person, "human:" + person, bot))


def opened_to_members(cloud, r, accepts):
    post(cloud.api, f"computers/{r['runner_id']}/member-bots", {"accepts": accepts})


def delivered(cloud, r):
    who = Identity("runner:" + r["runner_id"], "runner", runner_id=r["runner_id"])
    with cloud.store.read() as c:
        return [a["bot"] for a in cloud.execution.assigned(c, who)]


def test_transfer_and_assigned_agree_on_member_consent(cloud, monkeypatch):
    """A computer that stops taking members' bots between a move's choice and its commit gets none, and what the
    computer is told to run is what its claim hands out."""
    api, execution = cloud.api, cloud.execution
    pid = pool(api)
    src, shut, spare = [add(api, pid, 70, runner(api, "ben", label=name)) for name in ("Source", "Shut", "Spare")]
    member_made(cloud, "cpo")
    host(api, pid, src, "cpo")
    report(api, src, 70, "cpo")
    real = execution.assign

    def flips(c, who, bot, body, **kw):
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (shut["runner_id"],))
        return real(c, who, bot, body, **kw)

    monkeypatch.setattr(execution, "assign", flips)
    with cloud.store.transaction() as c:
        fleet = scheduler.fleet(c, pid, cloud.at[0])
        here, there = fleet[src["runner_id"]], fleet[shut["runner_id"]]
        assert scheduler.ranked(c, "cpo", [there], cloud.at[0]) == [there]
        assert not scheduler.transfer(c, execution, here, [there], "drain", cloud.at[0])
    monkeypatch.undo()
    assert where(api, "cpo") == src["runner_id"]
    # Its owner's right to place it by hand is not Tico's: the closed computer is not offered at all now.
    opened_to_members(cloud, shut, False)
    with cloud.store.read() as c:
        assert shut["runner_id"] not in {m["id"] for m in scheduler.options(c, pid, "cpo")}
        for bot in ("cpo", "ops"):  # the rule reads the stored records as Auth reads its own
            assert can_run(c, bot, c.execute("SELECT * FROM runners WHERE id=?", (spare["runner_id"],)).fetchone()) is (
                execution.auth.member_bot(c, bot)
            )
    ready(api, src, ["cpo"])
    work(cloud, "cpo")
    opened_to_members(cloud, src, False)
    assert delivered(cloud, src) == [] and claim(api, src) is None
    asked = {"runner_id": src["runner_id"], "expected_generation": 1}
    refused = api.post("/api/v2/bots/cpo/assignment", json=asked, headers=headers("cara-test"))
    assert refused.json()["error"]["code"] == "computer_closed"
    # An admin who puts it there by name means it: the same closed computer delivers and starts it.
    post(api, "bots/cpo/assignment", asked, token="ben-test")
    assert delivered(cloud, src) == ["cpo"]
    ready(api, src, ["cpo"])
    assert claim(api, src, "cpo")["bot"] == "cpo"


def test_closing_the_owners_mac_stops_a_members_bot_until_an_admin_places_it_there(cloud):
    api, execution = cloud.api, cloud.execution
    mac = enroll(api, "Owner Mac", "darwin")
    runner(api, label="Server")
    member_made(cloud, "cpo")
    with cloud.store.transaction() as c:
        body = SimpleNamespace(runner_id=mac["runner_id"], expected_generation=0)
        execution.assign(c, execution.auth.owner_identity(c), "cpo", body, automatic=True)
    ready(api, mac, ["cpo"])
    work(cloud, "cpo")
    assert delivered(cloud, mac) == ["cpo"]

    def close(accepts=False):
        opened_to_members(cloud, mac, accepts)

    def confirm():
        bot = get(api, "bots/cpo")
        asked = {"runner_id": mac["runner_id"], "expected_revision": bot["revision"], "expected_generation": 1}
        return post(api, "bots/cpo/placement", asked, token="ben-test")

    def chosen():
        with cloud.store.read() as c:
            return [r[0] for r in c.execute("SELECT value FROM registry_metadata WHERE key GLOB 'closed-computer*'")]

    close()
    assert delivered(cloud, mac) == [] and claim(api, mac) is None, "Tico's own choice does not outlast the consent"
    assert confirm()["assignment"]["generation"] == 1, "the bot is already there: nothing restarts"
    close()  # closed already: the admin's choice stands
    assert delivered(cloud, mac) == ["cpo"] and claim(api, mac, "cpo")["bot"] == "cpo"
    close(True)
    close()
    assert (delivered(cloud, mac), chosen()) == ([], []), "opening it forgets who was let in while it was closed"
    for asked, kept in (({}, []), ({"computer": "Owner Mac"}, [mac["runner_id"]])):
        assert post(api, "bots/cpo/place", asked, token="ben-test")["already"]
        assert chosen() == kept, "only naming the computer lets the bot stay"
    with cloud.store.transaction() as c:
        computers.revoke(c, "human:ana", mac["runner_id"])
    assert chosen() == []


def test_the_upgrade_keeps_members_bots_already_on_the_owners_closed_computer(cloud):
    api = cloud.api
    mac = runner(api, label="Owner computer")
    overflow = runner(api, label="Overflow")
    for bot in ("cpo", "finance"):
        member_made(cloud, bot)
        assign(api, mac, bot)
    assign(api, mac, "ops")
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (mac["runner_id"],))
    assert delivered(cloud, mac) == ["ops"]
    [path] = migrations.DIRECTORY.glob("*_closed_computer_placements.sql")
    lent = {"bot": "finance", "runner_id": overflow["runner_id"], "base_runner": mac["runner_id"]}
    with cloud.store.transaction() as c:
        assert compute_pool.move(c, lent, 2)
        c.execute(path.read_text())
        compute_pool.recall(c, overflow["runner_id"])
    assert delivered(cloud, mac) == ["cpo", "finance", "ops"]


def test_a_bots_own_cloud_machine_and_an_overflow_computer_take_a_members_bot(cloud):
    api = cloud.api
    member_made(cloud, "cpo")
    adopt(cloud, "cpo", "own")
    work(cloud, "cpo")
    own = enroll_made(cloud, "cpo")
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key GLOB 'closed-computer*'")
    assert delivered(cloud, own) == ["cpo"]
    overflow = runner(api, label="Overflow")
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (overflow["runner_id"],))
        row = c.execute("SELECT * FROM runners WHERE id=?", (overflow["runner_id"],)).fetchone()
        assert not can_run(c, "cpo", row, placed=True)
        c.execute(
            "INSERT INTO cloud_machines(bot,state,placement,runner_id) VALUES('_burst:1','running','own',?)",
            (row["id"],),
        )
        assert can_run(c, "cpo", row, placed=True) and not can_run(c, "cpo", row, automatic=True)


def enroll(api, label, platform, operator="ana", device=None):
    code = post(api, "enrollments", {"operator": operator})["code"]
    body = {"code": code, "label": label, "platform": platform, **({"device_id": device} if device else {})}
    return post(api, "runners/enroll", body)


def accepts(api, r):
    with api.app.state.store.read() as c:
        return bool(c.execute("SELECT accepts_member_bots FROM runners WHERE id=?", (r["runner_id"],)).fetchone()[0])


def test_personal_mac_default_private_with_peer_and_open_when_sole_host(api):
    execution = api.app.state.execution

    def placeable(bot="cpo"):
        with api.app.state.store.read() as c:
            return [r["id"] for r in placement.candidates(c, bot)]

    first = enroll(api, "Ana Mac", "darwin", device="a" * 64)
    mac = first["runner_id"]
    assert accepts(api, first) and placeable() == [mac], "the only computer takes everything"
    server = enroll(api, "Server", "linux")
    assert accepts(api, server) and accepts(api, first), "a computer joining changes no other"
    second = enroll(api, "Ben PC", "windows", "ben")
    assert not accepts(api, second)
    again = enroll(api, "Ana Mac", "darwin", device="a" * 64)
    assert accepts(api, again), "the same device keeps what it had"
    for r in (first, second, server):
        heartbeat(api, r, bots={})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), again["runner_id"]))
        c.execute("DELETE FROM assignments WHERE bot IN ('cpo','botops')")
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('ops',?,1,?,'t') "
            "ON CONFLICT(bot) DO UPDATE SET runner_id=excluded.runner_id",
            (mac, H.now()),
        )
        c.execute(
            "INSERT OR IGNORE INTO bots(id,slug,display_name,state) VALUES('botops','agent-ops','Agent Ops','active')"
        )
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('botops',?,1,?,'t')",
            (mac, H.now()),
        )
    assert placeable()[0] == server["runner_id"], "Agent Ops on a busier Mac does not pull new bots onto it"
    with api.app.state.store.transaction() as c:
        built_on.remember(c, "cpo", mac)
    assert placeable()[0] == mac, "unless only that Mac has the checkout"
    # Closed by an admin: Tico no longer picks it, and a person still may.
    post(api, f"computers/{mac}/member-bots", {"accepts": False})
    assert placeable() == [server["runner_id"]]
    post(api, f"computers/{second['runner_id']}/member-bots", {"accepts": True})
    assert set(placeable()) == {server["runner_id"], second["runner_id"]}, "opening one offers it again"
    post(api, f"computers/{second['runner_id']}/member-bots", {"accepts": False})
    pid = pool(api)
    with api.app.state.store.transaction() as c:
        built_on.forget(c, "cpo")
        pools.add(c, pid, server["runner_id"], "human:ana")
        c.execute("UPDATE bots SET state='active' WHERE id='cpo'")
        assert placement.auto_place(c, execution, "cpo") is None, "a Pool's computer is not an unpooled bot's"
        for refused in (mac, server["runner_id"]):
            try:
                body = SimpleNamespace(runner_id=refused, expected_generation=0)
                execution.assign(c, execution.auth.owner_identity(c), "cpo", body, automatic=True)
            except Problem as problem:
                assert problem.code == "computer_private"
            else:
                raise AssertionError("Tico placed a bot where only a person may")
    assert assign(api, first, "cpo")["runner_id"] == mac
    # The company's only computer again: nothing else can take its bots, so it does.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='cpo'")
        c.execute("DELETE FROM compute_pool_members")
        c.execute(
            "UPDATE runners SET revoked_at=? WHERE id IN (?,?)", (H.now(), server["runner_id"], second["runner_id"])
        )
    assert placeable() == [mac]


def test_zero_turns_at_once_pauses_claims_and_starts_and_raising_it_resumes(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    peer = runner(api, label="Peer")
    heartbeat(api, peer, bots={})
    granted = {}
    for name in ("managed", "legacy"):
        post(api, "chat/ops", {"text": name})
        granted[name] = claim(api, machine)
        if name == "managed":
            assert post(api, f"attempts/{granted[name]['id']}/start-place", {}, machine["token"])["reserved"]
        else:
            with api.app.state.store.transaction() as c:
                c.execute("DELETE FROM start_places WHERE attempt_id=?", (granted[name]["id"],))
        if name == "managed":
            post(api, f"computers/{machine['runner_id']}/turns-at-once", {"turns_at_once": 0})
            started = f"attempts/{granted[name]['id']}/started"
            refused = post(api, started, {"thread_id": "t"}, machine["token"], expected=409)
            assert refused["error"]["code"] == "start_wait" and "paused" in str(refused)
            place = post(api, f"attempts/{granted[name]['id']}/start-place", {}, machine["token"])
            assert (place["reserved"], place["waiting"]) == (False, start_places.PAUSED)
            assert claim(api, machine) is None, "a person's message waits too"
            post(api, "chat/ops", {"text": "While it is paused"})
            with api.app.state.store.read() as c:
                [wait] = start_places.summary(c, machine["runner_id"], api.app.state.store.settings)["waits"]
                label = views_machines.queued_label(c, "ops", views_machines.machine(c, "ops"), human=True)[0]
            assert (wait["reason"], label) == (
                start_places.PAUSED,
                "Saved — Test Mac is paused; this starts when it's resumed",
            )
            with api.app.state.store.read() as c:
                assert [r["label"] for r in placement.candidates(c, "cpo")] == ["Peer", "Test Mac"]
            post(api, f"computers/{machine['runner_id']}/turns-at-once", {"turns_at_once": None})
            assert post(api, f"attempts/{granted[name]['id']}/start-place", {}, machine["token"])["reserved"]
            post(api, started, {"thread_id": "t"}, machine["token"])
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE attempts SET state='completed' WHERE id=?", (granted[name]["id"],))
                c.execute("UPDATE jobs SET state='completed' WHERE attempt_id=?", (granted[name]["id"],))
    post(api, f"computers/{machine['runner_id']}/turns-at-once", {"turns_at_once": 0})
    started = f"attempts/{granted['legacy']['id']}/started"
    assert post(api, started, {"thread_id": "t"}, machine["token"], expected=409)["error"]["code"] == "start_wait"


def test_offline_byo_partitions_all_forty_one_waiters(cloud):
    api = cloud.api
    pid = pool(api)
    silent, peer = add(api, pid), add(api, pid)
    host(api, pid, silent, "ops", "finance", "cpo")
    report(api, silent, 70, "ops", "finance", "cpo")
    for bot, jobs in (("ops", 14), ("finance", 9), ("cpo", 18)):
        for n in range(jobs):
            work(cloud, bot, f"Synthetic request {n}")
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO assignment_pins(bot) VALUES('cpo')")
    away(api, silent, 3600)
    with cloud.store.read() as c:
        [before] = health.silent_computers(c)
    assert (before["queued"], before["moved"], before["blocked"]) == (41, 0, 18)
    for _ in range(4):
        report(api, peer, 70)
        balance(cloud)
    assert [where(api, bot) for bot in ("ops", "finance", "cpo")] == [
        peer["runner_id"],
        peer["runner_id"],
        silent["runner_id"],
    ]
    with cloud.store.read() as c:
        [after] = health.silent_computers(c)
        words = health._silent_words(after)
    assert (after["moved"], after["blocked"], after["queued"], after["bots"]) == (23, 18, 18, ["cpo"])
    assert after["moved"] + after["blocked"] == 41
    with cloud.store.transaction() as c:  # a shared Base's moves name its key, not its runner
        c.execute(
            "UPDATE events SET detail=json_set(detail,'$.from','_shared') WHERE action='cloud_machine.base_moved'"
        )
        assert health.silent_computers(c)[0]["moved"] == 0
        c.execute(
            "INSERT INTO cloud_machines(bot,state,placement,runner_id) VALUES('_shared','running','shared',?) "
            "ON CONFLICT(bot) DO UPDATE SET state='running',runner_id=excluded.runner_id",
            (silent["runner_id"],),
        )
        assert health.silent_computers(c)[0]["moved"] == 23
        c.execute("DELETE FROM bot_pools WHERE bot='cpo'")
        assert health.silent_computers(c)[0]["blocked"] == 0, "outside a Pool nothing was going to move"
    assert (
        words
        == "18 jobs queued and 18 of them can't move (pinned, or saved only there) and 23 jobs moved to other computers"
    )


both_pools = pytest.mark.parametrize("name", ["Default", "Production"])


def roomy_company(cloud, max_cpu=64):
    """HQ lists a CPU ceiling with room for several Bases."""
    cloud.hq.caps = {**cloud.hq.caps, "max_cpu": max_cpu}
    cloud.tick(61)


def state(cloud, pid):
    """(count, reason of its last change, {slot: its row}) of this Pool."""
    with cloud.store.read() as c:
        slots = [r[0] for r in c.execute("SELECT bot FROM cloud_machine_pools WHERE pool_id=? ORDER BY bot", (pid,))]
        change = CM._stored_json(c, pressure.scoped(CM.BASES_CHANGE_KEY, pid)) or {}
        return pools.find(c, pid)["tico_machines_count"], change.get("reason"), {k: CM.row(c, k) for k in slots}


def just_changed(cloud, pid, was, to, reason="load"):
    with cloud.store.transaction() as c:
        detail = {"at": cloud.at[0] - 60, "from": was, "to": to, "reason": reason, "by": H.TICO_ACTOR}
        CM._put(c, pressure.scoped(CM.BASES_CHANGE_KEY, pid), detail)


def looked(cloud, looks=()):
    with cloud.store.transaction() as c:
        return scheduler.balance(c, cloud.execution, cloud.at[0], set(looks), True)


@both_pools
def test_off_empties_every_rented_machine_during_a_cooldown(cloud, name):
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto", tico_machines_count=3)
    byo = add(api, pid)
    busy = add(api, pid, paid=base_computer(cloud, "_shared:31", 70, hq=True))
    paused = add(api, pid, paid=base_computer(cloud, "_shared:32", 70, hq=True))
    host(api, pid, busy, "ops")
    report(api, busy, 70, "ops")
    away(api, paused, 3600)
    with cloud.store.transaction() as c:
        CM.save(c, "_shared:32", state="stopped", always_on=0)
        CM.ensure_shared(c, "_shared:33")  # one still to be made
        c.execute("INSERT INTO cloud_machine_pools VALUES('_shared:33',?)", (pid,))
        c.execute("UPDATE compute_pools SET tico_machines_mode='off' WHERE id=?", (pid,))
    cloud.hq.machines["m-_shared:32"]["state"] = "stopped"
    just_changed(cloud, pid, 2, 3)
    cloud.hq.calls.clear()
    with cloud.store.read() as c:
        assert not [m for m in scheduler.options(c, pid, "finance") if m["tier"]], "no new work goes to one"
    for _ in range(3):
        balance(cloud)
        cloud.tick(60)
    count, reason, slots = state(cloud, pid)
    assert (count, reason, slots) == (0, "off", {})
    assert where(api) == byo["runner_id"]
    assert cloud.hq.machines["m-_shared:31"]["state"] == cloud.hq.machines["m-_shared:32"]["state"] == "deleted"
    assert not {"create", "start"} & set(cloud.hq.actions())


@both_pools
def test_off_keeps_a_machine_that_holds_the_only_copy_of_work_and_says_so(cloud, name):
    api = cloud.api
    pid = pool(api, name)
    add(api, pid)
    base = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70, hq=True))
    host(api, pid, base, "ops")
    report(api, base, 70)  # its checkout was never published
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_mode": "off"})

    def told():
        balance(cloud)
        return next(m for m in get(api, f"pools/{pid}")["members"] if m["runner_id"] == base["runner_id"])

    assert told()["draining"] and "not on GitHub" in told()["blocked"]
    assert not cloud.row(CM.SHARED)["deleting"] and where(api) == base["runner_id"]
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at) VALUES('live','ops',?,'running',?)",
            (base["runner_id"], H.now()),
        )
    assert "still running" in told()["blocked"]
    asked = {"runner_id": base["runner_id"]}
    assert "rents no Tico machines" in post(api, f"pools/{pid}/members", asked, expected=409)["error"]["detail"]
    with cloud.store.transaction() as c:  # an agent the Pool does not count, which keeps the machine all the same
        c.execute("DELETE FROM attempts WHERE id='live'")
        c.execute("DELETE FROM bot_pools WHERE bot='ops'")
    assert "still set to run here" in told()["blocked"] and not cloud.row(CM.SHARED)["deleting"]


@pytest.mark.parametrize("policy", [("off", 1), ("fixed", 0)], ids=["off", "none counted"])
def test_nothing_makes_the_shared_machine_of_a_default_pool_that_rents_none(cloud, policy):
    """Its slot is gone once it is emptied: the Pool's setting still answers for the machine's key."""
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, "Default", tico_machines_mode="auto", tico_machines_count=1)
    add(api, pid, paid=base_computer(cloud, CM.SHARED, 70, hq=True))
    mode, company = policy
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_mode": mode, "tico_machines_count": 0})
        CM.set_bases(c, company)
    for _ in range(4):
        balance(cloud)
        cloud.tick(61)
    assert state(cloud, pid)[2] == {} and cloud.hq.machines["m-_shared"]["state"] == "deleted"
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM cloud_machines WHERE bot=?", (CM.SHARED,))  # as on a company that never had one
        assert not CM.adopt(c, "ops") and CM.row(c, "ops") is None
        assert not CM.signin_wake(c, cloud.store.settings)
    cloud.hq.calls.clear()
    refused = post(api, "bots/ops/cloud-machine", {"placement": "shared"}, token="ana-test", expected=409)
    assert "rents no Tico machines" in refused["error"]["detail"]
    with cloud.store.transaction() as c:  # an agent set to run there before
        scheduler.reserve(c, "finance", CM.SHARED, "human:ana")
        CM.ensure_shared(c)
    work(cloud, "finance")
    for _ in range(2):
        balance(cloud)
        cloud.tick(61)
    assert cloud.hq.actions() == []
    assert state(cloud, pid)[0] == 0
    with cloud.store.read() as c:
        assert pools.find(c, pid)["tico_machines_mode"] == mode, "a row made for the machine turns nothing on"


def test_an_automatic_default_pool_at_none_adds_a_base_for_work_of_an_agent_in_no_pool(cloud):
    roomy_company(cloud)
    pid = pool(cloud.api, "Default", tico_machines_mode="auto")
    with cloud.store.transaction() as c:
        assert placement.auto_place(c, cloud.execution, "ops") is None and CM.row(c, "ops") is None
    work(cloud)
    looked(cloud, ["up"])
    count, reason, slots = state(cloud, pid)
    assert (count, reason, list(slots)) == (1, "work", [CM.SHARED])
    with cloud.store.read() as c:
        assert CM.members(c, CM.SHARED) == ["ops"]
    cloud.tick(60)
    assert "create" in cloud.hq.actions()


def unpooled_work(cloud, own=True):
    """An automatic default Pool at none, and queued work of an agent in no Pool. `own`: the Pool has a computer of the
    company's own online with room, which never takes that agent."""
    roomy_company(cloud)
    pid = pool(cloud.api, "Default", tico_machines_mode="auto")
    if own:
        add(cloud.api, pid)
    work(cloud)
    return pid


def swept(cloud):
    with cloud.store.transaction() as c:
        placement.sweep(c, cloud.execution)


def test_a_pools_own_computer_online_keeps_no_base_from_an_agent_in_no_pool(cloud):
    pid = unpooled_work(cloud)
    swept(cloud)
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM assignments WHERE bot='ops'").fetchone()
    looked(cloud, ["up"])
    assert state(cloud, pid)[:2] == (1, "work")
    computer = enroll_made(cloud, CM.SHARED)
    ready(cloud.api, computer, ["ops"])
    cloud.tick(60)
    assert claim(cloud.api, computer, "ops")["bot"] == "ops"
    looked(cloud, ["up"])
    assert state(cloud, pid)[0] == 1


@pytest.mark.parametrize(
    ("pool_computer", "own_machine"),
    [(False, False), (True, False), (False, True)],
    ids=["nothing else", "a Pool computer online", "its own machine asleep"],
)
def test_an_agent_in_no_pool_runs_after_the_base_made_for_it_was_refused(cloud, pool_computer, own_machine):
    pid = unpooled_work(cloud, own=pool_computer)
    looked(cloud, ["up"])
    with cloud.store.transaction() as c:
        assert CM.members(c, CM.SHARED) == ["ops"]
        if own_machine:  # from before a person moved it to the shared one
            CM.save(c, "ops", machine_id="m-ops", state="stopped")
    refusing(cloud, pid, "size_unavailable", 409)
    looked(cloud)
    assert state(cloud, pid) == (0, "create_failed", {}), "it holds up no slot"
    assert not writes(cloud, ()), "and has no look write again"
    if own_machine:
        row = cloud.row("ops")
        assert (row["mode"], row["placement"], row["machine_id"]) == ("cloud", "own", "m-ops")
        return
    cloud.at[0] += 6 * 3600 + 60
    swept(cloud)
    looked(cloud, ["up"])
    assert state(cloud, pid)[:2] == (1, "work")
    computer = enroll_made(cloud, CM.SHARED)
    ready(cloud.api, computer, ["ops"])
    cloud.tick(60)
    assert claim(cloud.api, computer, "ops")["bot"] == "ops"


def test_an_agent_in_no_pool_leaves_a_failed_slot_for_a_base_that_is_up(cloud):
    roomy_company(cloud)
    pid = pool(cloud.api, "Default", tico_machines_mode="auto", tico_machines_count=2)
    up = add(cloud.api, pid, paid=base_computer(cloud, CM.SHARED, 70, hq=True))
    with cloud.store.transaction() as c:
        CM.ensure_shared(c, "_shared:2")
        CM.save(c, "_shared:2", problem="hq:size_unavailable")
        c.execute("INSERT INTO cloud_machine_pools VALUES('_shared:2',?)", (pid,))
        scheduler.reserve(c, "ops", "_shared:2", "human:ana")
    looked(cloud)
    count, reason, slots = state(cloud, pid)
    assert (count, reason, list(slots)) == (1, "create_failed", [CM.SHARED])
    cloud.tick(60)
    assert where(cloud.api) == up["runner_id"]


@both_pools
def test_a_full_disk_adds_a_base_with_no_bot_to_move_and_its_queue_follows(cloud, name):
    """Under the turn floor (5 percent, 5 GB) the only bot has work queued, so nothing can move to a new Base first."""
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto")
    src = add(api, pid, 4)
    host(api, pid, src, "ops")
    report(api, src, 4, "ops")
    work(cloud)
    balance(cloud)
    cloud.at[0] += 2 * 3600 + 60
    report(api, src, 4, "ops")
    balance(cloud)
    count, reason, slots = state(cloud, pid)
    assert (count, reason) == (1, "disk_critical")
    [key] = slots
    with cloud.store.read() as c:
        assert CM.members(c, key) == [] and where(api) == src["runner_id"]
    new = enroll_made(cloud, key)
    add(api, pid, 90, new)
    report(api, src, 4, "ops")
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key GLOB ?", (bases.MOVED_KEY + "*",))
    balance(cloud)
    assert where(api) == new["runner_id"]
    ready(api, new, ["ops"])
    assert claim(api, new, "ops")["bot"] == "ops"
    assert state(cloud, pid)[0] == 1


@both_pools
def test_a_floor_is_made_with_no_bot_at_all(cloud, name):
    roomy_company(cloud)
    pid = pool(cloud.api, name, tico_machines_mode="auto", tico_machines_min=2)
    for made in (1, 2):
        for _ in range(3):
            balance(cloud)
            cloud.tick(60)
        assert cloud.hq.actions().count("create") == 2, made
    count, _, slots = state(cloud, pid)
    assert count == 2 and len(slots) == 2


def refusing(cloud, pid, *answers, ticks=1):
    cloud.hq.fail["create"] = CM.Refused(*answers)
    for _ in range(ticks):
        cloud.tick(60)
    cloud.hq.fail.clear()


@both_pools
def test_a_refused_base_gives_back_only_its_own_slot_and_the_job_it_was_for(cloud, name):
    cloud.hq.caps = {**cloud.hq.caps, "max_cpu": 64}
    pid, own = pool_short_of_room(cloud, name, tico_machines_mode="auto")
    found = job(cloud, pid, disk_gb=60)
    waited(cloud, found)
    assert machines(cloud, pid) == 1
    [key] = state(cloud, pid)[2]

    def bought():
        with cloud.store.read() as c:
            return c.execute("SELECT added FROM compute_jobs WHERE id=?", (found,)).fetchone()[0]

    assert bought() == 1
    refusing(cloud, pid, "size_unavailable", 409)
    looked(cloud)
    count, reason, slots = state(cloud, pid)
    assert (count, reason, slots, bought()) == (0, "create_failed", {}, 0)
    looked(cloud, ["up"])
    assert state(cloud, pid)[0] == 0, "it is not asked for again at every look"
    cloud.at[0] += 6 * 3600 + 60
    takes_jobs(cloud, own, free=40)
    look(cloud, pid)
    waited(cloud, found)
    looked(cloud, ["up"])
    assert state(cloud, pid)[:2] == (1, "job") and bought() == 1
    assert list(state(cloud, pid)[2]) == [key]


@both_pools
def test_a_refused_floor_slot_stays_wanted_and_stops_no_other_slot(cloud, name):
    roomy_company(cloud)
    pid = pool(cloud.api, name, tico_machines_mode="auto", tico_machines_min=1)
    balance(cloud)
    refusing(cloud, pid, "size_unavailable", 409)
    [key] = state(cloud, pid)[2]
    assert scale.slot_failed(cloud.row(key))
    balance(cloud)
    assert state(cloud, pid)[0] == 1 and list(state(cloud, pid)[2]) == [key], "the floor is a person's word"
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_min": 2})
    balance(cloud)
    assert state(cloud, pid)[0] == 2 and len(state(cloud, pid)[2]) == 2
    cloud.tick(3600)
    balance(cloud)
    cloud.tick(60)
    assert all(row["machine_id"] for row in state(cloud, pid)[2].values()), "both are made once HQ can"


@both_pools
def test_a_failed_floor_slot_adds_no_other_for_what_waits(cloud, name):
    cloud.hq.caps = {**cloud.hq.caps, "max_cpu": 64}
    pid, own = pool_short_of_room(cloud, name, tico_machines_mode="auto", tico_machines_min=1)
    balance(cloud)
    [key] = state(cloud, pid)[2]
    with cloud.store.transaction() as c:
        CM.save(c, key, problem="no_enroll", enroll_fails=CM.ENROLL_TRIES)
    cloud.at[0] += 6 * 3600 + 60
    takes_jobs(cloud, own, free=40)
    waited(cloud, job(cloud, pid, disk_gb=60))
    with cloud.store.read() as c:
        assert compute_jobs.wants_machine(c, pools.find(c, pid)), "something does wait for a machine"
    for _ in range(2):
        looked(cloud, ["up"])
    assert state(cloud, pid)[0] == 1 and list(state(cloud, pid)[2]) == [key]


@both_pools
def test_a_failed_slot_that_cannot_be_given_up_yet_writes_nothing(cloud, name):
    """An agent out on an overflow computer still counts the slot as its Base."""
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto", tico_machines_count=1)
    out = runner(api, label="overflow")
    assign(api, out, "ops")
    with cloud.store.transaction() as c:
        scheduler.reserve(c, "ops", CM.SHARED, "human:ana")
        CM.ensure_shared(c)
        CM.save(c, CM.SHARED, problem="hq:size_unavailable")
        c.execute("INSERT INTO cloud_machine_pools VALUES(?,?)", (CM.SHARED, pid))
        c.execute(
            "INSERT INTO cloud_machines(bot,mode,placement,runner_id,state) VALUES('_burst:1','cloud','own',?,'running')",
            (out["runner_id"],),
        )
    assert not writes(cloud, ()), "a look that would change nothing opens no write"
    assert not looked(cloud) and state(cloud, pid)[:2] == (1, None)
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM cloud_machines WHERE bot='_burst:1'")
    assert writes(cloud, ()) and looked(cloud)
    assert state(cloud, pid) == (0, "create_failed", {})


@both_pools
def test_an_unanswered_create_keeps_its_slot_until_hq_lists_it(cloud, name):
    roomy_company(cloud)
    pid = pool(cloud.api, name, tico_machines_mode="auto", tico_machines_count=1)
    just_changed(cloud, pid, 0, 1)
    looked(cloud)
    with cloud.store.transaction() as c:
        slot = scale._CM().base_keys(CM.BASES_MOST + 1)[-1]
        CM.ensure_shared(c, slot)
        c.execute("INSERT OR IGNORE INTO cloud_machine_pools VALUES(?,?)", (slot, pid))
        CM.save(c, slot, create_asked_at=cloud.at[0], problem="hq:timeout")
    assert not scale.slot_failed(cloud.row(slot))
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_mode": "off"})
    looked(cloud)
    assert slot in state(cloud, pid)[2], "it may exist, so nothing forgets it"
    with cloud.store.read() as c:
        member = scheduler.fleet(c, pid, cloud.at[0])[slot]
        assert "whether this machine was made" in scheduler.blocked(c, member)
        paid = {k: m for k, m in scheduler.fleet(c, pid, cloud.at[0]).items() if not m["id"]}
        assert not [m for m in paid.values() if scheduler.available(c, m)]
    with cloud.store.transaction() as c:
        CM.save(c, slot, create_asked_at=None)
    looked(cloud)
    assert slot not in state(cloud, pid)[2]


def test_a_drained_base_lets_go_of_bots_that_run_elsewhere(cloud):
    api = cloud.api
    pid = pool(api, tico_machines_mode="fixed", tico_machines_count=1)
    byo = add(api, pid)
    host(api, pid, byo, "ops")
    with cloud.store.transaction() as c:
        for bot in ("ops", "finance"):  # one runs on BYO, one nowhere
            pools.set_bot(c, bot, pid, "human:ana")
            scheduler.reserve(c, bot, CM.SHARED, "human:ana")
        CM.ensure_shared(c)
        c.execute("INSERT INTO cloud_machine_pools VALUES(?,?)", (CM.SHARED, pid))
        CM.save(c, CM.SHARED, problem="hq:size_unavailable")
        pools.update(c, pid, {"tico_machines_mode": "off"})
    assert writes(cloud, ()), "there is something to do"
    looked(cloud)
    with cloud.store.read() as c:
        assert CM.members(c, CM.SHARED) == []
        assert not c.execute("SELECT 1 FROM cloud_machine_pools").fetchone()
    assert where(api) == where(api, "finance") == byo["runner_id"]


def stuck_slot(cloud, name, slots):
    """A Pool of `slots` rented machines and one computer of its own, whose first slot HQ will not make while finance
    still waits for it: (Pool, the computer)."""
    roomy_company(cloud)
    pid = pool(cloud.api, name, tico_machines_mode="fixed", tico_machines_count=slots)
    own = add(cloud.api, pid)
    host(cloud.api, pid, own, "ops")
    with cloud.store.transaction() as c:
        pools.set_bot(c, "finance", pid, "human:ana")
        scheduler.reserve(c, "finance", CM.SHARED, "human:ana")
        CM.ensure_shared(c)
        c.execute("INSERT INTO cloud_machine_pools VALUES(?,?)", (CM.SHARED, pid))
        CM.save(c, CM.SHARED, problem="hq:size_unavailable")
    return pid, own


@both_pools
def test_an_agent_every_home_refuses_holds_up_nothing_else_in_its_pool(cloud, name):
    pid, own = stuck_slot(cloud, name, 2)

    def kept(on):
        with cloud.store.transaction() as c:
            inbox_isolation.set_inbox_only(c, own["runner_id"], on, views.roster(c))

    def waiting():
        with cloud.store.read() as c:
            return CM.members(c, CM.SHARED)

    kept(True)  # the only home, and it refuses finance
    looked(cloud)
    assert len(state(cloud, pid)[2]) == 2, "the Pool's other machine is still made"
    assert waiting() == ["finance"]
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_mode": "off"})
    for _ in range(3):
        looked(cloud)
    assert list(state(cloud, pid)[2]) == [CM.SHARED] and waiting() == ["finance"]
    assert not looked(cloud), "a slot that cannot empty yet is no change, so the Pool's gentle moves go on"
    assert not writes(cloud, ())
    kept(False)
    assert looked(cloud) and waiting() == []
    assert where(cloud.api, "finance") == own["runner_id"]


def test_a_refused_placement_takes_no_writer_where_inbox_computers_were_never_stored(cloud):
    _, own = stuck_slot(cloud, "Default", 1)

    def stored():
        with cloud.store.read() as c:
            return c.execute("SELECT value FROM registry_metadata WHERE key=?", (inbox_isolation.KEY,)).fetchone()

    with cloud.store.transaction() as c:
        finance = BS.read(c, "finance")
        BS.write(c, "finance", {**finance, "folder": H.bot_folder("ops", BS.read(c, "ops"))})  # taken there by ops
        c.execute("DELETE FROM registry_metadata WHERE key=?", (inbox_isolation.KEY,))
    assert not writes(cloud, ())
    assert not looked(cloud) and stored() is None
    with cloud.store.transaction() as c:
        BS.write(c, "finance", finance)
    assert looked(cloud) and stored() is not None
    assert where(cloud.api, "finance") == own["runner_id"]


@both_pools
def test_work_no_computer_can_take_adds_a_base_and_goes_there(cloud, name):
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto")
    lost = add(api, pid)
    host(api, pid, lost, "ops")
    work(cloud)
    away(api, lost, 300)
    looked(cloud, ["up"])
    assert state(cloud, pid)[0] == 0, "it may only have restarted"
    away(api, lost, 3600)
    looked(cloud, ["up"])
    count, reason, slots = state(cloud, pid)
    assert (count, reason, len(slots)) == (1, "work", 1)
    looked(cloud, ["up"])
    assert state(cloud, pid)[0] == 1, "one on its way is counted"


@pytest.mark.parametrize("offered", [True, False])
def test_a_docker_job_gets_a_first_base_only_where_hq_says_docker_runs(cloud, offered):
    cloud.hq.sizes = [{**size, "disk_gb": 100, "docker": offered} for size in SIZES]
    cloud.tick(3600)
    pid = pool(cloud.api, tico_machines_mode="auto")
    own = add(cloud.api, pid, 40)
    takes_jobs(cloud, own, free=40)
    found = job(cloud, pid, disk_gb=60)
    with cloud.store.transaction() as c:
        c.execute("UPDATE compute_jobs SET docker=1 WHERE id=?", (found,))
    waited(cloud, found)
    assert machines(cloud, pid) == int(offered)


def test_waiting_turns_add_a_base_with_no_overflow(cloud):
    """Work waiting at a computer with no place left counts alone, whether or not overflow ran."""
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, tico_machines_mode="auto", burst_enabled=0)
    local = add(api, pid)
    host(api, pid, local, "ops")
    saturate_base(api, cloud.store, local)
    post(api, "chat/ops", {"text": "Waiting to review"})
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=40 WHERE id=?", (local["runner_id"],))
        assert pressure.queued_at_capacity(c, cloud.at[0] + CM.BURST_WAIT + 1, cloud.execution) == set(), "1 of 40"
        # With the running one, they leave one place: `start_places` may keep the last for a person, so this fills it.
        names = ",".join(
            r[1] for r in c.execute("PRAGMA table_info(attempts)") if r[1] not in ("id", "lane", "token_hash")
        )
        copied = f"INSERT INTO attempts(id,lane,token_hash,{names}) SELECT ?1,?1,?1,{names} FROM attempts WHERE state='running' LIMIT 1"
        c.executemany(copied, [(f"held-{n}",) for n in range(38)])
    at = cloud.at[0] + CM.BURST_WAIT + 1
    with cloud.store.transaction() as c:
        c.execute(copied, ("held-last",))
        assert pressure.queued_at_capacity(c, at, cloud.execution) == {pid}
    for _ in range(scale.SAT_LEAST):
        cloud.at[0] += 60
        cloud.manager.pressure(cloud.at[0])
    with cloud.store.read() as c:
        kept = pressure.ledger(c, cloud.at[0], pid)
        assert sum(b["sat"] for b in kept) >= scale.SAT_LEAST - 1 and not any(b["ovf"] for b in kept)
    cloud.at[0] += 60
    cloud.manager.pressure(cloud.at[0])
    heartbeat(api, local)
    report(api, local, 70)
    looked(cloud, ["up"])
    assert state(cloud, pid)[:2] == (1, "load")


@pytest.mark.parametrize("session_gb,fits", [(5, True), (26, False)])
def test_only_what_the_bots_bring_must_fit_when_a_base_is_removed(cloud, session_gb, fits):
    """The Base left has 30 GB used. The one going has 60 GB used, nearly all system and caches that stay behind."""
    keys = [CM.SHARED, "_shared:2"]
    disks = {
        CM.SHARED: {"total_bytes": 100 * GB, "free_bytes": 70 * GB},
        "_shared:2": {"total_bytes": 100 * GB, "free_bytes": 40 * GB},
    }
    runners = [base_computer(cloud, key, 70)["runner_id"] for key in keys]
    said = {"session_worktrees": {"bots": {"ops": {"bytes": session_gb * GB}}}}
    with cloud.store.read() as c:
        moving = bases.moving_bytes(said, ["ops", "finance"])
        assert moving == session_gb * GB
        assert scale.fits_on(c, cloud.at[0], keys, disks, runners, "default", moving) is fits
        assert not scale.fits_on(c, cloud.at[0], keys, disks, runners, "default", bases.moving_bytes({}, ["ops"]))


@both_pools
def test_a_revoked_base_holds_up_no_look_and_no_other_is_removed_beside_it(cloud, name):
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto", tico_machines_count=2)
    lost, last = [add(api, pid, paid=base_computer(cloud, key, 70, hq=True)) for key in (CM.SHARED, "_shared:2")]
    host(api, pid, last, "ops")
    report(api, last, 70, "ops")
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_count": 2})
        CM._put(c, pressure.scoped(pressure.SINCE_KEY, pid), int(cloud.at[0] // 3600) - 24 * (scale.QUIET_DAYS + 1))
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), lost["runner_id"]))
        assert CM.SHARED in scheduler.fleet(c, pid, cloud.at[0]), "its machine still exists"
    looked(cloud, ["up", "down"])
    assert state(cloud, pid)[0] == 2
    with cloud.store.read() as c:
        keys, disks = [CM.SHARED, "_shared:2"], {"_shared:2": {"total_bytes": 100 * GB, "free_bytes": 70 * GB}}
        assert not scale.fits_on(c, cloud.at[0], keys, disks, [lost["runner_id"], last["runner_id"]], pid, 0)


def asleep(cloud, key, r, free, *bots):
    """Base `key` stopped, its last report `free` GB of 100 with these bots' checkouts published."""
    report(cloud.api, r, free, *bots)
    away(cloud.api, r, 3600)
    with cloud.store.transaction() as c:
        CM.save(c, key, state="stopped", always_on=0)
    cloud.hq.machines["m-" + key].update(state="stopped", stopped_at=H.now())


def five_bases(cloud, name="Default", second=5, third=11):
    """An automatic Pool of five Bases, floor 2: 2 (14 idle bots) and 3 (one) asleep on nearly full disks, the others
    running with room. Returns (pool id, {key: computer}, Base 2's bots)."""
    from backend.tests.helpers.bot_list_reads import add_bots

    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto", tico_machines_count=5, tico_machines_min=2)
    keys = [CM.SHARED, *(f"_shared:{n}" for n in range(2, 6))]
    homes = {key: add(api, pid, 70, base_computer(cloud, key, 70, hq=True)) for key in keys}
    idle = [f"idle-{n}" for n in range(14)]
    add_bots(api, {bot: {} for bot in idle})
    host(api, pid, homes["_shared:2"], *idle)
    host(api, pid, homes["_shared:3"], "finance")
    host(api, pid, homes["_shared:5"], "ops")
    report(api, homes["_shared:5"], 70, "ops")
    asleep(cloud, "_shared:2", homes["_shared:2"], second, *idle)
    asleep(cloud, "_shared:3", homes["_shared:3"], third, "finance")
    with cloud.store.transaction() as c:
        if name == "Default":
            CM.set_bases_policy(c, "auto", 2)
            CM.set_bases(c, 5)
        pools.update(c, pid, {"tico_machines_count": 5, "tico_machines_min": 2})
    return pid, homes, idle


def leaving(cloud, pid):
    with cloud.store.read() as c:
        return [m["key"] for m in scheduler.fleet(c, pid, cloud.at[0]).values() if m["draining"]]


def emptied(cloud, pid, homes, key, tries=40):
    """Look until Base `key` is gone, its Pool's running computers reporting as they go; the keys ever seen leaving."""
    seen = set()
    for _ in range(tries):
        with cloud.store.read() as c:
            hosted = {
                rid: [r[0] for r in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (rid,))]
                for rid in (r["runner_id"] for r in homes.values())
            }
        for at, r in homes.items():
            if cloud.row(at) and cloud.row(at)["state"] == "running":
                report(cloud.api, r, 70, *hosted[r["runner_id"]])
        looked(cloud, ["up", "down"])
        now = leaving(cloud, pid)
        assert len(now) <= 1
        seen.update(now)
        cloud.tick(61)
        if key not in state(cloud, pid)[2]:
            return seen
    raise AssertionError(f"{key} is still there")


@both_pools
def test_a_sleeping_full_base_in_the_middle_goes_first_and_stays_gone(cloud, name):
    api = cloud.api
    pid, homes, idle = five_bases(cloud, name)
    assert emptied(cloud, pid, homes, "_shared:2") == {"_shared:2"}
    left = [CM.SHARED, "_shared:3", "_shared:4", "_shared:5"]
    count, reason, slots = state(cloud, pid)
    assert (count, reason, sorted(slots)) == (4, "consolidated", left)
    assert cloud.hq.machines["m-_shared:2"]["state"] == "deleted"
    running = {homes[k]["runner_id"] for k in (CM.SHARED, "_shared:4", "_shared:5")}
    assert {where(api, bot) for bot in idle} <= running
    assert where(api, "ops") == homes["_shared:5"]["runner_id"]
    made = len([a for a in cloud.hq.actions() if a == "create"])
    for _ in range(3):
        looked(cloud, ["up", "down"])
        cloud.tick(61)
    assert sorted(state(cloud, pid)[2]) == left
    assert len([a for a in cloud.hq.actions() if a == "create"]) == made
    if name != "Default":
        return
    view = get(api, "cloud-machines")["shared"]["pool"]
    assert not [b for b in view["bases"] if b["state"] == "removing"] and len(view["bases"]) == 4
    post(api, "cloud-machines/shared", {"pause_minutes": 45})
    assert {k: cloud.row(k)["pause_minutes"] for k in left} == dict.fromkeys(left, 45)
    body = {"always_on": True, "tico_machines_size": "xlarge", "grow_storage": False}
    assert api.patch("/api/v2/pools/default", json=body, headers=headers()).status_code == 200
    for key in left:
        now = cloud.row(key)
        assert (now["always_on"], now["size"], now["grow_storage"]) == (1, "xlarge", 0)
    assert sorted(state(cloud, pid)[2]) == left


def test_consolidating_keeps_the_floor_and_a_day_between_two(cloud):
    pid, homes, _ = five_bases(cloud)
    just_changed(cloud, pid, 4, 5)
    looked(cloud, ["down"])
    assert (state(cloud, pid)[0], leaving(cloud, pid)) == (5, []), "a day after any change"
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (pressure.scoped(CM.BASES_CHANGE_KEY, pid),))
        pools.update(c, pid, {"tico_machines_min": 5})
        CM.set_bases_policy(c, "auto", 5)
    looked(cloud, ["down"])
    assert (state(cloud, pid)[0], leaving(cloud, pid)) == (5, []), "at its floor"
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_min": 4})
        CM.set_bases_policy(c, "auto", 4)
    looked(cloud, ["down"])
    assert (state(cloud, pid)[0], leaving(cloud, pid)) == (5, []), "only three of the four it needs are running"


@pytest.mark.parametrize("held", [None, "queued", "turn", "job", "unpublished", "room"])
def test_a_sleeping_full_base_stays_while_anything_there_is_not_ready_to_go(cloud, held):
    api = cloud.api
    pid, homes, idle = five_bases(cloud, "Production", third=60)
    base = homes["_shared:2"]["runner_id"]
    with cloud.store.transaction() as c:
        if held == "turn":
            c.execute(
                "INSERT INTO attempts(id,bot_id,runner_id,state,created_at) VALUES('a1',?,?,'running',?)",
                (idle[0], base, H.now()),
            )
        elif held == "unpublished":
            c.execute(
                "UPDATE runner_states SET readiness=json_set(readiness,'$.bots.idle-3.published',json('false')) "
                "WHERE runner_id=?",
                (base,),
            )
    if held == "queued":
        post(api, "chat/" + idle[0], {"text": "Please review the plan"})
    elif held == "job":
        found = job(cloud, pid, disk_gb=1)
        with cloud.store.transaction() as c:
            c.execute("UPDATE compute_jobs SET state='running',runner_id=? WHERE id=?", (base, found))
    elif held == "room":
        for key in (CM.SHARED, "_shared:4", "_shared:5"):
            report(api, homes[key], 12, *(["ops"] if key == "_shared:5" else []))
    looked(cloud, ["down"])
    assert (state(cloud, pid)[0], leaving(cloud, pid)) == ((5, []) if held else (4, ["_shared:2"]))


def test_a_sleeping_base_goes_with_agents_that_name_no_model_of_their_own(cloud):
    """One runs on the company's default and one on what its original does: neither says so in its own settings."""
    from backend import bot_settings, providers

    pid, homes, idle = five_bases(cloud, "Production", third=60)
    with cloud.store.transaction() as c:
        chosen = {"enabled": ["anthropic"], "runtime": "claude", "model": "claude-sonnet-5-5"}
        CM._put(c, providers.KEY, chosen)
        for bot, source in ((idle[0], {}), (idle[1], {"shared_from": idle[2]})):
            config = H._json(bot_settings.one(c, bot)["config"], {})
            bot_settings.write(c, bot, {**{k: v for k, v in config.items() if k not in ("runtime", "model")}, **source})
        members = scheduler.fleet(c, pid, cloud.at[0])
        assert all(scheduler.ranked(c, bot, members.values(), cloud.at[0]) for bot in idle[:2])
    looked(cloud, ["down"])
    assert leaving(cloud, pid) == ["_shared:2"]


def test_a_paused_agents_old_work_does_not_keep_a_sleeping_base(cloud):
    pid, _, idle = five_bases(cloud, "Production", third=60)
    post(cloud.api, "chat/" + idle[0], {"text": "Please review the plan"})
    with cloud.store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE id=?", (idle[0],))
        assert scheduler.queued_jobs(c, idle[0]) and not scheduler.claimable_work(c, idle[0])
    looked(cloud, ["down"])
    assert leaving(cloud, pid) == ["_shared:2"]


@both_pools
def test_a_sleeping_base_with_only_archived_agents_goes_and_takes_them_nowhere(cloud, name):
    from backend.settings_admin import archive_bot

    pid, homes, idle = five_bases(cloud, name, third=60)
    with cloud.store.transaction() as c:
        for bot in idle:
            scheduler.reserve(c, bot, "_shared:2", "human:ana")
            archive_bot(c, "human:ana", bot)
        assert set(CM.members(c, "_shared:2")) == set(idle)
        assert not c.execute(
            "SELECT 1 FROM assignments WHERE runner_id=?", (homes["_shared:2"]["runner_id"],)
        ).fetchone()
    emptied(cloud, pid, homes, "_shared:2")
    count, reason, slots = state(cloud, pid)
    assert (count, reason) == (4, "consolidated") and "_shared:2" not in slots
    assert cloud.hq.machines["m-_shared:2"]["state"] == "deleted"
    assert [cloud.row(bot) for bot in idle] == [None] * len(idle)
    with cloud.store.read() as c:
        marks = ",".join("?" * len(idle))
        assert not c.execute(f"SELECT 1 FROM assignments WHERE bot IN ({marks})", idle).fetchone()


def test_an_agent_in_no_pool_needs_a_rented_home_before_its_base_goes(cloud):
    api = cloud.api
    pid, homes, idle = five_bases(cloud, "Production", third=60)
    add(api, pid, 70)
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot=?", (idle[0],))
        c.execute("DELETE FROM bot_pools WHERE bot=?", (idle[0],))
        scheduler.reserve(c, idle[0], "_shared:2", "human:ana")
        members = scheduler.fleet(c, pid, cloud.at[0])
        own = [m for m in members.values() if not m["tier"]]
        assert scheduler.ranked(c, idle[1], own, cloud.at[0]) and not scheduler.homes_for(c, idle[0], own, cloud.at[0])
        rented = [m for m in members.values() if m["tier"] and m["online"]]
        base = members["_shared:2"]
        bots = scheduler.residents(c, base)
        assert idle[0] in bots
        assert not scale._asleep_for_good(c, base, bots, own, cloud.at[0])
        assert scale._asleep_for_good(c, base, bots, rented, cloud.at[0])


@pytest.mark.parametrize("left", ["row", "nothing"])
def test_changing_settings_while_a_base_is_short_brings_no_removed_one_back(cloud, left):
    pid, _, _ = five_bases(cloud)
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot GLOB 'idle-*'")
        c.execute("DELETE FROM cloud_machine_pools WHERE bot='_shared:2'")
        c.execute("DELETE FROM compute_pool_members WHERE runner_id=?", (CM.row(c, "_shared:2")["runner_id"],))
        CM.save(c, "_shared:2", state="deleted", runner_id=None, machine_id=None, always_on=0)
        if left == "nothing":
            c.execute("DELETE FROM cloud_machines WHERE bot='_shared:2'")
        assert len(CM.base_slots(c)) < CM.bases(c)
    kept = [CM.SHARED, "_shared:3", "_shared:4", "_shared:5"]
    post(cloud.api, "cloud-machines/shared", {"always_on": True})
    assert sorted(state(cloud, pid)[2]) == kept
    assert [cloud.row(key)["always_on"] for key in kept] == [1] * 4
    ghost = cloud.row("_shared:2")
    assert ghost is None if left == "nothing" else (ghost["state"], ghost["always_on"]) == ("deleted", 0)
    post(cloud.api, "cloud-machines/shared", {"bases": 5})
    assert cloud.row("_shared:2")["state"] == "none" and cloud.row("_shared:2")["always_on"], "asked for again"
    assert len(state(cloud, pid)[2]) == 5


def test_an_off_default_pool_runs_no_base_and_turned_on_keeps_those_it_was_emptying(cloud):
    pid, _, _ = five_bases(cloud)
    with cloud.store.transaction() as c:
        pools.update(c, pid, {"tico_machines_mode": "off"})
        assert CM.base_slots(c) == CM.due_bases(c) == []
    post(cloud.api, "cloud-machines/shared", {"bases": 5})
    with cloud.store.read() as c:
        assert CM.base_slots(c) == [CM.SHARED, "_shared:2", "_shared:3", "_shared:4", "_shared:5"]
        assert not CM.row(c, "_shared:6")


def checkout(c, bot, base):
    """Give `bot` a task whose checkout is on computer `base`; the link's id."""
    link = H.new_id()
    task = H.task_create(c, "human:ana", "Work", "Keep checkout", "bot:" + bot)
    detail = encode({"owner": "bot:" + bot, "checkout_state": "ready"})
    c.execute(
        """INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,branch,path,detail)
        VALUES(?,?,'worktree','',?,'present',?,?,'Acme/product','tico/work','tasks/work',?)""",
        (link, task["id"], H.now(), "bot:" + bot, base, detail),
    )
    c.execute("UPDATE jobs SET state='canceled'")
    return link


def test_a_leaving_base_waits_for_the_checkouts_only_its_disk_holds(cloud):
    api = cloud.api
    pid, homes, idle = five_bases(cloud, "Production")
    base = homes["_shared:2"]["runner_id"]
    with cloud.store.transaction() as c:
        link = checkout(c, idle[0], base)
    for _ in range(20):
        looked(cloud, ["down"])
    assert base not in {where(api, bot) for bot in idle}
    assert leaving(cloud, pid) == ["_shared:2"] and not cloud.row("_shared:2")["deleting"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE task_links SET state='removed' WHERE id=?", (link,))
    looked(cloud)
    assert cloud.row("_shared:2")["deleting"]


def test_a_leaving_base_wakes_to_save_an_archived_agents_checkout_before_it_goes(cloud):
    from backend.cloud_machines_bases import unsaved_due
    from backend.settings_admin import archive_bot

    pid, homes, idle = five_bases(cloud, "Production")
    base = homes["_shared:2"]["runner_id"]
    with cloud.store.transaction() as c:
        link = checkout(c, idle[0], base)
        for bot in idle:
            archive_bot(c, "human:ana", bot)
        assert unsaved_due(c, base) is None, "a Base that stays is not woken for it"
    for _ in range(5):
        looked(cloud, ["down"])
    assert leaving(cloud, pid) == ["_shared:2"] and not cloud.row("_shared:2")["deleting"]
    with cloud.store.read() as c:
        assert unsaved_due(c, base) == 0
        assert "not saved to GitHub" in scheduler.blocked(c, scheduler.fleet(c, pid, cloud.at[0])["_shared:2"])
        wants = CM.facts(c, cloud.store.settings, CM.row(c, "_shared:2"), cloud.at[0])["wants"]
        assert CM.UNSAVED_WANT + base in wants
    with cloud.store.transaction() as c:
        c.execute("UPDATE task_links SET state='removed' WHERE id=?", (link,))
    looked(cloud)
    assert cloud.row("_shared:2")["deleting"]


def test_a_quiet_pool_gives_up_an_empty_base_before_the_highest(cloud):
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, tico_machines_mode="auto", tico_machines_count=4, tico_machines_min=1)
    keys = [CM.SHARED, "_shared:2", "_shared:3", "_shared:4"]
    homes = {key: add(api, pid, 70, base_computer(cloud, key, 70, hq=True)) for key in keys}
    for key, bot in ((CM.SHARED, "cpo"), ("_shared:2", "finance"), ("_shared:4", "ops")):
        host(api, pid, homes[key], bot)
        report(api, homes[key], 70, bot)
    looked(cloud, ["down"])
    assert leaving(cloud, pid) == [], "no quiet days yet"
    with cloud.store.transaction() as c:
        CM._put(c, pressure.scoped(pressure.SINCE_KEY, pid), int(cloud.at[0] // 3600) - 24 * (scale.QUIET_DAYS + 1))
    looked(cloud, ["down"])
    count, reason, _ = state(cloud, pid)
    assert (count, reason) == (3, "quiet") and cloud.row("_shared:3")["deleting"]
    assert not cloud.row("_shared:4")["deleting"]


@both_pools
def test_a_pool_goes_from_one_base_to_none_and_back(cloud, name):
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto", tico_machines_count=1)
    byo = add(api, pid)
    paid = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70, hq=True))
    host(api, pid, byo, "ops")
    with cloud.store.transaction() as c:
        CM._put(c, pressure.scoped(pressure.SINCE_KEY, pid), int(cloud.at[0] // 3600) - 24 * (scale.QUIET_DAYS + 1))
    just_changed(cloud, pid, 0, 1)
    looked(cloud, ["down"])
    assert state(cloud, pid)[0] == 1, "one just added stays a day"
    cloud.at[0] += scale.DOWN_AFTER_ADD
    for r in (byo, paid):
        report(api, r, 70)
    looked(cloud, ["down"])
    assert state(cloud, pid)[:2] == (0, "quiet")
    for _ in range(2):
        cloud.tick(61)
        looked(cloud)
    assert cloud.hq.machines["m-" + CM.SHARED]["state"] == "deleted" and state(cloud, pid)[2] == {}
    work(cloud)
    away(api, byo, 3600)
    looked(cloud, ["up"])
    assert state(cloud, pid)[:2] == (1, "work")


@pytest.mark.parametrize("always_on", [0, 1])
def test_after_a_ten_minute_blip_a_bot_comes_home_unless_its_base_is_always_on(cloud, always_on):
    api = cloud.api
    pid = pool(api)
    home = add(api, pid)
    base = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70))
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, always_on=always_on)
    host(api, pid, home, "ops")
    report(api, home, 70, "ops")
    work(cloud)
    away(api, home, scheduler.OFFLINE_EVICT_DELAY + 5)
    balance(cloud)
    assert where(api) == base["runner_id"]
    with cloud.store.read() as c:
        assert bases.settled(c, "ops", cloud.at[0]) == bool(always_on), "no evening out moves it off a steady home"
    ready(api, base, ["ops"])
    turn = claim(api, base, "ops")
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t"}, base["token"])
    post(api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0}, base["token"])
    with cloud.store.transaction() as c:
        c.execute("UPDATE attempts SET finished_at=?", (CM.stamp(cloud.at[0] - bases.WARM_FOR - 60),))
    report(api, home, 70)
    report(api, base, 70, "ops")
    balance(cloud)
    assert where(api) == (base if always_on else home)["runner_id"]


@both_pools
def test_a_missing_disk_reading_keeps_the_wait_and_never_ends_it(cloud, name):
    api = cloud.api
    roomy_company(cloud)
    pid = pool(api, name, tico_machines_mode="auto")
    src = add(api, pid, 4)
    began = cloud.at[0]

    def waiting():
        with cloud.store.read() as c:
            return CM._stored_json(c, pressure.scoped(scale.CRITICAL_SINCE_KEY, pid))

    looked(cloud, ["up"])
    assert waiting() == {src["runner_id"]: began}
    cloud.at[0] += 3 * 3600
    away(api, src, 3600)  # silent: its last reading says nothing of its disk now
    looked(cloud, ["up"])
    assert waiting() == {src["runner_id"]: began} and state(cloud, pid)[0] == 0
    report(api, src, 70)
    looked(cloud, ["up"])
    assert waiting() == {}, "a reading with room ends it"
    report(api, src, 4)
    looked(cloud, ["up"])
    cloud.at[0] += 3 * 3600
    report(api, src, 4)
    looked(cloud, ["up"])
    assert state(cloud, pid)[:2] == (1, "disk_critical")


def sized(cloud, r, free, **gb):
    """The computer's report with these bots published and the bytes of their session worktrees."""
    report(cloud.api, r, free, *gb)
    with cloud.store.transaction() as c:
        doc = CM.H._json(
            c.execute("SELECT readiness FROM runner_states WHERE runner_id=?", (r["runner_id"],)).fetchone()[0], {}
        )
        doc["session_worktrees"] = {"bots": {bot: {"bytes": size * GB} for bot, size in gb.items()}}
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (encode(doc), r["runner_id"]))


def saved_session(cloud, r, bot, flag="lease_continue"):
    """A turn of `bot` that stopped on `r` and is queued to go on in the session it saved there."""
    work(cloud, bot)
    ready(cloud.api, r, [bot])
    turn = claim(cloud.api, r, bot)
    post(cloud.api, f"attempts/{turn['id']}/started", {"thread_id": "saved-here"}, r["token"])
    post(cloud.api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0}, r["token"])
    with cloud.store.transaction() as c:
        c.execute(f"UPDATE attempts SET result=json_set(result,'$.{flag}',1) WHERE id=?", (turn["id"],))
    return turn


def test_rebalance_prefers_largest_idle_and_vetoes_continuation_race(cloud, monkeypatch):
    api, execution = cloud.api, cloud.execution
    pid = pool(api)
    src, dst = add(api, pid), add(api, pid, 90)
    host(api, pid, src, "cpo", "finance", "ops")
    turn = saved_session(cloud, src, "ops")
    with cloud.store.transaction() as c:
        # cpo has the most to give back but is still warm; of the idle two, ops frees more than finance.
        c.execute("UPDATE attempts SET finished_at=? WHERE bot_id='ops'", (CM.stamp(cloud.at[0] - 7200),))
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,finished_at) VALUES('warm','cpo',?,'completed',?,?)",
            (src["runner_id"], H.now(), CM.stamp(cloud.at[0] - 60)),
        )
    sized(cloud, src, 8, cpo=30, finance=2, ops=20)
    with cloud.store.read() as c:
        order = scheduler.movable(c, scheduler.fleet(c, pid, cloud.at[0])[src["runner_id"]], "low_disk", cloud.at[0])
        assert [r["bot"] for r in order] == ["ops", "finance", "cpo"]
    real = execution.assign

    def races(c, who, bot, body, **kw):
        # The stopped turn is put back in the queue after the move was chosen and before it is written.
        if bot == "ops":
            c.execute("UPDATE jobs SET state='queued' WHERE id=?", (turn["job_id"],))
        return real(c, who, bot, body, **kw)

    monkeypatch.setattr(execution, "assign", races)
    with cloud.store.transaction() as c:
        here, there = (scheduler.fleet(c, pid, cloud.at[0])[r["runner_id"]] for r in (src, dst))
        assert scheduler.transfer(c, execution, here, [there], "low_disk", cloud.at[0])
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (turn["job_id"],))
    monkeypatch.undo()
    assert where(api) == src["runner_id"], "its session can go on nowhere else"
    assert where(api, "finance") == dst["runner_id"], "the next idle one goes"
    asked = {"runner_id": dst["runner_id"], "expected_generation": 1}
    refused = post(api, "bots/ops/assignment", asked, expected=409)["error"]
    assert refused["code"] == "continuation_home" and "BYO" in refused["detail"]
    ready(api, dst, ["ops"])
    assert claim(api, dst, "ops") is None
    ready(api, src, ["ops"])
    again = claim(api, src, "ops")
    assert again["job_id"] == turn["job_id"] and again["continue_thread"] == "saved-here"


@pytest.mark.parametrize("worked_there", [False, True])
def test_a_session_on_a_removed_computer_starts_fresh_or_waits_for_a_person(cloud, worked_there):
    api = cloud.api
    old, new = runner(api, label="Old"), runner(api, label="New")
    heartbeat(api, new)
    assign(api, old, "ops")
    turn = saved_session(cloud, old, "ops")
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (turn["job_id"],))
        c.execute("UPDATE attempts SET writes=? WHERE id=?", (int(worked_there), turn["id"]))
    post(api, f"computers/{old['runner_id']}/revoke", {"confirm_assigned": True})
    with cloud.store.read() as c:
        found = c.execute("SELECT generation FROM assignments WHERE bot='ops'").fetchone()
    assign(api, new, "ops", generation=found[0] if found else 0)
    with cloud.store.read() as c:
        state_now = c.execute("SELECT state FROM jobs WHERE id=?", (turn["job_id"],)).fetchone()[0]
        why = {r["action"]: r["detail"] for r in c.execute("SELECT action,detail FROM events")}
    if worked_there:
        assert state_now == "uncertain" and "was removed" in why["job.held"]
        assert compute_pool_hold(cloud, turn["id"]) == "session"
    else:
        assert state_now == "queued" and "was removed" in why["job.fresh_session"]
        ready(api, new, ["ops"], ["attempt_credentials_v1", "fresh_session_v1"])
        again = claim(api, new, "ops")
        assert again["job_id"] == turn["job_id"] and not again.get("continue_thread")


def compute_pool_hold(cloud, attempt):
    with cloud.store.read() as c:
        return compute_pool.recovery_hold(c, attempt)[0]


BIG = {**SIZES[0], "name": "same", "cpu": 4, "disk_gb": 100}


def test_cpu_cap_enforced_per_provider_at_every_create_and_wake(cloud):
    """Each provider's machines count against its own ceiling at the CPUs that provider gives the size, whatever another
    calls by the same name, and all of them against the company's."""
    other = {"label": "x", "enabled": True, "runtimes": ["vm"]}
    cloud.hq.sizes = [*SIZES, {**BIG, "cpu": 4}]
    cloud.hq.providers = [
        {**other, "id": "aws", "sizes": [{**BIG, "cpu": 8}], "max_cpu": 8},
        {**other, "id": "agent37", "sizes": [{**BIG, "cpu": 2}]},
    ]
    cloud.hq.caps = {"machines": 10, "max_cpu": 14}
    cloud.tick(3600)

    def put_machine(key, provider, state="running", **fields):
        with cloud.store.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO cloud_machines(bot,mode,placement,size,machine_size,state,machine_id) "
                "VALUES(?,'cloud','own','same','same',?,?)",
                (key, state, "m-" + key),
            )
            if provider != "boat":
                c.execute(
                    "INSERT OR REPLACE INTO cloud_machine_providers(bot,provider,runtime) VALUES(?,?,'vm')",
                    (key, provider),
                )
            CM.save(c, key, **fields)

    def over(provider, key=None):
        with cloud.store.read() as c:
            return CM.cpu_over(c, key, provider, "same", cloud.at[0])

    put_machine("cpo", "aws")  # 8 CPUs there
    assert [over(p) for p in ("boat", "aws", "agent37")] == [False, True, False]
    assert not over("aws", "cpo"), "a machine is not counted against itself"
    put_machine("finance", "boat")  # 4 more, 12 of the company's 14
    assert [over(p) for p in ("boat", "agent37")] == [True, False]
    for off in ("stopped", "deleted", "failed"):
        put_machine("finance", "boat", off)
        assert not over("boat"), off
    for on in (
        {"state": "stopping"},  # HQ has not said it stopped
        {"state": "none", "create_asked_at": cloud.at[0]},
        {"state": "stopped", "start_asked_at": cloud.at[0], "start_asked_size": "same"},
    ):
        put_machine("finance", "boat", **on)
        assert over("boat"), on
    put_machine("finance", "boat", "none", machine_id="m-new")
    with cloud.store.transaction() as c:  # replaced, and HQ has not said the old one is gone
        c.execute("INSERT INTO cloud_machine_deletions(bot,machine_id) VALUES('finance','m-finance')")
    assert over("boat")


def test_a_replaced_machine_counts_beside_the_one_that_takes_its_key(cloud):
    """Until HQ says the old machine is gone it may still run, whichever key it had."""
    other = {"label": "x", "enabled": True, "runtimes": ["vm"]}
    cloud.hq.providers = [{**other, "id": "aws", "sizes": [{**BIG, "cpu": 4}], "max_cpu": 6}]
    cloud.hq.sizes = [*SIZES, {**BIG, "cpu": 4}]
    cloud.hq.caps = {"machines": 10, "max_cpu": 64}
    cloud.tick(3600)
    with cloud.store.transaction() as c:
        for bot in ("ops", "cpo"):
            c.execute(
                "INSERT INTO cloud_machines(bot,mode,placement,size,machine_size,state,machine_id) "
                "VALUES(?,'cloud','own','same','same','running',?)",
                (bot, "m-" + bot),
            )
        c.execute("INSERT INTO cloud_machine_providers(bot,provider,runtime) VALUES('ops','aws','vm')")

    def over(key, provider, company=64):
        with cloud.store.transaction() as c:
            CM._put(c, CM.SIZES_KEY, {**CM._stored_json(c, CM.SIZES_KEY), "caps": {"max_cpu": company}})
            return CM.cpu_over(c, key, provider, "same", cloud.at[0])

    def told(sql, *args):
        with cloud.store.transaction() as c:
            c.execute(sql, args)

    assert not over("ops", "aws") and not over("cpo", "boat", 8), "a restart takes its own machine's place"
    for bot in ("ops", "cpo"):
        told("INSERT INTO cloud_machine_deletions(bot,machine_id) VALUES(?,?)", bot, "m-" + bot)
    assert over("ops", "aws"), "the provider's ceiling, while the old machine runs"
    assert over("cpo", "boat", 11) and not over("cpo", "boat", 12), "the company's"
    told("UPDATE cloud_machines SET create_asked_at=? WHERE bot='cpo'", cloud.at[0])
    with cloud.store.read() as c:
        assert CM.others_cpu(c, "ops") == 12, "both of cpo's machines, and the one of ops being deleted"
    # The new machine has the key now, and sleeps: a wake is held to the same ceilings until HQ says the old one is gone.
    told("UPDATE cloud_machines SET create_asked_at=NULL,state='stopped',machine_id='new-'||bot")
    assert over("ops", "aws") and over("cpo", "boat", 11) and not over("cpo", "boat", 12)
    told("DELETE FROM cloud_machine_deletions")
    assert not over("ops", "aws") and not over("cpo", "boat", 4)


@pytest.mark.parametrize("how", ["create", "start"])
def test_a_dedicated_machine_over_the_ceiling_is_not_asked_of_hq(cloud, how):
    cloud.hq.caps = {"machines": 10, "max_cpu": 5}
    cloud.tick(3600)
    own = own_computer(cloud) if how == "start" else None
    on_base(cloud, base_computer(cloud, CM.SHARED, 70, hq=True), "finance")  # 4 CPUs; a bot's own machine takes 2
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, always_on=1)
        if own:
            CM.save(c, "ops", state="stopped", start_asked_at=None, wake_key=None, woke_at=None)
    if own:
        cloud.hq.machines[cloud.row("ops")["machine_id"]]["state"] = "stopped"
        away(cloud.api, own, 3600)
    else:
        adopt(cloud, "ops", "own")
        work(cloud)
    cloud.hq.calls.clear()
    cloud.tick(10)
    assert how not in cloud.hq.actions()
    row = cloud.row("ops")
    assert row["problem"] == "hq:cpu_cap" and row["next_try_at"] > cloud.at[0]
    assert row["create_asked_at"] is None and row["start_asked_at"] is None, "nothing stays set aside for it"
    cloud.hq.machines["m-" + CM.SHARED]["state"] = "stopped"
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped", always_on=0)
    cloud.tick(3600)
    assert how in cloud.hq.actions(), "it is asked for once there is room"


def test_two_pools_cannot_both_take_the_last_cpus(cloud):
    """Four CPUs for one overflow machine stay aside, so 12 hold two Bases of 4 at most, whichever Pool asks."""
    roomy_company(cloud, 12)
    found = [pool(cloud.api, name, tico_machines_mode="auto", tico_machines_min=2) for name in ("One", "Two")]
    for _ in range(4):
        balance(cloud)
        cloud.tick(60)
    assert sum(len(state(cloud, pid)[2]) for pid in found) == 2
    assert cloud.hq.actions().count("create") == 2


def test_overflow_is_not_launched_over_the_ceiling(cloud):
    roomy_company(cloud, 6)
    base_computer(cloud, CM.SHARED, 70, hq=True)
    with cloud.store.transaction() as c:
        assert cloud.manager.reserve_burst(c, [], {"id": "j", "bot_id": "ops"}, cloud.at[0], {}) is None
        assert not c.execute("SELECT 1 FROM cloud_machines WHERE bot GLOB '_burst*'").fetchone()
