"""Two consumers, one company ledger, no hub or cloud credentials."""

from contextlib import ExitStack

import pytest

from backend.compute_ledger import Conflict
from backend.compute_provider import Instance, Quote, Refused, Resources, Started, Unknown
from backend.compute_service import (
    POLL_SECONDS,
    Cancel,
    ReleaseRequired,
    Confirm,
    Entry,
    Held,
    Machine,
    Operation,
    Reserve,
    Service,
    Starting,
    Waiting,
)

VM = ("isolation=vm",)
SIZE = Resources(cpu_millis=2000, memory_bytes=4000, disk_bytes=8000)
LOCAL = Entry(pool_id="pool", entry_id="local", position=1, runner_id="laptop")
SPOT = Entry(
    pool_id="pool",
    entry_id="spot",
    position=2,
    provider_id="spot",
    profile="small",
    capabilities=VM,
    daily_limit_microusd=125,
)
FALLBACK = Entry(pool_id="pool", entry_id="backup", position=3, provider_id="backup", profile="small", capabilities=VM)


def job(name="1", kind="ci", **changes):
    return Reserve(
        pool_id="pool",
        kind=kind,
        work_id=f"acme/repo:{name}",
        generation=1,
        queued_at=changes.pop("queued_at", 100),
        **{**SIZE.model_dump(), **changes},
    )


def machine(runner="laptop", **changes):
    return Machine.model_validate(
        dict(dict(runner_id=runner, machine_epoch="boot", resources=SIZE, capabilities=VM), **changes)
    )


def op(held, key, execution=None):
    fields = dict(reservation_id=held.reservation_id, machine_epoch=held.machine_epoch, operation_id=key)
    return Confirm(**fields, execution_id=execution) if execution else Operation(**fields)


class Cloud:
    settle_seconds = 60

    def __init__(self):
        self.starts = []
        self.stops = []
        self.inventory = []
        self.result: Started | Refused | Unknown | OSError = Started(machine_id="m1")
        self.final = 25

    def price(self, profile, resources):
        return Quote(hourly_microusd=50, max_charge_microusd=100, expires_at=2**62)

    def start(self, request_id, profile, resources, boot):
        self.starts.append(request_id)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def machines(self):
        return self.inventory

    def stop(self, machine_id, request_id):
        assert request_id in self.starts
        self.stops.append((machine_id, request_id))
        return self.final


@pytest.fixture
def fleet(tmp_path):
    clock = [115]
    clouds = {"spot": Cloud(), "backup": Cloud()}
    with ExitStack() as stack:

        def open_service(entries=(FALLBACK, SPOT, LOCAL)):
            service = Service(tmp_path / "compute.sqlite", entries, clouds, clock=lambda: clock[0])
            stack.callback(service.close)
            return service

        yield open_service, clock, clouds


@pytest.mark.parametrize("owned", [False, True])
def test_ci_rents_immediately_when_no_owned_runner_can_isolate_it(fleet, owned):
    open_service, clock, clouds = fleet
    service = open_service([LOCAL, SPOT] if owned else [SPOT])
    if owned:
        service.report(machine(capabilities=()))
    request = job(queued_at=clock[0])
    started = service.reserve(request)
    assert isinstance(started, Starting)
    assert service.reserve(request) == started
    assert clouds["spot"].starts == [started.request_id]


def test_ci_requires_vm_and_uses_the_original_queue_time(fleet):
    open_service, clock, clouds = fleet
    service = open_service()
    service.report(machine())
    clock[0] = 101
    assert service.reserve(job(kind="bot")).runner_id == "laptop"
    request = Reserve.model_validate_json(job().model_dump_json())
    assert service.reserve(request) == Waiting(reason="rent_delay", retry_at=115)
    assert service.reserve(request.model_copy(update={"queued_at": 101})).reason == "request_changed"
    clock[0] = 115
    clouds["spot"].result = Refused(reason="capacity")
    started = service.reserve(request)
    assert started == Starting(entry_id="backup", request_id=clouds["backup"].starts[0])
    assert len(clouds["spot"].starts) == 1
    assert service._launch(clouds["spot"].starts[0])["charge"] == 0
    service.report(machine("vm", request_id=started.request_id))
    assert service.reserve(request).runner_id == "vm"


@pytest.mark.parametrize("resource", ["cpu_millis", "memory_bytes", "disk_bytes"])
def test_consumers_share_one_resource_ledger_and_unused_holds_expire(fleet, resource):
    open_service, clock, _ = fleet
    service = open_service([LOCAL])
    large = {k: v if k == resource else 2 * v for k, v in SIZE.model_dump().items()}
    service.report(machine(resources=Resources(**large)))
    held = service.reserve(job(kind="bot"))
    assert isinstance(held, Held) and service.reserve(job(kind="bot")) == held
    assert service.reserve(job()).reason == "no_capacity"
    clock[0] = held.expires_at
    assert isinstance(service.reserve(job()), Held)
    with pytest.raises(Conflict):
        service.confirm(op(held, "start", "late"))


def test_restart_grants_full_window_and_fenced_execution_blocks_every_generation(fleet):
    open_service, clock, _ = fleet
    service = open_service([LOCAL])
    service.report(machine())
    held = service.reserve(job())
    confirm = op(held, "start", "execution")
    receipt = service.confirm(confirm)
    assert service.confirm(confirm) == receipt
    with pytest.raises(Conflict, match="operation_changed"):
        service.confirm(op(held, "start", "other"))
    with pytest.raises(Conflict, match="invalid_transition"):
        service.confirm(op(held, "again", "other"))
    service.close()
    clock[0] += 600
    service = open_service([LOCAL])
    clock[0] += 89
    renew = op(held, "heartbeat")
    renewed = service.renew(renew)
    assert renewed.expires_at == clock[0] + 90
    clock[0] += 1
    assert service.renew(renew) == renewed
    clock[0] = renewed.expires_at
    assert service.reserve(job()).reason == "fenced"
    service.close()
    service = open_service([LOCAL])
    service.report(machine(machine_epoch="new"))
    next_job = job().model_copy(update={"generation": 2})
    assert service.reserve(next_job).reason == "work_outstanding"
    assert service.reserve(job("other")).reason == "no_capacity"
    with pytest.raises(Conflict, match="wrong_machine_epoch"):
        service.release(op(held, "done").model_copy(update={"machine_epoch": "new"}))
    with pytest.raises(Conflict, match="no_longer_confirmed"):
        service.confirm(confirm)
    assert service.release(op(held, "done")) == service.release(op(held, "done"))
    replacement = service.reserve(next_job)
    assert replacement.machine_epoch == "new"
    assert service.reserve(job()).reason == "stale_generation"
    service.lost("laptop", "boot")
    service.confirm(op(replacement, "confirm", "next"))
    service.lost("laptop", "new")
    assert service.reserve(next_job).reason == "fenced"


