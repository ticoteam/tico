"""Run the offline placement report against the real claim selector."""

from contextlib import closing
import json
import sys

import pytest

from backend import bot_settings, cloud_machines as CM, compute_pool, compute_shadow, hubdb_pools, models_preset
from backend.tests.helpers.api import assign, claim, post, runner
from backend.tests.helpers.cloud_machines import cloud
from backend.tests.helpers.cloud_machines_shared import base_computer
from backend.tests.helpers.compute_pool import heartbeat


def wave(cloud, monkeypatch, bots=("ops",)):
    monkeypatch.setenv("TICO_GATEWAY_KEY", "synthetic-test-key")
    api = cloud.api
    paid = base_computer(cloud, CM.SHARED, 80)
    local = runner(api)
    for bot in bots:
        assign(api, paid, bot)
    with cloud.store.transaction() as c:
        pid = hubdb_pools.create(c, "Team", None)["id"]
        hubdb_pools.update(c, pid, {"burst_enabled": True})
        for machine in (paid, local):
            hubdb_pools.add(c, pid, machine["runner_id"], "human:ana")
        for bot in bots:
            hubdb_pools.set_bot(c, bot, pid, "human:ana")
            bot_settings.write(c, bot, models_preset.on_gateway(bot_settings.read(c, bot)))
            c.execute("UPDATE bot_config SET repo=? WHERE bot=?", ("acme/" + bot, bot))

        CM.put_meta(c, compute_pool.SETTING, "true")
        CM.put_meta(c, compute_pool.AUTOSCALE, "true")
    for machine in (paid, local):
        body = heartbeat(api, machine, runtime="pi", bots={} if machine is local else None)
        if machine is paid:
            body["readiness"]["bots"] = {bot: body["readiness"]["bots"]["ops"] for bot in bots}
        body["readiness"]["disk"] = dict(total_bytes=100 * 1024**3, free_bytes=80 * 1024**3)
        post(api, "runners/heartbeat", body, token=machine["token"])
    for bot in bots:
        post(api, "chat/" + bot, {"text": "First"})
    return pid, local["runner_id"], paid


def test_shadow_order_only_changes_the_estimate(cloud, monkeypatch):
    pid, local, paid = wave(cloud, monkeypatch)
    with closing(compute_shadow.snapshot(cloud.store.settings.db_path)) as c:
        result = compute_shadow.shadow(c, cloud.execution, pid)
        assert [e["entry_id"] for e in result["entries"]] == [local, CM.SHARED, "provider:boat"]
        assert result["jobs"][0]["destination"] == local, result
        changed = compute_shadow.shadow(c, cloud.execution, pid, [CM.SHARED, local])
        assert changed["jobs"][0]["destination"] == paid["runner_id"], changed
        with pytest.raises(ValueError):
            compute_shadow.shadow(c, cloud.execution, pid, [local, local])
        assert c.total_changes == 0
    assert not cloud.hq.actions()
    assert claim(cloud.api, paid, "ops")


def test_shadow_skips_draining_machine_and_compares_starts(cloud, monkeypatch, capsys, tmp_path):
    pid, local, paid = wave(cloud, monkeypatch)
    with cloud.store.transaction() as c:
        c.execute("UPDATE compute_pool_members SET draining=1 WHERE runner_id=?", (local,))
    db = str(cloud.store.settings.db_path)
    monkeypatch.setattr(sys, "argv", ["compute_shadow", db, pid])
    compute_shadow.main()
    path = tmp_path / "estimate.json"
    saved = json.loads(capsys.readouterr().out)
    # A copy can be analyzed after the job has already started in the source database.
    saved["sampled_at"] = "2099-01-01T00:00:00Z"
    path.write_text(json.dumps(saved))
    monkeypatch.setattr(sys, "argv", ["compute_shadow", db, pid, "--compare", str(path)])
    attempt = claim(cloud.api, paid, "ops")
    compute_shadow.main()
    report = json.loads(capsys.readouterr().out)
    assert report["jobs"][0]["observed_runner"] is None
    assert report["jobs"][0]["destination"] == paid["runner_id"]
    assert report["jobs"][0]["skipped"] == {local: "no_room"}
    post(cloud.api, f"attempts/{attempt['id']}/started", {"thread_id": "started"}, token=paid["token"])
    compute_shadow.main()
    assert json.loads(capsys.readouterr().out)["jobs"][0]["observed_runner"] == paid["runner_id"]


