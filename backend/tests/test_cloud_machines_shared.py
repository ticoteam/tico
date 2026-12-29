"""Cloud machines (backend/cloud_machines.py), the shared machine and what runs on it: every new bot defaults to the
shared machine, a person's plans follow each agent onto it, the stop is fenced against a claim, health names a
machine's problems, a sign-in holds the machine on, and burst computers return their guests. The rest of the cloud
machine tests are in test_cloud_machines.py and test_cloud_machines_replace.py. HQ is a fake client and the clock is a
fake one."""

import json
import time
from types import SimpleNamespace

import pytest

from backend import (
    cloud_access,
    cloud_machines as CM,
    cloud_machines_bases as bases,
    hubdb_pools,
    maintenance_health,
    performance,
    placement,
    readiness,
)
from backend import start_places, thread_bot_status, views_machines
from backend.models import PerformanceSample
from backend.store import H, Problem
from backend.tests.helpers.api import assign, get, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.cloud_access import signals
from backend.tests.helpers.performance import sample
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import OTHER, TOKEN, add, codex_file, company, on, pick
from backend.auth import Identity
from backend.names import SUPPORT_ACTOR
from backend.execution import bot_claimable
from backend.settings_admin import repository_present
from backend import bot_settings as BS
from backend.tests.helpers.cloud_machines import (
    FakeHQ,
    adopt,
    claim_on,
    cloud,
    cloud_store,
    employee,
    enrolled,
    events,
    idle,
    pausing,
    shared_enrolled,
    stopped_when_idle,
    work,
    stamp,
    placed,
    plan_company,
    change_as,
    enroll_made,
    own_computer,
    given,
    payer,
    sign_in_report,
    can_run,
    generation,
    leased,
    reported,
    draining,
    health_of,
)


# ----------------------------------------------------------------------------- the shared machine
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


def test_the_shared_machine_is_made_large_and_pauses_when_idle(cloud):
    adopt(cloud, "ops", "shared")
    assert cloud.row(CM.SHARED)["always_on"] == 0 and cloud.row(CM.SHARED)["size"] == "large"
    assert cloud.tick() == []  # no work yet: Base stays asleep until work arrives
    work(cloud, "ops")
    assert cloud.tick() == ["create"]
    _, key, size, code, _ = cloud.hq.calls[-1]
    assert (key, size) == (CM.SHARED, "large")
    post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})
    idle(cloud)
    cloud.hq.calls.clear()
    cloud.tick(400)
    assert cloud.hq.actions()[-1] == "stop" and cloud.row(CM.SHARED)["state"] == "stopped"


def test_pending_go_live_wakes_paused_shared_base(cloud):
    adopt(cloud, "ops", "shared")
    adopt(cloud, "finance", "shared")
    work(cloud, "ops")
    assert cloud.tick() == ["create"]
    _, _, _, code, _ = cloud.hq.calls[-1]
    rid = post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})["runner_id"]
    idle(cloud)
    cloud.hq.calls.clear()
    cloud.tick(400)
    assert cloud.row(CM.SHARED)["state"] == "stopped"
    # Planned bot with a pending go-live on this paused Base must wake Base so readiness can finish go-live.
    with cloud.store.transaction() as c:
        c.execute("UPDATE bots SET state='planned' WHERE id='finance'")
        c.execute(
            "INSERT INTO registry_metadata VALUES(?,?)",
            (
                "go-live-pending:finance",
                CM.encode(
                    {
                        "bot": "finance",
                        "runner_id": rid,
                        "computer": "Shared cloud machine",
                        "requested_at": CM.H.now(),
                    }
                ),
            ),
        )
    cloud.hq.calls.clear()
    assert cloud.tick(410) == ["start"]
    assert cloud.row(CM.SHARED)["state"] == "starting"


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
        offered = {r["id"] for r in placement.candidates(c, "cpo")}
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


def test_exact_picks_follow_each_agent_onto_shared_and_own_cloud_machines_and_no_machine_gets_a_plan(cloud):
    """Plans run on any computer: a pick is the agent's, never the machine's. Each agent keeps its own exact pick on the
    shared machine or its own one (an admin's choice), a provider added later does not move it, a separate Codex pick
    runs its task model, the agent runs with no local login, and no cloud machine is given a plan."""
    first = plan_company(cloud, "cpo", "ops")
    pick(cloud.api, "cpo", "claude", first)
    shared = shared_for(cloud, "cpo")
    newer = add(cloud.api, secret=OTHER, name="Newer Max")["id"]
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"]
    task_on(cloud.api, "ops", "gpt-6.2-sol", "codex")
    pick(cloud.api, "ops", "claude", newer)
    pick(cloud.api, "ops", "codex", csid)
    own = own_computer(cloud, token="ben-test")
    sign_in_report(cloud, own, "missing")
    assert can_run(cloud, "ops", own["runner_id"]) is True
    codex_heartbeat(cloud, own)
    with cloud.store.read() as c:
        assert readiness.can_run(c, "ops", "codex", model="gpt-6.2-sol")["can_run"]
    assert payer(cloud, "cpo")["subscription_id"] == first
    assert payer(cloud, "ops")["subscription_id"] == newer
    assert payer(cloud, "ops", "codex")["subscription_id"] == csid
    assert not given(cloud, shared["runner_id"]) and not given(cloud, own["runner_id"])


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


def test_a_pool_pick_waits_for_a_connected_plan_and_unblocks_only_the_agents_that_chose_it(cloud):
    """An agent whose pick is a person's pool waits on cloud while that pool is empty or disconnected; a plan added
    after placement joins it on the shared and an own machine alike. An agent with no pick keeps running on its
    computer's own login, and a plan added to one person's pool unblocks only the agents that chose that pool."""
    plan_company(cloud, "cpo", "ops", "inbox", saved=False)
    shared = shared_for(cloud, "cpo")
    own = own_computer(cloud, "ops")
    signed = own_computer(cloud, "inbox")
    sign_in_report(cloud, signed, "ready")
    for bot in ("cpo", "ops"):
        pick(cloud.api, bot, "claude", person="ana")
    for box in (shared, own):
        sign_in_report(cloud, box, "missing")
    assert can_run(cloud, "cpo", shared["runner_id"]) is False
    assert can_run(cloud, "ops", own["runner_id"]) is False
    sid = add(cloud.api)["id"]
    assert can_run(cloud, "cpo", shared["runner_id"]) is True
    assert can_run(cloud, "ops", own["runner_id"]) is True
    assert not payer(cloud, "inbox") and can_run(cloud, "inbox", signed["runner_id"])
    with cloud.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (sid,))
    assert can_run(cloud, "ops", own["runner_id"]) is False
    sign_in_report(cloud, signed, "rejected")
    pick(cloud.api, "inbox", "claude", person="ben")
    assert can_run(cloud, "inbox", signed["runner_id"]) is False
    add(cloud.api, secret=OTHER, name="Ben Max", token="ben-test")
    assert can_run(cloud, "inbox", signed["runner_id"]) is True
    assert can_run(cloud, "ops", own["runner_id"]) is False


