"""A self-hosted server linked to its Tico company borrows cloud machines (backend/hybrid_cloud.py), against a fake HQ:
whatever HQ says of the machines, the server and its own computers keep working."""

import json

import httpx
import pytest

from backend import cloud_access, cloud_machines as CM, company_server as CS, gateway_connection, hybrid_cloud
from backend import hubdb_pools as pools, pool_scheduler
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner
from backend.tests.helpers.cloud_machines import FakeHQ

COMPANY = {"id": "2615c13e-d164-414f-94a5-782f0ea1b2f8", "name": "Acme", "slug": "acme"}
PATH = "/api/v2/company/server-connection"
ADDRESS = "https://tico.acme.example"
BILLING = "https://app.tico.dev/hosting/cloud/self-run/ws_1/billing"


def refusal(code, status, billing_url=None):
    return CM.Refused(code, status, billing_url=billing_url)


class Linked:
    """The server, its fake HQ (`hq` for machines, `portal` for the company's page) and a fake clock."""

    def __init__(self, api, clock):
        self.api, self.clock = api, clock
        self.store, self.manager = api.app.state.store, api.app.state.cloud_machines
        self.hq = FakeHQ()
        self.portal = {
            "company": COMPANY,
            "workspace_id": "ws_1",
            "portal_url": "https://app.tico.dev/servers",
            "credit": {"balance_cents": 500},
        }
        self.placed = []

    def tick(self, seconds=0):
        self.clock[0] += seconds
        self.manager.tick()

    def shown(self):
        return get(self.api, "cloud-machines")

    def refresh(self):
        """Settings reads the company's page again."""
        with self.store.transaction() as c:
            CS._write(c, {**CS._row(c), "checked": ""})
        return self.api.get(PATH, headers=headers()).json()

    def connect(self):
        r = self.api.post(PATH, headers=headers(), json={"code": "synthetic_" + "s" * 33, "preview": False})
        assert r.status_code == 200, r.text

    def rows(self):
        with self.store.read() as c:
            return CM.rows(c)

    def pool(self, slug):
        with self.store.read() as c:
            return pools.find(c, slug)


@pytest.fixture
def server(api, monkeypatch):
    """A self-hosted server with one Pool made before it was linked, linked to Acme; the manager has not looked yet."""
    monkeypatch.setenv("TICO_HQ_URL", "https://api.tico.dev")
    monkeypatch.delenv("TICO_CELL", raising=False)
    monkeypatch.setattr(gateway_connection, "check_soon", lambda *args, **kwargs: None)
    monkeypatch.setattr(gateway_connection, "check_later", lambda *args, **kwargs: None)
    monkeypatch.setattr(CS, "public_url", lambda settings: ADDRESS)
    clock = [CM.epoch(H.now())]
    monkeypatch.setattr(CM, "now", lambda: clock[0])
    out = Linked(api, clock)
    monkeypatch.setattr(out.manager, "client", out.hq)
    monkeypatch.setattr(out.manager, "on_offered", out.placed.append)

    def answer(request):
        if request.method == "DELETE":
            return httpx.Response(204, stream=httpx.ByteStream(b""))
        if request.method == "GET":
            return httpx.Response(200, stream=httpx.ByteStream(json.dumps(out.portal).encode()))
        link = {k: out.portal[k] for k in ("company", "workspace_id", "portal_url")}
        made = {**link, "server_key": "tsk_synthetic_server_key_0123456789"}
        return httpx.Response(201, stream=httpx.ByteStream(json.dumps(made).encode()))

    monkeypatch.setattr(CS, "TRANSPORT", httpx.MockTransport(answer))
    with out.store.transaction() as c:
        pools.create(c, "Early", None)
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata VALUES('usage-count',?)",
            (json.dumps({"install_id": "cc4a8541-2661-4eb8-a1d3-a34e913571c0"}),),
        )
    out.connect()
    return out


def unlocked(server, title="Count the invoices"):
    """No company access word, no lock or freeze anywhere, no banner, and people's routes answer."""
    with server.store.read() as c:
        assert cloud_access.state(c) is None
        assert not cloud_access.locked(c) and not cloud_access.frozen(c)
        assert cloud_access.shown(c, cloud_access.state(c)) is None
    task = post(server.api, "tasks", {"owner": "ops", "title": title, "body": "Count them."})
    task = task.get("task", task)
    assert get(server.api, f"tasks/{task['id']}") and get(server.api, "tasks") is not None
    get(server.api, "pools")


