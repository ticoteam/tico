"""Pool migration, placement and compatibility with shared machines."""

from importlib import import_module

from backend import cloud_machines as CM
from backend import computers
from backend import pool_scheduler as scheduler
from backend.store import H
from backend.tests.helpers.api import get, headers, post, ready, runner
from backend.tests.helpers.cloud_machines import adopt, cloud, enroll_made, work
from backend.tests.helpers.cloud_machines_shared import balance, base_computer
from backend.tests.helpers.pools import add, host, pool, report, where


def change(api, method, path, body=None, status=200, token="ana-test"):
    response = api.request(method, "/api/v2/" + path, json=body, headers=headers(token))
    assert response.status_code == status, response.text
    return response.json()


def test_backfill_only_shared_machines_and_bots(api):
    migration = import_module("backend.migrations.20261217071708_compute_pools")
    first, second, own, byo, revoked = [runner(api, label=str(i))["runner_id"] for i in range(5)]
    with api.app.state.store.transaction() as c:
        CM.ensure_shared(c)
        CM.set_bases(c, 2)
        CM.set_bases_policy(c, "fixed", 0)
        CM.save(c, "_shared", runner_id=first, size="large", always_on=1, pause_minutes=45, grow_storage=0)
        CM.save(c, "_shared:2", runner_id=second)
        c.execute("UPDATE runners SET revoked_at='gone' WHERE id=?", (revoked,))
        c.executemany(
            "INSERT INTO cloud_machines(bot,placement,runner_id,changed_by,updated_at) VALUES(?,?,?,'test','now')",
            [
                ("ops", "shared", None),
                ("assistant", "shared", None),
                ("cpo", "own", own),
                ("_burst:1", "shared", None),
                ("_shared:3", "shared", revoked),
            ],
        )
        for table in ("bot_pools", "compute_pool_members", "cloud_machine_pools", "compute_pools"):
            c.execute(f"DELETE FROM {table}")  # as before the migration: Bases with no Pool
        migration.up(c)
        migration.up(c)
        assert {r[0] for r in c.execute("SELECT bot FROM cloud_machine_pools WHERE pool_id='default'")} == {
            "_shared",
            "_shared:2",
            "_shared:3",
            "_burst:1",
        }
        assert not c.execute("SELECT 1 FROM compute_pool_members WHERE runner_id IN (?,?)", (own, byo)).fetchone()
    post(api, "pools/default/members", {"runner_id": revoked}, expected=404)
    post(api, "pools/default/members", {"runner_id": own}, expected=409)
    pool = get(api, "pools/default")
    assert pool["bots"] == ["assistant", "ops"]
    assert {m["runner_id"] for m in pool["members"]} == {first, second}
    assert pool["tico_count"] == 2 and pool["byo_count"] == 0
    assert (pool["tico_machines_mode"], pool["tico_machines_count"], pool["tico_machines_min"]) == ("fixed", 2, 0)
    assert pool["always_on"] and pool["pause_minutes"] == 45 and not pool["grow_storage"]


def test_pool_controls_and_access(api):
    post(api, "pools", {"name": "No"}, token="cara-test", expected=403)
    dev = post(api, "pools", {"name": "Dev Pool"}, token="ben-test")
    assert dev["slug"] == "dev-pool"
    post(api, "pools", {"name": "Dev Pool"}, expected=409)
    post(api, "pools", {"name": "Default"})
    page = get(api, "pools?limit=1")
    assert page["next_offset"] == 1 and page["pools"][0]["is_default"]
    assert get(api, "pools?offset=1")["pools"] == [dev]
    assert get(api, "pools/dev-pool")["week"]["overflow_minutes"] == 0
    change(api, "DELETE", "pools/default", status=409)
    change(api, "PATCH", "pools/dev-pool", {"name": "No"}, 403, "cara-test")
    change(api, "PATCH", "pools/dev-pool", {"tico_machines_count": 9}, 422)
    changed = change(
        api,
        "PATCH",
        "pools/" + dev["id"],
        {"name": "Build", "burst_enabled": False, "tico_machines_mode": "auto", "tico_machines_min": 0},
    )
    assert changed["name"] == "Build" and not changed["burst_enabled"]
    change(api, "DELETE", "pools/dev-pool")
    get(api, "pools/dev-pool", expected=404)