def test_moves_by_members_support_and_admins_keep_every_pick_and_give_no_computer_a_plan(cloud):
    """A move never clears Paid by (who may set a pick is checked when it is set) and never gives a computer a plan:
    a member moving its bot to the shared machine, to its own, off to an ordinary computer and back; Support
    reassigning it after its pick was cleared; an admin's cloud choice; a look after its assignment went; and a size
    change or a new member on the shared machine, which never restore a cleared pick."""
    sid = plan_company(cloud, "cpo", "ops", "finance")
    pick(cloud.api, "cpo", "claude", sid)
    pick(cloud.api, "ops", "claude", sid)
    pick(cloud.api, "finance", "claude")  # clears what the first plan started it on (first_payer.py)
    shared = shared_for(cloud, "cpo")["runner_id"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    change_as(cloud, "ops", "cara-test", mode="cloud", placement="shared")
    assert placed(cloud)["ops"] == shared
    assert payer(cloud, "ops")["subscription_id"] == sid and payer(cloud, "cpo")["subscription_id"] == sid
    change_as(cloud, "ops", "cara-test", mode="cloud", placement="own")
    work(cloud, "ops")
    own = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == own["runner_id"] and payer(cloud, "ops")["subscription_id"] == sid

    other = runner(cloud.api, label="Office Mac")
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (other["runner_id"],))
    idle(cloud)
    assign(cloud.api, other, "ops", generation(cloud, "ops"), operator="cara-test")
    assert placed(cloud)["ops"] == other["runner_id"] and given(cloud, other["runner_id"]) == {}
    assign(cloud.api, own, "ops", generation(cloud, "ops"), operator="cara-test")
    assert placed(cloud)["ops"] == own["runner_id"] and given(cloud, own["runner_id"]) == {}
    assert payer(cloud, "ops")["subscription_id"] == sid

    pick(cloud.api, "ops", "claude")
    # Support's session is checked by the route; assign itself is what decides, so it is called with support's identity.
    before = generation(cloud, "ops")
    with cloud.store.transaction() as c:
        cloud.api.app.state.execution.assign(
            c,
            Identity(SUPPORT_ACTOR, "owner", support="full"),
            "ops",
            SimpleNamespace(runner_id=own["runner_id"], expected_generation=before),
        )
    assert generation(cloud, "ops") == before + 1 and payer(cloud, "ops") is None
    assign(cloud.api, other, "ops", generation(cloud, "ops"), operator="ben-test")
    chose = cloud.api.post("/api/v2/bots/ops/cloud-machine", headers=headers("ben-test"), json={"mode": "cloud"})
    assert chose.status_code == 200, chose.text
    assert placed(cloud)["ops"] == own["runner_id"] and payer(cloud, "ops") is None
    with cloud.store.transaction() as c:  # archiving a bot drops its assignment, keeps its row
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    cloud.tick()
    assert given(cloud, own["runner_id"]) == {} and payer(cloud, "ops") is None

    pick(cloud.api, "cpo", "claude")
    change_as(cloud, "cpo", size="large")
    change_as(cloud, "finance", mode="cloud", placement="shared")
    assert placed(cloud)["finance"] == shared
    assert payer(cloud, "cpo") is None and payer(cloud, "finance") is None
    assert given(cloud, shared) == {} and events(cloud, "subscription.given") == []


def test_connect_on_shared_cloud_saves_a_provider_without_assigning_it_to_the_machine(cloud):
    setup(cloud.api)
    company(cloud.api)
    computer, token = _shared_up(cloud)
    login = _connect(cloud)
    sent = post(cloud.api, f"runner-logins/{login['id']}/subscription", {"value": TOKEN}, token=token)
    assert sent["state"] == "done"
    [sub] = get(cloud.api, "model-subscriptions")["subscriptions"]
    assert sub["owner_id"] == "human:ana"
    # It pays for Ana's agents that had no payer (first_payer.py); the computer itself is given nothing.
    with cloud.store.read() as c:
        rows = c.execute("SELECT DISTINCT kind,person,set_by FROM agent_subscriptions").fetchall()
    assert [tuple(row) for row in rows] == [("pool", "human:ana", "keeper")] and sub["agents"]
    assert not given(cloud, computer)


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


# ----------------------------------------------------------------------------- the stop's fence against the claim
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


@pytest.mark.parametrize("refused", [CM.Refused("unreachable"), CM.Refused("sandbox_stopping", 409)])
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


def person_on_own(cloud, with_codex=False):
    setup(cloud.api)
    company(cloud.api)
    on(cloud.api, "ops", "codex", "gpt-6.2-sol")
    sid = add(cloud.api)["id"]
    csid = add(cloud.api, "codex_login", codex_file(), name="ChatGPT")["id"] if with_codex else None
    old = own_computer(cloud)
    pick(cloud.api, "ops", "claude", person="ana")
    return old, sid, csid