def own_machine(server):
    """A person puts Ops on a cloud machine of its own, with work waiting."""
    post(server.api, "bots/ops/cloud-machine", {"mode": "cloud", "placement": "own"})
    post(server.api, "chat/ops", {"text": "Summarize the open work."})


def test_an_offer_places_no_bot_makes_no_base_and_leaves_every_pool_opted_out(server):
    server.tick()
    shown = server.shown()
    assert shown["offered"] and shown["sizes"] and shown["shared"]["bases"] == 0
    assert shown["hybrid"] == {"mode": "hybrid", "reason": "", "billing_url": None, "linked": True}
    with server.store.transaction() as c:
        pools.create(c, "Late", None)
    for slug in ("early", "late"):
        pool = server.pool(slug)
        assert (pool["tico_machines_mode"], pool["tico_machines_count"], pool["burst_enabled"]) == ("off", 0, False)
    # A bot nobody placed waits for a computer here: neither placement nor a sign-in makes a cloud machine for it.
    post(server.api, "chat/ops", {"text": "Summarize the open work."})
    from backend import placement

    with server.store.transaction() as c:
        assert placement.auto_place(c, server.manager.execution, "ops") is None
        assert CM.signin_wake(c, server.manager.settings) is False
    for _ in range(3):
        server.tick(60)
    assert server.placed == [] and server.rows() == {} and server.hq.actions() == []
    # Someone's choice stands: a later list does not opt the Pool out again.
    with server.store.transaction() as c:
        pools.update(c, server.pool("early")["id"], {"tico_machines_mode": "auto", "burst_enabled": 1})
    server.tick(60)
    early = server.pool("early")
    assert (early["tico_machines_mode"], early["burst_enabled"]) == ("auto", True)
    assert server.rows() == {}


def test_a_pool_that_asks_for_a_machine_gets_one_made_for_the_proved_address(server):
    server.tick()
    r = runner(server.api, label="Office Mac")
    assign(server.api, r, "ops")
    ready(server.api, r, ["ops"])
    with server.store.transaction() as c:
        pid = pools.find(c, "early")["id"]
        pools.add(c, pid, r["runner_id"], "human:ana")
        pools.set_bot(c, "ops", pid, "human:ana")
        pools.update(c, pid, {"tico_machines_mode": "fixed", "tico_machines_count": 1})
        pool_scheduler.reserve(c, "finance", CM.SHARED, "human:ana")
        CM.ensure_shared(c)
    post(server.api, "chat/finance", {"text": "Match the receipts."})
    server.tick(60)
    made = [call for call in server.hq.calls if call[0] == "create"]
    assert made and {call[4] for call in made} == {ADDRESS}
    with server.store.read() as c:  # the local bot stays on the local computer
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == r["runner_id"]


@pytest.mark.parametrize(
    "said",
    [
        refusal("frozen", 402, BILLING),
        refusal("payment_method_required", 402, BILLING),
        refusal("not_configured", 503),
        refusal("http_503", 503),
    ],
    ids=lambda r: r.code,
)
def test_hq_refusing_the_machines_never_reaches_the_server_or_its_own_computers(server, said):
    server.tick()
    own_machine(server)
    for action in ("create", "start", "heartbeat"):
        server.hq.fail[action] = said
    if said.code != "frozen":  # HQ still lists for a company out of credit
        server.hq.fail["list"] = said
    server.tick(1)
    server.tick(60)
    unlocked(server)
    r = runner(server.api, label="Office Mac")
    assign(server.api, r, "finance")
    ready(server.api, r, ["finance"])
    post(server.api, "chat/finance", {"text": "Match the receipts."})
    server.tick(60)
    turn = claim(server.api, r, "finance")
    assert turn
    post(server.api, f"attempts/{turn['id']}/started", {"thread_id": "thread"}, r["token"])
    post(server.api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0}, r["token"])
    with server.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (turn["id"],)).fetchone()[0] == "completed"
    unlocked(server, "Review the supplier list")


