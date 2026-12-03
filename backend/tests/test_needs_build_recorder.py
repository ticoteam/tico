"""Each Needs you build is in the flight recorder, kept with its events (LONG_DAYS), so "at most one build over 200
statements per app open, none over 650" can be read over 7 days (task #6168, sent back from Validate: slow samples
cover about an hour). A list served from a kept build records nothing: it built nothing.
"""

import json
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from backend import flight, needs_share
from backend.app import create_app
from backend.auth import Identity
from backend.config import Settings
from backend.store import H
from backend.tests.helpers import engine as X


@pytest.fixture(autouse=True)
def _fresh():
    needs_share.clear()
    yield
    needs_share.clear()


@pytest.fixture
def recorded(tmp_path):
    """A server with its flight recorder on (the test `api` runs without one): Ana owns it, QA is a bot."""
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "hub-access.yaml").write_text(yaml.safe_dump({"owner": "ana@acme.example"}))
    app = create_app(
        Settings(
            db_path=tmp_path / "hub.db",
            registry_dir=registry,
            flight_recorder=True,
            test_identities={
                "ana-test": Identity("human:ana", "owner", "ana@acme.example"),
                "qa-test": Identity("bot:qa", "bot", agent="hermes"),
            },
        )
    )
    with TestClient(app) as client:
        with app.state.store.transaction() as c:
            H.sync_registry(
                c, {"qa": {"name": "QA", "status": "active"}}, {"people": [{"id": "ana", "email": "ana@acme.example"}]}
            )
            c.execute(
                "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES('qa','hermes','x',?,'human:ana')",
                (H.now(),),
            )

        def get(path, token="ana-test"):
            response = client.get("/api/v2/" + path, headers={"Authorization": "Bearer " + token})
            assert response.status_code == 200, response.text
            return response.json()

        yield app, get


def _builds(app):
    rec = app.state.flight
    rec.drain()
    with flight.tables(app.state.store, write=True) as c:
        flight.write(c, rec.take(int(time.time()) // 60 * 60 + 60))
        rows = c.execute("SELECT detail FROM flight_events WHERE kind='needs_build' ORDER BY id").fetchall()
    return [json.loads(r[0]) for r in rows]


def test_a_build_is_recorded_with_its_person_route_and_statements_and_a_kept_list_is_not(recorded):
    app, get = recorded
    with app.state.store.transaction() as c:
        made = H.task_create(c, "bot:qa", "Payroll run", "x", "bot:qa", lint=False)
        X.ok_ask(c, made["id"], "bot:qa", "human:ana", "OK Payroll run")
    assert len(get("needs-you")["items"]) == 1
    get("needs-you")  # no write in between: the kept list, no build
    [built] = _builds(app)
    assert built["person"] == "human:ana"
    assert built["route"] == "GET /api/v2/needs-you"
    assert built["statements"] > 0 and built["ms"] >= 0


def _event(at, person, statements, route="GET /api/v2/needs-you"):
    return at, {"person": person, "route": route, "statements": statements, "ms": 50.0}


def _seed(app, events):
    with flight.tables(app.state.store, write=True) as c:
        for at, detail in events:
            flight._event(c, "needs_build", detail, now=at)


def test_the_needs_section_counts_builds_by_person_and_app_open(recorded):
    """An app open is one person's builds within OPEN_SECONDS of its first. Ana opens twice: once with two heavy builds
    (over 200 statements), once with one; Ben once with a build over 650. A build before the window is not counted."""
    app, _ = recorded
    now = int(time.time())
    t = now - 3600
    _seed(
        app,
        [
            _event(t, "human:ana", 300),
            _event(t + 2, "human:ana", 250, route="GET /api/v2/events"),
            _event(t + 4, "human:ana", 120),
            _event(t + 600, "human:ana", 210),
            _event(t + 5, "human:ben", 700),
            _event(now - 8 * 86400, "human:ana", 900),
        ],
    )
    with app.state.store.read() as c:
        needs = flight.view(c, minutes=7 * 1440, sections=("needs",), now=now)["needs"]
    assert needs["builds"] == 5 and needs["opens"] == 3
    assert needs["over_200"] == 4 and needs["over_650"] == 1
    assert needs["opens_with_more_than_one_over_200"] == 1
    assert needs["max_statements"] == 700
    by = {p["person"]: p for p in needs["people"]}
    assert by["human:ana"]["builds"] == 4 and by["human:ana"]["opens"] == 2
    assert by["human:ana"]["most_over_200_in_one_open"] == 2
    assert by["human:ben"]["over_650"] == 1


def test_a_bot_reads_the_needs_section_without_who_was_waiting(recorded):
    app, get = recorded
    _seed(app, [_event(int(time.time()) - 60, "human:ana", 300)])
    seen = get("system/metrics?section=needs&minutes=60", token="qa-test")["needs"]
    assert seen["builds"] == 1
    assert [p["person"] for p in seen["people"]] == ["person 1"]
    owner = get("system/metrics?section=needs&minutes=60")["needs"]
    assert [p["person"] for p in owner["people"]] == ["human:ana"]