def test_a_replacement_keeps_exact_and_pool_picks_but_never_brings_back_a_removed_one(cloud):
    """A Replace keeps the agent's pool pick and its exact Codex pick, even when its bot left the old computer before the
    new one enrolled (deleted() clears the row's computer first), and gives the new machine no plan. A provider
    deleted, or a pick cleared, while a replacement is on its way does not come back with the next machine."""
    old, _, csid = person_on_own(cloud, with_codex=True)
    pick(cloud.api, "ops", "codex", csid)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    second = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == second["runner_id"] != old["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"
    assert payer(cloud, "ops", "codex")["subscription_id"] == csid
    assert not given(cloud, second["runner_id"])
    cloud.tick(400)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    assert cloud.api.delete(f"/api/v2/model-subscriptions/{csid}?confirm=true", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    third = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == third["runner_id"]
    assert payer(cloud, "ops")["person"] == "human:ana"  # the Codex provider's deletion leaves the Claude pool alone
    assert payer(cloud, "ops", "codex") is None
    pick(cloud.api, "ops", "claude")
    cloud.tick(400)
    assert cloud.api.post("/api/v2/bots/ops/cloud-machine/replace", headers=headers()).status_code == 200
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='ops'")
    fourth = enroll_made(cloud, "ops")
    assert placed(cloud)["ops"] == fourth["runner_id"] and payer(cloud, "ops") is None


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


def guest_on_burst(c, burst, base):
    """Puts ops on computer `burst` as a settled guest whose home was `base`; returns `burst`."""
    c.execute("DELETE FROM burst_guests WHERE bot='ops'")
    generation = c.execute(
        "UPDATE assignments SET runner_id=?,generation=generation+1 WHERE bot='ops' RETURNING generation",
        (burst,),
    ).fetchone()[0]
    c.execute(
        "INSERT INTO burst_guests(bot,runner_id,generation,base_runner,return_pending) VALUES(?,?,?,?,?)",
        ("ops", burst, generation, base, "settled"),
    )
    return burst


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


def test_a_burst_return_never_lands_on_a_computer_that_is_gone_or_being_deleted(cloud):
    """#3587, #3767: a burst guest goes home to the shared machine, else the computer it left, else its own machine.
    None is a home while its computer is revoked or its machine has a pending deletion (an HQ refusal can leave the
    intent with the computer still enrolled): the guest goes to the next one, or waits on the burst computer and goes
    home once HQ refused the deletion for good."""
    from backend import compute_pool

    computer = own_computer(cloud, "ops")["runner_id"]
    gone, shared, burst = (runner(cloud.api, label=label)["runner_id"] for label in ("Gone", "Shared", "Burst"))

    def home(c):
        return c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0]

    with cloud.store.transaction() as c:
        assert not CM.row(c, CM.SHARED)
        # The computer it left is its own machine's, being deleted: no home, it waits.
        guest_on_burst(c, burst, computer)
        CM.intend_delete(c, CM.row(c, "ops"), "manual")
        assert not compute_pool.return_guests(c, burst) and home(c) == burst
        # The computer it left is revoked: its own machine is the fallback, but not while that is being deleted.
        guest_on_burst(c, burst, gone)
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), gone))
        assert not compute_pool.return_guests(c, burst) and home(c) == burst
        c.execute("DELETE FROM cloud_machine_deletions")  # the same machine, not being deleted: the return lands
        assert compute_pool.return_guests(c, burst) and home(c) == computer
        # A shared machine whose computer is revoked, or that is being deleted, is no home: back to the computer it left.
        c.execute(
            "INSERT INTO cloud_machines(bot,mode,placement,machine_id,runner_id,state) VALUES(?,?,?,?,?,?)",
            (CM.SHARED, "cloud", "shared", "m-shared", shared, "running"),
        )
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), shared))
        guest_on_burst(c, burst, computer)
        assert compute_pool.return_guests(c, burst) and home(c) == computer
        c.execute("UPDATE runners SET revoked_at=NULL WHERE id=?", (shared,))
        CM.intend_delete(c, CM.row(c, CM.SHARED), "manual")
        guest_on_burst(c, burst, computer)
        assert compute_pool.return_guests(c, burst) and home(c) == computer
        # With no own machine left either, a guest that left the shared computer waits while its deletion is pending,
        # then returns to it once HQ refused the deletion for good.
        CM.save(c, "ops", state="deleted")
        guest_on_burst(c, burst, shared)
        assert not compute_pool.return_guests(c, burst) and home(c) == burst
        c.execute("DELETE FROM cloud_machine_deletions")
        assert compute_pool.return_guests(c, burst) and home(c) == shared


# ----------------------------------------------------------------------------- several shared Bases
from backend.tests.helpers.cloud_machines_shared import GB, balance, base_computer, bases_of, disk, on_base


def test_more_bases_make_their_rows_and_a_new_shared_bot_goes_on_the_roomiest(cloud):
    cloud.hq.caps = {**cloud.hq.caps, "max_cpu": 64}  # a Pool adds a machine only under a listed CPU cap
    # One Base (every company until a person or the autoscaler chooses more): nothing is written for it and no other row is made.
    adopt(cloud, "ops", "shared")
    assert cloud.row("ops")["base"] is None and cloud.row("_shared:2") is None
    assert get(cloud.api, "cloud-machines")["shared"]["bases"] == 1
    post(cloud.api, "cloud-machines/shared", {"bases": 9}, expected=422)

    body = post(cloud.api, "cloud-machines/shared", {"bases": 2, "always_on": True})
    assert body["shared"]["bases"] == 2
    base2 = cloud.row("_shared:2")
    assert (base2["placement"], base2["size"], base2["always_on"]) == ("shared", cloud.row(CM.SHARED)["size"], 1)
    with cloud.store.transaction() as c:  # a row lost another way is made again at the next look
        c.execute("DELETE FROM cloud_machines WHERE bot='_shared:2'")
    cloud.tick(CM.SYNC)
    assert cloud.row("_shared:2")["placement"] == "shared"

    one = base_computer(cloud, CM.SHARED, 12)
    two = base_computer(cloud, "_shared:2", 60)
    adopt(cloud, "finance", "shared")
    assert bases_of(cloud, "ops", "finance") == {"ops": CM.SHARED, "finance": "_shared:2"}  # ops stays where it was
    disk(cloud, one, 70)
    adopt(cloud, "cpo", "shared")
    assert bases_of(cloud, "cpo") == {"cpo": CM.SHARED}
    disk(cloud, one, 5)  # nearly full
    with cloud.store.read() as c:
        assert CM.roomiest_base(c, at=cloud.at[0]) == "_shared:2"
    # Both are low and only 9 GiB apart. The quieter Base is critical.
    disk(cloud, one, 14)
    disk(cloud, two, 5)
    with cloud.store.read() as c:
        assert CM.roomiest_base(c, at=cloud.at[0]) == CM.SHARED


def test_a_nearly_full_base_gives_one_idle_bot_an_hour_to_a_roomy_one(cloud):
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 90)
    on_base(cloud, one, "ops", "finance", "cpo")
    disk(cloud, one, 12, ("ops", "finance", "cpo"))  # low but above the emergency threshold
    work(cloud, "cpo")  # a turn queued
    with cloud.store.transaction() as c:  # a task worktree on Base 1's disk
        task = H.task_create(c, "human:ana", "Work", "Keep a checkout", "bot:finance")
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id) "
            "VALUES(?,?,'worktree','',?,'present','bot:finance',?)",
            (H.new_id(), task["id"], H.now(), one["runner_id"]),
        )
    balance(cloud)  # in id order: cpo and finance are passed over
    assert bases_of(cloud, "ops", "finance", "cpo") == {"ops": "_shared:2", "finance": CM.SHARED, "cpo": CM.SHARED}
    with cloud.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == two["runner_id"]
    assert [json.loads(e["detail"]) for e in events(cloud, "cloud_machine.base_moved")] == [
        {"from": CM.SHARED, "to": "_shared:2", "reason": "low_disk", "jobs": 0}
    ]

    idle(cloud)  # cpo is free to go now, but Base 1 gave a bot this hour
    balance(cloud)
    assert bases_of(cloud, "cpo") == {"cpo": CM.SHARED}
    cloud.at[0] += 3599
    balance(cloud)
    assert bases_of(cloud, "cpo") == {"cpo": CM.SHARED}
    cloud.at[0] += 1
    disk(cloud, two, 20)  # 20% and under 25 GB free: no room to spare
    balance(cloud)
    assert bases_of(cloud, "cpo") == {"cpo": CM.SHARED}
    disk(cloud, two, 30)
    balance(cloud)
    assert bases_of(cloud, "cpo", "finance") == {"cpo": "_shared:2", "finance": CM.SHARED}