@pytest.mark.parametrize(
    "status,body,reason,offered",
    [
        (409, {"error": "needs_public_url"}, "needs_public_url", False),
        (402, {"error": "payment_method_required", "billing_url": BILLING}, "payment_method_required", False),
        (402, {"error": "frozen", "billing_url": BILLING}, "frozen", True),
        (403, {"error": "hub_url_mismatch"}, "hub_url_mismatch", True),
        (404, {"error": "not_cloud"}, "not_cloud", False),
    ],
)
def test_settings_says_what_hq_refused_over_the_wire(server, monkeypatch, status, body, reason, offered):
    server.tick()
    own_machine(server)
    sent = []

    def answer(request):
        if request.method == "GET" and offered:
            return httpx.Response(200, json=server.hq.list())
        if request.method == "POST":
            sent.append(json.loads(request.content))
        return httpx.Response(status, json=body)

    monkeypatch.setattr(CM, "TRANSPORT", httpx.MockTransport(answer))
    monkeypatch.setattr(server.manager, "client", CM.HQ("synthetic-key", "https://gateway.acme.example/v1"))
    for _ in range(3):
        server.tick(60)
    shown = server.shown()
    assert shown["offered"] is offered and shown["hybrid"]["reason"] == reason
    assert shown["hybrid"]["billing_url"] == body.get("billing_url")
    assert all(machine["hub_url"] == ADDRESS for machine in sent) and bool(sent) is offered
    with server.store.read() as c:
        assert not c.execute("SELECT 1 FROM events WHERE action='cloud_machine.list_refused'").fetchone()


def test_a_billing_page_that_is_not_https_is_never_shown(server):
    server.tick()
    server.hq.fail["list"] = refusal("payment_method_required", 402, cloud_access._url("javascript:alert(1)"))
    server.tick(60)
    hybrid = server.shown()["hybrid"]
    assert hybrid["reason"] == "payment_method_required" and hybrid["billing_url"] is None
    server.portal["billing_url"] = "http://app.tico.dev/billing"
    assert "billing_url" not in {k for k, v in server.refresh().items() if v}


def test_without_a_public_https_address_hq_is_not_asked_and_nothing_is_offered(server, monkeypatch):
    server.tick()
    assert server.shown()["offered"]
    monkeypatch.setattr(CS, "public_url", lambda settings: None)
    server.hq.calls.clear()
    server.tick(60)
    assert server.hq.calls == []
    shown = server.shown()
    assert not shown["offered"] and shown["hybrid"]["reason"] == "needs_public_url"
    with server.store.read() as c:
        assert CM.sizes(c) == [] and not CM.cloud_compute_enabled(c)


def pool_base(server):
    """A Pool's Tico machine, chosen for Finance, with work waiting: the shared Base HQ is asked to make."""
    with server.store.transaction() as c:
        pid = pools.find(c, "early")["id"]
        pools.update(c, pid, {"tico_machines_mode": "fixed", "tico_machines_count": 1, "burst_enabled": 1})
        pool_scheduler.reserve(c, "finance", CM.SHARED, "human:ana")
        CM.ensure_shared(c)
        c.execute("INSERT INTO cloud_machine_pools VALUES(?,?)", (CM.SHARED, pid))
    post(server.api, "chat/finance", {"text": "Match the receipts."})


def takes_bots(server):
    """Whether the Pool may put a bot on its shared Base as the row stands."""
    with server.store.read() as c:
        base = CM.rows(c)[CM.SHARED]
        member = dict(revoked_at=None, draining=0, tier=1, online=False, cloud=base)
        return CM.base_open(base) and pool_scheduler.available(c, member)


@pytest.mark.parametrize("wait", [60, CM.CREDIT_FRESH + 1], ids=["at once", "after the reason lapsed"])
def test_a_pools_machine_out_of_credit_is_made_once_the_company_may_burst(server, wait):
    server.tick()
    server.portal.update(has_payment_method=True, cloud_burst_eligible=False, billing_url=BILLING)
    server.refresh()
    pool_base(server)
    server.hq.fail["create"] = refusal("frozen", 402, BILLING)
    server.tick(1)
    server.tick(60)  # HQ still lists: that alone does not say there is credit
    assert server.shown()["hybrid"]["reason"] == "frozen"
    assert server.rows()[CM.SHARED]["problem"] == "out_of_credit" and not takes_bots(server)
    server.clock[0] += wait
    server.hq.fail.clear()
    server.portal["cloud_burst_eligible"] = True
    with server.store.transaction() as c:
        CS._write(c, {**CS._row(c), "checked": ""})
    server.tick(60)
    assert server.shown()["hybrid"]["reason"] == ""
    # The Pool still counts the machine, so the first check after the company may burst has HQ make it.
    base = server.rows()[CM.SHARED]
    assert (base["problem"], base["state"], base["machine_id"]) == ("", "starting", "m1") and CM.base_open(base)


