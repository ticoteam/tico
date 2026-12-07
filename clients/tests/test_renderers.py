"""Unit tests for Growth, Brand, and Contacts CLI text renderers (`clients/renderers.py`)."""

import argparse

from clients import remotecli, renderers
from clients.commands import strategy


def test_reexports_and_strategy_helper_share_renderers_without_cycle():
    assert remotecli.growth_text is renderers.growth_text
    assert remotecli.contacts_text is renderers.contacts_text
    out = strategy._growth_text(argparse.Namespace(fn="brand summary"), {"text": "Clear voice."})
    assert out == "Clear voice."


def test_plain_and_table_helpers():
    assert renderers._plain(
        {"a": 1, "empty": "", "none": None, "nested": {"k": "v"}, "items": ["x", {"m": 2}, {}]}
    ) == ["a: 1", "nested:", "  k: v", "items:", "  - x", "  - m: 2"]
    assert renderers._plain("scalar") == ["scalar"]
    assert renderers.growth_text("brand other", ["one", "two"]) == "- one\n- two"
    assert renderers.growth_text("brand other", {}) == "Nothing yet."


def test_brand_and_growth_list_renderers():
    assert renderers.growth_text("brand summary", {}) == "Nothing published yet."
    assert renderers.growth_text("brand check", {"hits": [], "n": 0}) == "No brand published yet."
    assert renderers.growth_text("brand check", {"hits": [], "n": 3}) == "No hits against brand v3."
    hits = renderers.growth_text(
        "brand check",
        {"n": 3, "hits": [{"level": "warn", "kind": "word", "match": "synergy", "index": 5, "rule": "plain"}]},
    )
    assert hits == 'warn: word "synergy" at 5 (plain)'

    assert renderers.growth_text("growth channel list", {"channels": []}) == "No channels yet."
    assert renderers.growth_text("growth source list", {"sources": []}) == "No sources yet."
    assert renderers.growth_text("growth cohort list", {"cohorts": []}) == "No months yet."
    assert (
        renderers.growth_text("growth segment list", {"segments": []})
        == "No segments yet: customers' segment labels read as they are."
    )

    channels_out = renderers.growth_text(
        "growth channel list",
        {
            "channels": [
                {
                    "slug": "seo",
                    "name": "SEO",
                    "segment": "smb",
                    "stage": "scaling",
                    "track": "organic",
                    "owner_ref": "ana",
                    "budget_month": 5000,
                }
            ]
        },
    )
    assert "segment" in channels_out and "seo" in channels_out

    segments_out = renderers.growth_text(
        "growth segment list",
        {
            "segments": [
                {
                    "slug": "smb",
                    "name": "SMB",
                    "churn_days": 30,
                    "revenue_month": 99,
                    "margin_pct": 80,
                    "channels": ["seo", "ads"],
                    "customer_rule": "seats < 20",
                }
            ]
        },
    )
    assert "SMB" in segments_out and "seo, ads" in segments_out


