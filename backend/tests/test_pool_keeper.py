"""The Pool keeper: Decide picks one agent and one computer from what the scheduler allows, or nothing moves."""

from backend import pool_keeper as PK
from backend.tests.helpers.api import get, headers, post, runner
from backend.tests.helpers.cloud_machines import cloud  # noqa: F401 - the fixture
from backend.tests.helpers.cloud_machines import work
from backend.tests.test_compute_jobs import sample
from backend.tests.test_pool_scheduler import add, host, pool, report, where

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
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (r["runner_id"],))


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


def test_a_room_lost_while_decide_thought_cancels_the_move(cloud):
    api = cloud.api
    studio, spare = two(api, "ops")
    decides = Decides("ops", "spare")

    def slow(state, questions, label=None):
        if "computer" in questions:
            full(api, spare)
        return decides(state, questions, label)

    slow.model = "test"
    look(cloud, slow)
    assert len(decides.read) == 2 and where(api) == studio["runner_id"]


def test_it_reads_the_jobs_and_load_and_people_can_change_the_guidance(cloud):
    api = cloud.api
    studio, _ = two(api, "ops")
    sample(api, studio, used=8, cpu=40)
    post(api, "compute/jobs", {"command": "true", "about": "Count the listings", "pool": "production"})
    decides = Decides()
    look(cloud, decides)
    state = decides.read[0][1]
    assert state["jobs"] == [{"what": "Count the listings", "on": "waiting for room"}]
    assert {(c["name"], c["cpu_pct"], c["memory_pct"]) for c in state["computers"].values()} >= {("studio", 40, 50)}
    assert guide(api, "production", "") == ""
    assert get(api, "pools/production")["guidance"] == ""