def test_verifying_the_link_again_ends_an_address_mismatch_and_keeps_what_people_chose(server):
    server.tick()
    server.portal.update(has_payment_method=True, cloud_burst_eligible=True, billing_url=BILLING)
    pool_base(server)
    server.hq.fail["create"] = refusal("hub_url_mismatch", 403)
    server.tick(1)
    server.refresh()  # eligible says HQ proved an address, not that it is this one
    assert server.shown()["hybrid"]["reason"] == "hub_url_mismatch"
    base = server.rows()[CM.SHARED]
    assert base["problem"] == "hq:hub_url_mismatch" and base["failures"] and not CM.base_open(base)
    server.hq.fail.clear()
    server.connect()
    assert server.shown()["hybrid"]["reason"] == ""
    base = server.rows()[CM.SHARED]
    assert (base["problem"], base["problem_at"], base["next_try_at"], base["failures"]) == ("", None, None, 0)
    assert CM.base_open(base)
    server.hq.calls.clear()
    server.tick(60)
    assert server.hq.actions() == ["create"]
    early = server.pool("early")
    assert (early["tico_machines_mode"], early["burst_enabled"]) == ("fixed", True)


def test_the_end_of_the_link_forgets_what_hq_refused_its_machines(server):
    server.tick()
    pool_base(server)
    server.hq.fail["create"] = refusal("hub_url_mismatch", 403)
    server.tick(1)
    assert server.rows()[CM.SHARED]["problem"] == "hq:hub_url_mismatch"
    assert server.api.delete(PATH, headers=headers()).status_code == 200
    assert CM.base_open(server.rows()[CM.SHARED])


@pytest.mark.parametrize("access", ["locked", "frozen"])
def test_a_cloud_companys_gateway_key_never_locks_a_linked_self_hosted_server(server, monkeypatch, access):
    from backend import company_billing

    cloud = {"access": access, "reason": "out_of_credit", "balance_micros": 0, "billing_url": BILLING}
    monkeypatch.setattr(company_billing, "cloud", lambda key, base: (200, cloud))
    monkeypatch.setattr(company_billing, "read", lambda *args: {"cloud": cloud_access.parse(cloud)})
    get(server.api, "billing")
    unlocked(server)
    assert cloud_access.sync(server.store, server.api.app.state.vault, server.store.settings) is None
    unlocked(server, "Review the supplier list")
    # A word kept from before the link goes with the next check, even when HQ does not answer.
    with server.store.transaction() as c:
        CM._put(c, cloud_access.KEY, cloud_access.parse(cloud))
    monkeypatch.setattr(company_billing, "cloud", lambda key, base: (503, None))
    cloud_access.sync(server.store, server.api.app.state.vault, server.store.settings)
    unlocked(server, "Order the new chairs")


def test_a_refused_machine_puts_no_banner_on_a_linked_server_someone_else_updates(server, monkeypatch):
    monkeypatch.setenv("TICO_UPDATES", "tico")
    server.tick()
    own_machine(server)
    server.hq.fail["create"] = refusal("frozen", 402, BILLING)
    server.tick(1)
    with server.store.read() as c:
        assert cloud_access.cell() and CM.credit_refused(c)
    assert server.api.get("/api/status", headers=headers()).json()["cloud_access"] is None
    unlocked(server)


@pytest.mark.parametrize("page", ["https:billing", "https://", "https://[", "http://app.tico.dev/billing"])
def test_a_billing_page_with_no_https_host_is_neither_kept_nor_shown(server, page):
    server.tick()
    with server.store.transaction() as c:
        assert hybrid_cloud.refused(c, "frozen", 402, page, CM.now())
        assert not CM._stored_json(c, hybrid_cloud.KEY)["billing_url"]
        CM._put(c, hybrid_cloud.KEY, {**CM._stored_json(c, hybrid_cloud.KEY), "billing_url": page})
    hybrid = server.shown()["hybrid"]
    assert hybrid["reason"] == "frozen" and hybrid["billing_url"] is None


