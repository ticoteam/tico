"""Wave 11C: a stalled GitHub or Tico support holds no thread the database routes share, and a plan's live turns are
counted once a read snapshot, and not at all for a reader that has no use for them."""

import threading
from contextlib import contextmanager

import anyio.to_thread
import pytest

from backend import agent_subscriptions as paid_by
from backend import github_app, inbox_plans, repositories
from backend.auth import Identity
from backend.modules.support import support
from backend.store import H
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.github_app import api as github_api  # noqa: F401 (fixture; `api` is the shared one here)
from backend.tests.helpers.github_app import auth, gh, runner_token  # noqa: F401 (gh: fixture)
from backend.tests.helpers.model_subscriptions import add, company, machine, pick
from backend.tests.helpers.onboarding import environment, signed_in  # noqa: F401 (environment: fixture)
from backend.tests.helpers.repositories import catalog, put
from backend.tests.helpers.support import file, hq  # noqa: F401 (hq: fixture)
from backend.tests.helpers.wait import wait_for

MODEL = "claude-sonnet-5-5"


# ------------------------------------------------------------------------------------------------ outbound lanes
@contextmanager
def _one_shared_thread(api):
    """The pool every ordinary route shares, down to a single thread."""

    async def resize(tokens):
        shared = anyio.to_thread.current_default_thread_limiter()
        before, shared.total_tokens = shared.total_tokens, tokens
        return before

    before = api.portal.call(resize, 1)
    try:
        yield
    finally:
        api.portal.call(resize, before)


def _stalls_on_its_lane(api, monkeypatch, lane, outside, ask, read):
    """Three `ask()` calls stall in `outside` (owner, name) on `lane` while `read()`, which only reads the database,
    answers on the one shared thread; once the service answers, so do they."""
    owner, name = outside
    release, answers, lanes = threading.Event(), [], api.app.state.outbound_lanes
    real = getattr(owner, name)

    def stall(*args, **kwargs):
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, stall)
    calls = [threading.Thread(target=lambda: answers.append(ask().status_code)) for _ in range(3)]
    with _one_shared_thread(api):
        try:
            for call in calls:
                call.start()
            wait_for(lambda: lanes[lane].borrowed_tokens == 3, f"three calls on the {lane} lane")
            assert read().status_code == 200
            assert answers == []
            assert {n: used.borrowed_tokens for n, used in lanes.items()} == {**dict.fromkeys(lanes, 0), lane: 3}
        finally:
            release.set()
            for call in calls:
                call.join(10)
    assert answers == [200] * 3
    assert all(used.borrowed_tokens == 0 for used in lanes.values())


@pytest.mark.parametrize("route", ["runners/me/repositories/token", "repositories/refresh"])
def test_a_stalled_github_leaves_the_database_routes_answering(github_api, gh, monkeypatch, route):  # noqa: F811
    api = github_api
    catalog(api, gh)
    runner_token(api, "cpo")
    put(api, "repositories/Acme/product", {"enabled": True})
    put(api, "bots/cpo/repositories", {"mode": "all"})
    outside = (github_app.GitHubApp, "mint_reachable") if route.endswith("token") else (repositories, "sync")
    who = auth("runner-test" if route.endswith("token") else "owner-test")
    _stalls_on_its_lane(
        api,
        monkeypatch,
        "github",
        outside,
        lambda: api.post("/api/v2/" + route, headers=who),
        lambda: api.get("/api/v2/repositories", headers=auth()),
    )


def test_a_stalled_support_leaves_the_database_routes_answering(environment, hq, monkeypatch):  # noqa: F811
    api = environment()
    assert file(api).status_code == 200
    _stalls_on_its_lane(
        api,
        monkeypatch,
        "support",
        (support, "_ask_hq"),
        lambda: api.post("/api/v2/support/tickets/refresh", headers=signed_in()),
        lambda: api.get("/api/v2/support/tickets", headers=signed_in()),
    )


def test_a_ticket_is_filed_answered_and_deleted_on_the_support_lane(environment, hq, monkeypatch):  # noqa: F811
    api = environment()
    ran, ask, lane = [], support._ask_hq, api.app.state.outbound_lanes["support"]

    def seen(method, path, **kwargs):
        ran.append((method, lane.borrowed_tokens))
        return ask(method, path, **kwargs)

    monkeypatch.setattr(support, "_ask_hq", seen)
    ticket = "/api/v2/support/tickets/" + file(api).json()["id"]
    assert api.post(ticket + "/messages", json={"message": "Still stuck"}, headers=signed_in()).status_code == 200
    assert api.delete(ticket, headers=signed_in()).status_code == 200
    assert {method for method, _ in ran} >= {"POST", "DELETE"} and {used for _, used in ran} == {1}