@pytest.mark.parametrize("outcome", [TimeoutError(), Unknown()])
def test_lost_reply_survives_restart_without_paying_for_fallback(fleet, outcome):
    open_service, clock, clouds = fleet
    service = open_service()
    spot = clouds["spot"]
    spot.result = outcome
    started = service.reserve(job())
    key = started.request_id
    assert service._launch(key)["charge"] == 100
    assert not service.stop(key)
    service.close()
    clock[0] += 59
    service = open_service()
    spot.inventory = [Instance(request_id="unrelated", machine_id="other", state="running", market="spot")]
    assert service.reserve(job()) == started
    assert service.reserve(job().model_copy(update={"generation": 2})).reason == "work_outstanding"
    spot.inventory.append(
        Instance(request_id=key, machine_id="m1", state="running", market="spot", started_at=115, interruption_at=None)
    )
    clock[0] += POLL_SECONDS
    assert service.reserve(job()) == started
    service.report(machine("vm", request_id=key))
    held = service.reserve(job())
    assert held.runner_id == "vm"
    assert spot.starts == [key] and not clouds["backup"].starts
    with pytest.raises(Conflict):
        service.stop(key)
    service.release(op(held, "done"))
    assert service.stop(key) and service.stop(key)


def test_budget_is_committed_before_start_and_settles_only_on_stop(fleet, monkeypatch):
    open_service, clock, clouds = fleet
    service = open_service([SPOT])
    spot = clouds["spot"]
    start = spot.start

    def launch(key, profile, resources, boot):
        assert not service.ledger.db.in_transaction
        assert service._launch(key)["charge"] == 100
        assert service.reserve(job("second")) == Waiting(status="blocked", reason="daily_limit", retry_at=86400)
        return start(key, profile, resources, boot)

    monkeypatch.setattr(spot, "start", launch)
    started = service.reserve(job())
    monkeypatch.setattr(spot, "start", start)
    spot.final = None
    assert not service.stop(started.request_id)
    assert service.reserve(job("second")).reason == "daily_limit"
    spot.final = 25
    assert service.stop(started.request_id)
    assert service._launch(started.request_id)["charge"] == 25
    assert isinstance(service.reserve(job("second")), Starting)
    assert len(spot.starts) == 2


def test_definitive_refusal_allows_fallback_on_first_inventory(fleet):
    open_service, clock, clouds = fleet
    service = open_service()
    spot = clouds["spot"]
    spot.result = Unknown()
    key = service.reserve(job()).request_id
    clock[0] += 15
    spot.inventory = [Instance(request_id=key, state="refused", market="spot")]
    assert service.reserve(job()).entry_id == "backup"
    assert service._launch(key)["charge"] == 0


def test_epoch_change_and_rejected_late_renewal_remain_fenced(fleet):
    open_service, clock, _ = fleet
    service = open_service([LOCAL])
    service.report(machine())
    old = service.reserve(job())
    service.report(machine(machine_epoch="next"))
    with pytest.raises(Conflict):
        service.confirm(op(old, "start", "old"))
    held = service.reserve(job("new"))
    service.confirm(op(held, "start", "live"))
    clock[0] += 91
    with pytest.raises(Conflict):
        service.renew(op(held, "late"))
    service.close()
    assert open_service([LOCAL]).reserve(job("new")).reason == "fenced"


def test_interrupted_machine_skipped_and_stop_settled_by_inventory(fleet):
    open_service, _, clouds = fleet
    service = open_service([SPOT])
    pending = service.reserve(job())
    service.report(machine("vm", request_id=pending.request_id))
    instance = Instance(
        request_id=pending.request_id, machine_id="m1", market="spot", state="running", interruption_at=130
    )
    clouds["spot"].inventory = [instance]
    assert service.reserve(job()).reason == "stopping"
    clouds["spot"].inventory = [instance.model_copy(update={"state": "stopped", "charge_microusd": 12})]
    service.reconcile(pending.request_id)
    assert service._launch(pending.request_id)["charge"] == 12
    assert service.reserve(job()).reason == "stopped"


def test_confirm_checks_current_vm_isolation_before_authorizing_ci(fleet):
    open_service, _, _ = fleet
    service = open_service([LOCAL])
    service.report(machine())
    held = service.reserve(job())
    service.report(machine(capabilities=()))
    with pytest.raises(Conflict, match="machine_unavailable"):
        service.confirm(op(held, "start", "ci"))
    assert service.reserve(job()).reason == "expired"
    assert service.reserve(job(kind="bot")).runner_id == "laptop"


def test_fenced_rental_can_stop_but_another_generation_still_needs_release(fleet):
    open_service, clock, clouds = fleet
    service = open_service([SPOT])
    start = service.reserve(job())
    key = start.request_id
    service.report(machine("vm", request_id=key))
    grant = service.reserve(job())
    service.confirm(op(grant, "start", "ci"))
    clock[0] += 100
    adapter = clouds.pop("spot")
    assert not service.stop(key)
    assert service._launch(key)["state"] == "started"
    clouds["spot"] = adapter
    assert service.stop(key)
    assert service.reserve(job()).reason == "fenced"
    retry = job().model_copy(update={"generation": 2})
    assert service.reserve(retry).reason == "work_outstanding"
    service.release(op(grant, "done"))
    assert isinstance(service.reserve(retry), Starting)