def test_a_link_that_ends_while_hq_lists_leaves_nothing_offered(server, monkeypatch):
    def ends(listed=server.hq.list):
        answer = listed()
        assert server.api.delete(PATH, headers=headers()).status_code == 200
        return answer

    monkeypatch.setattr(server.hq, "list", ends)
    server.tick()
    with server.store.read() as c:
        assert CM.sizes(c) == []
    # Sizes left by an ended link go at the next look.
    with server.store.transaction() as c:
        CM._put(c, CM.SIZES_KEY, {"sizes": [{"name": "large"}], "caps": {}, "at": H.now()})
    server.tick(60)
    with server.store.read() as c:
        assert CM.sizes(c) == []


def test_an_older_answer_of_hq_never_stands_and_an_odd_one_is_refused_whole(server):
    server.portal.update(has_payment_method=True, cloud_burst_eligible=True, billing_url=BILLING)
    assert server.refresh()["billing_url"] == BILLING
    with server.store.read() as c:
        assert CS.hybrid_burst_status(c, server.manager.settings) == {
            "linked": True,
            "public_url": True,
            "has_payment_method": True,
            "cloud_burst_eligible": True,
            "billing_url": BILLING,
        }
    for odd in ({"has_payment_method": "yes"}, {"billing_url": "http://app.tico.dev/"}, {"surprise": 1}):
        kept = dict(server.portal)
        server.portal.update(odd)
        assert server.refresh()["billing_url"] == BILLING
        server.portal.clear()
        server.portal.update(kept)
    for field in ("has_payment_method", "cloud_burst_eligible", "billing_url"):
        server.portal.pop(field)
    seen = server.refresh()
    assert seen["has_payment_method"] is seen["cloud_burst_eligible"] is seen["billing_url"] is None


def test_the_end_of_the_link_stops_borrowing_and_leaves_local_computers_alone(server):
    server.tick()
    r = runner(server.api, label="Office Mac")
    assign(server.api, r, "finance")
    ready(server.api, r, ["finance"])
    with server.store.transaction() as c:
        pid = pools.find(c, "early")["id"]
        pools.add(c, pid, r["runner_id"], "human:ana")
        pools.set_bot(c, "finance", pid, "human:ana")
        pools.update(c, pid, {"tico_machines_mode": "auto", "burst_enabled": 1})
    own_machine(server)
    server.tick(1)
    assert server.hq.actions() == ["create"]
    server.hq.fail["heartbeat"] = refusal("frozen", 402, BILLING)
    server.tick(61)
    assert server.shown()["hybrid"]["reason"] == "frozen"
    assert server.api.delete(PATH, headers=headers()).json() == {"company": None}
    shown = server.shown()
    assert not shown["offered"]
    assert shown["hybrid"] == {"mode": "standalone", "reason": "", "billing_url": None, "linked": False}
    server.hq.calls.clear()
    for _ in range(3):
        server.tick(60)
    assert server.hq.calls == []  # HQ is not asked again, and nothing is made or started
    with server.store.read() as c:
        assert CM.sizes(c) == [] and not hybrid_cloud.reason(c)
        assert [m["runner_id"] for m in pools.members(c, pid)] == [r["runner_id"]]
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='finance'").fetchone()[0] == r["runner_id"]
    post(server.api, "chat/finance", {"text": "Match the receipts."})
    assert claim(server.api, r, "finance")
    unlocked(server)
    # The next link asks for its own opt-in.
    server.hq.fail.clear()
    server.connect()
    server.tick(60)
    early = server.pool("early")
    assert server.shown()["offered"] and (early["tico_machines_mode"], early["burst_enabled"]) == ("off", False)


def busy_pool(server, monkeypatch):
    """Ops has work waiting on the early Pool's own busy computer, with overflow sizes on offer. The Pool's id."""
    from backend import bot_settings, compute_pool, models_preset, providers
    from backend.tests.helpers.compute_pool import heartbeat, saturate_base
    from backend.tests.helpers.model_subscriptions import on

    monkeypatch.setenv("TICO_GATEWAY_KEY", "synthetic-test-key")
    monkeypatch.setattr(compute_pool, "_BASE_WAITS", {})
    server.hq.sizes = [{"name": "large", "cpu": 8, "memory_gb": 16, "usd_per_hour": 0.4, "start_usd": 0.04}]
    server.hq.caps = {"max_running": 4, "max_cpu": 32}
    server.tick()
    api = server.api
    r = runner(api, label="Office Mac")
    on(api, "ops", "codex", providers.recommended("openai", "codex"))
    assign(api, r, "ops")
    with server.store.transaction() as c:
        c.execute("UPDATE bot_config SET repo='acme/ops' WHERE bot='ops'")
        bot_settings.write(c, "ops", models_preset.on_gateway(bot_settings.read(c, "ops")))
        pid = pools.find(c, "early")["id"]
        pools.add(c, pid, r["runner_id"], "human:ana")
        pools.set_bot(c, "ops", pid, "human:ana")
    heartbeat(api, r, runtime="pi")
    saturate_base(api, server.store, r)
    post(api, "chat/ops", {"text": "Summarize the open work."})
    return pid


