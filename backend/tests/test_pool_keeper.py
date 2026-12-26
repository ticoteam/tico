"""The Pool keeper: Decide picks one agent and one computer from what the scheduler allows, or nothing moves."""

import pytest

from backend import cloud_machines as CM, cloud_machines_bases as bases, pool_keeper as PK, pool_scheduler as scheduler
from backend import start_places
from backend.store import H
from backend.tests.helpers.api import get, headers, post, runner
from backend.tests.helpers.cloud_machines import (
    cloud,  # noqa: F401 - the fixture
    work,
)
from backend.tests.helpers.cloud_machines_shared import balance, base_computer
from backend.tests.helpers.pools import add, away, host, pool, report, sample, where
from backend.tests.helpers.turns_at_once import set_computer

GUIDANCE = "Keep QA off the studio"


class Decides:
    """Picks the option whose words hold `agent`, then the one that holds `computer`, as sure as `confidence`."""

    model = "test"

    def __init__(self, agent="", computer="", confidence=0.9):
        self.wants, self.confidence, self.read = {"agent": agent, "computer": computer}, confidence, []

    def __call__(self, state, questions, label=None):
        ((name, question),) = questions.items()
        self.read.append((name, state, question["criteria"]))
        escape = {"agent": "leave", "computer": "stay"}[name]
        want = self.wants[name]
        picked = next((o for o, said in question["criteria"].items() if want and o != escape and want in said), escape)
        return {"answers": {name: {"choice": picked, "confidence": self.confidence}}, "model": "test"}