def test_sources_campaigns_customers_economics_and_cohorts():
    sources_out = renderers.growth_text(
        "growth source list",
        {
            "sources": [
                {
                    "id": "s1",
                    "truth_for": "spend",
                    "system": "stripe",
                    "reach_kind": "db",
                    "reach_ref": "prod",
                    "may": "read",
                    "fills": ["spend"],
                    "health": "fresh",
                },
                {
                    "id": "s2",
                    "truth_for": "customers",
                    "system": "csv",
                    "reach_kind": "manual",
                    "may": "write",
                    "fills": [],
                    "health": "not_synced",
                },
                {
                    "id": "s3",
                    "truth_for": "ads",
                    "system": "meta",
                    "reach_kind": "api",
                    "may": "read",
                    "fills": ["spend"],
                    "health": "failing",
                    "last_error": "401",
                },
                {
                    "id": "s4",
                    "truth_for": "ads",
                    "system": "google",
                    "reach_kind": "api",
                    "may": "read",
                    "fills": ["spend"],
                    "health": "stale",
                    "health_since": "2026-12-01T10:00:00Z",
                },
            ],
            "conflicts": [{"month": "2026-11", "field": "spend"}],
        },
    )
    assert "failing: 401" in sources_out
    assert "stale since 2026-12-01T10:00" in sources_out
    assert "typed by hand" in sources_out
    assert "Conflicts:" in sources_out

    assert renderers.growth_text("growth source sync", {"started": True, "text": "Run queued."}) == "Run queued."
    assert (
        renderers.growth_text("growth source run", {"ok": False, "error": "timeout"})
        == "Failing: timeout. Nothing changed; 0 numbers written."
    )
    push_out = renderers.growth_text(
        "growth source push",
        {
            "ok": True,
            "written": 4,
            "held": 1,
            "not_written": [{"row": 2, "channel": "", "month": "2026-11", "reason": "bad spend"}],
            "not_written_count": 3,
        },
    )
    assert "Synced: 4 numbers written, 1 held" in push_out
    assert "row 2 Unknown 2026-11: bad spend" in push_out
    assert "and 2 more rows not written" in push_out

    load_out = renderers.growth_text(
        "growth customers load",
        {
            "customers": 10,
            "spells": 12,
            "removed": 2,
            "unknown_channel": 1,
            "new_by_month": [{"month": "2026-11", "channel": "seo", "new_customers": 10}],
        },
    )
    assert "10 customers loaded (12 spells)." in load_out
    assert "2 customers the last load had are gone." in load_out
    assert "1 have no Growth channel and count as Unknown." in load_out

    assert (
        renderers.growth_text("growth customers delete", {"deleted": 5})
        == "5 customers deleted; the figures fall back to typed values."
    )

    campaigns_out = renderers.growth_text(
        "growth source campaigns",
        {
            "accounts": [{"label": "Main Ads"}],
            "campaigns": [{"key": "c1", "name": "Brand", "last_month": "2026-11", "last_month_spend": 1200}],
        },
    )
    assert "From Finance: Main Ads." in campaigns_out and "Brand" in campaigns_out

    econ_out = renderers.growth_text(
        "growth economics",
        {
            "month": "2026-11",
            "rows": [{"name": "SEO", "spend": 1000, "bot_cost": 50, "new_customers": 10, "cac": 105}],
            "total": {"name": "Total", "spend": 1000, "bot_cost": 50, "new_customers": 10, "cac": 105},
        },
    )
    assert "Month: 2026-11" in econ_out and "Total" in econ_out

    cohorts_out = renderers.growth_text(
        "growth cohort list",
        {
            "cohorts": [
                {
                    "month": "2026-11",
                    "channel": None,
                    "spend": 500,
                    "bot_cost": 0,
                    "new_customers": 5,
                    "kept_d30": 80,
                    "kept_d90": 70,
                    "kept_d180": None,
                    "quality": "ok",
                }
            ]
        },
    )
    assert "unknown" in cohorts_out and "2026-11" in cohorts_out


def test_growth_setup_and_next_step():
    setup_done = {
        "done": True,
        "steps": [{"step": "settings", "done": True, "at": "2026-11-01T00:00:00Z"}],
        "first_opened_at": "2026-11-01T00:00:00Z",
        "numbers_seen_at": "2026-11-05T00:00:00Z",
    }
    done_text = renderers.growth_text("growth setup", setup_done)
    assert "Set up: done." in done_text and "First opened: 2026-11-01" in done_text

    setup_you_may = {
        "done": False,
        "steps": [
            {"step": "settings", "done": True, "at": "2026-11-01"},
            {"step": "channel", "done": False},
        ],
        "next": {
            "step": "channel",
            "number": 2,
            "says": "Add your first channel",
            "you_may": True,
            "command": "tico growth channel add seo",
            "then": "tico growth source add",
        },
    }
    text = renderers.growth_text("growth setup", setup_you_may)
    assert "Set up: 1 of 2 steps done." in text
    assert "Next (step 2 of 4): Add your first channel" in text
    assert "then: tico growth source add" in text

    setup_propose = {
        "done": False,
        "next": {
            "number": 1,
            "says": "Set settings",
            "you_may": False,
            "bots_may": False,
            "who_may": [{"name": "Ana"}],
            "you_may_propose": {
                "says": "Propose settings",
                "command": "tico proposal create",
                "tool": "tico_proposal_create",
                "oks": [{"name": "Ana"}],
            },
        },
    }
    propose_text = renderers.growth_next(setup_propose)
    assert "Only the owner or an admin can: Ana." in propose_text
    assert "tool: tico_proposal_create; OK'd by Ana" in propose_text


