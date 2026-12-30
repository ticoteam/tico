"""A Pool's computer that runs out of disk, memory or CPU: the work waiting on it goes where there is room.

On 30 December 2026 one computer of a five-computer Pool fell under the disk floor for new turns. About 36 turns waited
there for two hours beside computers with room, until a person grew the disk."""

import pytest

from backend import cloud_machines as CM
from backend import compute_pool, computers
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
    another(cloud, bot)
    ready(cloud.api, r, [bot])
    turn = claim(cloud.api, r, bot)
    post(cloud.api, f"attempts/{turn['id']}/started", {"thread_id": "saved-here"}, r["token"])
    post(cloud.api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0}, r["token"])
    with cloud.store.transaction() as c:
        c.execute("UPDATE attempts SET result=json_set(result,'$.lease_continue',1) WHERE id=?", (turn["id"],))
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (turn["job_id"],))
    return turn


def held(cloud, minutes=11):
    """The computers stay as they are this long, seen at the start of it."""
    balance(cloud)
    cloud.at[0] += 60 * minutes


def another(cloud, bot="ops"):
    """Work of `bot` that no earlier turn has touched."""
    with cloud.store.transaction() as c:
        return H.task_create(c, "human:ana", "Another", "Unrelated work", "bot:" + bot)


def rescues(cloud, times=1):
    """Looks far enough apart that each computer may take one bot in each."""
    for _ in range(times):
        balance(cloud)
        cloud.at[0] += scheduler.TOOK_GAP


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


def test_work_on_a_checkout_leaves_the_full_computer_and_starts_once_it_is_saved(cloud):
    api = cloud.api
    _, full, roomy = full_and_roomy(cloud, "ops")
    checkout(cloud, full)
    balance(cloud)
    assert where(api) == roomy["runner_id"]
    ready(api, roomy, ["ops"])
    assert claim(api, roomy, "ops") is None, "its checkout is still on the full computer"
    with cloud.store.transaction() as c:
        c.execute("UPDATE task_links SET state='removed' WHERE kind='worktree'")
    assert claim(api, roomy, "ops") is not None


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
    another(cloud)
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
        rescues(cloud)
        assert homes(cloud, *AGENTS).count(full["runner_id"]) == left


def test_a_rescue_never_fills_the_next_computer(cloud):
    api = cloud.api
    _, full, roomy = full_and_roomy(cloud, *AGENTS)
    for bot in AGENTS:
        work(cloud, bot)
    balance(cloud)
    report(api, roomy, 20)  # what the first one brought left it neither low nor roomy
    rescues(cloud, 4)
    assert homes(cloud, *AGENTS).count(full["runner_id"]) == 2


def test_one_reading_of_a_computer_with_room_brings_it_one_agent(cloud):
    _, full, _ = full_and_roomy(cloud, *AGENTS)
    for bot in AGENTS:
        work(cloud, bot)
    for _ in range(5):
        balance(cloud)
        cloud.at[0] += 10
    assert homes(cloud, *AGENTS).count(full["runner_id"]) == 2


def test_agents_that_leave_a_full_computer_spread_over_those_with_room(cloud):
    pid, full, roomy = full_and_roomy(cloud, *AGENTS)
    third = add(cloud.api, pid)
    for bot in AGENTS:
        work(cloud, bot)
    for _ in range(3):
        balance(cloud)
    assert sorted(homes(cloud, *AGENTS)) == sorted(r["runner_id"] for r in (full, roomy, third))


def test_nothing_moves_among_computers_that_are_all_full(cloud):
    _, full, other = full_and_roomy(cloud, "ops")
    report(cloud.api, other, FLOOR)
    work(cloud)
    held(cloud)
    rescues(cloud, 3)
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
    held(cloud)
    balance(cloud)
    assert where(cloud.api) == sleeper["runner_id"]


def loaded(cloud, r, **load):
    for minute in range(6):
        sample(cloud.api, r, at=cloud.at[0] - 60 * minute, **load)


def test_a_computer_that_rests_between_two_agents_wakes_no_other(cloud):
    pid, full, roomy = full_and_roomy(cloud, *AGENTS)
    report(cloud.api, roomy, 10)
    for bot in AGENTS:
        work(cloud, bot)
    held(cloud)
    report(cloud.api, roomy, 70)
    asleep(cloud, pid)
    for _ in range(4):
        balance(cloud)
        cloud.at[0] += 10
    assert sorted(homes(cloud, *AGENTS)) == sorted([full["runner_id"]] * 2 + [roomy["runner_id"]])


def test_time_a_full_computer_was_away_is_not_time_its_work_was_stuck(cloud):
    pid, full, other = full_and_roomy(cloud, "ops")
    report(cloud.api, other, 10)
    asleep(cloud, pid)
    work(cloud)
    balance(cloud)
    away(cloud.api, full, 300)
    held(cloud)
    report(cloud.api, full, FLOOR, "ops")
    balance(cloud)
    assert where(cloud.api) == full["runner_id"]