def test_rental_limits_do_not_defer_an_owned_machine_until_midnight(fleet):
    open_service, clock, _ = fleet
    service = open_service([LOCAL, SPOT])
    assert isinstance(service.reserve(job()), Starting)
    assert service.reserve(job("second")).retry_at == clock[0] + 15
    service.report(machine(capabilities=()))
    assert service.reserve(job("second")) == Waiting(status="blocked", reason="daily_limit", retry_at=86400)
    service.report(machine())
    assert service.reserve(job("second")).runner_id == "laptop"


def test_compute_migration_cannot_run_on_the_hub(tmp_path):
    from backend import migrations
    from backend.compute_ledger import COMPUTE_MIGRATIONS
    from backend.config import Settings
    from backend.store import Store

    versions = {m.version for m in migrations.files(COMPUTE_MIGRATIONS)}
    assert versions and versions.isdisjoint(m.version for m in migrations.files())
    hub = tmp_path / "hub.sqlite"
    Store(Settings(db_path=hub)).initialize()
    before = hub.read_bytes()
    with pytest.raises(ValueError, match="dedicated compute ledger"):
        Service(hub, [], {})
    assert hub.read_bytes() == before


@pytest.mark.parametrize("lost_after_expiry", [False, True])
def test_listener_ready_over_private_socket_needs_no_inbound_runner(fleet, monkeypatch, tmp_path, lost_after_expiry):
    import json
    from pathlib import Path
    import socket
    import tempfile

    from backend.compute_service import local_socket

    open_service, clock, clouds = fleet
    service = open_service([SPOT])
    opaque = "opaque-test-input"

    def start(request_id, profile, resources, boot):
        clouds["spot"].starts.append(request_id)
        assert boot == opaque and not service.ledger.db.in_transaction
        return Started(machine_id="vm")

    monkeypatch.setattr(clouds["spot"], "start", start)
    assert opaque not in repr(job(boot=opaque))
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = Path(directory) / "compute.sock"
        with local_socket(service, path) as server:

            def send(route, fields, status=200):
                data = json.dumps(fields).encode()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(2)
                    client.connect(str(path))
                    client.sendall(f"POST /v1/{route} HTTP/1.0\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
                    server.handle_request()
                    with client.makefile("rb") as stream:
                        header, body = stream.read().split(b"\r\n\r\n")
                assert str(status).encode() in header.splitlines()[0]
                assert opaque.encode() not in body
                return json.loads(body)

            never = {"kind": "ci", "work_id": "tico-123-1", "generation": 0}
            for _ in range(2):
                assert send("cancel", never) == {"status": "released"}
            blocked = send("reserve", {**job().model_dump(), **never})
            assert blocked == {"status": "blocked", "reason": "cancelled", "retry_at": None}
            assert send("reserve", {**job().model_dump(), **never, "queued_at": clock[0] + 1}) == blocked
            send("reserve", {**job().model_dump(), "boot": [opaque]}, 400)
            assert not clouds["spot"].starts
            key = dict(kind="ci", work_id="tico-321-1", generation=0)
            request = {**job().model_dump(), **key, "boot": opaque}
            pending = send("reserve", request)
            ready = dict(request_id=pending["request_id"], machine_epoch=key["work_id"])
            assigned = send("ready", ready)
            assert assigned["status"] == "confirmed" and assigned["expires_at"] == clock[0] + 90
            assert send("ready", ready) == assigned
            send("ready", {**ready, "machine_epoch": "stale"}, 409)
            if lost_after_expiry:
                clock[0] += 91
                send("ready", ready, 409)
            recovery = send("cancel", key, 409)
            assert recovery["reason"] == "release_required"
            assert recovery["reservation_id"] == assigned["reservation_id"]
            assert recovery["machine_epoch"] == ready["machine_epoch"]
            assert send("cancel", key, 409) == recovery
            lease = {field: recovery[field] for field in ("reservation_id", "machine_epoch")}
            if lost_after_expiry:
                send("renew", dict(lease, operation_id="too-late"), 409)
            else:
                clock[0] += 30
                assert send("renew", dict(lease, operation_id="tick"))["expires_at"] == clock[0] + 90
            send("release", dict(lease, machine_epoch="wrong", operation_id="no"), 409)
            assert not clouds["spot"].stops
            assert send("release", dict(lease, operation_id="done"))["status"] == "released"
            assert send("cancel", key) == {"status": "released"}
            assert send("reserve", request) == {"status": "blocked", "reason": "released", "retry_at": None}
            assert clouds["spot"].stops == [("vm", pending["request_id"])]
            send("ready", ready, 409)
    assert opaque.encode() not in (tmp_path / "compute.sqlite").read_bytes()


def test_complete_inventory_after_settlement_allows_fallback_then_reaps_late_arrival(fleet, monkeypatch):
    open_service, clock, clouds = fleet
    spot = clouds["spot"]
    spot.result = Unknown()
    service = open_service()
    first = service.reserve(job())
    clock[0] += 59
    assert service.reserve(job()) == first
    clock[0] += 1

    # An empty snapshot taken at 59 seconds cannot settle a request at 60.
    assert service.reserve(job()) == first
    clock[0] += POLL_SECONDS - 1

    def partial():
        raise TimeoutError()

    with monkeypatch.context() as m:
        m.setattr(spot, "machines", partial)
        assert service.reserve(job()) == first
    clock[0] += POLL_SECONDS
    second = service.reserve(job())
    assert second.entry_id == "backup"
    assert service._launch(first.request_id)["refusal"] == "not_seen"
    spot.inventory = [Instance(request_id=first.request_id, machine_id="late", state="running", market="spot")]
    service.reconcile()
    assert spot.stops == [("late", first.request_id)]
    assert service._launch(first.request_id)["charge"] == 25
    with pytest.raises(Conflict):
        service.ready(first.request_id, "late")
    assert service.ready(second.request_id, "live").status == "confirmed"


def test_boot_deadline_stops_before_fallback_and_cools_repeated_failures(fleet):
    open_service, clock, clouds = fleet
    service = open_service([SPOT.model_copy(update={"daily_limit_microusd": None}), FALLBACK])
    spot = clouds["spot"]
    first = service.reserve(job())
    clock[0] += 300 - POLL_SECONDS
    assert service.reserve(job()) == first
    clock[0] += POLL_SECONDS
    assert service.reserve(job()).entry_id == "backup"
    assert spot.stops == [("m1", first.request_id)]
    second = service.reserve(job("b"))
    clock[0] += 300
    assert service.reserve(job("b")).entry_id == "backup"
    assert spot.stops[-1] == ("m1", second.request_id)
    assert service.reserve(job("c")).entry_id == "backup"
    clock[0] += 300
    assert service.reserve(job("d")).entry_id == "spot"


def test_newly_free_machine_cannot_cancel_a_ci_runner_while_github_accepts_it(fleet):
    open_service, _, clouds = fleet
    service = open_service()
    pending = service.reserve(job())
    service.report(machine())
    assert service.reserve(job()) == pending
    assert service.reserve(job("new", queued_at=101)).runner_id == "laptop"
    assert service.ready(pending.request_id, "runner").status == "confirmed"
    assert not clouds["spot"].stops


def test_higher_machine_wins_race_with_pending_rental(fleet):
    open_service, _, clouds = fleet
    service = open_service()
    pending = service.reserve(job(kind="bot"))
    service.report(machine())
    assert isinstance(service.reserve(job("new", queued_at=101)), Waiting)
    held = service.reserve(job(kind="bot"))
    assert held.runner_id == "laptop"
    assert clouds["spot"].stops == [("m1", pending.request_id)]
    assert service.reserve(job(kind="bot")) == held
    with pytest.raises(Conflict):
        service.ready(pending.request_id, "stale")
    service.confirm(op(held, "go", "owned"))


@pytest.mark.parametrize("gone", [True, False])
def test_known_machine_ending_without_a_bill_preserves_debit_and_frees_machine_limit(fleet, gone):
    open_service, _, clouds = fleet
    service = open_service([SPOT.model_copy(update={"max_machines": 1, "daily_limit_microusd": 200})])
    key = service.reserve(job(kind="bot")).request_id
    spot = clouds["spot"]
    item = Instance(request_id=key, machine_id="m1", state="running", market="spot")
    spot.inventory = [item]
    service.reconcile()
    assert service.reserve(job("second")).reason == "machine_limit"
    spot.inventory = [] if gone else [item.model_copy(update={"state": "stopped"})]
    service.reconcile()
    assert service._launch(key)["state"] == "stopped"
    assert service._launch(key)["charge"] == 100
    assert isinstance(service.reserve(job("second")), Starting)


def test_no_price_requires_uncapped_entry(fleet, monkeypatch):
    open_service, _, clouds = fleet
    service = open_service([SPOT, FALLBACK.model_copy(update={"daily_limit_microusd": None})])
    for cloud in clouds.values():
        monkeypatch.setattr(cloud, "price", lambda *_: None)
    assert service.reserve(job()).entry_id == "backup"
    assert not clouds["spot"].starts


def test_newer_poll_cannot_take_older_compatible_waiters_slot(fleet):
    open_service, clock, _ = fleet
    service = open_service([LOCAL])
    older = job()
    newer = job("new", queued_at=101)
    assert isinstance(service.reserve(older), Waiting)
    service.report(machine())
    assert isinstance(service.reserve(newer), Waiting)
    held = service.reserve(older)
    assert isinstance(held, Held)
    service.release(op(held, "done"))
    assert isinstance(service.reserve(newer), Held)


def test_listener_witnesses_unknown_rental_even_if_provider_never_lists_it(fleet):
    open_service, clock, clouds = fleet
    clouds["spot"].result = Unknown()
    service = open_service([SPOT.model_copy(update={"max_machines": 1, "daily_limit_microusd": 200})])
    key = service.reserve(job()).request_id
    receipt = service.ready(key, "epoch")
    clock[0] += 60
    service.reconcile()
    service.renew(op(receipt, "still-here"))
    assert service.reserve(job("second")).reason == "machine_limit"
    service.release(op(receipt, "done"))
    service.reconcile()
    assert service._launch(key)["charge"] == 100
    assert isinstance(service.reserve(job("second")), Starting)


def test_boot_timeout_waits_for_stop_before_spending_on_fallback(fleet):
    open_service, clock, clouds = fleet
    spot = clouds["spot"]
    spot.final = None
    service = open_service()
    key = service.reserve(job()).request_id
    item = Instance(request_id=key, machine_id="m1", state="running", market="spot")
    spot.inventory = [item]
    clock[0] += 300
    assert service.reserve(job()).reason == "stopping"
    assert spot.stops == [("m1", key)]
    assert service._launch(key)["charge"] == 100
    assert not clouds["backup"].starts
    with pytest.raises(Conflict):
        service.ready(key, "too-late")
    spot.inventory = [item.model_copy(update={"state": "stopped"})]
    clock[0] += POLL_SECONDS
    assert service.reserve(job()).entry_id == "backup"
    assert service._launch(key)["charge"] == 100
    # Even a machine reappearing under a finished request cannot take the work.
    spot.inventory = [item]
    service.reconcile()
    assert spot.stops == [("m1", key), ("m1", key)]


def test_superseded_unknown_is_stopped_when_provider_finally_finds_it(fleet):
    open_service, _, clouds = fleet
    spot = clouds["spot"]
    spot.result = Unknown()
    service = open_service()
    key = service.reserve(job(kind="bot")).request_id
    service.report(machine())
    held = service.reserve(job(kind="bot"))
    assert held.runner_id == "laptop"
    with pytest.raises(Conflict):
        service.ready(key, "stale")
    spot.inventory = [Instance(request_id=key, machine_id="vm", state="running", market="spot")]
    service.reconcile()
    assert spot.stops == [("vm", key)]
    assert service.reserve(job(kind="bot")) == held


def test_boot_limit_is_in_utf8_bytes_and_errors_hide_input():
    script = "é" * 8192
    request = job(boot=script)
    assert request.boot == script and "boot" not in request.model_dump()
    with pytest.raises(ValueError, match="16384") as error:
        job(boot=script + "x")
    assert "é" not in str(error.value)


def test_unknown_waits_fifteen_seconds_before_inventory_even_across_restart(fleet, monkeypatch):
    open_service, clock, clouds = fleet
    spot = clouds["spot"]
    spot.result = Unknown()
    calls = []

    def machines():
        calls.append(clock[0])
        return spot.inventory

    monkeypatch.setattr(spot, "machines", machines)
    service = open_service()
    pending = service.reserve(job(boot="once"))
    service.close()
    clock[0] += 14
    service = open_service()
    assert service.reserve(job(boot="once")) == pending
    assert not calls
    spot.inventory = [Instance(request_id=pending.request_id, machine_id="vm", state="running", market="spot")]
    service.reconcile()
    assert service._launch(pending.request_id)["state"] == "unknown"
    clock[0] += 1
    assert service.reserve(job(boot="once")) == pending
    assert calls[-1] == clock[0]
    assert service._launch(pending.request_id)["machine"] == "vm"
    assert spot.starts == [pending.request_id] and not clouds["backup"].starts


@pytest.mark.parametrize("result", [Unknown(), Started(machine_id="newer")])
def test_keep_oldest_live_machine_and_stop_only_distinct_duplicates(fleet, result):
    open_service, clock, clouds = fleet
    spot = clouds["spot"]
    spot.result = result
    service = open_service()
    pending = service.reserve(job())
    key = pending.request_id
    clock[0] += 15
    oldest = Instance(request_id=key, machine_id="oldest", started_at=116, state="running", market="spot")
    spot.inventory = [
        oldest.model_copy(update={"machine_id": "newer", "started_at": 117}),
        oldest.model_copy(update={"machine_id": "gone", "state": "stopped", "started_at": 115}),
        oldest,
        oldest,
    ]
    assert service.reserve(job()) == pending
    assert service._launch(key)["machine"] == "oldest"
    assert spot.stops == [("newer", key)]
    assert spot.starts == [key]


def test_older_duplicate_discovered_after_ready_cannot_displace_running_job(fleet):
    open_service, _, clouds = fleet
    service = open_service()
    key = service.reserve(job()).request_id
    receipt = service.ready(key, "live")
    cloud = clouds["spot"]
    active = Instance(request_id=key, machine_id="m1", state="running", market="spot", started_at=115)
    cloud.inventory = [active.model_copy(update={"machine_id": "late", "started_at": 114}), active]
    service.reconcile()
    assert cloud.stops == [("late", key)]
    assert service._launch(key)["machine"] == "m1"
    assert service.renew(op(receipt, "tick")).status == "confirmed"


def test_cancel_wins_race_with_delayed_reserve_and_survives_restart(fleet):
    open_service, _, clouds = fleet
    service = open_service()
    cancel = Cancel(kind="ci", work_id=job().work_id, generation=1)
    assert service.cancel(cancel).status == "released"
    service.close()
    service = open_service()
    assert service.reserve(job()).reason == "cancelled"
    assert not clouds["spot"].starts
    assert isinstance(service.reserve(job().model_copy(update={"generation": 2})), Starting)
    assert service.cancel(cancel).status == "released"
    assert not clouds["spot"].stops


def test_cancel_pending_waits_for_teardown_and_rejects_late_ready(fleet):
    open_service, _, clouds = fleet
    service = open_service()
    spot = clouds["spot"]
    spot.final = None
    key = service.reserve(job()).request_id
    cancel = Cancel(kind="ci", work_id=job().work_id, generation=1)
    assert service.cancel(cancel).status == "stopping"
    assert spot.stops == [("m1", key)]
    assert service.reserve(job()).reason == "released"
    retry = job().model_copy(update={"generation": 2})
    assert service.reserve(retry).reason == "work_outstanding"
    with pytest.raises(Conflict):
        service.ready(key, "stale")
    spot.inventory = [Instance(request_id=key, machine_id="m1", state="stopped", market="spot", charge_microusd=20)]
    assert service.cancel(cancel).status == "released"
    assert service.cancel(cancel).status == "released"
    assert service.reserve(retry).entry_id == "spot"


def test_cancel_releases_owned_hold_but_cannot_replace_fenced_execution(fleet):
    open_service, clock, _ = fleet
    service = open_service([LOCAL])
    service.report(machine())
    held = service.reserve(job())
    assert service.cancel(Cancel(kind="ci", work_id=job().work_id, generation=1)).status == "released"
    with pytest.raises(Conflict):
        service.confirm(op(held, "go", "stale"))
    active = service.reserve(job("next"))
    service.confirm(op(active, "go", "running"))
    clock[0] += 91
    with pytest.raises(Conflict, match="release_required"):
        service.cancel(Cancel(kind="ci", work_id=job("next").work_id, generation=1))
    assert service.reserve(job("third")).reason == "no_capacity"


def test_host_recovers_dead_socket_and_reaps_late_machine_while_idle(monkeypatch):
    from pathlib import Path
    import socket
    import tempfile
    from time import monotonic

    from backend import compute_host

    monkeypatch.setattr(compute_host, "SCAN_SECONDS", 0)
    spot = Cloud()
    spot.result = Refused(reason="quota")
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory)
        path = home / "compute.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
            dead.bind(str(path))
        passes = []

        def refresh(service):
            passes.append(True)
            if len(passes) == 1:
                assert isinstance(service.reserve(job()), Starting)
                with pytest.raises(BlockingIOError):
                    compute_host.serve(home, [], {}, stopping=lambda: True)
            elif len(passes) == 2 and service.starting:
                passes.pop()
            elif len(passes) == 2:
                assert service.reserve(job()).reason == "quota"
                spot.inventory = [
                    Instance(request_id=spot.starts[0], machine_id="late", state="running", market="spot")
                ]

        deadline = monotonic() + 5
        compute_host.serve(
            home, [SPOT], {"spot": spot}, stopping=lambda: bool(spot.stops) or monotonic() > deadline, refresh=refresh
        )
        assert spot.stops == [("late", spot.starts[0])]
        assert not path.exists()
        path.write_text("unrelated")
        with pytest.raises(FileExistsError):
            compute_host.serve(home, [], {}, stopping=lambda: True)
        assert path.read_text() == "unrelated"