def test_channel_brief_segment_brief_and_computed_text():
    channel = {
        "name": "Paid Search",
        "stage": "scaling",
        "owner_ref": "ana",
        "budget_month": 12000.5,
        "kpi": {
            "linked": True,
            "name": "New Customers",
            "value": 42,
            "unit": "",
            "at": "2026-11-30",
            "target": "→ 40",
            "colour": "green",
        },
        "guardrail": {"name": "CAC", "value": 250, "max": 200, "breached": True},
        "months": [
            {
                "month": "2026-11",
                "spend": 10000,
                "new_customers": 40,
                "cac": 250,
                "kept_d30": 85.5,
                "ltv_cac": 3.2,
                "quality": "good",
            }
        ],
        "changed": {
            "month": "2026-11",
            "before": "2026-10",
            "figures": [
                {"figure": "spend", "name": "Spend", "recorded": False},
                {
                    "figure": "cac",
                    "name": "CAC",
                    "recorded": True,
                    "before": 200,
                    "value": 250,
                    "diff": 50,
                    "pct": 25,
                    "beside": [{"at": "2026-11-10", "text": "Raised bids"}],
                    "data_gap": ["Missing 2 days"],
                    "note": "Watch payback",
                },
            ],
            "events": [{"kind": "crossing", "at": "2026-11-15", "text": "Crossed guardrail"}],
        },
        "tests": {
            "open": [{"title": "New copy", "stage": "running", "started": "2026-11-01"}],
            "finished": [{"title": "Old LP", "outcome": "won", "at": "2026-10-20", "result": "+12%"}],
        },
        "sources": {
            "sources": [{"name": "Google Ads", "last_good": "2026-11-29", "stale": True, "health": "fresh"}],
            "newest_month_stale": True,
            "newest_month": "2026-09",
        },
        "alerts": [{"title": "CAC high", "task_id": "T-9"}],
    }
    brief = renderers.growth_text("growth channel show", channel)
    assert "Paid Search · scaling · owner ana · budget $12,000.5/mo" in brief
    assert "Guardrail  CAC: 250 (max 200) · OVER" in brief
    assert "CAC $200 -> $250 (+$50, +25%)" in brief
    assert "Crossed guardrail" in brief
    assert "Finished:" in brief
    assert "STALE" in brief
    assert "Open alerts" in brief

    # Unlinked/hidden KPI and empty months/sources branches
    minimal_unlinked = renderers.channel_brief_text(
        {"name": "Blog", "stage": "new", "kpi": {"linked": False, "text": "None.", "fix": "link", "who_may": "owner"}}
    )
    assert "Link one: link" in minimal_unlinked and "No months yet." in minimal_unlinked
    minimal_hidden = renderers.channel_brief_text(
        {"name": "Blog", "stage": "new", "kpi": {"linked": True, "hidden": True, "text": "Hidden"}}
    )
    assert "KPI  Hidden" in minimal_hidden

    seg = {
        "name": "Enterprise",
        "spend": "direct",
        "customer_rule": "seats >= 50",
        "churn_days": 60,
        "channels": ["outbound"],
        "health": {"no_segment": 2, "mismatch": 1},
        "months": [
            {
                "month": "2026-11",
                "new_customers": 12,
                "kept_d30": 90,
                "kept_d90": 85,
                "ltv": 1200,
                "cac": 300,
                "cac_loaded": None,
                "status": {"cac_loaded": "not_split"},
            }
        ],
        "changed": {
            "month": "2026-11",
            "figures": [
                {"figure": "kept_d30", "name": "Kept30", "recorded": True, "before": 95, "value": 90, "diff": -5}
            ],
        },
    }
    seg_out = renderers.growth_text("growth segment show", seg)
    assert "Segment Enterprise · direct" in seg_out and "not split" in seg_out and "Kept30 95% -> 90% (-5%)" in seg_out

    seg_counts_only = renderers.segment_brief_text(
        {
            "segment": "small",
            "spend": "shared",
            "counts_only": True,
            "min_cohort": 20,
            "months": [{"month": "2026-11", "new_customers": 3}],
        }
    )
    assert "Under the minimum cohort (20): counts only." in seg_counts_only

    assert "No customer facts yet" in renderers.computed_text({"by": "channel", "cohorts": []})
    comp_out = renderers.growth_text(
        "growth cohort list",
        {
            "by": "segment",
            "min_cohort": 10,
            "cac_note": "channel only",
            "keys_visible": False,
            "health": {"no_segment": 1, "mismatch": 0},
            "cohorts": [
                {
                    "period": "2026-10",
                    "value": "smb",
                    "too_few": True,
                    "new_customers": {"value": 8},
                    "kept_d30": {
                        "status": "ok",
                        "value": 75,
                        "count": 6,
                        "denominator": 8,
                        "rule": "active on day 30",
                        "customers": {"still": ["c1"], "churned": [{"key": "c2", "churned": "2026-11-05"}]},
                    },
                    "kept_d90": {"status": "too_few", "count": 4, "denominator": 8},
                    "kept_d180": {"status": "not_yet", "fills_on": "2027-04-01"},
                    "ltv": {"status": "ok", "value": 400},
                    "cac": {"status": "not_split"},
                    "cac_loaded": {"status": "ok", "value": 120},
                    "payback_months": {"status": "spend_monthly"},
                }
            ],
        },
    )
    assert "75% (6/8)" in comp_out
    assert "4 of 8" in comp_out
    assert "not yet 2027-04-01" in comp_out
    assert "loaded CAC" in comp_out
    assert "still customers (1): c1" in comp_out
    assert "Customer keys show only to the owner" in comp_out