@pytest.mark.parametrize("load", [{"used": 15}, {"cpu": 100}], ids=["memory", "cpu"])
def test_work_a_busy_computer_holds_goes_to_one_with_room(cloud, load):
    api = cloud.api
    _, busy, calm = full_and_roomy(cloud, "ops", free=70)
    loaded(cloud, busy, **load)
    loaded(cloud, calm)
    work(cloud)
    balance(cloud)
    assert where(api) == busy["runner_id"], "a short spike passes by itself"
    held(cloud)
    loaded(cloud, busy, **load)
    loaded(cloud, calm, **load)
    balance(cloud)
    assert where(api) == busy["runner_id"], "no computer is better off"
    loaded(cloud, calm)
    balance(cloud)
    assert where(api) == calm["runner_id"]


def test_old_work_does_not_make_a_short_spike_a_long_one(cloud):
    api = cloud.api
    _, busy, calm = full_and_roomy(cloud, "ops", free=70)
    loaded(cloud, calm)
    work(cloud)
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET created_at=?", (H.shift(H.now(), seconds=-7200),))
    loaded(cloud, busy, used=15)
    held(cloud, minutes=5)
    loaded(cloud, busy)
    loaded(cloud, calm)
    held(cloud, minutes=6)
    loaded(cloud, busy, used=15)
    loaded(cloud, calm)
    balance(cloud)
    assert where(api) == busy["runner_id"]


def rented(cloud, pid):
    balance(cloud)
    with cloud.store.read() as c:
        return c.execute("SELECT tico_machines_count FROM compute_pools WHERE id=?", (pid,)).fetchone()[0]


def auto(cloud):
    """A Pool that may rent, whose computers are one full and one low."""
    cloud.hq.caps = {**cloud.hq.caps, "max_cpu": 64}
    cloud.tick(61)
    pid, full, other = full_and_roomy(cloud, "ops")
    report(cloud.api, other, 10)
    with cloud.store.transaction() as c:
        c.execute("UPDATE compute_pools SET tico_machines_mode='auto' WHERE id=?", (pid,))
    return pid, full


def test_auto_adds_a_machine_for_work_stuck_on_a_full_computer_when_every_other_is_low(cloud):
    pid, _ = auto(cloud)
    work(cloud)
    assert rented(cloud, pid) == 0
    held(cloud)
    assert rented(cloud, pid) == 1
    assert rented(cloud, pid) == 1, "the one being made is enough"


def test_auto_adds_a_machine_when_the_only_computer_with_room_cannot_host_the_agent(cloud):
    pid, _ = auto(cloud)
    toolless = add(cloud.api, pid)
    report(cloud.api, toolless, 70, installed=False)
    work(cloud)
    held(cloud)
    assert rented(cloud, pid) == 1


def pinned(cloud, full):
    work(cloud)
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO assignment_pins(bot) VALUES('ops')")


def only_a_session(cloud, full):
    report(cloud.api, full, 70, "ops")
    resumes(cloud, full)
    report(cloud.api, full, FLOOR, "ops")


@pytest.mark.parametrize("bound", [pinned, only_a_session])
def test_work_that_can_go_nowhere_else_rents_and_wakes_nothing(cloud, bound):
    pid, full = auto(cloud)
    bound(cloud, full)
    held(cloud)
    assert rented(cloud, pid) == 0
    asleep(cloud, pid)
    held(cloud)
    balance(cloud)
    assert where(cloud.api) == full["runner_id"]


