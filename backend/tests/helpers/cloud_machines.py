"""Helpers the cloud machine tests (test_cloud_machines.py, test_cloud_machines_replace.py,
test_cloud_machines_shared.py) and other tests share, so they import no test file."""

import time

import pytest
from backend import cloud_access, cloud_machines as CM, placement, readiness
from backend.store import H
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.cloud_access import signals
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import add, company, on


SIZES = [
    {"name": name, "cpu": cpu, "memory_gb": cpu * 2, "usd_per_hour": 0.05 * cpu, "start_usd": 0.04, "idle_stop_s": idle}
    for name, cpu, idle in (("small", 1, 600), ("default", 2, 300), ("large", 4, 180), ("xlarge", 8, 120))
]


class FakeHQ:
    """The machines routes as Python calls. `fail[action]` is a Refused to raise (once each), or a list of them."""

    def __init__(self):
        self.calls, self.fail, self.machines, self.n = [], {}, {}, 0
        self.clock = None  # a test's fake clock (an ISO time): start and stop then stamp as HQ does
        self.sizes = None  # None offers the module's SIZES (a test may patch them); a test sets its own list
        self.caps = {"machines": 10}
        self.providers = None  # None is an HQ from before providers, which lists none; a test sets its own list
        self.launch_options = []
        self.switch = False  # HQ's helper switch for Tico support

    def _check(self, action):
        failing = self.fail.get(action)
        if isinstance(failing, list) and failing:
            raise failing.pop(0)
        if isinstance(failing, CM.Refused):
            raise failing

    def _machine(self, mid, **changes):
        self.machines[mid].update(changes)
        return dict(self.machines[mid])

    def list(self):
        self.calls.append(("list",))
        self._check("list")
        sizes = SIZES if self.sizes is None else self.sizes
        listed = {"machines": [dict(m) for m in self.machines.values()], "sizes": sizes, "caps": self.caps}
        return listed if self.providers is None else {**listed, "providers": self.providers}

    def create(self, key, size, enroll_token, hub_url, **options):
        if options:
            self.launch_options.append(options)
        self.calls.append(("create", key, size, enroll_token, hub_url))
        self._check("create")
        for machine in self.machines.values():
            if machine["key"] == key and machine["state"] not in ("deleted", "failed"):
                return dict(machine)
        for machine in self.machines.values():  # as HQ: the dead one is kept under a renamed key
            if machine["key"] == key:
                machine["key"] = f"{key}:superseded:{machine['id']}"
        self.n += 1
        mid = f"m{self.n}"
        self.machines[mid] = {
            "id": mid,
            "key": key,
            "size": size,
            "state": "starting",
            "started_at": H.now(),
            "stopped_at": None,
            "cost_month_usd": 0.0,
            "starts_month": 1,
            "last_error": "",
            "pending": None,
        }
        return dict(self.machines[mid])

    def start(self, machine_id, size=None, **options):
        if options:
            self.launch_options.append(options)
        self.calls.append(("start", machine_id, size))
        self._check("start")
        machine = self.machines[machine_id]
        if machine["state"] in ("starting", "running"):
            return dict(machine)  # as HQ: a live machine is left as it is, never restarted
        changes = {"state": "starting", "size": size or machine["size"], "starts_month": machine["starts_month"] + 1}
        if self.clock:
            changes["started_at"] = self.clock()
        return self._machine(machine_id, **changes)

    def stop(self, machine_id):
        self.calls.append(("stop", machine_id))
        self._check("stop")
        return self._machine(machine_id, state="stopped", stopped_at=self.clock() if self.clock else H.now())

    def heartbeat(self, machine_id):
        self.calls.append(("heartbeat", machine_id))
        self._check("heartbeat")
        return 300

    def delete(self, machine_id):
        self.calls.append(("delete", machine_id))
        self._check("delete")
        if machine_id not in self.machines or self.machines[machine_id]["state"] == "deleted":
            raise CM.Refused("not_found", 404)
        self.machines[machine_id]["state"] = "deleted"

    def support(self, on=None, revision=None, idempotency_key=None):
        """HQ's helper switch: read when `on` is None, else set to `on`. HQ's revision check is not modelled."""
        self.calls.append(("support", on))
        self._check("support")
        if on is not None:
            self.switch = on
        return {"on": self.switch, "machines": []}

    def actions(self):
        return [call[0] for call in self.calls if call[0] != "list"]


@pytest.fixture
def cloud(api, monkeypatch):  # noqa: F811
    """A Tico Cloud company, open, with a fake HQ and a fake clock (`cloud.at[0]`, seconds)."""
    store = api.app.state.store
    manager = api.app.state.cloud_machines
    monkeypatch.setattr(manager, "client", FakeHQ())
    # The finished setup's bots go on cloud machines when HQ first lists sizes (test_a_setup_finished_before_...);
    # here each test places its own.
    monkeypatch.setattr(manager, "on_offered", None)
    return opened(store, manager, api.app.state.execution, monkeypatch, api=api)