def test_a_new_pool_borrows_paid_machines_only_on_a_hosted_server(api, monkeypatch):
    assert not post(api, "pools", {"name": "Own"})["burst_enabled"]
    # With no company linked, the switch is the Pool's alone.
    assert change(api, "PATCH", "pools/own", {"burst_enabled": True})["burst_enabled"]
    monkeypatch.setattr(api.app.state.deps.settings, "hosted", "managed")
    assert post(api, "pools", {"name": "Hosted"})["burst_enabled"]
    change(api, "PATCH", "pools/hosted", {"burst_enabled": True})
    for setting in ("burst-rehome", "burst-autoscale"):
        assert get(api, "settings/" + setting) == {"enabled": False}


def test_pool_placement_drain_and_standalone(cloud):
    api = cloud.api
    post(api, "pools", {"name": "Default"})
    change(api, "PATCH", "pools/default", {"tico_machines_mode": "fixed", "tico_machines_count": 1})
    adopt(cloud, "ops", "shared")
    work(cloud, "ops")
    enrolled = enroll_made(cloud, CM.SHARED)
    ready(api, enrolled, ["ops"])
    base = enrolled["runner_id"]
    member = get(api, "pools/default")["members"][0]
    assert member["runner_id"] == base
    assert member["online"]
    assert post(api, "pools/default/members", {"runner_id": base})["tier"] == 1
    dev = post(api, "pools", {"name": "Dev"})
    r = runner(api, label="Studio")
    tool = {"installed": True}
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {"schema_version": 1, "bots": {}, "runtimes": {"fake": tool}, "harnesses": {"hermes": tool}},
        },
        token=r["token"],
    )
    assert post(api, "pools/default/members", {"runner_id": "studio"})["tier"] == 0
    post(api, "pools/dev/members", {"runner_id": r["runner_id"]}, expected=409)
    post(api, "bots/cpo/place", {"pool": "default", "computer": "Studio"}, expected=400)
    result = post(api, "bots/cpo/place", {"pool": "default"})
    assert result["computer"] == "Studio" and result["placed"]
    assert get(api, "pools/default")["bots"] == ["cpo"]
    before = list(cloud.hq.calls)
    assert change(api, "DELETE", "pools/default/members/Studio")["draining"]
    assert post(api, "bots/cpo/place", {"computer": "Studio"})["already"]
    assert not get(api, "pools/default")["bots"]
    assert not change(api, "DELETE", "pools/default/members/Studio")["draining"]
    assert cloud.hq.calls == before
    post(api, "pools/dev/members", {"runner_id": "Studio"})
    change(api, "DELETE", "pools/dev", status=409)
    change(api, "DELETE", "pools/dev/members/Studio")
    assert post(api, "bots/cpo/place", {"pool": dev["id"]})["waiting"]
    change(api, "DELETE", "pools/dev", status=409)


def test_enrollment_preserves_an_explicit_machine_pool(cloud):
    api = cloud.api
    post(api, "pools", {"name": "Default"})
    dev = post(api, "pools", {"name": "Dev"})
    change(api, "PATCH", "pools/dev", {"tico_machines_mode": "fixed", "tico_machines_count": 1})
    adopt(cloud, "ops", "shared")
    with cloud.store.transaction() as c:
        c.execute("INSERT OR REPLACE INTO cloud_machine_pools(bot,pool_id) VALUES(?,?)", (CM.SHARED, dev["id"]))
    post(api, "cloud-machines/shared", {"bases": 1})
    work(cloud, "ops")
    cloud.tick()
    # Dev has the company's first number, so the Base the default Pool counts takes the next one.
    codes = {call[1]: call[3] for call in cloud.hq.calls if call[0] == "create"}
    assert sorted(codes) == [CM.SHARED, "_shared:2"]
    enrolling = {"code": codes[CM.SHARED], "label": "boat-vm", "platform": "linux"}
    rid = post(api, "runners/enroll", enrolling)["runner_id"]
    assert get(api, "pools/dev")["members"][0]["runner_id"] == rid
    assert not get(api, "pools/default")["members"]
    change(api, "DELETE", f"pools/dev/members/{rid}")
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM cloud_machine_pools WHERE bot=?", (CM.SHARED,)).fetchone()