def test_fewer_bases_empty_the_highest_one_bot_a_look_then_delete_it(cloud):
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 50)
    on_base(cloud, two, "ops", "finance")
    disk(cloud, two, 50, ("ops", "finance"))
    adopt(cloud, "cpo", "shared")  # set to Base 2, with no computer yet
    with cloud.store.transaction() as c:
        CM.save(c, "cpo", base="_shared:2")
    work(cloud, "finance")

    post(cloud.api, "cloud-machines/shared", {"bases": 1})
    balance(cloud)
    assert bases_of(cloud, "ops", "finance", "cpo") == {"ops": CM.SHARED, "finance": "_shared:2", "cpo": CM.SHARED}
    with cloud.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == one["runner_id"]
    balance(cloud)  # finance has a turn queued: it waits on Base 2, and Base 2 is kept for it
    assert cloud.row("_shared:2") and not cloud.row("_shared:2")["deleting"]
    idle(cloud)
    balance(cloud)
    assert bases_of(cloud, "finance") == {"finance": CM.SHARED}
    assert cloud.row("_shared:2")["deleting"]
    with cloud.store.transaction() as c:  # a later Base 2 must not take these for its own
        c.execute("INSERT INTO cloud_machine_enrollment_failures(machine_id,bot) VALUES('m-old','_shared:2')")
        CM.put_meta(c, bases.MOVED_KEY + "_shared:2", str(cloud.at[0]))
    cloud.manager.cleanup_deletions(cloud.hq, cloud.at[0])  # HQ confirms: it never knew this machine
    assert cloud.row("_shared:2") is None
    with cloud.store.read() as c:
        assert c.execute("SELECT revoked_at FROM runners WHERE id=?", (two["runner_id"],)).fetchone()[0]
        assert not c.execute("SELECT 1 FROM cloud_machine_enrollment_failures WHERE bot='_shared:2'").fetchone()
        assert CM.meta_float(c, bases.MOVED_KEY + "_shared:2") is None
    assert len(events(cloud, "cloud_machine.base_removed")) == 1


@pytest.mark.parametrize("queued", ["paused", "planned", "held", "runnable", "continuation"])
def test_a_removed_base_lets_a_bot_go_whose_queued_turn_starts_nowhere_soon(cloud, queued):
    """A turn of a bot no claim takes (paused, planned), or one under a limit's hold, waits for the bot wherever it
    is: it never holds a Base being emptied for good. A turn that could start now, or a continuation that may have to
    resume on that computer, does."""
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 50)
    on_base(cloud, two, "ops")
    disk(cloud, two, 50, ("ops",))
    work(cloud, "ops")
    with cloud.store.transaction() as c:
        if queued in ("paused", "planned"):
            c.execute("UPDATE bots SET state=? WHERE id='ops'", (queued,))
        if queued == "held":
            c.execute("UPDATE jobs SET held=1 WHERE bot_id='ops'")
        if queued == "continuation":  # held too: only its saved run on Base 2's computer holds the bot there
            c.execute("UPDATE jobs SET attempt_id='saved-on-base-2',held=1 WHERE bot_id='ops'")
    post(cloud.api, "cloud-machines/shared", {"bases": 1})
    balance(cloud)
    moves = queued in ("paused", "planned", "held")
    assert bases_of(cloud, "ops") == {"ops": CM.SHARED if moves else "_shared:2"}
    with cloud.store.read() as c:
        assert (
            c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0]
            == (one if moves else two)["runner_id"]
        )
        assert c.execute("SELECT state FROM jobs WHERE bot_id='ops'").fetchone()[0] == "queued"  # nothing is lost
    balance(cloud)
    assert bool(cloud.row("_shared:2")["deleting"]) == moves


def test_a_removed_base_lets_a_bot_with_an_idle_task_checkout_go_once_its_computer_saved_it(cloud):
    """A full Base keeps a bot with a task worktree on its computer; a Base being emptied lets it go. Its computer
    saves and removes the checkout (left behind), the bot's new computer sets it up again, and only then is the old
    machine deleted."""
    from backend import pool_scheduler, worktrees as W
    from backend.models import WorktreeStatus

    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 50)
    on_base(cloud, two, "ops")
    disk(cloud, two, 50, ("ops",))
    with cloud.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Work", "Keep a checkout", "bot:ops")
        link = H.new_id()
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,branch,path,detail) "
            "VALUES(?,?,'worktree','',?,'present','bot:ops',?,'Acme/product','tico/work','tasks/work',?)",
            (link, task["id"], H.now(), two["runner_id"], json.dumps({"owner": "bot:ops", "checkout_state": "ready"})),
        )
        c.execute("UPDATE jobs SET state='canceled'")  # idle: no turn of the task waits
        full = pool_scheduler.fleet(c, "default", cloud.at[0])["_shared:2"]
        assert not pool_scheduler.movable(c, full, "low_disk", cloud.at[0])
        assert [r["bot"] for r in pool_scheduler.movable(c, full, "drain", cloud.at[0])] == ["ops"]
    post(cloud.api, "cloud-machines/shared", {"bases": 1})
    balance(cloud)
    assert bases_of(cloud, "ops") == {"ops": CM.SHARED}
    with cloud.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == one["runner_id"]
    balance(cloud)
    assert not cloud.row("_shared:2")["deleting"]  # the checkout is only on Base 2's disk
    later = cloud.at[0] + 3600  # long past its pause: only the unsaved checkout keeps it up

    def look(state):
        """What the manager does with Base 2's machine, running or stopped, an hour on."""
        with cloud.store.read() as c:
            current = {**CM.row(c, "_shared:2"), "state": state, "always_on": 0, "active_at": 0}
            return CM.decide(current, CM.facts(c, cloud.store.settings, current, later), later, 300)[0]

    assert look("running") != "stop" and look("stopped") == "start"
    old = Identity("runner:" + two["runner_id"], "runner", runner_id=two["runner_id"])
    with cloud.store.transaction() as c:
        actions = W.heartbeat(c, old, [], True)
        assert [a["action"] for a in actions if a["link_id"] == link] == ["remove"]
        row = c.execute("SELECT computer_id,state,detail FROM task_links WHERE id=?", (link,)).fetchone()
        assert row["state"] == "present" and json.loads(row["detail"])["left_behind"] == one["runner_id"]
    balance(cloud)
    assert not cloud.row("_shared:2")["deleting"]
    with cloud.store.transaction() as c:  # Base 2 saved it and removed it: it is set up again on Base 1
        W.heartbeat(c, old, [WorktreeStatus(link_id=link, state="removed", branch=None)], True)
        row = c.execute("SELECT computer_id,state FROM task_links WHERE id=?", (link,)).fetchone()
        assert tuple(row) == (one["runner_id"], "pending")
    assert look("running") == "stop" and look("stopped") is None  # saved: nothing holds it up
    balance(cloud)
    assert cloud.row("_shared:2")["deleting"]


