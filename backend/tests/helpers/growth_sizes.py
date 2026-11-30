"""The sizes two Growth acceptance criteria name, built in one place for the tests that count their work
(test_growth_brief AC-2, test_growth_computed AC-18) and for scripts/benchmark_growth.py, which times the same work
against the criteria's budgets."""

from datetime import date, timedelta

from backend import hubdb as H
from backend.modules.growth import growth_computed as GX
from backend.tests.helpers.api import post, put

AC2_SECONDS = 1.0  # AC-2: the channel read at 24 months, 20 channels and 200 tasks
AC18_SECONDS = 60.0  # AC-18: 100,000 customers over 36 months, every cut and grain
AC18_CHANNELS = frozenset({"search-ads", "referrals", "social"})


def seo(api, owner="ops", target=True, **more):
    """Channel `seo` owned by the bot, its KPI linked to a goal (green at 10,000+, red under 9,000)."""
    kpi = post(api, "kpis", {"name": "Organic clicks", "unit": "", "cadence": "monthly"})["kpi"]
    if target:
        goal = post(api, "goals", {"title": "Grow organic traffic", "owner": "company"})["goal"]
        post(api, f"goals/{goal['id']}/kpis", {"kpi_id": kpi["id"], "kind": "maintain", "min": 9000})
    body = {"slug": "seo", "name": "SEO", "stage": "scaling", "budget_month": 2000, "input_kpi_id": kpi["id"], **more}
    if owner:
        body["owner_ref"] = owner
    post(api, "growth/channels", body)
    return kpi


def ac2_one_of_each(api):
    """Channel `seo` with one month of cohorts and one task: the smallest channel read."""
    seo(api)
    put(api, "growth/cohorts", {"channel": "seo", "month": "2025-01", "spend": 100, "new_customers": 9})
    with api.app.state.store.transaction() as c:
        H.task_create(c, "human:ana", "Idea", "", "human:ana", labels=["channel:seo"], deduplicate=False, lint=False)


def ac2_grow(api):
    """From `ac2_one_of_each` to AC-2's size: 20 channels, 24 months of `seo` cohorts and 200 more `seo` tasks."""
    for i in range(19):
        post(api, "growth/channels", {"slug": f"ch-{i}", "name": f"Channel {i}"})
    for n in range(24):
        y, m = 2025 + (n // 12), n % 12 + 1
        put(api, "growth/cohorts", {"channel": "seo", "month": f"{y}-{m:02d}", "spend": 100 + n, "new_customers": 9})
    with api.app.state.store.transaction() as c:
        for i in range(200):
            H.task_create(
                c, "human:ana", f"Idea {i}", "", "human:ana", labels=["channel:seo"], deduplicate=False, lint=False
            )


def ac18_facts(count, make=GX.Fact):
    """`count` customer spells over 36 months, across four channels, three segments and two plans."""
    start = date(2023, 11, 1)
    facts = []
    for n in range(count):
        became = start + timedelta(days=n % 1095)
        facts.append(
            make(
                f"cus_{n}",
                became,
                became + timedelta(days=20 + n % 400) if n % 3 else None,
                ["search-ads", "referrals", "social", "other"][n % 4],
                ["agency", "studio", "solo"][n % 3],
                ["pro", "basic"][n % 2],
            )
        )
    return facts
