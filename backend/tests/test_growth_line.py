"""The Growth line (backend/modules/growth/growth_line.py, task #414) keeps to its reader: only the bot that owns a channel
links it to an input KPI, and a KPI the reader may not see is not linked on their line. Acme, a home-cleaning company,
has four channels and Unknown, three sources, a CAC guardrail on Search Ads and an input KPI that Search Ads moves."""

from backend.modules.growth import growth_sync as GS
from backend.tests.helpers.api import get, headers, post, put
from backend.tests.helpers.company import bot

M = GS._month(GS._index(GS.this_month()) - 1)  # last month: inside a synced source's window
OLD = "2026-01-10T08:00:00.000000Z"  # a good sync long before twice its refresh time


def patch(api, path, body, token="ana-test", expected=200):
    r = api.patch("/api/v2/" + path, json=body, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def kpi(api, name, unit="", role=None, value=None):
    found = post(api, "kpis", {"name": name, "unit": unit})["kpi"]
    if role:
        post(api, f"kpis/{found['id']}", {"growth_role": role})
    if value is not None:
        post(api, f"kpis/{found['id']}/readings", {"value": value, "period_end": f"{M}-28T00:00:00Z"})
    return found["id"]


def source(api, name, fields, rows):
    found = post(
        api,
        "growth/sources",
        {"truth_for": name, "system": name, "sync_kind": "file", "sync_map": {"fields": fields}},
    )
    header = ["month", "channel", *fields.values()]
    text = ",".join(header) + "\n" + "".join(f"{M},{ch}," + ",".join(map(str, vals)) + "\n" for ch, vals in rows)
    assert post(api, f"growth/sources/{found['id']}/rows", {"csv": text})["ok"]
    return found["id"]


def acme(api):
    north = kpi(api, "Active customers", role="north_star", value=480)
    new_kpi = kpi(api, "New customers", role="input", value=142)
    cac_kpi = kpi(api, "Search Ads CAC", unit="$", role="guardrail", value=372)
    post(
        api,
        "growth/channels",
        {
            "slug": "search-ads",
            "name": "Search Ads",
            "budget_month": 15000,
            "guardrail_kpi_id": cac_kpi,
            "guardrail_max": 350,
            "input_kpi_id": new_kpi,
            "sort": 1,
        },
    )
    for i, (slug, name) in enumerate((("seo", "SEO"), ("referrals", "Referrals"), ("social", "Social")), 2):
        post(api, "growth/channels", {"slug": slug, "name": name, "sort": i})
    put(api, "growth/cohorts", {"channel": "search-ads", "month": M, "new_customers": 50, "quality": "actual"})
    put(api, "growth/cohorts", {"channel": "referrals", "month": M, "new_customers": 30, "spend": 900})
    put(api, "growth/cohorts", {"month": M, "new_customers": 14, "quality": "actual"})  # Unknown
    sheet = source(api, "Ad spend sheet", {"spend": "spend"}, [("search-ads", [18600]), ("seo", [2000])])
    query = source(api, "Customers query", {"new_customers": "signups"}, [("seo", [40]), ("social", [8])])
    stripe = post(api, "growth/sources", {"truth_for": "bookings", "system": "Stripe", "reach_kind": "mcp"})["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE gtm_sources SET last_good_run_at=? WHERE id=?", (OLD, query))
    return {"north": north, "new": new_kpi, "cac": cac_kpi, "sheet": sheet, "query": query, "stripe": stripe}


def line(api, token="ana-test", month=M):
    return get(api, f"growth/numbers?months=6&month={month}", token)["line"]


def row(view, slug):
    return next(ch for ch in view["channels"] if ch["slug"] == slug)


def test_the_bot_that_owns_a_channel_links_it_to_an_input_kpi_and_a_member_may_not(api):
    """AC-10, AC-11: the owning bot sets the input KPI; a member, another bot or a KPI that does not exist is refused;
    unlinked, the row has no KPI and says so by null."""
    ops, finance = bot(api, "ops"), bot(api, "finance")
    post(api, "growth/channels", {"slug": "seo", "name": "SEO", "owner_ref": "ops"})
    goal = kpi(api, "Organic sign-ups", role="input")
    assert row(line(api), "seo")["input_kpi"] is None
    assert patch(api, "growth/channels/seo", {"input_kpi_id": goal}, token=ops)["input_kpi_id"] == goal
    assert row(line(api), "seo")["input_kpi"] == goal
    assert next(k for k in line(api)["kpis"] if k["id"] == goal)["moved_by"] == ["seo"]
    patch(api, "growth/channels/seo", {"input_kpi_id": None}, token=finance, expected=403)
    patch(api, "growth/channels/seo", {"input_kpi_id": None}, token="cara-test", expected=403)
    patch(api, "growth/channels/seo", {"input_kpi_id": "nope"}, token="ben-test", expected=404)
    assert patch(api, "growth/channels/seo", {"input_kpi_id": ""}, token="ben-test")["input_kpi_id"] is None


def test_a_kpi_the_reader_may_not_see_is_not_linked_on_their_line(api):
    """A channel's KPIs owned by a bot the reader may not read are no link and no column for that reader."""
    from backend.modules.growth import growth_line as GL

    ids = acme(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE kpis SET owner_id='bot:inbox' WHERE id IN (?,?)", (ids["new"], ids["cac"]))
    with api.app.state.store.read() as c:
        hidden = GL.line(c, M, {"bot:inbox"})
    ads = row(hidden, "search-ads")
    assert ads["input_kpi"] is None and ads["guardrail"] is None
    assert [k["id"] for k in hidden["kpis"]] == [ids["north"]]