def test_a_removed_base_whose_checkout_save_was_refused_pauses_between_retries_and_shows_on_health(cloud):
    """A save its computer refused waits for its retry (worktrees' backoff): until then nothing holds the machine up,
    and the retry wakes it under a want of its own. A Base still being emptied long after the count went down, or whose
    computer has used up its fast retries, needs a look on Health."""
    from backend import cloud_machines_views as V
    from backend.worktrees import ACTION_FAILED, CLEANUP_TRIES

    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 50)
    on_base(cloud, two, "ops")
    disk(cloud, two, 50, ("ops",))
    detail = {"owner": "bot:ops", "checkout_state": "ready", "cleanup_requested": True, "error": ACTION_FAILED + " x"}
    with cloud.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Work", "Keep a checkout", "bot:ops")
        link = H.new_id()
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,created_at,state,added_by,computer_id,repo,branch,path,detail) "
            "VALUES(?,?,'worktree','',?,'present','bot:ops',?,'Acme/product','tico/work','tasks/work','{}')",
            (link, task["id"], H.now(), two["runner_id"]),
        )
        c.execute("UPDATE jobs SET state='canceled'")
    post(cloud.api, "cloud-machines/shared", {"bases": 1})
    balance(cloud)
    assert bases_of(cloud, "ops") == {"ops": CM.SHARED}
    later = cloud.at[0] + 3600
    retry = later + 600

    def refused(attempts):
        with cloud.store.transaction() as c:
            found = {**detail, "cleanup_attempts": attempts, "cleanup_retry_at": CM.stamp(retry)}
            c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(found), link))

    def look(state, at):
        with cloud.store.read() as c:
            current = {**CM.row(c, "_shared:2"), "state": state, "always_on": 0, "active_at": 0}
            found = CM.facts(c, cloud.store.settings, current, at)
            return CM.decide(current, found, at, 300)[0], found["wants"]

    refused(2)
    assert look("running", later) == ("stop", []) and look("stopped", later) == (None, [])
    assert look("stopped", retry) == ("start", [f"{CM.UNSAVED_WANT}{two['runner_id']}@{int(retry)}"])
    balance(cloud)
    assert not cloud.row("_shared:2")["deleting"]  # still unsaved: never deleted

    def health():
        with cloud.store.read() as c:
            pool = CM.pool_view(c)
        return pool["health"], pool["bases"][1]["problem"]

    assert health() == ("healthy", "")
    refused(CLEANUP_TRIES)
    assert health() == ("attention", V.DRAIN_STUCK)
    refused(2)
    cloud.at[0] += V.DRAIN_STUCK_AFTER + 1
    assert health() == ("attention", V.DRAIN_STUCK)


def test_a_bot_on_its_own_computer_keeps_its_checkouts_there_whichever_computer_base_1_runs_on(cloud):
    """Only a guest out on an overflow computer has a home elsewhere: a bot on Base 2 or on its own machine keeps its
    checkouts where it runs, and its computer never takes them for left behind."""
    from backend import worktrees as W

    own = own_computer(cloud, "finance")["runner_id"]
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 50)
    on_base(cloud, two, "ops")
    with cloud.store.read() as c:
        for bot, computer in (("ops", two["runner_id"]), ("finance", own)):
            assert W.home_computer(c, bot) == computer
            assert W.left_behind(c, {"owner_id": "bot:" + bot}, computer) is None


def test_a_nearly_full_base_gives_a_bot_to_a_base_not_made_yet_which_its_move_makes(cloud):
    one = base_computer(cloud, CM.SHARED, 50, hq=True)
    on_base(cloud, one, "ops", "finance")
    disk(cloud, one, 5, ("ops", "finance"))
    post(cloud.api, "cloud-machines/shared", {"bases": 2})  # Base 2 has a row and no machine yet
    balance(cloud)
    assert bases_of(cloud, "ops", "finance") == {"finance": "_shared:2", "ops": CM.SHARED}
    with cloud.store.read() as c:  # it stays on Base 1's computer until Base 2's enrolls
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='finance'").fetchone()[0] == one["runner_id"]
    assert len(events(cloud, "cloud_machine.base_moved")) == 1
    cloud.hq.calls.clear()
    cloud.tick()
    (made,) = [call for call in cloud.hq.calls if call[0] == "create"]
    assert made[1] == "_shared:2"
    two = post(cloud.api, "runners/enroll", {"code": made[3], "label": "boat-vm", "platform": "linux"})
    with cloud.store.read() as c:
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='finance'").fetchone()[0] == two["runner_id"]


def test_a_removed_base_rehomes_bots_off_its_computer_and_waits_for_anything_still_on_it(cloud):
    post(cloud.api, "cloud-machines/shared", {"bases": 2})
    one = base_computer(cloud, CM.SHARED, 50)
    two = base_computer(cloud, "_shared:2", 50)
    on_base(cloud, one, "ops")
    on_base(cloud, two, "finance")
    with cloud.store.transaction() as c:
        CM.save(c, "ops", base="_shared:2")  # set to Base 2 while Base 1's computer runs it
        CM.save(c, "finance", base=None)  # set to Base 1 while still on Base 2's computer
    post(cloud.api, "cloud-machines/shared", {"bases": 1})
    balance(cloud)
    assert bases_of(cloud, "ops", "finance") == {"ops": CM.SHARED, "finance": CM.SHARED}
    assert not cloud.row("_shared:2")["deleting"]  # finance is still on its computer
    with cloud.store.transaction() as c:
        c.execute("UPDATE assignments SET runner_id=? WHERE bot='finance'", (one["runner_id"],))
        CM.save(c, "_shared:2", create_asked_at=cloud.at[0])  # a create still unanswered
    balance(cloud)
    assert not cloud.row("_shared:2")["deleting"]
    with cloud.store.transaction() as c:
        CM.save(c, "_shared:2", create_asked_at=None)
    balance(cloud)
    assert cloud.row("_shared:2")["deleting"]