@pytest.fixture
def cloud_store(company, monkeypatch):
    """`cloud` without the app: the manager on the fictional company's store (backend/tests/helpers/company.py), for a
    test of the manager alone that sends no request (`cloud_store.api` is None)."""
    from backend.auth import Auth
    from backend.execution import Execution

    execution = Execution(company, Auth(company))
    manager = CM.Manager(company, company.settings, execution, client=FakeHQ())
    return opened(company, manager, execution, monkeypatch)


def opened(store, manager, execution, monkeypatch, api=None):
    """The company on Tico Cloud and open, its manager on a fake clock, after HQ's first list."""
    cloud_access.apply(store, cloud_access.parse(signals("open")))
    fake = manager.client
    at = [CM.epoch(H.now())]
    monkeypatch.setattr(CM, "now", lambda: at[0])
    # The fake HQ answers at once: a look waits for each call, so calls are made in one order.
    monkeypatch.setattr(CM, "HQ_PATIENCE", 60)
    # These tests time a pause in seconds: 5 minutes (the least a person can set) keeps them at 300 s. The 30-minute
    # default is tested on its own, in test_the_default_pause_is_30_minutes_of_idle_and_not_before.
    monkeypatch.setattr(CM, "PAUSE_MINUTES", 5)

    class Cloud:
        pass

    out = Cloud()
    out.api, out.store, out.hq, out.manager, out.at = api, store, fake, manager, at
    out.execution = execution

    def tick(seconds=0):
        at[0] += seconds
        manager.tick()
        return fake.actions()

    out.tick = tick
    tick()  # HQ lists its sizes: the option is offered
    with store.read() as c:
        assert CM.offered(c, store.settings)

    def row(bot="ops"):
        with store.read() as c:
            return CM.row(c, bot)

    out.row = row
    return out


def adopt(cloud, bot="ops", place="own"):
    """The bot on a cloud machine; `place` own (most tests here are of one bot's own machine) or shared."""
    with cloud.store.transaction() as c:
        assert placement.auto_place(c, cloud.execution, bot) is None
        CM.save(c, bot, placement=place)
        CM.ensure_shared(c)
    return cloud.row(bot)


def work(cloud, bot="ops", text="Please summarize the current work."):
    return post(cloud.api, "chat/" + bot, {"text": text})


def enrolled(cloud, bot="ops"):
    """Create the bot's own machine for its queued work and enroll its runner with the code HQ was handed."""
    adopt(cloud, bot)
    work(cloud, bot)
    assert cloud.tick()[-1] == "create"
    code = cloud.hq.calls[-1][3]
    return post(cloud.api, "runners/enroll", {"code": code, "label": "boat-vm", "platform": "linux"})


def employee(api, bot="ops"):  # noqa: F811
    return next(e for e in api.get("/api/employees", headers=headers()).json() if e["name"] == bot)


def write_transactions(store, monkeypatch):
    """The options of each write transaction `store` opens from now on."""
    opened, real = [], store.transaction
    monkeypatch.setattr(store, "transaction", lambda *args, **options: opened.append(options) or real(*args, **options))
    return opened


def events(cloud, action):
    with cloud.store.read() as c:
        return [dict(r) for r in c.execute("SELECT * FROM events WHERE action=?", (action,))]


# ----------------------------------------------------------------------------- the policy, pure
def facts(**kw):
    return {
        "active": True,
        "turns": False,
        "activity": 0,
        "want": None,
        "want_at": 0,
        "frozen": False,
        "retry_now": False,
        "update": None,
        "updating": False,
        **kw,
    }


def machine_row(**kw):
    return {
        "bot": "ops",
        "mode": "cloud",
        "size": "default",
        "always_on": 0,
        "machine_id": "m1",
        "runner_id": "r1",
        "state": "stopped",
        "machine_size": "default",
        "active_at": None,
        "heartbeat_at": None,
        "next_try_at": None,
        "failures": 0,
        "problem": "",
        "problem_at": None,
        "wake_key": None,
        "woke_at": None,
        "enroll_by": 0,
        "enroll_fails": 0,
        "pause_minutes": None,
        **kw,
    }


def shared_enrolled(cloud, *bots):
    """These bots on the shared machine, made for the first one's work and enrolled; returns its computer's id."""
    for bot in bots:
        adopt(cloud, bot, "shared")
    work(cloud, bots[0])
    assert cloud.tick()[-1] == "create" and cloud.hq.calls[-1][1] == CM.SHARED
    return post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})[
        "runner_id"
    ]