def test_default_settings_both_directions(cloud):
    api = cloud.api
    post(api, "pools", {"name": "Default"})
    post(api, "cloud-machines/shared", {"bases": 0, "bases_min": 0, "always_on": True, "pause_minutes": 15})
    pool = get(api, "pools/default")
    assert pool["tico_machines_count"] == pool["tico_machines_min"] == 0
    assert pool["always_on"] and pool["pause_minutes"] == 15
    change(
        api,
        "PATCH",
        "pools/default",
        {
            "tico_machines_mode": "auto",
            "tico_machines_count": 2,
            "tico_machines_min": 0,
            "grow_storage": False,
            "always_on": False,
            "pause_minutes": 30,
            "tico_machines_size": "large",
        },
    )
    shared = get(api, "cloud-machines")["shared"]
    assert shared["bases"] == 2 and shared["bases_mode"] == "auto" and shared["bases_min"] == 0
    assert not shared["grow_storage"] and not shared["always_on"] and shared["pause_minutes"] == 30
    change(api, "PATCH", "pools/default", {"tico_machines_mode": "off"})
    cloud.tick()
    assert get(api, "cloud-machines")["shared"]["bases"] == 0
    assert cloud.row(CM.SHARED)["pause_minutes"] == 30


def test_a_named_pools_machine_settings_reach_its_machines_and_no_others(cloud):
    api = cloud.api
    mine, other = (pool(api, name, tico_machines_mode="fixed", tico_machines_count=2) for name in ("Dev", "Builds"))
    slots = {"_shared:2": mine, "_shared:3": mine, "_shared:4": other}
    for key, pid in slots.items():
        add(api, pid, paid=base_computer(cloud, key, 70, hq=True))
    guest = "_burst:1"
    adopt(cloud, "ops")
    with cloud.store.transaction() as c:
        CM.ensure_shared(c)
        c.execute("INSERT INTO cloud_machines(bot,size) VALUES(?,'large')", (guest,))
        c.execute("INSERT INTO cloud_machine_pools(bot,pool_id) VALUES(?,?)", (guest, mine))
    names = ("size", "always_on", "pause_minutes", "grow_storage")

    def settings(key):
        return tuple(cloud.row(key)[name] for name in names)

    others = {key: settings(key) for key in (CM.SHARED, "_shared:4", guest, "ops")}
    body = {"tico_machines_size": "xlarge", "always_on": True, "pause_minutes": 45, "grow_storage": False}
    change(api, "PATCH", "pools/dev", body)
    assert settings("_shared:2") == settings("_shared:3") == ("xlarge", 1, 45, 0)
    change(api, "PATCH", "pools/dev", {"always_on": False})
    assert settings("_shared:2") == settings("_shared:3") == ("xlarge", 0, 45, 0), "what is left out stays"
    assert {key: settings(key) for key in others} == others


def test_cli_and_mcp_share_pool_arguments(cloud):
    from backend.tests.helpers.automation_cli import Client
    from backend.tests.helpers.mcp import call
    from clients import cli_spec, hubcli

    api = cloud.api
    client = Client(api, "ana-test")

    def cli(*argv):
        args = hubcli.parser_for(argv).parse_args(argv)
        return cli_spec.of(args).call(client, args)

    pool = cli("pool", "create", "Dev")
    assert cli("pool", "list")["pools"] == [pool]
    updated = cli(
        "pool", "set", "dev", "--tico-machines", "auto", "--min", "0", "--no-burst", "--always-on", "--no-grow-storage"
    )
    assert (
        updated["tico_machines_min"] == 0
        and updated["always_on"]
        and not updated["grow_storage"]
        and not updated["burst_enabled"]
    )
    r = runner(api, label="Test Studio")
    ready(api, r, [])
    cli("pool", "add", "dev", "Test Studio")
    err, shown = call(api, "tico_pool_show", {"pool": "dev"})
    assert not err and shown == cli("pool", "show", "dev")
    cli("pool", "remove", "dev", "Test Studio")
    assert cli("pool", "delete", "dev")["deleted"]
    cli("pool", "create", "Default")
    assert cli("cloud", "set", "--bases", "0", "--min", "0")["shared"]["bases"] == 0
    assert cli("bot", "place", "cpo", "--pool", "default")["waiting"]
    assert cli("bot", "place", "cpo", "--computer", "Test Studio")["placed"]