def test_a_new_bot_never_goes_on_a_base_being_deleted_or_stuck_unmade(cloud):
    post(cloud.api, "cloud-machines/shared", {"bases": 3})
    base_computer(cloud, CM.SHARED, 50)
    base_computer(cloud, "_shared:2", 90)
    with cloud.store.transaction() as c:
        CM.save(c, "_shared:3", problem="no_enroll")
        assert CM.roomiest_base(c, at=cloud.at[0]) == "_shared:2"
        CM.intend_delete(c, CM.row(c, "_shared:2"))
        assert CM.roomiest_base(c, at=cloud.at[0]) == CM.SHARED


def overloaded(cloud, *computers):
    """A minute passes and each computer reports it: load 30, its CPU spent, 20% of its memory used."""
    cloud.at[0] += 60
    for computer in computers:
        reading = PerformanceSample(
            **sample(int(cloud.at[0]), cpu=97.0, mem=0.2) | {"load": [30.0, 30.0, 30.0], "disk": []}
        )
        with cloud.store.transaction() as c:
            performance.ingest(c, computer["runner_id"], [reading], now=cloud.at[0])
            beat(c, cloud, computer)
    cloud.manager.tick()


def beat(c, cloud, computer):
    """A heartbeat as the route takes it (`checked_in`), at the manager's clock."""
    rid = computer["runner_id"]
    c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (CM.stamp(cloud.at[0]), rid))
    CM.checked_in(c, rid)


def test_online_wedged_shared_base_restarts_once_keeping_disk(cloud, monkeypatch):
    """Two Bases report load 30 with 20% of memory used and start nothing for 15 minutes, one of them holding a turn it
    was given: each is stopped and started once, on the machine it has, and one that comes back and still starts nothing
    is not restarted again."""
    keys = (CM.SHARED, "_shared:4")
    post(cloud.api, "cloud-machines/shared", {"bases": 4})
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('botops','botops','Agent Ops','active')")
        c.execute("DELETE FROM cloud_machines WHERE bot IN ('_shared:2','_shared:3')")
    one, four = (base_computer(cloud, key, 60, hq=True) for key in keys)
    for key in ("_shared:2", "_shared:3"):  # these two have no bot, and pause
        base_computer(cloud, key, 30, hq=True)
    on_base(cloud, one, "ops")
    on_base(cloud, four, "finance")
    ready(cloud.api, one, ["ops"])
    ready(cloud.api, four, ["finance"])
    for bot in ("ops", "finance"):
        work(cloud, bot)
    parked = claim_on(cloud, one, "ops")["attempt"]["id"]  # given to the first Base, which never starts it
    cloud.at[0] = time.time()
    monkeypatch.setattr(H, "now", lambda: CM.stamp(cloud.at[0]))  # events are dated on the clock the hold is timed by
    with cloud.store.transaction() as c:
        c.execute("UPDATE cloud_machines SET pause_minutes=30,active_at=?", (cloud.at[0],))
        machines = {key: CM.row(c, key)["machine_id"] for key in keys}
        homes = placed(cloud)

    def asked(action):
        return sorted(call[1] for call in cloud.hq.calls if call[0] == action and call[1] in machines.values())

    def minute():
        with cloud.store.transaction() as c:  # the parked turn's runner renews its lease
            c.execute("UPDATE attempts SET lease_until=? WHERE state='leased'", (H.shift(H.now(), hours=9),))
        for machine in machines.values():  # HQ soon lists what it started as running
            if cloud.hq.machines[machine]["state"] == "starting":
                cloud.hq.machines[machine]["state"] = "running"
        overloaded(cloud, one, four)

    cloud.hq.calls.clear()
    for _ in range(5 + CM.OFFLINE_RESTART_DELAY // 60):  # six readings make a hold, which then lasts 15 minutes
        minute()
        assert asked("stop") == [] and leased(cloud, one["runner_id"]) == ["ops"]
    minute()
    assert asked("stop") == sorted(machines.values())
    with cloud.store.read() as c:
        gone = c.execute("SELECT state,started_at FROM attempts WHERE id=?", (parked,)).fetchone()
        assert (gone["state"], gone["started_at"]) == ("expired", None)  # handed back, not lost
        assert [r[0] for r in c.execute("SELECT state FROM jobs WHERE bot_id IN ('ops','finance')")] == ["queued"] * 2
        assert CM.held(c, one["runner_id"]) and CM.held(c, four["runner_id"])  # no claim comes in between
    # A heartbeat sent before the stop arrives after it.
    for key, computer in zip(keys, (one, four), strict=True):
        with cloud.store.transaction() as c:
            beat(c, cloud, computer)
        assert cloud.row(key)["problem"] == CM.OFFLINE_RESTARTING
    cloud.tick(10)
    assert asked("start") == sorted(machines.values())
    with cloud.store.transaction() as c:  # still held by the readings from before: not back yet
        beat(c, cloud, one)
    assert cloud.row(CM.SHARED)["problem"] == CM.OFFLINE_RESTARTING

    for computer in (one, four):  # a calm reading and a beat since the start: they are back
        calm = PerformanceSample(**sample(int(cloud.at[0]) + 50, mem=0.2) | {"disk": []})
        with cloud.store.transaction() as c:
            performance.ingest(c, computer["runner_id"], [calm], now=cloud.at[0] + 50)
    cloud.at[0] += 50
    for key, computer in zip(keys, (one, four), strict=True):
        with cloud.store.transaction() as c:
            beat(c, cloud, computer)
        assert cloud.row(key)["problem"] == "" and cloud.row(key)["machine_id"] == machines[key]
    assert placed(cloud) == homes

    # They hold again and no turn has started since. finance's Base was restarted for nothing; ops's turn starts there.
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at,started_at,finished_at) "
            "VALUES('ran','ops',?,'completed',?,?,?)",
            (one["runner_id"], *[CM.stamp(cloud.at[0] + 1)] * 3),
        )
    cloud.hq.calls.clear()
    for _ in range(2 * CM.OFFLINE_RESTART_GAP // 60):
        minute()  # its look renews the machines, and the next has nothing to send
        cloud.tick()
    assert asked("stop") == [machines[CM.SHARED]]  # past the hour, once: a turn had started on it
    assert [cloud.row(key)["problem"] for key in keys] == [CM.WEDGED] * 2
    assert sorted(e["target"] for e in events(cloud, "cloud_machine.wedged")) == sorted(keys)
    with cloud.store.read() as c:
        found = c.execute("SELECT id FROM tasks WHERE title LIKE 'Check %cloud machine' AND owner_id='bot:botops'")
        cards = sorted(H.task_words(c, r["id"]) for r in found)
        assert len(cards) == 2 and "Shared cloud machine 4 was restarted and came back" in cards[0]
        assert all("will not replace the machine" in card for card in cards)
        # New bots and overflow go elsewhere, though its disk is the emptiest.
        assert CM.roomiest_base(c, at=cloud.at[0]) in ("_shared:2", "_shared:3")
        base = c.execute("SELECT * FROM runners_with_state WHERE id=?", (four["runner_id"],)).fetchone()
        job = c.execute("SELECT * FROM jobs WHERE bot_id='finance'").fetchone()
        assert not cloud.manager.base_slot(c, cloud.execution, base, job, cloud.at[0])
    # Its hold lets go: it is open again.
    calm = PerformanceSample(**sample(int(cloud.at[0]) + 60, mem=0.2) | {"disk": []})
    cloud.at[0] += 60
    with cloud.store.transaction() as c:
        performance.ingest(c, four["runner_id"], [calm], now=cloud.at[0])
        beat(c, cloud, four)
    cloud.tick()
    cloud.tick(1)
    assert cloud.row("_shared:4")["problem"] == ""
    assert not {"create", "delete"} & set(cloud.hq.actions()) and placed(cloud) == homes


def test_a_turn_claimed_without_a_start_place_keeps_a_wedged_base_from_a_restart(cloud, monkeypatch):
    """An older runner starts a turn as it claims it: leased is all the server knows of it, and it may be running."""
    base = base_computer(cloud, CM.SHARED, 60, hq=True)
    on_base(cloud, base, "ops")
    ready(cloud.api, base, ["ops"])
    work(cloud, "ops")
    aid = post(cloud.api, "jobs/claim", {"bot": "ops"}, token=base["token"])["attempt"]["id"]
    cloud.at[0] = time.time()
    monkeypatch.setattr(H, "now", lambda: CM.stamp(cloud.at[0]))
    cloud.hq.calls.clear()

    def past_the_hold():
        for _ in range(8 + CM.OFFLINE_RESTART_DELAY // 60):
            with cloud.store.transaction() as c:
                c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), hours=9), aid))
            overloaded(cloud, base)

    past_the_hold()
    with cloud.store.read() as c:
        assert CM.start_held(c, base["runner_id"]) and CM.parked(c, base["runner_id"]) == []
    assert "stop" not in cloud.hq.actions() and leased(cloud, base["runner_id"]) == ["ops"]
    with cloud.store.transaction() as c:  # the same turn, had its runner asked for a place: it goes back
        c.execute("INSERT INTO start_places(attempt_id,managed) VALUES(?,1)", (aid,))
        assert CM.parked(c, base["runner_id"]) == [aid]
    past_the_hold()
    assert "stop" in cloud.hq.actions() and leased(cloud, base["runner_id"]) == []