# ------------------------------------------------------------------------------------------------ live turns
def _turn(c, aid, sid):
    c.execute(
        "INSERT INTO attempts(id,bot_id,lane,state,lease_until,created_at) VALUES(?,'ops',?,'running',?,?)",
        (aid, aid, H.shift(H.now(), seconds=300), H.now()),
    )
    c.execute(
        "INSERT INTO attempt_subscriptions(attempt_id,runtime,subscription_id,revision,delivery) "
        "VALUES(?,'claude',?,1,'claim')",
        (aid, sid),
    )


def _counter(c):
    """counts(read): what `read()` gives, and how many times it counted turns in SQL. One trace for the connection's
    whole use: setting one clears its read cache (backend/store.py)."""
    ran = []
    c.set_trace_callback(ran.append)

    def counts(read):
        ran.clear()
        return read(), sum("FROM attempts a INDEXED BY attempts_live_lease" in sql for sql in ran)

    return counts


@pytest.fixture
def plan(api):
    """Ana's one plan, picked by ops and full: one turn runs on it and it takes one."""
    setup(api)
    company(api)
    sid = add(api)["id"]
    pick(api, "ops", "claude", sid)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET max_live_turns=1 WHERE id=?", (sid,))
        _turn(c, "turn-1", sid)
    return sid


def test_a_read_snapshot_counts_a_plans_turns_once_and_its_holds_every_time(api, plan):
    store = api.app.state.store
    with store.read() as c:
        counts = _counter(c)

        def turns(*ids, **kwargs):
            return counts(lambda: paid_by.live_turns(c, list(ids), **kwargs))

        assert turns(plan) == turns(plan) == ({plan: 1}, 1)  # no snapshot is open: nothing is kept
        c.execute("BEGIN")
        assert turns(plan) == ({plan: 1}, 1)
        assert turns(plan) == ({plan: 1}, 0)
        assert paid_by.hold_live_turn(store, plan, "rewrite-1", runner_id="r1", ttl=60)
        try:
            assert turns(plan) == ({plan: 2}, 0)
        finally:
            assert paid_by.release_live_turn(store.token, "rewrite-1")
        assert turns(plan) == ({plan: 1}, 0)
        assert turns(plan, exclude="turn-1") == ({}, 1)
        assert turns(plan) == ({plan: 1}, 0)  # the count without a turn is not the one kept
        assert turns(plan, "idle-plan") == ({plan: 1}, 1)
        assert turns("idle-plan") == ({}, 0)  # none is an answer too
        c.commit()


def test_a_connection_that_writes_counts_again(api, plan):
    with api.app.state.store.transaction() as c:
        counts = _counter(c)
        assert counts(lambda: paid_by.live_turns(c, [plan])) == ({plan: 1}, 1)
        _turn(c, "turn-2", plan)
        for _ in range(2):
            assert counts(lambda: paid_by.live_turns(c, [plan])) == ({plan: 2}, 1)


def test_a_reader_with_no_use_for_the_turns_does_not_count_them(api, plan):
    box = machine(api, bot="cpo")  # ops is in its turn
    ana = Identity("human:ana", "owner", email="ana@acme.example")
    with api.app.state.store.read() as c:
        counts = _counter(c)
        assert counts(lambda: inbox_plans.connected_runtimes(c, ana)) == (frozenset({"claude"}), 0)
        assert counts(lambda: inbox_plans.has_plan(c, ana, runtime="claude")) == (True, 0)
        row = c.execute("SELECT * FROM runners_with_state WHERE id=?", (box["runner_id"],)).fetchone()
        config = {"runtime": "claude", "model": MODEL}
        for pay in (
            lambda **kw: paid_by.resolve(c, "ops", "claude", MODEL, **kw),
            lambda **kw: paid_by.for_runner(c, row, "ops", config, **kw),
        ):
            payment, counted = counts(lambda pay=pay: pay(enforce_live_limit=False))
            assert (payment.subscription["id"], counted) == (plan, 0)
            waits, counted = counts(lambda pay=pay: pay())
            assert (waits.subscription, waits.full, counted) == (None, True, 1)
