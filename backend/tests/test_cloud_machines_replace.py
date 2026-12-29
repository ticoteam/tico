"""Cloud machines (backend/cloud_machines.py), replacing and deleting one: a person replaces a bot's own machine or the
shared one, a machine HQ lost or marked failed is made again, an old machine's id stays fenced while its deletion
waits for HQ, and an answer HQ gives for a machine replaced meanwhile changes nothing. The rest of the cloud machine
tests are in test_cloud_machines.py and test_cloud_machines_shared.py. HQ is a fake client and the clock is a fake one."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from backend import cloud_machines as CM
from backend.tests.helpers.api import assign, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.model_subscriptions import pick
from backend.tests.helpers.member_bots import agent_ops  # noqa: F401 - fixture for settings confirmation
from backend.tests.helpers.cloud_machines import (
    SIZES,
    adopt,
    claim_on,
    cloud,
    cloud_store,
    employee,
    enrolled,
    idle,
    pausing,
    stopped_when_idle,
    work,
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
    health_of,
)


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


@pytest.mark.parametrize("kind", ["unused", "never_enrolled"])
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


def test_deletion_cleanup_is_bounded_and_continues_without_sizes_or_a_readable_list(cloud_store, monkeypatch):
    monkeypatch.setattr(CM, "DELETION_BATCH", 2)
    with cloud_store.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (CM.SIZES_KEY,))
        for n in range(5):
            mid = f"old-{n}"
            CM.intend_delete(c, {"bot": "ops", "machine_id": mid, "runner_id": None})
            cloud_store.hq.machines[mid] = {"id": mid, "key": f"ops:superseded:{n}", "state": "deleted"}
    cloud_store.hq.fail["list"] = CM.Refused("unreachable")
    cloud_store.manager.synced = None
    for left in (3, 1, 0):
        cloud_store.tick(CM.TICK)
        with cloud_store.store.read() as c:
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


@pytest.mark.parametrize("kind, old_settles", [("replace", False), ("shared", True)])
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


# Each recovery is one of: adopt the lost create first, settle the old id first, lose the create's reply (HQ keeps the
# new machine starting), or have HQ fail it. Every route and every recovery appear without the full cross product.
@pytest.mark.parametrize(
    "kind, recovery",
    [("auto", "adopt_first"), ("auto", "lost_create"), ("replace", "failed_create"), ("shared", "settle_first")],
)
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


@pytest.mark.parametrize("kind, recover", [("replace", "backoff"), ("shared", "replace")])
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


@pytest.mark.parametrize(
    "kind, recover, refusal",
    [
        ("replace", "list", CM.Refused("unreachable")),
        ("shared", "timeout", CM.Refused("http_503", 503)),
        ("replace", "replace", CM.Refused("http_408", 408)),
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


@pytest.mark.parametrize("kind, state", [("replace", "leased"), ("shared", "running")])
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


@pytest.mark.parametrize("settled", [False, "not_found", "deleted"])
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


# A start HQ refuses, a stop HQ takes, and an unanswered stop, whose hold an ordinary deletion still honors.
@pytest.mark.parametrize(
    "kind, action, refused",
    [
        ("shared", "start", CM.Refused("forbidden", 403)),
        ("replace", "stop", None),
        ("unused", "stop", CM.Refused("unreachable")),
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


# A timeout, out of credit and a 4xx: none of them says the boat is not already going.
@pytest.mark.parametrize(
    "kind, refused",
    [
        ("replace", CM.Refused("unreachable")),
        ("shared", CM.Refused("frozen", 402)),
        ("unused", CM.Refused("starts_full", 429)),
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


# A 5xx retry settled by a 404, a 4xx retry HQ cancels, an out-of-credit retry on a stopped boat, and an older HQ's
# machine with no pending field: every settlement and every route.
@pytest.mark.parametrize(
    "kind, state, retry, settlement",
    [
        ("replace", "running", CM.Refused("http_503", 503), "not_found"),
        ("unused", "running", CM.Refused("forbidden", 403), "canceled"),
        ("shared", "stopped", CM.Refused("frozen", 402), "deleted"),
        ("replace", "legacy", None, "deleted"),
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


@pytest.mark.parametrize(
    "kind, refused", [("shared", CM.Refused("forbidden", 403)), ("unused", CM.Refused("machine_busy", 409))]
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


@pytest.mark.parametrize(
    "kind, when, enroll_first",
    [("replace", "during_unknown", False), ("shared", "before_commit", True), ("unused", "during_hq", True)],
)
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