def test_claim_budget_uses_fresh_disk_points_and_ignores_the_previous_boot(cloud):
    computer = base_computer(cloud, CM.SHARED, 60)
    rid = computer["runner_id"]
    start = (int(cloud.at[0]) // 60 - 3) * 60

    def send(at, free):
        point = sample(at)
        point["disk"] = [{"volume": "state", "total_bytes": 40 * 1024**3, "free_bytes": free * 1024**3}]
        post(cloud.api, "runners/performance", {"samples": [point]}, token=computer["token"])

    send(start, 4)  # Above the percentage floor, below the absolute one.
    with cloud.store.transaction() as c:
        assert "disk" in CM.held(c, rid)
        CM.save(c, CM.SHARED, woke_at=start + 30)
        assert not CM.held(c, rid)
    send(start + 60, 4)
    with cloud.store.read() as c:
        assert "disk" in CM.held(c, rid)
    send(start + 120, 9)  # Under the grow reserve (10 GiB), over the claim floor: turns still run.
    with cloud.store.read() as c:
        assert not CM.held(c, rid)


def test_cloud_waits_to_bind_a_bot_until_the_only_base_has_room(cloud):
    adopt(cloud, "ops", "shared")
    machine = base_computer(cloud, CM.SHARED, 12)
    with cloud.store.transaction() as c:
        assert not CM.first_home(c, "ops")
        assert not CM.bind(c, cloud.execution, "ops")
        assert not c.execute("SELECT 1 FROM assignments WHERE bot='ops'").fetchone()
    disk(cloud, machine, 20)
    with cloud.store.transaction() as c:
        assert CM.bind(c, cloud.execution, "ops")
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == machine["runner_id"]


def test_a_full_large_base_still_takes_turns_until_the_hard_floor(cloud):
    """A Base at 12% free is low for placement and growth, yet takes turns: the bots that free space must run."""
    adopt(cloud, "ops", "shared")
    machine = base_computer(cloud, CM.SHARED, 20, ("ops",))
    rid = machine["runner_id"]
    with cloud.store.transaction() as c:
        assert CM.bind(c, cloud.execution, "ops")
    disk(cloud, machine, 12, ("ops",))
    with cloud.store.read() as c:
        assert CM.low_disk(CM.computer_disk(c, rid, CM.row(c, CM.SHARED)))
        assert CM.disk_holds_work(c, rid, CM.row(c, CM.SHARED))  # placement and binding still pass it over
        assert not CM.held(c, rid)
    for free in (4, 0):  # under 5%
        disk(cloud, machine, free, ("ops",))
        with cloud.store.read() as c:
            assert CM.held(c, rid) == CM.DISK_HELD
    assert CM.out_of_disk({"free_bytes": 4 * GB, "total_bytes": 40 * GB})  # 10% free, but under 5 GiB
    assert not CM.out_of_disk({"free_bytes": 6 * GB, "total_bytes": 100 * GB})


def test_work_a_full_disk_holds_is_said_so_everywhere_and_is_no_tico_bug(cloud):
    """The claim gives a computer under its disk floor nothing: Health, the chat, the bot and the Turns line name the
    disk, and Check health files no "queued but no turn starts" bug for it."""
    adopt(cloud, "ops", "shared")
    machine = base_computer(cloud, CM.SHARED, 20, ("ops",))
    with cloud.store.transaction() as c:
        assert CM.bind(c, cloud.execution, "ops")
    work(cloud)
    with cloud.store.transaction() as c:
        old = (H.shift(H.now(), minutes=-16),)
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops' AND state='queued'", old)

    def said():
        queue = next(row for row in get(cloud.api, "health")["checks"] if row["id"] == "queue")["summary"]
        with cloud.store.read() as c:
            rid, settings = machine["runner_id"], cloud.store.settings
            turns = start_places.summary(c, rid, settings)["waits"]
            bugs = {f["check_id"] for f in maintenance_health.findings(c, settings)}
            wait = thread_bot_status.own_wait(c, "ops", detailed=True)
            label = views_machines.queued_label(c, "ops", views_machines.machine(c, "ops"), settings, human=True)[0]
        return queue, turns, bugs, wait, label

    queue, turns, bugs, wait, label = said()
    assert "disk space" not in queue + label and not turns and not wait and "queue_idle" in bugs
    disk(cloud, machine, 4, ("ops",))
    queue, turns, bugs, wait, label = said()
    words = "is almost out of disk space: it starts new work once it has room"
    assert "is low on disk space (4.0 GB, 4% free). Free space or add a computer" in queue
    assert words in label and words in wait["detail"] and wait["code"] == "disk_full"
    assert [(w["reason"], w["code"], w["count"]) for w in turns] == [("disk space", "disk_full", 1)]
    assert "queue_idle" not in bugs

    # Beside work held for another reason, the jobs the disk holds still say so with the same figures.
    with cloud.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Wait for a decision", "", "bot:ops", private=False, lint=False)
        notice = H._wake(c, H.task(c, task["id"]), "bot:ops", "A related task moved.", {"wake": "update"})
        H.task_snooze(c, "human:ana", task["id"], "Approve the plan first.")
        c.execute(
            "UPDATE jobs SET state='queued',created_at=? WHERE message_id=?",
            (H.shift(H.now(), hours=-4), notice["id"]),
        )
    queue = said()[0]
    assert "1 job: waiting for a snooze to end" in queue, queue
    assert "1 job: _shared is low on disk space (4.0 GB, 4% free). Free space or add a computer" in queue, queue


def test_a_long_reason_for_older_work_never_cuts_the_full_disk_out_of_health(cloud):
    """Health clips an agent's row. The disk, which its button is about, is read before work held for its checkouts,
    even with every computer's name as long as a name may be."""
    adopt(cloud, "ops", "shared")
    machine = base_computer(cloud, CM.SHARED, 20, ("ops",))
    homes = [runner(cloud.api, label=letter * 100)["runner_id"] for letter in "ab"]
    with cloud.store.transaction() as c:
        assert CM.bind(c, cloud.execution, "ops")
        c.execute("UPDATE runners SET label=? WHERE id=?", ("m" * 100, machine["runner_id"]))
        task = H.task_create(c, "human:ana", "Split over two computers", "", "bot:ops", private=False, lint=False)
        H.task_create(c, "human:ana", "Held by the disk alone", "", "bot:ops", private=False, lint=False)
        for rid in homes:
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,computer_id,detail) "
                "VALUES(?,?,'worktree',?,'work','present','bot:ops',?,?,'{}')",
                (H.new_id(), task["id"], f"file:///work/{rid}", H.now(), rid),
            )
        c.execute("UPDATE jobs SET created_at=? WHERE state='queued'", (H.shift(H.now(), minutes=-16),))
        c.execute(
            "UPDATE jobs SET created_at=? WHERE state='queued' AND message_id IN "
            "(SELECT id FROM messages WHERE conversation_id=?)",
            (H.shift(H.now(), hours=-4), task["conversation_id"]),
        )
    disk(cloud, machine, 4, ("ops",))
    [row] = [row for row in get(cloud.api, "health")["stuck"] if row["slug"] == "ops"]
    assert [group["reason"] for group in row["queue_reasons"]] == ["worktree_conflict", "disk_full"], row
    told = f"1 job: {'m' * 100} is low on disk space (4.0 GB, 4% free). Free space or add a computer"
    assert told in row["why"], row["why"]
    assert "Task worktrees are split" in row["why"]