def left_behind(cloud, home, full=FLOOR):
    """`ops` left `home`, where a queued turn of its saved a session, for a computer with room."""
    turn = resumes(cloud, home)
    another(cloud)
    report(cloud.api, home, full, "ops")
    balance(cloud)
    assert where(cloud.api) != home["runner_id"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE id<>?", (turn["job_id"],))
    return turn


def test_an_agent_goes_back_for_its_session_to_a_computer_that_is_low_but_not_nearly_full(cloud):
    api = cloud.api
    _, home, roomy = full_and_roomy(cloud, "ops", free=70)
    left_behind(cloud, home)
    report(api, roomy, 70, "ops")
    report(api, home, 7)
    balance(cloud)
    assert where(api) == roomy["runner_id"], "it would soon be full again"
    report(api, home, 12)
    balance(cloud)
    assert where(api) == home["runner_id"]


def paid_home(cloud):
    pid = pool(cloud.api)
    home = add(cloud.api, pid, paid=base_computer(cloud, CM.SHARED, 75, hq=True))
    roomy = add(cloud.api, pid)
    host(cloud.api, pid, home, "ops")
    report(cloud.api, home, 70, "ops")
    turn = left_behind(cloud, home)
    report(cloud.api, roomy, 70, "ops")
    return pid, home, roomy, turn


def test_an_agent_goes_back_for_its_session_to_a_machine_that_sleeps(cloud):
    _, home, _, _ = paid_home(cloud)
    report(cloud.api, home, 70)
    away(cloud.api, home, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
    cloud.hq.machines["m-_shared"]["state"] = "stopped"
    balance(cloud)
    assert where(cloud.api) == home["runner_id"]


def test_a_machine_whose_saved_session_a_turn_waits_for_is_awaited(cloud):
    _, home, roomy, turn = paid_home(cloud)
    with cloud.store.read() as c:
        assert scheduler.awaited(c, home["runner_id"]) and not scheduler.awaited(c, roomy["runner_id"])
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (turn["job_id"],))
        assert not scheduler.awaited(c, home["runner_id"])


@pytest.mark.parametrize("why", ["offline", "draining"])
def test_a_session_left_behind_does_not_hold_the_agent_on_its_next_computer(cloud, why):
    api = cloud.api
    pid, home, second = full_and_roomy(cloud, "ops", free=70)
    left_behind(cloud, home)
    third = add(api, pid)
    another(cloud)
    report(api, second, 70, "ops")
    if why == "offline":
        away(api, second, 900)
    else:
        with cloud.store.transaction() as c:
            c.execute("UPDATE compute_pool_members SET draining=1 WHERE runner_id=?", (second["runner_id"],))
            c.execute("UPDATE jobs SET state='canceled' WHERE attempt_id IS NULL")
    balance(cloud)
    assert where(api) == third["runner_id"]


@pytest.mark.parametrize("free, given_up", [(70, False), (7, True)])
def test_auto_keeps_a_sleeping_machine_a_saved_session_waits_on_unless_it_is_nearly_full(
    cloud, monkeypatch, free, given_up
):
    monkeypatch.setattr(scheduler.scale, "quiet", lambda *_: True)
    pid, home, _, turn = paid_home(cloud)
    report(cloud.api, home, free)
    away(cloud.api, home, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")

    def spare():
        with cloud.store.read() as c:
            members = scheduler.fleet(c, pid, cloud.at[0])
            siblings = [m for m in members.values() if m["online"]]
            return scheduler.scale._asleep_for_good(c, members[CM.SHARED], [], siblings, cloud.at[0])

    assert spare() is given_up
    with cloud.store.read() as c:
        machine = scheduler.fleet(c, pid, cloud.at[0])[CM.SHARED]
        given = scheduler.scale._least_missed(
            c, pid, {CM.SHARED: machine}, [], [CM.SHARED], 0, {CM.SHARED: machine["disk"]}, cloud.at[0]
        )
        assert (given is not None) is given_up
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (turn["job_id"],))
    assert spare() is True


def test_a_turn_left_behind_starts_fresh_once_its_computer_is_removed(cloud):
    api = cloud.api
    _, home, roomy = full_and_roomy(cloud, "ops", free=70)
    turn = left_behind(cloud, home)
    with cloud.store.transaction() as c:
        computers.mark_revoked(c, home["runner_id"])
    report(api, roomy, 70, "ops")
    ready(api, roomy, ["ops"], ["attempt_credentials_v1", "fresh_session_v1"])
    again = claim(api, roomy, "ops")
    assert again["job_id"] == turn["job_id"] and again["fresh_session"] and not again.get("continue_thread")


def test_sessions_saved_on_two_computers_both_go_on(cloud):
    api = cloud.api
    _, home, roomy = full_and_roomy(cloud, "ops", free=70)
    first = left_behind(cloud, home)
    report(api, roomy, 70, "ops")
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET held=1 WHERE id=?", (first["job_id"],))
    second = resumes(cloud, roomy)
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET held=0 WHERE id=?", (first["job_id"],))
    assert first["job_id"] != second["job_id"]
    report(api, home, 70)
    report(api, roomy, 70, "ops")
    for _ in range(3):
        balance(cloud)
    assert where(api) == roomy["runner_id"], "the session saved here goes on first"
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (second["job_id"],))
    balance(cloud)
    assert where(api) == home["runner_id"]


def test_a_full_computer_lets_an_agent_go_on_with_its_session_elsewhere(cloud):
    api = cloud.api
    _, home, roomy = full_and_roomy(cloud, "ops", free=70)
    left_behind(cloud, home)
    resumes(cloud, roomy)
    report(api, home, 70)
    report(api, roomy, FLOOR, "ops")
    balance(cloud)
    assert where(api) == home["runner_id"]
    for _ in range(3):
        balance(cloud)
    assert where(api) == home["runner_id"], "the other computer is still full"