def test_host_rejects_shared_directory_before_opening_ledger(tmp_path):
    from backend.compute_host import serve

    home = tmp_path / "unsafe"
    home.mkdir()
    home.chmod(0o755)
    with pytest.raises(ValueError, match="owner-only"):
        serve(home, [], {}, stopping=lambda: True)
    assert not (home / "compute.sqlite").exists()


@pytest.mark.parametrize("state", ["waiting", "held", "confirmed", "fenced", "expired", "released"])
def test_cancel_only_releases_unconfirmed_work_and_protects_one_generation(fleet, state):
    open_service, clock, _ = fleet
    service = open_service([LOCAL])
    op_key = Cancel(kind="ci", work_id="tico-77-1", generation=0)
    request = job().model_copy(update=op_key.model_dump())
    if state != "waiting":
        service.report(machine())
    grant = service.reserve(request)
    if state in ("confirmed", "fenced"):
        service.confirm(op(grant, "start", "runner"))
    if state in ("expired", "fenced"):
        clock[0] += 181
        service.reserve(request)
    if state == "released":
        service.release(op(grant, "done"))
    assert service.ledger.db.execute("SELECT state FROM work").fetchone()[0] == state
    if state in ("confirmed", "fenced"):
        with pytest.raises(ReleaseRequired) as protected:
            service.cancel(op_key)
        assert protected.value.reservation_id == grant.reservation_id
        assert protected.value.machine_epoch == grant.machine_epoch
        assert service.ledger.db.execute("SELECT state FROM work").fetchone()[0] == state
        service.release(op(grant, "verified"))
    assert service.cancel(op_key).model_dump() == {"status": "released"}
    service.close()
    service = open_service([LOCAL])
    assert service.cancel(op_key).status == "released"
    assert service.reserve(request) == Waiting(status="blocked", reason="released")
    service.report(machine())
    newer = request.model_copy(update={"generation": 1})
    held = service.reserve(newer)
    service.cancel(op_key)
    assert isinstance(held, Held) and service.reserve(newer) == held
    assert service.reserve(request) == Waiting(status="blocked", reason="released")