def test_the_full_computers_read_together_are_those_the_claim_holds_for_their_disk(cloud):
    """Health reads the full computers in one batch (CM.disk_held): each is one the claim itself holds for its disk,
    never one held for a stop, a deletion, a restart at another size or a missing lease, nor one it does not hold."""
    at, rid = CM.now(), {}

    def add(name, free=4, bot=None, pooled=False, lease=False, sampled=None, **machine):
        rid[name] = runner(cloud.api, label=name)["runner_id"]
        with cloud.store.transaction() as c:
            c.execute(
                "UPDATE runner_states SET readiness=?,capabilities=? WHERE runner_id=?",
                (
                    json.dumps(
                        {"schema_version": 1, "bots": {}, "disk": {"free_bytes": free * GB, "total_bytes": 100 * GB}}
                    ),
                    json.dumps(["burst_lease_v1"] if lease else []),
                    rid[name],
                ),
            )
            if pooled:
                pid = c.execute("SELECT id FROM compute_pools LIMIT 1").fetchone()[0]
                c.execute(
                    "INSERT INTO compute_pool_members(runner_id,pool_id,tier,added_at) VALUES(?,?,0,'now')",
                    (rid[name], pid),
                )
            if bot:
                row = {"bot": bot, "runner_id": rid[name], "machine_id": "m-" + name, "state": "running", **machine}
                c.execute(
                    f"INSERT INTO cloud_machines({','.join(row)}) VALUES({','.join('?' * len(row))})",
                    tuple(row.values()),
                )
            if sampled:
                when, left = sampled
                c.execute(
                    "INSERT INTO perf_points(runner_id,span,created_at,n,cpu,cpu_max,disk_free,disk_total) VALUES(?,60,?,1,0,0,?,?)",
                    (rid[name], int(when), left * GB, 100 * GB),
                )

    with cloud.store.transaction() as c:
        hubdb_pools.create(c, "Production", None)
    add("pool full", pooled=True)
    add("pool roomy", free=50, pooled=True)
    add("pool full by its newest sample", free=50, pooled=True, sampled=(at - 30, 4))
    add("pool with room since its report", pooled=True, sampled=(at - 30, 50))
    add("neither cloud nor pool")
    add("cloud full", bot="_shared:7")
    add("cloud full before its restart", free=50, bot="_shared:8", woke_at=at - 10, sampled=(at - 30, 4))
    add("stopping", bot="_shared:9", stop_until=at + 600)
    add("deleting by computer", bot="_shared:10")
    add("deleting by machine", bot="_shared:11")
    add("resizing", bot="_shared:12", size="large", machine_size="small")
    add("burst without a lease", bot="_burst:1")
    add("burst full", bot="_burst:2", lease=True)
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO burst_launches(bot,managed) VALUES('_burst:1',1),('_burst:2',1)")
        c.execute(
            "INSERT INTO cloud_machine_deletions(machine_id,bot,runner_id) VALUES('m-old','_shared:10',?)",
            (rid["deleting by computer"],),
        )
        c.execute("INSERT INTO cloud_machine_deletions(machine_id,bot) VALUES('m-deleting by machine','_shared:11')")
    with cloud.store.read() as c:
        together = CM.disk_held(c, list(rid.values()))
        assert {name for name in rid if rid[name] in together} == {
            "pool full",
            "pool full by its newest sample",
            "cloud full",
            "burst full",
        }
        assert {name for name in rid if CM.held(c, rid[name]) == CM.DISK_HELD} == {
            name for name in rid if rid[name] in together
        }
        assert together[rid["pool full by its newest sample"]]["free_bytes"] == 4 * GB  # the reading that holds it
        assert CM.disk_held(c, []) == {}