def test_bots_cannot_spend_the_same_slot_or_borrow_after_opt_out(cloud, monkeypatch):
    pid, local, paid = wave(cloud, monkeypatch, ("ops", "finance", "cpo"))
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=2 WHERE id=?", (local,))
        result = compute_shadow.shadow(c, cloud.execution, pid)
        assert [r["destination"] for r in result["jobs"]] == [local, local, paid["runner_id"]], result
        assert result["jobs"][2]["skipped"] == {local: "no_room"}
        hubdb_pools.update(c, pid, {"burst_enabled": False})
        result = compute_shadow.shadow(c, cloud.execution, pid)
        assert len(result["entries"]) == 2
        assert result["jobs"][0]["skipped"] == {local: "ineligible"}
        assert all(r["destination"] != local for r in result["jobs"])


def test_pin_prevents_overflow_when_only_the_other_machine_has_room(cloud, monkeypatch):
    pid, local, paid = wave(cloud, monkeypatch)
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=json_set(readiness,'$.disk.free_bytes',0) WHERE runner_id=?",
            (paid["runner_id"],),
        )
        assert compute_shadow.shadow(c, cloud.execution, pid)["jobs"][0]["destination"] == local
        c.execute("INSERT INTO assignment_pins(bot) VALUES('ops')")
        result = compute_shadow.shadow(c, cloud.execution, pid)
        assert result["jobs"][0]["skipped"] == {local: "ineligible", paid["runner_id"]: "no_room"}
        assert result["jobs"][0]["destination"] is None
        assert not cloud.hq.actions()


def test_live_preview_observes_a_full_home_without_taking_the_job(cloud, monkeypatch, caplog):
    import logging

    pid, local, paid = wave(cloud, monkeypatch)
    home = paid["runner_id"]
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (home,))
    at = cloud.at[0] + CM.BURST_WAIT + 61
    cloud.manager.pressure(at)
    sample = cloud.manager.placement_sample
    assert sample and sample["pool_id"] == pid
    assert [j["destination"] for j in sample["jobs"]] == [local]
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=2 WHERE id=?", (home,))
    attempt = claim(cloud.api, paid, "ops")
    post(cloud.api, f"attempts/{attempt['id']}/started", {"thread_id": "home"}, token=paid["token"])
    with caplog.at_level(logging.INFO):
        cloud.manager.pressure(at + 60)
    assert "predicted=would_prepare observed=home" in caplog.text
    assert home not in caplog.text and sample["jobs"][0]["job"] not in caplog.text
    assert cloud.manager.placement_sample is None
    assert not cloud.hq.actions()


def test_preview_failure_leaves_the_pressure_reading_intact(cloud, monkeypatch, caplog):
    from backend import cloud_machines_pressure as pressure

    pid, _, paid = wave(cloud, monkeypatch)
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (paid["runner_id"],))

    def unavailable(*args, **kwargs):
        raise ValueError("private job details")

    monkeypatch.setattr(compute_shadow, "shadow", unavailable)
    at = cloud.at[0] + CM.BURST_WAIT + 61
    cloud.manager.pressure(at)
    assert "preview unavailable (ValueError)" in caplog.text and "private job details" not in caplog.text
    with cloud.store.read() as c:
        assert pressure.ledger(c, at, pid)[-1]["sat"] == 1
    assert cloud.manager.placement_sample is None


def test_live_preview_forgets_a_disabled_pool_and_ignores_an_absent_job(cloud, monkeypatch):
    pid, _, paid = wave(cloud, monkeypatch)
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (paid["runner_id"],))
        assert compute_shadow.observe(c, cloud.execution, {pid: "absent"}, None, 0) is None
    at = cloud.at[0] + CM.BURST_WAIT + 61
    cloud.manager.pressure(at)
    assert cloud.manager.placement_sample
    with cloud.store.transaction() as c:
        hubdb_pools.update(c, pid, {"burst_enabled": False})
    cloud.manager.pressure(at + 60)
    assert cloud.manager.placement_sample is None


@pytest.mark.parametrize("scope", ["bot", "job"])
def test_preview_peer_error_does_not_log_claim_details(cloud, monkeypatch, caplog, scope):
    from backend import execution

    pid, peer, paid = wave(cloud, monkeypatch)
    with cloud.store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=0 WHERE id=?", (paid["runner_id"],))

    original = execution.claim_refusal

    def check(c, settings, runner, *args, **kwargs):
        if runner["id"] == peer:
            raise ValueError("private peer details")
        return original(c, settings, runner, *args, **kwargs)

    if scope == "bot":
        monkeypatch.setattr(execution, "claim_refusal", check)
    else:
        monkeypatch.setattr(compute_pool, "_offer", check)
    cloud.manager.pressure(cloud.at[0] + CM.BURST_WAIT + 61)
    assert "preview unavailable (ValueError)" in caplog.text
    assert "private peer details" not in caplog.text and peer not in caplog.text
    assert cloud.manager.placement_sample is None