def looks(server):
    for _ in range(4):
        server.tick(CM.BURST_WAIT + 1)


def switch(server, pool, **fields):
    r = server.api.patch(f"/api/v2/pools/{pool}", headers=headers(), json=fields)
    assert r.status_code == 200, r.text


def company_settings(server):
    return tuple(get(server.api, "settings/" + name)["enabled"] for name in ("burst-rehome", "burst-autoscale"))


def test_burst_overflow_waits_for_credit_while_the_pools_own_computer_works_on(server, monkeypatch):
    """Turned on for its Pool, a busy local computer's queue goes to an overflow machine; out of credit it only waits."""
    pid = busy_pool(server, monkeypatch)
    put(server.api, "settings/burst-rehome", {"enabled": True})
    put(server.api, "settings/burst-autoscale", {"enabled": True})
    looks(server)
    assert server.hq.actions() == []  # company-wide switches on, but nobody chose it for this Pool
    with server.store.transaction() as c:
        pools.update(c, pid, {"burst_enabled": 1})
        hybrid_cloud.refused(c, "frozen", 402, BILLING, CM.now())
    looks(server)
    assert server.hq.actions() == []
    with server.store.transaction() as c:
        hybrid_cloud.clear(c, "frozen")
    looks(server)
    made = [call for call in server.hq.calls if call[0] == "create"]
    assert made and CM.burst_key(made[0][1]) and made[0][4] == ADDRESS


def test_a_pools_switch_alone_borrows_a_machine_and_the_last_one_off_stops_borrowing(server, monkeypatch):
    pid = busy_pool(server, monkeypatch)
    looks(server)
    assert company_settings(server) == (False, False) and server.hq.actions() == []
    switch(server, pid, burst_enabled=True)
    assert company_settings(server) == (True, True)
    looks(server)
    assert [CM.burst_key(call[1]) is not None for call in server.hq.calls if call[0] == "create"] == [True]
    late = post(server.api, "pools", {"name": "Late"})
    switch(server, "late", burst_enabled=True)
    switch(server, "late", burst_enabled=False)
    assert not late["burst_enabled"] and company_settings(server) == (True, True)
    switch(server, pid, burst_enabled=False)
    assert company_settings(server) == (False, False)
    with server.store.read() as c:  # the paid machine goes too
        borrowed = c.execute("SELECT drain_started_at FROM cloud_machines WHERE bot GLOB '_burst:*'").fetchall()
    assert borrowed and all(row[0] is not None for row in borrowed)


def test_deleting_the_last_pool_that_bursts_stops_borrowing(server, monkeypatch):
    pid = busy_pool(server, monkeypatch)
    switch(server, pid, burst_enabled=True)
    looks(server)
    for name in ("Late", "Later"):
        post(server.api, "pools", {"name": name})
    switch(server, "late", burst_enabled=True)
    assert server.api.delete("/api/v2/pools/later", headers=headers()).status_code == 200
    with server.store.transaction() as c:  # Early stops bursting without its switch, as an opted-out Pool does
        pools.update(c, pid, {"burst_enabled": 0})
    assert company_settings(server) == (True, True)
    assert server.api.delete("/api/v2/pools/late", headers=headers()).status_code == 200
    assert company_settings(server) == (False, False)
    with server.store.read() as c:
        borrowed = c.execute("SELECT drain_started_at FROM cloud_machines WHERE bot GLOB '_burst:*'").fetchall()
    assert borrowed and all(row[0] is not None for row in borrowed)


