"""Who may act on and read the Growth channel (backend/modules/growth/growth_brief.py, task #288): only the owner bot
links its KPI, the channel read lists only the tests its reader may see, and a crossing's event carries ids only. Acme, a
home-cleaning company, runs SEO with its SEO bot (`ops` here) as owner. Each test names the spec criterion it checks."""

from datetime import date, timedelta

from backend.modules.growth import growth_brief as B
from backend import hubdb as H
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.company import bot
from backend.tests.helpers.growth_sizes import seo


def patch(api, path, body, token="ana-test", expected=200):
    r = api.patch("/api/v2/" + path, json=body, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def log(api, kpi, value, ago=1):
    """A reading for the day `ago` days back: a weekly KPI read today stays fresh, whatever the day the suite runs."""
    day = (date.today() - timedelta(days=ago)).isoformat()
    post(api, f"kpis/{kpi['id']}/readings", {"value": value, "period_end": f"{day}T00:00:00Z"})


def test_ac5_the_owner_bot_links_its_kpi_and_another_bot_is_refused(api):
    ops, finance = bot(api, "ops"), bot(api, "finance")
    post(api, "growth/channels", {"slug": "seo", "name": "SEO", "owner_ref": "ops"})
    kpi = post(api, "kpis", {"name": "Organic clicks"})["kpi"]
    assert patch(api, "growth/channels/seo", {"input_kpi_id": kpi["id"]}, token=ops)["input_kpi_id"] == kpi["id"]
    refused = patch(api, "growth/channels/seo", {"input_kpi_id": None}, token=finance, expected=403)
    assert "owner" in str(refused).lower()


def test_ac8_tests_the_reader_may_see_with_stage_start_and_result(api):
    seo(api)
    with api.app.state.store.transaction() as c:
        running = H.task_create(
            c,
            "human:ana",
            "Comparison pages",
            "",
            "human:ana",
            labels=["channel:seo", "growth:running"],
            deduplicate=False,
            lint=False,
        )
        hidden = H.task_create(
            c,
            "human:ben",
            "Secret test",
            "",
            "human:ben",
            private=True,
            labels=["channel:seo", "growth:running"],
            deduplicate=False,
            lint=False,
        )
    tests = get(api, "growth/channels/seo", token="cara-test")["tests"]
    titles = [t["title"] for t in tests["open"]]
    assert "Comparison pages" in titles and "Secret test" not in titles
    first = next(t for t in tests["open"] if t["title"] == "Comparison pages")
    assert first["stage"] == "testing" and first["started"]
    assert running and hidden


def test_ac15_a_crossing_emits_the_event_once_with_ids_only(api, monkeypatch):
    bot(api, "ops")
    kpi = seo(api)
    heard = []
    real = H.hook

    def hook(conn, type, subject, data, actor, revision=None):
        if type == B.EVENT:
            heard.append(data())
        return real(conn, type, subject, data, actor, revision)

    monkeypatch.setattr(H, "hook", hook)
    log(api, kpi, 10500, 9)
    log(api, kpi, 8100, 4)
    assert len(heard) == 1 and heard[0]["kind"] == "kpi" and heard[0]["kpi_id"] == kpi["id"]
    assert set(heard[0]) == {"channel_id", "kind", "kpi_id", "source_id", "crossing_id"}
