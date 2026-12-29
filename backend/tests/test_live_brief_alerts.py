"""The live brief's alerts (live_routes.fleet_alerts): the same lines the whole fleet snapshot's bots give
(live_routes.alerts of views.fleet_snapshot), for a reader of every bot and for one who may only send some of them requests,
read without the snapshot's tasks or Needs you."""

from backend import live_routes as B
from backend import views
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import as_member, get, post, restrict

ANA = Identity("human:ana", "human", email="ana@acme.example")
BEN = Identity("human:ben", "human", email="ben@acme.example")


def _fleet(api):
    as_member(api, "ben@acme.example")
    for n, owner in enumerate(("ops", "ops", "cpo", "doc-updater", "product-design")):
        post(api, "tasks", {"title": f"Work {n} for {owner}", "body": f"Do part {n}", "owner": owner})
    with api.app.state.store.transaction() as c:
        # A private task ben may not read: its queued job is not counted in his alerts.
        H.task_create(c, "human:ana", "Private work", "Hidden", "bot:doc-updater", private=True, lint=False)
        for bot, state in (("ops", "crashed"), ("cpo", "limited")):
            c.execute(
                "INSERT INTO bot_status(bot,state,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(bot) DO UPDATE SET state=excluded.state",
                (bot, state, H.now()),
            )
        c.execute("UPDATE bots SET state='quarantined' WHERE id='finance'")
        restrict(c, "finance", people=["ana"])  # ben may only send it requests, or not see it at all


def _both(api, who):
    with api.app.state.store.read_transaction() as c:
        whole = B.alerts(views.fleet_snapshot(c, api.app.state.auth, who, lambda row, **k: row))
        alone = B.fleet_alerts(c, api.app.state.auth, who)
    return whole, alone


def test_fleet_alerts_are_the_fleet_snapshots_alerts(api):
    _fleet(api)
    for who in (ANA, BEN):
        whole, alone = _both(api, who)
        assert alone == whole, who.actor
    whole, _ = _both(api, ANA)
    assert any(line.startswith("ops is crashed with 2 tasks queued") for line in whole)
    assert any("is rate limited" in line for line in whole)
    assert any("is offline with" in line for line in whole)


def test_the_live_brief_reads_no_fleet_snapshot(api, monkeypatch):
    _fleet(api)

    def whole(*_args, **_kw):
        raise AssertionError("the live brief reads the alerts alone, not the whole fleet snapshot")

    monkeypatch.setattr(views, "fleet_snapshot", whole)
    brief = get(api, "live/brief")
    with api.app.state.store.read_transaction() as c:
        assert brief["alerts"] == B.fleet_alerts(c, api.app.state.auth, ANA)
    assert brief["alerts"]