@pytest.mark.parametrize("offered", [True, False])
def test_the_end_of_the_link_turns_the_company_settings_off(server, offered):
    if offered:
        server.tick()
    switch(server, "early", burst_enabled=True)
    assert company_settings(server) == (True, True)
    assert server.api.delete(PATH, headers=headers()).status_code == 200
    assert company_settings(server) == (False, False) and not server.pool("early")["burst_enabled"]
    with server.store.read() as c:  # and what running work reads of it
        assert not c.burst_rehome


def test_the_end_of_a_hosted_servers_link_leaves_its_pools_alone(server, monkeypatch):
    switch(server, "early", burst_enabled=True)
    monkeypatch.setenv("TICO_CELL", "1")
    with server.store.read() as c:
        assert hybrid_cloud.hosted(c, server.store.settings)
    with server.store.transaction() as c:
        CS._forget(server.store, c, "human:ana", "company_server.disconnected", CS._row(c)["key"])
    assert company_settings(server) == (True, True) and server.pool("early")["burst_enabled"]


def test_a_hosted_server_is_known_from_the_connection_alone_and_is_never_stranded(server, monkeypatch):
    with server.store.read() as c:
        assert hybrid_cloud.linked(c) and not hybrid_cloud.hosted(c)
    monkeypatch.setattr(server.store.settings, "hosted", "own")
    with server.store.read() as c:
        assert hybrid_cloud.hosted(c) and not hybrid_cloud.linked(c)
        assert not hybrid_cloud.stranded(c)  # else its offline rented machines' bots would be moved off them


def test_a_pool_left_on_while_the_company_settings_are_off_is_finished_by_its_own_switch(server):
    server.tick()
    for name in ("Late", "Later"):
        post(server.api, "pools", {"name": name})
        switch(server, name.lower(), burst_enabled=True)
    put(server.api, "settings/burst-rehome", {"enabled": False})
    # Turning one Pool off never turns the company settings back on for another.
    switch(server, "later", burst_enabled=False)
    switch(server, "late", name="Late nights")
    assert company_settings(server) == (False, False)
    switch(server, "late", burst_enabled=True)
    assert company_settings(server) == (True, True)


def test_bots_leave_a_cloud_machine_hq_will_not_start_for_the_pools_own_computer(server):
    from backend import providers
    from backend.tests.helpers.model_subscriptions import on

    server.tick()
    api = server.api
    # A Pool moves an agent only to a computer with the tools its settings resolve to, so it needs a real runtime.
    on(api, "ops", "codex", providers.recommended("openai", "codex"))
    local = runner(api, label="Office Mac")
    with server.store.transaction() as c:
        pid = pools.find(c, "early")["id"]
        pools.update(c, pid, {"tico_machines_mode": "fixed", "tico_machines_count": 1})
        CM.ensure_shared(c)
        code = CM.mint(c, CM.SHARED, "ana")
        CM.save(c, CM.SHARED, machine_id="m1", machine_size="large", state="stopped", next_try_at=server.clock[0] + 600)
    paid = post(api, "runners/enroll", {"code": code, "label": "Cloud", "platform": "linux"})
    server.hq.create(CM.SHARED, "large", code, ADDRESS)
    server.hq._machine("m1", state="stopped")
    assign(api, paid, "ops")
    with server.store.transaction() as c:
        for r in (local, paid):
            pools.add(c, pid, r["runner_id"], "human:ana")
        pools.set_bot(c, "ops", pid, "human:ana")
    installed = {"installed": True, "authenticated": "ready"}
    tools = {name: installed for name in ("fake", "pi", "codex", "claude", "claude-code")}
    for r in (local, paid):
        readiness = {
            "schema_version": 1,
            "isolated": True,
            "runtimes": tools,
            "harnesses": tools,
            "disk": {"total_bytes": 100 * 1024**3, "free_bytes": 20 * 1024**3},
            "bots": {"ops": {"ready": True, "published": True}},
        }
        beat = {"version": "test", "platform": "test", "readiness": readiness}
        post(api, "runners/heartbeat", beat, token=r["token"])
    with server.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-900), paid["runner_id"]),
        )
    post(api, "chat/ops", {"text": "Summarize the open work."})

    def where():
        server.manager.looked.clear()
        server.tick(10)
        with server.store.read() as c:
            return c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0]

    assert where() == paid["runner_id"]  # it would start again by itself
    with server.store.transaction() as c:
        hybrid_cloud.refused(c, "frozen", 402, BILLING, CM.now())
    assert where() == local["runner_id"]