def pausing(cloud):
    """Explicitly pin always_on=0 on the shared machine so idle-stop tests stay independent of the default."""
    with cloud.store.transaction() as c:
        c.execute("UPDATE cloud_machines SET always_on=0 WHERE bot=?", (CM.SHARED,))


def idle(cloud):
    with cloud.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled'")


def claim_on(cloud, computer, bot):
    """A claim through the real route, as the machine's runner does it."""
    return post(cloud.api, "jobs/claim", {"bot": bot, "start_places": True}, token=computer["token"])


def stopped_when_idle(cloud, key="ops"):
    """Nothing queued for the machine and its clock at its pause: it is stopped."""
    idle(cloud)
    cloud.hq.calls.clear()
    cloud.at[0] = cloud.row(key)["active_at"] + 300
    cloud.tick()
    assert cloud.hq.actions() == ["stop"] and cloud.row(key)["state"] == "stopped"
    cloud.hq.calls.clear()


def stamp(cloud, ago=0):
    """The fake clock's now (less `ago` seconds) as the hub's ISO time."""
    return H.shift(H.now(), seconds=cloud.at[0] - time.time() - ago)


def placed(cloud):
    with cloud.store.read() as c:
        return {r["bot"]: r["runner_id"] for r in c.execute("SELECT bot,runner_id FROM assignments")}


def plan_company(cloud, *bots, saved=True):
    """A Tico Cloud company (no Gateway choice) with these bots running Claude, and a Claude plan saved unless not."""
    setup(cloud.api)
    company(cloud.api)
    for bot in bots:
        on(cloud.api, bot, "claude", "claude-sonnet-5-5")
    return add(cloud.api)["id"] if saved else None


def change_as(cloud, bot, token="ana-test", **body):
    """A person's choice for the bot's cloud machine, through the real route (the row's changed_by is that person)."""
    return post(cloud.api, f"bots/{bot}/cloud-machine", body, token=token)


def enroll_made(cloud, key):
    """The machine HQ was just asked to make for `key` enrolls with its code; returns the computer's enrollment answer."""
    assert cloud.tick()[-1] == "create" and cloud.hq.calls[-1][1] == key
    return post(cloud.api, "runners/enroll", {"code": cloud.hq.calls[-1][3], "label": "boat-vm", "platform": "linux"})


def own_computer(cloud, bot="ops", token="ana-test"):
    """The bot's own cloud machine made for its work and enrolled; returns the computer's enrollment answer."""
    change_as(cloud, bot, token, mode="cloud", placement="own")
    work(cloud, bot)
    return enroll_made(cloud, bot)


def given(cloud, runner_id):
    with cloud.store.read() as c:
        return {
            r["runtime"]: r["subscription_id"]
            for r in c.execute(
                "SELECT runtime,subscription_id FROM computer_subscriptions WHERE runner_id=?", (runner_id,)
            )
        }


def payer(cloud, bot, runtime="claude"):
    return get(cloud.api, f"bots/{bot}/subscriptions")["subscriptions"].get(runtime)


def sign_in_report(cloud, computer, authenticated):
    """The computer's first report: Claude signed in as `authenticated` (a takes-subscriptions runner)."""
    return post(
        cloud.api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "linux",
            "capabilities": ["model_subscriptions_v1", "attempt_credentials_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {"claude": {"installed": True, "authenticated": authenticated}},
                "bots": {},
            },
        },
        token=computer["token"],
    )


def can_run(cloud, bot, runner_id):
    with cloud.store.read() as c:
        return readiness.can_run(c, bot, "claude", runner=runner_id)["can_run"]


def generation(cloud, bot):
    with cloud.store.read() as c:
        return c.execute("SELECT generation FROM assignments WHERE bot=?", (bot,)).fetchone()["generation"]


def leased(cloud, rid):
    with cloud.store.read() as c:
        return [
            r["bot_id"]
            for r in c.execute(
                "SELECT bot_id FROM attempts WHERE runner_id=? AND state IN ('leased','running')", (rid,)
            )
        ]


def reported(cloud, computer, release="", update=None, target=""):
    """The computer's heartbeat as its runner sends it: its release (none when blank) and how its self-update stands."""
    body = {"version": "test", "platform": "test", "release": release, "kind": "linux"}
    if update:
        body["update"] = {"state": update, "target": target}
    return post(cloud.api, "runners/heartbeat", body, token=computer["token"])


def draining(cloud, bot, value):
    with cloud.store.transaction() as c:
        c.execute(
            "INSERT INTO bot_control(bot,draining) VALUES(?,?) ON CONFLICT(bot) DO UPDATE SET "
            "draining=excluded.draining",
            (bot, value),
        )


def health_of(cloud):
    body = cloud.api.get("/api/v2/health", headers=headers("ana-test")).json()
    return {check["id"]: check for check in body["checks"]}