def test_revoked_byo_and_replaced_base_drain_and_delete_row(cloud):
    """Pool rows of computers that never come back finish by themselves, and no live machine is touched for them."""
    api = cloud.api
    pid = pool(api)
    old = add(api, pid, paid=base_computer(cloud, CM.SHARED, 70, hq=True))["runner_id"]
    fresh = runner(api, label="Fresh base")
    byo, peer = add(api, pid), add(api, pid, 60)
    host(api, pid, byo, "ops", "finance", "cpo")
    report(api, byo, 70, "ops", "finance", "cpo")
    work(cloud, "ops")
    with cloud.store.transaction() as c:
        c.execute("INSERT INTO assignment_pins(bot) VALUES('cpo')")
        c.execute(
            "INSERT INTO compute_jobs(id,pool_id,runner_id,actor,name,command,memory_gb,disk_gb,hours,state,created_at,"
            "queued_at,started_at) VALUES('job-1',?,?,'human:ana','Nightly','true',1,1,1,'running',?,?,?)",
            (pid, byo["runner_id"], *[H.now()] * 3),
        )
        # The Base is made again: its machine names the new computer, and the old row names nothing.
        computers.mark_revoked(c, old)
        assert not c.execute("SELECT draining FROM compute_pool_members WHERE runner_id=?", (old,)).fetchone()[0]
        CM.save(c, CM.SHARED, runner_id=fresh["runner_id"])
        c.execute(
            "INSERT INTO attempts(id,bot_id,runner_id,state,created_at) VALUES('last','x',?,'running','now')", (old,)
        )
        computers.revoke(c, "human:ana", byo["runner_id"])

    def rows():
        with cloud.store.read() as c:
            return {r[0]: r[1] for r in c.execute("SELECT runner_id,draining FROM compute_pool_members")}

    assert rows()[byo["runner_id"]] == 1
    with cloud.store.read() as c:
        gone = scheduler.fleet(c, pid, cloud.at[0])[byo["runner_id"]]
        assert gone["gone"] and not scheduler.available(c, gone)
    before = list(cloud.hq.calls)
    balance(cloud)
    assert where(api, "ops") == peer["runner_id"], "queued work leaves first"
    assert where(api, "finance") == byo["runner_id"] and old in rows(), "a run still recorded there keeps the row"
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM attempts WHERE id='last'")
    balance(cloud)
    assert where(api, "finance") == peer["runner_id"] and where(api, "cpo") == byo["runner_id"]
    settled = {byo["runner_id"]: 1, peer["runner_id"]: 0}
    assert rows() == settled
    with cloud.store.read() as c:
        assert not scheduler.balance(c, None, cloud.at[0], (), True), "nothing left to do while a person's pin holds"
    balance(cloud)
    assert rows() == settled and where(api, "cpo") == byo["runner_id"]
    with cloud.store.transaction() as c:
        c.execute("DELETE FROM assignment_pins WHERE bot='cpo'")
    balance(cloud)
    assert where(api, "cpo") == peer["runner_id"] and rows() == {peer["runner_id"]: 0}
    assert cloud.hq.calls == before and cloud.row(CM.SHARED)["runner_id"] == fresh["runner_id"]


def pools_of(c):
    return [tuple(r) for r in c.execute("SELECT id,tico_machines_mode,tico_machines_count FROM compute_pools")]


def test_the_shared_base_brings_the_default_pool_and_only_work_rents_its_machine(cloud):
    with cloud.store.read() as c:
        assert pools_of(c) == []
    with cloud.store.transaction() as c:
        for _ in range(2):
            CM.ensure_shared(c)
        assert pools_of(c) == [("default", "auto", 1)]
        assert [tuple(r) for r in c.execute("SELECT * FROM cloud_machine_pools")] == [(CM.SHARED, "default")]
    for _ in range(3):
        cloud.tick(3600)
    assert cloud.hq.actions() == [], "no company pays for a machine it has no work for"
    adopt(cloud, "ops", "shared")
    work(cloud)
    computer = enroll_made(cloud, CM.SHARED)
    pool = get(cloud.api, "pools/default")
    assert pool["bots"] == ["ops"] and [m["runner_id"] for m in pool["members"]] == [computer["runner_id"]]
    assert where(cloud.api) == computer["runner_id"]


