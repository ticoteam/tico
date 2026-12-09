"""Reliable automation failure watchdog (backend/maintenance_health.py + backend/health_monitor.py)
and SEO/GEO auth proxy services (backend/tool_services.py).
"""

import json

from backend import bot_tools, health, health_monitor as HM, holds, hosted_updates, invariants
from backend import maintenance as M, maintenance_health as MH, replication, tool_services as TS
from backend.maintenance_steps import check_health
from backend.store import H
from backend.tests.helpers.goal_manager import BASE
from backend.tests.helpers.onboarding import draft, environment, machine, signed_in  # noqa: F401


def _quiet_other_readers(monkeypatch):
    monkeypatch.setattr(health, "view", lambda c, *a, **k: {"checks": []})
    monkeypatch.setattr(invariants, "CHECKS", [])
    monkeypatch.setattr(hosted_updates, "notice", lambda *a, **k: {})
    monkeypatch.setattr(replication, "status", lambda *a, **k: {})


def _setup_install(environment):
    api = environment(seed={}, cards=BASE)
    machine(api, label="Acme Mac")
    draft(api)
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    return api


def _run_health_step(api, monkeypatch):
    store = api.app.state.store
    monkeypatch.setattr(HM, "engine", lambda _store: None)
    ctx = check_health.context(api.app.state.auth, store.settings, store)
    with store.transaction() as c:
        ctx["run_id"] = M._insert(c, "run_now:" + H.new_id(), "run_now", "check_health", H.now())
    try:
        with store.read() as c:
            return check_health.run(c, ctx)
    finally:
        with store.transaction() as c:
            c.execute("UPDATE maintenance_runs SET finished_at=? WHERE id=?", (H.now(), ctx["run_id"]))


def _insert_automation(
    c,
    aid="auto_watch_1",
    *,
    name="Daily site health",
    owner_id="bot:seo",
    enabled=1,
    version=1,
    updated_at="2026-12-09T00:00:00Z",
    deleted_at=None,
):
    c.execute(
        "INSERT INTO automations(id, name, owner_id, trigger_type, enabled, builtin, flow, version, "
        "created_at, created_by_id, updated_at, deleted_at) "
        "VALUES(?, ?, ?, 'schedule', ?, 0, '{}', ?, ?, ?, ?, ?)",
        (aid, name, owner_id, enabled, version, updated_at, owner_id, updated_at, deleted_at),
    )


def _insert_run(
    c,
    rid,
    *,
    aid="auto_watch_1",
    version=1,
    started_at="2026-12-09T01:00:00Z",
    status="failed",
    saved_state=None,
):
    c.execute(
        "INSERT INTO automation_runs(id, automation_id, version, trigger_ref, started_at, finished_at, "
        "status, cost, saved_state) VALUES(?, ?, ?, '', ?, ?, ?, 0, ?)",
        (rid, aid, version, started_at, started_at, status, saved_state),
    )


def test_automation_failing_requires_two_consecutive_failures_and_sanitizes_detail(environment):
    api = environment(seed={}, cards=BASE)
    with api.app.state.store.transaction() as c:
        _insert_automation(c)
        # Single failure stays quiet (blip protection)
        _insert_run(
            c,
            "run_1",
            started_at="2026-12-09T01:00:00Z",
            status="failed",
            saved_state=json.dumps({"steps": [{"id": "fetch_site", "status": "failed", "error": "SECRET_TOKEN_XYZ"}]}),
        )
        assert MH._automation_checks(c) == []

        # An `only_if` skipped run between failures does not break the failure streak
        _insert_run(c, "run_skip", started_at="2026-12-09T02:00:00Z", status="skipped")
        _insert_run(
            c,
            "run_2",
            started_at="2026-12-09T03:00:00Z",
            status="failed",
            saved_state=json.dumps({"steps": [{"id": "fetch_site", "status": "failed", "error": "SECRET_TOKEN_XYZ"}]}),
        )
        found = MH._automation_checks(c)
        assert len(found) == 1
        item = found[0]
        assert item["check_id"] == "automation_failing"
        assert item["key"] == "automation_failing:auto_watch_1"
        assert item["kind"] == MH.SETUP
        assert item["severity"] == MH.WARN
        assert "at step fetch_site" in item["detail"]
        assert "SECRET_TOKEN_XYZ" not in item["detail"]
        assert "SECRET_TOKEN_XYZ" not in item["title"]