def test_contacts_text():
    self_out = renderers.contacts_text(
        "contacts self",
        {"name": "Acme", "primary_domain": "acme.test", "operates_in": [{"name": "US"}], "obligations": [{"id": "o1"}]},
    )
    assert self_out == "Acme (acme.test)\noperates in: US\nobligations: 1"

    find_out = renderers.contacts_text(
        "contacts find",
        {"rows": [{"id": "e1", "name": "Beta", "status": "active", "links_to_us": ["customer_of"]}], "next": "tok"},
    )
    assert find_out == "e1  Beta  active  [customer_of]\nmore: --after tok"
    assert renderers.contacts_text("contacts find", {"rows": []}) == "(none you can see)"

    get_out = renderers.contacts_text(
        "contacts get",
        {
            "id": "e1",
            "name": "Beta",
            "type": "company",
            "values": {"domain": {"value": "beta.test", "source_type": "manual", "updated_at": "2026-11-01T00:00:00Z"}},
            "links": [{"link_key": "customer_of", "other_name": "Acme", "other_type": "company"}],
            "refs": [{"system": "crm", "external_type": "org", "external_id": "42"}],
            "notes": [{"audience": "team", "author_key": "ana", "body": "VIP"}],
        },
    )
    assert "Beta (company) e1" in get_out and "note (team, ana): VIP" in get_out

    amb = renderers.contacts_text(
        "contacts get",
        {"ambiguous": True, "ref": "Beta", "matches": [{"id": "e1", "name": "Beta", "status": "active"}]},
    )
    assert "Beta matches 1 entities" in amb

    assert '"ok": true' in renderers.contacts_text("contacts other", {"ok": True})