def test_a_shared_base_from_before_pools_gets_its_pool_at_the_next_look(cloud):
    computers = {key: base_computer(cloud, key, 60, hq=True) for key in (CM.SHARED, "_shared:2")}
    adopt(cloud, "ops", "shared")
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments VALUES('ops',?,1,?,'human:ana')", (computers[CM.SHARED]["runner_id"], H.now())
        )
        for table in ("bot_pools", "compute_pool_members", "cloud_machine_pools", "compute_pools"):
            c.execute(f"DELETE FROM {table}")
        CM.set_bases(c, 2)
    cloud.tick(61)
    pool = get(cloud.api, "pools/default")
    assert (pool["tico_machines_count"], pool["bots"]) == (2, ["ops"])
    assert {m["runner_id"] for m in pool["members"]} == {r["runner_id"] for r in computers.values()}
    assert "delete" not in cloud.hq.actions()


def test_a_self_hosted_server_with_no_shared_base_has_no_pool_until_one_is_made(api):
    manager, store = api.app.state.cloud_machines, api.app.state.store
    runner(api, label="Studio")
    for _ in range(2):
        manager.looked.clear()
        manager.tick()
    with store.read() as c:
        assert not CM.rows(c) and pools_of(c) == []
    pool(api, "Dev")
    with store.transaction() as c:
        CM.ensure_shared(c)
        assert [r[1:] for r in pools_of(c)] == [("off", 0)], "a company with a Pool keeps the ones it has"


def test_the_default_pool_tico_makes_borrows_machines_on_a_hosted_server(api, monkeypatch):
    """`hosted` is all that says so on a server with no Tico Cloud company of its own."""
    for hosted, borrows in (("", 0), ("own", 1), ("invited", 1)):
        monkeypatch.setattr(api.app.state.store.settings, "hosted", hosted)
        with api.app.state.store.transaction() as c:
            CM.ensure_shared(c)
            assert c.execute("SELECT burst_enabled FROM compute_pools WHERE id='default'").fetchone()[0] == borrows
            for table in ("cloud_machine_pools", "compute_pools"):
                c.execute(f"DELETE FROM {table}")


def codes(c, bot=CM.SHARED):
    return c.execute(
        "SELECT count(*) FROM enrollments e JOIN cloud_machine_codes m USING(code_hash) WHERE m.bot=?", (bot,)
    ).fetchone()[0]


def test_base_1_is_made_again_once_wanted_after_its_machines_never_connected(cloud):
    adopt(cloud, "ops", "shared")
    work(cloud)
    for _ in range(CM.ENROLL_TRIES * 2):
        cloud.tick(CM.ENROLL_MINUTES * 60 + CM.ENROLL_GRACE)
        cloud.tick(CM.SYNC)
    spent = cloud.row(CM.SHARED)
    assert (spent["enroll_fails"], spent["problem"]) == (CM.ENROLL_TRIES, "no_enroll")
    with cloud.store.transaction() as c:
        CM.mint(c, CM.SHARED, cloud.execution.auth.owner_id(c))

    post(cloud.api, "cloud-machines/shared", {"bases": 0})
    for _ in range(2):
        balance(cloud)
    with cloud.store.read() as c:
        assert not c.execute("SELECT 1 FROM cloud_machine_pools").fetchone()
        assert not codes(c) and not c.execute("SELECT 1 FROM cloud_machine_codes").fetchone()
        assert not c.execute("SELECT 1 FROM cloud_machine_enrollment_failures").fetchone()
    given_up = cloud.row(CM.SHARED)
    assert (given_up["enroll_fails"], given_up["problem"]) == (0, "")

    post(cloud.api, "cloud-machines/shared", {"bases": 1})
    balance(cloud)
    enroll_made(cloud, CM.SHARED)
    assert cloud.row(CM.SHARED)["runner_id"]


def test_a_removed_base_asked_for_again_keeps_the_code_of_the_machine_being_made(cloud):
    base_computer(cloud, CM.SHARED, 60, hq=True)
    with cloud.store.transaction() as c:
        CM.intend_delete(c, CM.row(c, CM.SHARED), "base_removed")
        CM.mint(c, CM.SHARED, cloud.execution.auth.owner_id(c))
        CM.save(c, CM.SHARED, create_asked_at=cloud.at[0])
        intent = c.execute("SELECT * FROM cloud_machine_deletions").fetchone()
        cloud.manager.deletion_done(c, intent)
        assert codes(c) == 1 and CM.base_slots(c) == [CM.SHARED]