@pytest.mark.parametrize("picked_up", [False, True])
def test_cancel_or_release_commits_before_stop_and_preserves_the_debit_until_settlement(fleet, monkeypatch, picked_up):
    open_service, clock, clouds = fleet
    service = open_service([SPOT])
    done = Cancel(kind="ci", work_id="tico-54-3", generation=0)
    request = job().model_copy(update=done.model_dump())
    cloud = clouds["spot"]
    pending = service.reserve(request)
    key = pending.request_id
    if picked_up:
        grant = service.ready(key, done.work_id)
        assert service.ready(key, done.work_id) == grant
        assert service.reserve(request).retry_at is not None
        for i in range(3):
            clock[0] += 30
            service.renew(op(grant, str(i)))
        assert service.ledger.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 3

    def stop(machine_id, request_id):
        assert not service.ledger.db.in_transaction
        assert service.reserve(request) == Waiting(status="blocked", reason="released")
        cloud.stops.append((machine_id, request_id))
        raise OSError("reply lost")

    monkeypatch.setattr(cloud, "stop", stop)
    if picked_up:
        with pytest.raises(ReleaseRequired):
            service.cancel(done)
        service.release(op(grant, "done"))
    else:
        assert service.cancel(done).status == "stopping"
    assert cloud.stops == [("m1", key)]
    assert service.ledger.db.execute("SELECT count(*) FROM operations WHERE action='renew'").fetchone()[0] == 0
    assert service._launch(key)["charge"] == 100
    assert service.reserve(request.model_copy(update={"generation": 1})).retry_at is not None
    with pytest.raises(Conflict):
        service.ready(key, done.work_id)
    service.close()
    service = open_service([SPOT])
    cloud.inventory = [Instance(request_id=key, machine_id="m1", market="spot", state="stopped", charge_microusd=7)]
    service.reconcile()
    assert service.cancel(done).status == "released"
    assert service._launch(key)["charge"] == 7
    assert isinstance(service.reserve(job("other")), Starting)


