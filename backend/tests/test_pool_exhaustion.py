"""A Pool's computer that runs out of disk, memory or CPU: the work waiting on it goes where there is room.

On 30 December 2026 one computer of a five-computer Pool fell under the disk floor for new turns. About 36 turns waited
there for two hours beside computers with room, until a person grew the disk."""

import pytest

from backend import cloud_machines as CM
from backend import compute_pool
from backend import pool_scheduler as scheduler
from backend.store import H, encode
from backend.tests.helpers.api import claim, post, ready
from backend.tests.helpers.cloud_machines import cloud, work
from backend.tests.helpers.cloud_machines_shared import balance, base_computer
from backend.tests.helpers.pools import add, away, host, pool, report, sample, where

FLOOR = 4  # GB free of 100: under the 5% floor for new turns
AGENTS = ("ops", "finance", "cpo")


def full_and_roomy(cloud, *bots, free=FLOOR):
    """A Pool of one full computer that hosts `bots` and one with room."""
    pid = pool(cloud.api)
    full, roomy = add(cloud.api, pid), add(cloud.api, pid)
    host(cloud.api, pid, full, *bots)
    report(cloud.api, full, free, *bots)
    return pid, full, roomy


def checkout(cloud, r, bot="ops"):
    """An open task of `bot` with its checkout on `r`."""
    with cloud.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Work", "Keep checkout", "bot:" + bot)
        c.execute(
            """INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,branch,path,detail)
            VALUES(?,?,'worktree','',?,'present',?,?,'Acme/product','tico/work','tasks/work',?)""",
            (
                H.new_id(),
                task["id"],
                H.now(),
                "bot:" + bot,
                r["runner_id"],
                encode({"owner": "bot:" + bot, "checkout_state": "ready"}),
            ),
        )


def resumes(cloud, r, bot="ops"):
    """A stopped turn of `bot`, queued to go on in the session it saved on `r`."""
    work(cloud, bot)
    ready(cloud.api, r, [bot])
    turn = claim(cloud.api, r, bot)
    post(cloud.api, f"attempts/{turn['id']}/started", {"thread_id": "saved-here"}, r["token"])
    post(cloud.api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0}, r["token"])
    with cloud.store.transaction() as c:
        c.execute("UPDATE attempts SET result=json_set(result,'$.lease_continue',1) WHERE id=?", (turn["id"],))
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (turn["job_id"],))
    return turn


def waited(cloud, minutes=11):
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE state='queued'", (H.shift(H.now(), seconds=-60 * minutes),))


def homes(cloud, *bots):
    return [where(cloud.api, bot) for bot in bots]


def test_an_agent_with_task_checkouts_leaves_a_full_computer(cloud):
    _, full, roomy = full_and_roomy(cloud, "ops")
    checkout(cloud, full)
    work(cloud)
    balance(cloud)
    assert where(cloud.api) == roomy["runner_id"]
    ready(cloud.api, roomy, ["ops"])
    assert claim(cloud.api, roomy, "ops") is not None


def test_checkouts_still_hold_an_agent_on_a_computer_that_is_only_low(cloud):
    _, full, _ = full_and_roomy(cloud, "ops", free=10)
    checkout(cloud, full)
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled'")
    balance(cloud)
    assert where(cloud.api) == full["runner_id"]


def test_a_saved_session_does_not_hold_the_other_work_and_goes_on_once_its_computer_has_room(cloud):
    api = cloud.api
    _, full, roomy = full_and_roomy(cloud, "ops", free=70)
    turn = resumes(cloud, full)
    report(api, full, FLOOR, "ops")
    balance(cloud)
    assert where(api) == full["runner_id"], "its only work can go on nowhere else"
    with cloud.store.transaction() as c:
        H.task_create(c, "human:ana", "Another", "Unrelated work", "bot:ops")
    balance(cloud)
    assert where(api) == roomy["runner_id"]
    ready(api, roomy, ["ops"])
    fresh = claim(api, roomy, "ops")
    assert fresh["job_id"] != turn["job_id"]
    report(api, roomy, 70, "ops")
    report(api, full, 70)
    balance(cloud)
    assert where(api) == roomy["runner_id"], "a turn still runs"
    post(api, f"attempts/{fresh['id']}/started", {"thread_id": "new"}, roomy["token"])
    post(api, f"attempts/{fresh['id']}/complete", {"outcome": "completed", "last_seq": 0}, roomy["token"])
    report(api, roomy, 70, "ops")
    report(api, full, FLOOR)
    balance(cloud)
    assert where(api) == roomy["runner_id"], "its computer is still full"
    report(api, full, 70)
    balance(cloud)
    assert where(api) == full["runner_id"]
    ready(api, full, ["ops"])
    again = claim(api, full, "ops")
    assert again["job_id"] == turn["job_id"] and again["continue_thread"] == "saved-here"


