"""Each person's request to the routes that read Needs you (needs-you, the live stream, the company floor, places) is
in the flight recorder: when it arrived, its whole statements and time, and whether it built the list or was served a
kept one. Kept SHORT_DAYS, so the spec's "each app open (one person's requests within 10 s) has at most one such request
over 200 statements, none over 650" reads over 7 days (task #6168, sent back from Validate: slow samples cover about an
hour). A window where the recorder dropped anything says it is incomplete; a bot reads no one's name.
"""

import collections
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


def _taken(app):
    rec = app.state.flight
    rec.drain()
    with flight.tables(app.state.store, write=True) as c:
        flight.write(c, rec.take(int(time.time()) // 60 * 60 + 60))
        rows = c.execute("SELECT created_at, kind, detail FROM flight_events WHERE kind LIKE 'needs_%' ORDER BY id")
        return [(r[0], r[1], json.loads(r[2])) for r in rows.fetchall()]


def _ask(app):
    with app.state.store.transaction() as c:
        made = H.task_create(c, "bot:qa", "Payroll run", "x", "bot:qa", lint=False)
        X.ok_ask(c, made["id"], "bot:qa", "human:ana", "OK Payroll run")


def test_each_request_is_recorded_whole_with_its_arrival_and_whether_it_built(recorded):
    app, get = recorded
    _ask(app)
    before = int(time.time())
    assert len(get("needs-you")["items"]) == 1
    get("needs-you")  # no write in between: served the kept list, built nothing, still recorded
    get("company/floor")
    rows = [d for _, kind, d in _taken(app) if kind == "needs_request"]
    assert [r["route"] for r in rows] == ["GET /api/v2/needs-you", "GET /api/v2/needs-you", "GET /api/v2/company/floor"]
    assert {r["person"] for r in rows} == {flight.pseudonym("human:ana")}  # one person, never their id
    assert flight.pseudonym("human:ana") != flight.pseudonym("human:ben")
    assert all(before - 1 <= r["arrived"] <= time.time() for r in rows)
    first, kept, _ = rows
    assert first["build_ms"] is not None and kept["build_ms"] is None
    # The request's own statements, not only its build's: the kept answer still read its caller's own rows.
    assert kept["statements"] > 0 and first["statements"] > kept["statements"]


def test_a_bot_and_a_runners_requests_and_other_routes_are_not_recorded(recorded):
    app, get = recorded
    get("health")
    get("system/metrics?section=needs", token="qa-test")
    assert not [1 for _, kind, _ in _taken(app) if kind == "needs_request"]


def _request(arrived, person, statements, route="GET /api/v2/needs-you", built=True, ms=50.0):
    return {
        "arrived": arrived,
        "person": person,
        "route": route,
        "statements": statements,
        "ms": ms,
        "build_ms": 40.0 if built else None,
    }


def _seed(app, requests, kind="needs_request", at=None):
    with flight.tables(app.state.store, write=True) as c:
        for r in requests:
            flight._event(c, kind, r, now=at or r["arrived"])


def _needs(app, now, minutes=7 * 1440, written=True):
    """The window's needs section, read at `now`. Written: the window ends two minutes back, at the newest minute the
    recorder has written by then."""
    until = now // 60 * 60 - 60 if written else now
    with app.state.store.read() as c:
        return flight.view(c, since=until - minutes * 60, until=until, sections=("needs",), now=now)["needs"]


def test_an_app_open_is_one_persons_requests_by_arrival_and_each_is_counted_whole(recorded):
    """Ana's first open: three requests arrive within 10 s (one ends a minute later, as a live stream does); two are
    over 200 statements though one built nothing (a kept list, read heavy for its caller): over the bar. Her second open
    has one over 200: within it. Ben's only request is over 650. A request before the window is not read."""
    app, _ = recorded
    now = int(time.time())
    t = now - 3600
    _seed(
        app,
        [
            _request(t, "human:ana", 300),
            _request(t + 9, "human:ana", 250, route="GET /api/v2/events", built=False, ms=60000.0),
            _request(t + 4, "human:ana", 120, route="GET /api/v2/company/floor"),
            _request(t + 600, "human:ana", 210),
            _request(t + 5, "human:ben", 700),
            _request(now - 8 * 86400, "human:ana", 900),
        ],
    )
    needs = _needs(app, now)
    assert needs["requests"] == 5 and needs["builds"] == 4 and needs["opens"] == 3
    assert needs["over_200"] == 4 and needs["over_650"] == 1 and needs["max_statements"] == 700
    assert needs["opens_over_the_bar"] == 2  # Ana's first (two over 200) and Ben's (one over 650)
    assert needs["complete"] is True and needs["dropped"] == 0
    by = {p["person"]: p for p in needs["people"]}
    assert by["human:ana"]["opens"] == 2 and by["human:ana"]["most_over_200_in_one_open"] == 2
    assert by["human:ana"]["opens_over_the_bar"] == 1 and by["human:ben"]["opens_over_the_bar"] == 1
    assert needs["needs_you_p95_ms"] == 50.0  # the needs-you route's own requests


def _needs_cost(n=5, built=None):
    return [1.0, 0.0, n, {}, {"needs_build": built} if built is not None else {}]


def test_requests_past_the_minutes_allowance_are_counted_in_their_arrival_minute(recorded, monkeypatch):
    """A recorder of its own, so no minute's flush falls between the requests. The second request is past the
    allowance: counted as dropped in the minute it arrived, not the minute it ended, and the window says incomplete."""
    app, _ = recorded
    monkeypatch.setattr(flight, "NEEDS_PER_MINUTE", 1)
    rec = flight.Recorder()
    rec.request("GET /api/v2/needs-you", "human", 200, 20.0, actor="human:ana", cost=_needs_cost(built=10.0))
    before = time.time() - 150
    rec.request("GET /api/v2/events", "human", 200, 150_000.0, actor="human:ana", cost=_needs_cost())
    after = time.time() - 150
    taken = rec.take(int(time.time()) // 60 * 60)
    dropped = [(at, d["n"]) for at, kind, d in taken["events"] if kind == "needs_dropped"]
    # The live stream arrived 150 s before it ended: its minute, not the flush's.
    assert len(dropped) == 1 and dropped[0][1] == 1
    assert dropped[0][0] in {int(before) // 60 * 60, int(after) // 60 * 60}
    with flight.tables(app.state.store, write=True) as c:
        flight.write(c, taken)
    read_at = int(time.time()) + 180
    needs = _needs(app, read_at, minutes=10)
    # The recording app's own start (written by its thread, maybe not yet) leaves its minute unverified too.
    until = read_at // 60 * 60 - 60
    with flight.tables(app.state.store) as c:
        starts = {
            max(until - 600, (at - 60) // 60 * 60)
            for (at,) in c.execute(
                "SELECT created_at FROM flight_events WHERE kind='start' AND created_at<?", (until + 60,)
            )
            if (at - 60) // 60 * 60 < until
        }
    assert needs["complete"] is False and needs["dropped"] == 1
    assert set(needs["unverified_minutes"]) - starts == {dropped[0][0]}


def test_a_full_buffer_counts_the_request_record_it_loses(monkeypatch):
    monkeypatch.setattr(flight, "BUFFER", 1)
    rec = flight.Recorder()
    rec.samples = collections.deque(maxlen=1)
    rec.request("GET /api/v2/needs-you", "human", 200, 20.0, actor="human:ana", cost=_needs_cost())
    assert rec.dropped == 1  # the request's own sample went to make room for its Needs you record


def test_a_minute_the_recorder_could_not_write_leaves_the_window_incomplete(recorded):
    app, _ = recorded
    now = int(time.time())
    lost = now // 60 * 60 - 300
    with flight.tables(app.state.store, write=True) as c:
        flight._event(c, "recorder_gap", {"minutes": [lost, lost - 86400 * 30], "count": 2}, now=now - 60)
    needs = _needs(app, now, minutes=60)
    assert needs["complete"] is False and needs["unverified_minutes"] == [lost]


def test_all_sections_leave_the_needs_count_out_until_asked(recorded):
    _, get = recorded
    assert "needs" not in get("system/metrics?minutes=60")
    assert "needs" in get("system/metrics?section=needs&minutes=60")


def test_a_minute_the_recorder_dropped_samples_in_leaves_the_window_incomplete(recorded):
    app, _ = recorded
    now = int(time.time())
    minute = now // 60 * 60 - 600
    with flight.tables(app.state.store, write=True) as c:
        c.execute("INSERT INTO flight_process(created_at, dropped) VALUES(?, ?)", (minute, 7))
    needs = _needs(app, now, minutes=60)
    assert needs["complete"] is False and needs["dropped"] == 7 and needs["unverified_minutes"] == [minute]


def test_a_bot_reads_no_ones_name_in_any_section(recorded):
    app, get = recorded
    _ask(app)
    get("needs-you")
    _taken(app)
    with flight.tables(app.state.store, write=True) as c:
        flight._event(c, "catch_up_unchecked", {"reader": "human:ana", "roots": 1})
    for section in ("all", "events", "needs"):
        seen = get(f"system/metrics?section={section}&minutes=60", token="qa-test")
        if section == "all":
            seen = {**seen, **get("system/metrics?section=events,needs&minutes=60", token="qa-test")}
        assert "human:ana" not in json.dumps(seen), section
    assert [
        p["person"] for p in get("system/metrics?section=needs&minutes=60", token="qa-test")["needs"]["people"]
    ] == ["person 1"]
    owner = get("system/metrics?section=needs&minutes=60")
    assert [p["person"] for p in owner["needs"]["people"]] == [flight.pseudonym("human:ana")]
    # The request rows are read by `needs`; they never crowd the recent events out.
    recent = get("system/metrics?section=events&minutes=60")["events"]["recent"]
    assert recent and all(e["kind"] != "needs_request" for e in recent)


def test_a_window_is_unverified_where_the_recorder_may_have_lost_or_not_yet_written_minutes(recorded):
    """Losses are kept at the start of their minute, so a window starting mid-minute still sees them. A restart may
    have lost the minute before it, a gap may name fewer minutes than it lost, and the newest two minutes are not
    written yet: each leaves the window incomplete."""
    app, _ = recorded
    now = int(time.time())
    minute = now // 60 * 60 - 1200
    with flight.tables(app.state.store, write=True) as c:
        c.execute("INSERT INTO flight_process(created_at, dropped) VALUES(?, ?)", (minute, 3))
    with app.state.store.read() as c:
        mid = flight.view(c, since=minute + 30, until=minute + 90, sections=("needs",), now=now)["needs"]
    assert mid["complete"] is False and mid["dropped"] == 3 and mid["unverified_minutes"] == [minute]

    with flight.tables(app.state.store, write=True) as c:
        flight._event(c, "start", {}, now=minute + 600)
    with app.state.store.read() as c:
        started = flight.view(c, since=minute + 300, until=minute + 900, sections=("needs",), now=now)["needs"]
    assert started["complete"] is False and started["dropped"] == 0 and started["unverified_minutes"] == [minute + 540]
    with app.state.store.read() as c:  # the restart right after a window may have lost the window's last minute
        before = flight.view(c, since=minute + 480, until=minute + 600, sections=("needs",), now=now)["needs"]
    assert before["complete"] is False and before["unverified_minutes"] == [minute + 540]

    with flight.tables(app.state.store, write=True) as c:
        flight._event(c, "recorder_gap", {"minutes": [minute - 86400], "count": 40}, now=minute + 960)
    with app.state.store.read() as c:
        gap = flight.view(c, since=minute + 900, until=minute + 1020, sections=("needs",), now=now)["needs"]
    assert gap["complete"] is False and gap["unlisted_losses"] == 39

    fresh = _needs(app, now, minutes=5, written=False)
    newest = [m for m in (now // 60 * 60 - 60, now // 60 * 60) if m < now]  # the window ends at now, excluded
    assert fresh["complete"] is False and fresh["unverified_minutes"][-len(newest) :] == newest