def test_cancel_before_unknown_is_found_only_reaps_the_machine(fleet):
    open_service, _, clouds = fleet
    service = open_service()
    cloud = clouds["spot"]
    cloud.result = Unknown()
    pending = service.reserve(job())
    assert service.cancel(Cancel(kind="ci", work_id=job().work_id, generation=1)).status == "stopping"
    cloud.inventory = [Instance(request_id=pending.request_id, machine_id="late", market="spot", state="running")]
    service.reconcile()
    assert cloud.stops == [("late", pending.request_id)]
    assert not clouds["backup"].starts
    assert service.reserve(job()) == Waiting(status="blocked", reason="released")


def test_fifty_starting_runners_share_one_provider_scan_per_poll_window(fleet, monkeypatch):
    open_service, clock, clouds = fleet
    service = open_service([FALLBACK])
    provider = clouds["backup"]
    scans = []

    def scan():
        scans.append(clock[0])
        return provider.inventory

    monkeypatch.setattr(provider, "machines", scan)
    pending = [(job(str(n)), service.reserve(job(str(n)))) for n in range(50)]
    provider.inventory = [
        Instance(request_id=p.request_id, machine_id="m1", market="on-demand", state="running") for _, p in pending
    ]
    for request, p in pending:
        assert service.reserve(request) == p
        assert service._launch(p.request_id)["seen"] == 1
    assert len(scans) == 1
    clock[0] += POLL_SECONDS
    for request, p in pending:
        assert service.reserve(request) == p
    assert len(scans) == 2


def test_cancel_retries_share_inventory_and_never_resurrect_demand(fleet, monkeypatch):
    open_service, clock, clouds = fleet
    service = open_service([FALLBACK])
    provider = clouds["backup"]
    provider.final = None
    scans = []

    def scan():
        scans.append(clock[0])
        return provider.inventory

    monkeypatch.setattr(provider, "machines", scan)
    jobs = [job(str(i)) for i in range(3)]
    pending = [service.reserve(request) for request in jobs]
    cancellations = [Cancel(kind="ci", work_id=request.work_id, generation=1) for request in jobs]
    for cancel in cancellations:
        assert service.cancel(cancel).status == "stopping"
    provider.inventory = [
        Instance(request_id=p.request_id, machine_id="m1", state="stopping", market="on-demand") for p in pending
    ]
    for request, cancel in zip(jobs, cancellations, strict=True):
        assert service.cancel(cancel).status == "stopping"
        delayed = request.model_copy(update={"queued_at": clock[0] + 1, "boot": "unused"})
        assert service.reserve(delayed) == Waiting(status="blocked", reason="released")
    assert len(scans) == 1
    provider.inventory = [
        item.model_copy(update={"state": "stopped", "charge_microusd": 12}) for item in provider.inventory
    ]
    clock[0] += POLL_SECONDS
    for cancel in cancellations:
        assert service.cancel(cancel).status == "released"
    assert len(scans) == 2
    assert len(provider.starts) == len(provider.stops) == len(jobs)
    assert all(service._launch(p.request_id)["charge"] == 12 for p in pending)