def test_every_waiting_agent_leaves_a_full_computer_without_an_emergency_gap(cloud):
    _, full, _ = full_and_roomy(cloud, *AGENTS)
    for bot in AGENTS:
        work(cloud, bot)
    for left in (2, 1, 0):
        balance(cloud)
        assert homes(cloud, *AGENTS).count(full["runner_id"]) == left


def test_a_rescue_never_fills_the_next_computer(cloud):
    api = cloud.api
    _, full, roomy = full_and_roomy(cloud, *AGENTS)
    for bot in AGENTS:
        work(cloud, bot)
    balance(cloud)
    report(api, roomy, 20)  # what the first one brought left it neither low nor roomy
    for _ in range(3):
        balance(cloud)
    assert homes(cloud, *AGENTS).count(full["runner_id"]) == 2


def test_nothing_moves_among_computers_that_are_all_full(cloud):
    _, full, other = full_and_roomy(cloud, "ops")
    report(cloud.api, other, FLOOR)
    work(cloud)
    waited(cloud)
    for _ in range(3):
        balance(cloud)
    assert where(cloud.api) == full["runner_id"]


def asleep(cloud, pid):
    r = add(cloud.api, pid, paid=base_computer(cloud, CM.SHARED, 75, hq=True))
    away(cloud.api, r, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
    cloud.hq.machines["m-_shared"]["state"] = "stopped"
    return r


def test_work_stuck_on_a_full_computer_wakes_a_sleeping_one_when_no_other_has_room(cloud):
    pid, full, other = full_and_roomy(cloud, "ops")
    report(cloud.api, other, 10)
    sleeper = asleep(cloud, pid)
    work(cloud)
    balance(cloud)
    assert where(cloud.api) == full["runner_id"], "a disk that dips for a moment wakes nothing"
    waited(cloud)
    balance(cloud)
    assert where(cloud.api) == sleeper["runner_id"]


@pytest.mark.parametrize("short_of", ["memory", "cpu"])
def test_work_a_busy_computer_holds_goes_to_one_with_room(cloud, short_of):
    api = cloud.api
    _, busy, calm = full_and_roomy(cloud, "ops", free=70)
    load = {"used": 15} if short_of == "memory" else {"cpu": 100}
    for minute in range(6):
        sample(api, busy, at=cloud.at[0] - 60 * minute, **load)
    sample(api, calm, at=cloud.at[0])
    work(cloud)
    balance(cloud)
    assert where(api) == busy["runner_id"], "a short spike passes by itself"
    waited(cloud)
    for minute in range(6):
        sample(api, calm, at=cloud.at[0] - 60 * minute, **load)
    balance(cloud)
    assert where(api) == busy["runner_id"], "no computer is better off"
    for minute in range(6):
        sample(api, calm, at=cloud.at[0] - 60 * minute)
    balance(cloud)
    assert where(api) == calm["runner_id"]


def test_auto_adds_a_machine_for_work_stuck_on_a_full_computer_when_every_other_is_low(cloud):
    cloud.hq.caps = {**cloud.hq.caps, "max_cpu": 64}
    cloud.tick(61)
    pid, full, other = full_and_roomy(cloud, "ops")
    report(cloud.api, other, 10)
    with cloud.store.transaction() as c:
        c.execute("UPDATE compute_pools SET tico_machines_mode='auto' WHERE id=?", (pid,))

    def rented():
        balance(cloud)
        with cloud.store.read() as c:
            return c.execute("SELECT tico_machines_count FROM compute_pools WHERE id=?", (pid,)).fetchone()[0]

    work(cloud)
    assert rented() == 0
    waited(cloud)
    assert rented() == 1
    assert rented() == 1, "the one being made is enough"
