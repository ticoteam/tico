"""Named Pool scheduling with real assignments, a fake clock and no external machines."""

from types import SimpleNamespace

from backend import cloud_machines as CM
from backend import cloud_machines_bases as bases
from backend import cloud_machines_pressure as pressure
from backend import (
    built_on,
    compute_jobs,
    compute_pool,
    computers,
    health,
    migrations,
    placement,
    providers,
    start_places,
    views_machines,
)
from backend import hubdb_pools as pools
from backend import pool_scheduler as scheduler
from backend.auth import Identity
from backend.execution_machines import can_run
from backend.store import H, Problem, encode
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner
from backend.tests.helpers.cloud_machines import SIZES, adopt, cloud, enroll_made, work
from backend.tests.helpers.cloud_machines_shared import balance, base_computer
from backend.tests.helpers.compute_pool import PREP, SWITCH, heartbeat, machine, prepare, saturate_base
from backend.tests.helpers.model_subscriptions import on
from backend.tests.helpers.pools import add, away, host, pool, report, sample, where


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
    """Two hours of turns for each, so there is turn time to even out."""
    with cloud.store.transaction() as c:
        c.executemany(
            "INSERT INTO attempts(id,bot_id,state,created_at,started_at,finished_at) VALUES(?1,?1,'completed',?2,?2,?3)",
            [(b, CM.stamp(cloud.at[0] - 7200), CM.stamp(cloud.at[0] - 60)) for b in bots],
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
        bases.drain(c, cloud.execution, cloud.at[0])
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


def pool_short_of_room(cloud, **fields):
    """A Pool of one computer of the company's own, with 40 GB of disk free, where a new machine has 100 GB and 8 GB of
    memory."""
    cloud.hq.sizes = [{**size, "disk_gb": 100} for size in SIZES]
    cloud.tick(3600)
    pid = pool(cloud.api, **fields)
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
        CM._put(c, CM.SIZES_KEY, {**listed, "caps": {"max_cpu": 16}})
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
    with cloud.store.read() as c:
        assert not bases.wanted(c, cloud.at[0], looks=())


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
        c.execute("UPDATE runners SET turns_at_once=2 WHERE id=?", (local["runner_id"],))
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