def test_host_renews_while_provider_inventory_is_blocked(monkeypatch, caplog):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    import json
    import socket
    import tempfile
    import threading

    from backend import compute_host

    monkeypatch.setattr(compute_host, "SCAN_SECONDS", 0)
    done = threading.Event()
    resumed = threading.Event()
    scanning = threading.Event()
    resume = threading.Event()

    class Slow(Cloud):
        def machines(self):
            scanning.set()
            assert resume.wait(timeout=10)
            return []

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory)
        path = home / "compute.sock"
        with ExitStack() as stack:
            service = Service(home / "compute.sqlite", [LOCAL], {})
            stack.callback(service.close)
            service.report(machine())
            held = service.reserve(job())
            service.confirm(op(held, "start", "active"))

        def post(grant, status, action="renew"):
            if action == "ready":
                data = json.dumps(dict(request_id=grant.request_id, machine_epoch="runner")).encode()
            else:
                data = op(grant, action, "new-job" if action == "confirm" else None).model_dump_json().encode()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(path))
                client.sendall(f"POST /v1/{action} HTTP/1.0\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
                response = client.makefile("rb").read()
            assert response.startswith(f"HTTP/1.0 {status}".encode())
            return json.loads(response.split(b"\r\n\r\n")[1])

        attempts = []
        other = LOCAL.model_copy(update={"entry_id": "other", "runner_id": "second", "position": 3})

        def refresh(service):
            if not attempts:
                attempts.append(True)
                raise RuntimeError("private refresh detail")
            if len(attempts) == 1:
                service.report(machine("second"))
                attempts.append(service.reserve(job("pending")))
                attempts.append(service.reserve(job("rental")))
                monkeypatch.setattr(compute_host, "SCAN_SECONDS", 15)

        def stopping():
            if resume.is_set():
                resumed.set()
            return done.is_set()

        with ThreadPoolExecutor(max_workers=1) as host:
            future = host.submit(
                compute_host.serve,
                home,
                [LOCAL, other, SPOT.model_copy(update={"position": 4})],
                {"spot": Slow()},
                stopping=stopping,
                refresh=refresh,
            )
            try:
                assert scanning.wait(timeout=5)
                assert "inventory unavailable (RuntimeError)" in caplog.text
                assert "private refresh detail" not in caplog.text
                assert post(held, 503, "release") == {"reason": "busy"}
                assert post(held.model_copy(update={"machine_epoch": "wrong"}), 409)["reason"] == "wrong_machine_epoch"
                result = post(held, 200)
                assert result["status"] == "confirmed" and post(held, 200) == result
                assert post(attempts[1], 200, "confirm")["status"] == "confirmed"
                ready = post(attempts[2], 200, "ready")
                assert ready["machine_epoch"] == "runner" and post(attempts[2], 200, "ready") == ready
                resume.set()
                assert resumed.wait(timeout=5)
                assert post(held, 200, "release")["status"] == "released"
                assert post(held, 409)["reason"] == "invalid_transition"
            finally:
                resume.set()
                done.set()
            future.result(timeout=5)
        assert not path.exists()


class ProviderCalls:
    """Manual executor for controlling when a cloud call finishes."""

    def __init__(self):
        self.calls = []

    def submit(self, method, *args):
        from concurrent.futures import Future

        result = Future()
        self.calls.append((result, method, args))
        return result

    def complete(self):
        for future, method, args in self.calls:
            future.set_result(method(*args))
        self.calls.clear()


def test_parallel_host_charges_before_start_and_isolates_teardown():
    """45 rentals on a fake clock, including a retry while all start slots are full."""
    from backend import compute_host

    class Slots(Cloud):
        def start(self, request_id, profile, resources, boot):
            self.starts.append(request_id)
            return Started(machine_id="m-" + request_id)

    from tempfile import TemporaryDirectory
    from pathlib import Path

    clock = [100]
    cloud = Slots()
    starts, stops = ProviderCalls(), ProviderCalls()
    adapter = compute_host._Provider(cloud, lambda method, *args: method(*args), starts, stops)
    first = SPOT.model_copy(update={"position": 0, "entry_id": "first", "max_machines": 1})
    overflow = SPOT.model_copy(update={"daily_limit_microusd": 4400})
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        service = Service(Path(tmp) / "db", [first, overflow], {"spot": adapter}, clock=lambda: clock[0])
        stack.callback(service.close)
        adapter.service = service
        decisions = []
        while len(decisions) < 45:
            for number in range(len(decisions), min(45, len(decisions) + compute_host.STARTS)):
                request = job(str(number))
                decision = service.reserve(request)
                assert isinstance(decision, Starting)
                assert service.reserve(request) == decision
                assert decision.entry_id == ("spot" if number else "first")
                decisions.append(decision)
            assert len(service.starting) == len(starts.calls)
            clock[0] += 7
            starts.complete()
            adapter.collect()
            if not stops.calls:
                held = service.ready(decisions[1].request_id, "runner")
                service.release(op(held, "stop"))
                assert len(stops.calls) == 1
            clock[0] += 3  # retries at five second intervals
        assert clock[0] - 3 - 100 <= 30
        assert len(set(cloud.starts)) == len(cloud.starts) == 45
        assert service.reserve(job("over")).reason == "machine_limit"
        assert service.ledger.db.execute("SELECT sum(charge) FROM launches").fetchone()[0] == 4500
        service.finish_stop(decisions[1].request_id, "duplicate", 0)
        assert service._launch(decisions[1].request_id)["state"] == "stopping"
        stops.complete()
        adapter.collect()
        assert service._launch(decisions[1].request_id)["charge"] == cloud.final


def test_host_handles_cancel_and_unknown_while_launching(tmp_path, caplog):
    from backend import compute_host

    cloud = Cloud()
    pool = ProviderCalls()
    adapter = compute_host._Provider(cloud, lambda method, *args: method(*args), pool, pool)
    clock = [100]
    service = Service(tmp_path / "test.db", [SPOT], {"spot": adapter}, clock=lambda: clock[0])
    adapter.service = service
    try:
        request = job()
        key = service.reserve(request).request_id
        clock[0] += 90
        service.reconcile()
        assert service.reserve(request).request_id == key and len(pool.calls) == 1
        assert service.cancel(Cancel(kind="ci", work_id=request.work_id, generation=1)).status == "stopping"
        pool.calls[0][0].set_result(Started(machine_id="late"))
        adapter.collect()
        service.stop(key)
        assert len(pool.calls) == 2
        assert pool.calls[1][1:] == (cloud.stop, ("late", key))
        pool.calls[1][0].set_result(0)
        adapter.collect()
        assert service._launch(key)["state"] == "stopped"
        second = service.reserve(job("second"))
        pool.calls[2][0].set_exception(RuntimeError("private input"))
        adapter.collect()
        assert "private input" not in caplog.text
        assert service._launch(second.request_id)["state"] == "unknown"
        clock[0] += 61
        service.reconcile()
        assert service.reserve(job("second")).reason == "not_seen"
        cloud.inventory = [Instance(request_id=second.request_id, machine_id="late", state="running", market="spot")]
        service.reconcile()
        assert service._launch(second.request_id)["charge"] == 100
        pool.calls[-1][0].set_result(25)
        adapter.collect()
        assert service._launch(second.request_id)["charge"] == 25
        cloud.inventory = [cloud.inventory[0].model_copy(update={"state": "stopped", "charge_microusd": 28})]
        service.reconcile()
        assert service._launch(second.request_id)["charge"] == 28
    finally:
        service.close()


def test_socket_launches_concurrently_during_a_stuck_stop_and_renews(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import json
    from pathlib import Path
    import socket
    from tempfile import TemporaryDirectory
    from threading import Event

    from backend import compute_host

    monkeypatch.setattr(compute_host, "STARTS", 2)
    done, listening, stopped, both = Event(), Event(), Event(), Event()

    class Blocked(Cloud):
        def machines(self):
            listening.set()
            return []

        def start(self, request_id, profile, resources, boot):
            if boot == "slow":
                self.starts.append(request_id)
                if len(self.starts) == 2:
                    both.set()
                assert done.wait(10)
            return Started(machine_id=request_id)

        def stop(self, machine_id, request_id):
            stopped.set()
            assert done.wait(10)
            return None

    with TemporaryDirectory(dir="/tmp") as tmp, ThreadPoolExecutor(max_workers=1) as host:
        home = Path(tmp)

        def post(action, payload, status=200):
            data = json.dumps(payload).encode()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(str(home / "compute.sock"))
                client.sendall(f"POST /v1/{action} HTTP/1.0\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
                response = client.makefile("rb").read()
            assert response.startswith(f"HTTP/1.0 {status}".encode()), response
            return json.loads(response.split(b"\r\n\r\n")[1])

        entry = SPOT.model_copy(update={"daily_limit_microusd": 300})
        task = host.submit(compute_host.serve, home, [entry], {"spot": Blocked()}, stopping=done.is_set)
        try:
            assert listening.wait(3)
            first = post("reserve", job().model_dump())
            grant = post("ready", dict(request_id=first["request_id"], machine_epoch="one"))
            post("release", dict(reservation_id=grant["reservation_id"], machine_epoch="one", operation_id="end"))
            assert stopped.wait(3)
            a, b = [post("reserve", dict(job(n).model_dump(), boot="slow")) for n in (2, 3)]
            assert both.wait(3) and a["request_id"] != b["request_id"]
            assert post("reserve", dict(job(2).model_dump(), boot="slow")) == a
            assert post("reserve", job(4).model_dump(), 503)["reason"] == "busy"
            second = post("ready", dict(request_id=a["request_id"], machine_epoch="two"))
            lease = dict(reservation_id=second["reservation_id"], machine_epoch="two", operation_id="keep")
            assert post("renew", lease)["status"] == "confirmed"
        finally:
            done.set()
            task.result(timeout=5)


@pytest.mark.parametrize("refusal_in_inventory", [True, False])
def test_listener_pickup_precedes_late_refusal(fleet, refusal_in_inventory):
    open_service, clock, clouds = fleet
    service = open_service([SPOT, FALLBACK])
    clouds["spot"].result = Unknown()
    key = service.reserve(job()).request_id
    service.starting.add(key)
    grant = service.ready(key, "ci-runner")
    service.finish_start(key, Refused(reason="quota"))
    assert service._launch(key)["charge"] == 100
    assert service.ready(key, "ci-runner") == grant
    clock[0] += 61
    service.reconcile()
    assert service.reserve(job()).reason == "confirmed"
    assert not clouds["backup"].starts
    service.release(op(grant, "released"))
    if refusal_in_inventory:
        clouds["spot"].inventory = [Instance(request_id=key, state="refused", market="spot")]
    service.reconcile()
    assert service._launch(key)["state"] == "stopped"


def test_launch_backpressure_keeps_queue_age_and_fences_expired_leases(fleet):
    from backend.compute_service import Busy

    open_service, clock, _ = fleet
    service = open_service([LOCAL, SPOT])
    service.report(machine())
    held = service.reserve(job("active"))
    service.confirm(op(held, "start", "active"))
    clock[0] += 100
    service.max_starting = 1
    service.starting.add("other")
    with pytest.raises(Busy):
        service.reserve(job("pending"))
    rows = service.ledger.db.execute("SELECT state,polled_at FROM work ORDER BY work_id").fetchall()
    assert rows[0]["state"] == "fenced"
    assert rows[1]["state"] == "waiting" and rows[1]["polled_at"] == clock[0]