def test_automation_failing_clears_on_ok_version_bump_disable_or_runaway_hold(environment):
    api = environment(seed={}, cards=BASE)
    with api.app.state.store.transaction() as c:
        _insert_automation(c, aid="a_ok")
        _insert_run(c, "r1", aid="a_ok", started_at="2026-12-09T01:00:00Z", status="failed")
        _insert_run(c, "r2", aid="a_ok", started_at="2026-12-09T02:00:00Z", status="failed")
        assert len(MH._automation_checks(c)) == 1

        # One ok run clears it immediately
        _insert_run(c, "r3", aid="a_ok", started_at="2026-12-09T03:00:00Z", status="ok")
        assert MH._automation_checks(c) == []

        # Version bump (user edited the automation) clears prior version's failures immediately
        _insert_automation(c, aid="a_edit", version=1, updated_at="2026-12-09T00:00:00Z")
        _insert_run(c, "e1", aid="a_edit", version=1, started_at="2026-12-09T01:00:00Z", status="failed")
        _insert_run(c, "e2", aid="a_edit", version=1, started_at="2026-12-09T02:00:00Z", status="failed")
        assert [f["key"] for f in MH._automation_checks(c)] == ["automation_failing:a_edit"]
        c.execute("UPDATE automations SET version=2, updated_at='2026-12-09T03:00:00Z' WHERE id='a_edit'")
        assert MH._automation_checks(c) == []

        # Disabled automation is ignored
        _insert_automation(c, aid="a_off", enabled=0)
        _insert_run(c, "o1", aid="a_off", started_at="2026-12-09T01:00:00Z", status="failed")
        _insert_run(c, "o2", aid="a_off", started_at="2026-12-09T02:00:00Z", status="failed")
        assert MH._automation_checks(c) == []

        # Runaway-held automation is skipped (run guard already alerts)
        _insert_automation(c, aid="a_hold")
        _insert_run(c, "h1", aid="a_hold", started_at="2026-12-09T01:00:00Z", status="failed")
        _insert_run(c, "h2", aid="a_hold", started_at="2026-12-09T02:00:00Z", status="failed")
        holds.put(c, "runaway", "automation", "a_hold", actor="tico", reason="loop")
        assert MH._automation_checks(c) == []


def test_automation_failing_resting_honors_company_and_bot_pause(environment):
    api = environment(seed={}, cards=BASE)
    now = H.now()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO bots(id, slug, display_name, state, created_at) "
            "VALUES('seo', 'seo', 'SEO', 'active', ?)",
            (now,),
        )
        _insert_automation(c, aid="a_rest", owner_id="bot:seo")
        item = {"check_id": "automation_failing", "key": "automation_failing:a_rest"}
        assert HM.resting(c, item, now) is False

        # Pausing the owner bot puts the finding to rest
        c.execute("UPDATE bots SET state='paused' WHERE id='seo'")
        assert HM.resting(c, item, now) is True
        c.execute("UPDATE bots SET state='active' WHERE id='seo'")
        assert HM.resting(c, item, now) is False

        # Pausing the company puts the finding to rest (PAUSE_SENSITIVE)
        holds.put(c, "paused", "company", "company", actor="human:chris", reason="paused")
        assert HM.resting(c, item, now) is True


def test_automation_failing_end_to_end_noisy_two_pass_and_auto_clear(environment, monkeypatch):
    _quiet_other_readers(monkeypatch)
    api = _setup_install(environment)
    with api.app.state.store.transaction() as c:
        _insert_automation(c, aid="a_e2e", owner_id="human:chris", name="Morning site check")
        _insert_run(c, "e2e_1", aid="a_e2e", started_at="2026-12-09T01:00:00Z", status="failed")
        _insert_run(c, "e2e_2", aid="a_e2e", started_at="2026-12-09T02:00:00Z", status="failed")

    # Pass 1: noisy check stays pending, 0 tasks opened
    _run_health_step(api, monkeypatch)
    sig = MH.signature("automation_failing")
    with api.app.state.store.read() as c:
        assert check_health.task_of(c, sig) is None

    # Pass 2: opens 1 Agent Ops Health task
    _run_health_step(api, monkeypatch)
    with api.app.state.store.read() as c:
        task_id = check_health.task_of(c, sig)
        assert task_id is not None
        status = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()["status"]
        assert status == "open"

    # Recovery: 1 ok run auto-closes the Health task
    with api.app.state.store.transaction() as c:
        _insert_run(c, "e2e_3", aid="a_e2e", started_at="2026-12-09T03:00:00Z", status="ok")
    _run_health_step(api, monkeypatch)
    with api.app.state.store.read() as c:
        status = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()["status"]
        assert status == "closed"


def test_seo_auth_proxy_services_registered():
    gsc = TS.SERVICES["google-search-console"]
    assert gsc["base_url"] == "https://searchconsole.googleapis.com"
    assert gsc["check_path"] == "/webmasters/v3/sites"
    assert gsc["auth_scheme"] == "bearer"

    bing = TS.SERVICES["bing-webmaster"]
    assert bing["base_url"] == "https://ssl.bing.com/webmaster/api.svc/json"
    assert bing["check_path"] == ""
    assert bing["auth_scheme"] == "query:apikey"

    peec = TS.SERVICES["peec"]
    assert peec["base_url"] == "https://api.peec.ai"
    assert peec["check_path"] == ""
    assert peec["auth_scheme"] == "bearer"

    assert TS.match(name="gsc") == "google-search-console"
    assert TS.match(env="BING_WEBMASTER_API_KEY") == "bing-webmaster"
    assert TS.match(name="peec ai") == "peec"
    assert TS.service_for_host("searchconsole.googleapis.com") == "google"
    assert TS.service_for_host("generativelanguage.googleapis.com") == "gemini"
    assert TS.service_for_host("ssl.bing.com") == "bing-webmaster"
    assert TS.service_for_host("api.peec.ai") == "peec"
    assert bot_tools.SERVICE_NAMES["google-search-console"] == "Google Search Console"
    assert bot_tools.SERVICE_NAMES["bing-webmaster"] == "Bing Webmaster Tools"
    assert bot_tools.SERVICE_NAMES["peec"] == "Peec AI"