def guide(api, pid, guidance):
    r = api.patch(f"/api/v2/pools/{pid}", json={"guidance": guidance}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    return r.json()["guidance"]


def two(api, *bots, guidance=GUIDANCE):
    """A Pool of a studio with `bots` on it and an empty spare."""
    pid = pool(api)
    guide(api, pid, guidance)
    studio, spare = (add(api, pid, paid=runner(api, label=label)) for label in ("studio", "spare"))
    host(api, pid, studio, *bots)
    report(api, studio, 70, *bots)
    return studio, spare


def look(cloud, decides):
    PK.Keeper(cloud.store, cloud.execution, decides).one_pass(cloud.at[0])


def full(api, r):
    """Its one turn is taken, by a bot no look may move."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=1 WHERE id=?", (r["runner_id"],))
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at) VALUES(?,?,?,'running',?)",
            ("busy-" + r["runner_id"], "other-" + r["runner_id"], r["runner_id"], H.now()),
        )


def test_it_moves_the_agent_the_guidance_names_and_then_lets_it_rest(cloud):
    api = cloud.api
    studio, spare = two(api, "ops", "finance")
    decides = Decides("ops", "spare")
    look(cloud, decides)
    assert (where(api), where(api, "finance")) == (spare["runner_id"], studio["runner_id"])
    (_, first, agents), (_, second, computers) = decides.read
    assert first["guidance"] == GUIDANCE
    assert {a["name"] for a in first["agents"].values()} == {"ops", "finance"} and "leave" in agents
    assert [c["full"] for c in first["computers"].values()] == [False, False]
    assert second["moving"]["name"] == "ops" and sorted(computers.values())[-1] == "spare" and "stay" in computers
    report(api, spare, 70, "ops")
    back = Decides("ops", "studio")
    look(cloud, back)
    assert where(api) == spare["runner_id"]
    assert {a["name"] for a in back.read[0][1]["agents"].values()} == {"finance"}


def test_unsure_leave_and_stay_change_nothing(cloud):
    api = cloud.api
    studio, _ = two(api, "ops")
    for decides in (Decides(), Decides("ops"), Decides("ops", "spare", confidence=0.4), lambda *a: {"answers": None}):
        look(cloud, decides)
        assert where(api) == studio["runner_id"]


def test_without_guidance_it_asks_only_about_a_full_computer(cloud):
    api = cloud.api
    studio, spare = two(api, "ops", guidance="")
    decides = Decides("ops", "spare")
    look(cloud, decides)
    assert decides.read == []
    set_computer(api, studio, 0)
    look(cloud, decides)
    assert (decides.read, where(api)) == ([], studio["runner_id"]), "a paused computer keeps its agents"
    full(api, studio)
    look(cloud, decides)
    assert where(api) == spare["runner_id"]


def test_it_asks_nothing_when_no_computer_has_room_or_no_agent_may_move(cloud):
    api = cloud.api
    studio, spare = two(api, "ops")
    decides = Decides("ops", "spare")
    full(api, spare)
    full(api, studio)
    look(cloud, decides)
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=NULL")
    work(cloud, "ops")
    look(cloud, decides)
    assert (decides.read, where(api)) == ([], studio["runner_id"])


@pytest.mark.parametrize("changes", ["room", "guidance"])
def test_a_change_while_decide_thought_cancels_the_move(cloud, changes):
    api = cloud.api
    studio, spare = two(api, "ops")
    decides = Decides("ops", "spare")

    def slow(state, questions, label=None):
        if "computer" in questions:
            full(api, spare) if changes == "room" else guide(api, "production", "")
        return decides(state, questions, label)

    slow.model = "test"
    look(cloud, slow)
    assert len(decides.read) == 2 and where(api) == studio["runner_id"]


def test_it_reads_the_jobs_and_load_and_people_can_change_the_guidance(cloud):
    api = cloud.api
    studio, _ = two(api, "ops")
    sample(api, studio, used=8, cpu=40, at=cloud.at[0])
    post(api, "compute/jobs", {"command": "true", "about": "Count the listings", "pool": "production"})
    decides = Decides()
    look(cloud, decides)
    state = decides.read[0][1]
    assert state["jobs"] == [{"what": "Count the listings", "on": "waiting for room"}]
    assert {(c["name"], c["cpu_pct"], c["memory_pct"]) for c in state["computers"].values()} >= {("studio", 40, 50)}
    assert guide(api, "production", "") == ""
    assert get(api, "pools/production")["guidance"] == ""


def test_a_full_computer_gives_one_agent_an_hour_with_or_without_guidance(cloud):
    api = cloud.api
    studio, spare = two(api, "ops", "finance", guidance="")
    full(api, studio)
    look(cloud, Decides("ops", "spare"))
    cloud.at[0] += PK.EVERY
    decides = Decides("finance", "spare")
    look(cloud, decides)
    guide(api, "production", GUIDANCE)
    look(cloud, decides)
    assert (where(api), where(api, "finance")) == (spare["runner_id"], studio["runner_id"])
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=NULL")
    look(cloud, decides)
    assert where(api, "finance") == spare["runner_id"]


def test_an_agent_the_scheduler_just_moved_rests_too(cloud):
    api = cloud.api
    studio, spare = two(api, "ops")
    with cloud.store.transaction() as c:
        bases.settle(c, "ops", cloud.at[0])
    decides = Decides("ops", "spare")
    look(cloud, decides)
    assert (decides.read, where(api)) == ([], studio["runner_id"])
    cloud.at[0] += scheduler.GUIDED_REST
    report(api, studio, 70, "ops")
    report(api, spare, 70)
    look(cloud, decides)
    assert where(api) == spare["runner_id"]
    with cloud.store.read() as c:
        assert not bases.settled(c, "ops", cloud.at[0])


def test_a_computer_that_went_silent_is_not_full_and_its_old_readings_are_left_out(cloud):
    api = cloud.api
    studio, _ = two(api, "ops", guidance="")
    sample(api, studio, at=cloud.at[0] - 3600)
    decides = Decides("ops", "spare")
    look(cloud, decides)
    assert decides.read == []
    guide(api, "production", GUIDANCE)
    look(cloud, decides)
    shown = {c["name"]: c for c in decides.read[0][1]["computers"].values()}
    assert (shown["studio"]["full"], shown["studio"]["cpu_pct"]) == (False, None)


def test_a_rented_machine_that_is_stopping_gets_no_agent_and_guidance_keeps_one_there(cloud):
    api = cloud.api
    pid = pool(api)
    guide(api, pid, "Keep ops on the rented machine")
    studio = add(api, pid, paid=runner(api, label="studio"))
    rented = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70))
    host(api, pid, studio, "ops")
    report(api, studio, 70, "ops")
    decides = Decides("ops")
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopping")
    look(cloud, decides)
    assert (decides.read, where(api)) == ([], studio["runner_id"])
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="running")
        label = c.execute("SELECT label FROM runners WHERE id=?", (rented["runner_id"],)).fetchone()[0]
    look(cloud, Decides("ops", label))
    assert where(api) == rented["runner_id"]
    report(api, rented, 70, "ops")
    cloud.at[0] += 8 * 86400
    report(api, studio, 70)
    look(cloud, Decides())
    balance(cloud)
    assert where(api) == rented["runner_id"]
    cloud.at[0] += scheduler.GUIDING_FOR  # no decision model since: the usual moves carry on
    balance(cloud)
    assert where(api) == studio["runner_id"]


def test_it_takes_an_agent_off_a_sleeping_machine_but_never_sends_one_there(cloud):
    api = cloud.api
    pid = pool(api)
    guide(api, pid, GUIDANCE)
    studio = add(api, pid, paid=runner(api, label="studio"))
    rented = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70))
    host(api, pid, rented, "ops")
    host(api, pid, studio, "finance")
    report(api, rented, 70, "ops")
    report(api, studio, 70, "finance")
    away(api, rented, 900)
    with cloud.store.transaction() as c:
        CM.save(c, CM.SHARED, state="stopped")
    decides = Decides("ops", "studio")
    look(cloud, decides)
    assert where(api) == studio["runner_id"]
    assert {a["name"] for a in decides.read[0][1]["agents"].values()} == {"ops"}


def test_a_busy_disk_makes_a_computer_full_but_holds_no_start(cloud):
    api = cloud.api
    studio, spare = two(api, "ops", guidance="")

    def disk(io, second):
        at = int(cloud.at[0]) // 60 * 60 + second
        reading = {"at": at, "cpu": 10, "mem_total": 16 << 30, "mem_used": 4 << 30, "io_psi": io}
        post(api, "runners/performance", {"samples": [reading]}, studio["token"])
        with api.app.state.store.read() as c:
            m = scheduler.fleet(c, pid, cloud.at[0])[studio["runner_id"]]
            assert start_places.computer_hold(c, m["id"], cloud.at[0], row=m) is None
            return scheduler.has_capacity(c, m)

    with api.app.state.store.read() as c:
        pid = c.execute("SELECT pool_id FROM bot_pools WHERE bot='ops'").fetchone()[0]
    assert [disk(io, n) for n, io in enumerate((49, 73, 30, 24, 30, 73, None))] == [
        True,
        False,
        False,
        True,
        True,
        False,
        True,
    ]
    disk(73, 8)
    decides = Decides("ops", "spare")
    look(cloud, decides)
    assert where(api) == spare["runner_id"]
    assert [c["disk_busy"] for c in decides.read[0][1]["computers"].values()] in ([True, False], [False, True])
