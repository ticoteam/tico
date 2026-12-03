"""The answers the web app's Finance queries read declare (backend/api_schemas/finance.py), checked against what the
routes return: each route the typed web client calls (web/src/features/money/queries.ts) answers its declared shape,
with the fields the pages read declared, nullable where the handler sends null, and enums that hold every live value."""

import re

import pytest

from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance.store import banking as SK
from backend.tests.helpers.api import headers
from backend.tests.helpers.finance_fixtures import AT, OWNER, _seed, account, act, open_views, spend
from backend.tests.helpers.finance_tab import _bank
from backend.tests.helpers.openapi_v2 import conforms, undeclared

OCT = {"start": "2026-10-01", "end": "2026-10-31"}

# What the money pages read of each answer (web/src/features/money: Pnl.tsx, Budgets.tsx, model.ts, Sources.tsx, caps.ts).
LINE_READS = ("$.account", "$.total", "$.by_vendor", "$.by_team", "$.by_teammate") + tuple(
    "$.entries[]." + f
    for f in ("line_id", "entry_id", "date", "amount", "vendor_name", "description", "memo", "source")
)
BUDGET_READS = tuple(
    "$.budgets[]." + f
    for f in ("account_id", "parent_id", "catch_all", "team", "teammate", "vendor", "period", "active")
) + tuple("$.budgets[].state." + f for f in ("amount", "actual", "pace_end", "remaining", "as_of"))
SOURCE_READS = tuple(
    "$.groups[].rows[]." + f
    for f in (
        "provider",
        "last4",
        "connected",
        "entries",
        "bills",
        "invoices",
        "manual",
        "balance",
        "account",
        "mirror",
        "sync.status",
        "sync.last_ok_at",
        "sync.last_sync_at",
        "sync.last_error",
        "sync.connection_id",
    )
)
ACCESS_READS = ("$.finance_approver",) + tuple(
    "$.teammates[].grants[]." + f
    for f in ("id", "what", "whose", "whose_team", "account_ids", "granted_by", "expires_at", "status", "live")
)


@pytest.fixture
def call(api):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, who="ana-test", reads=(), **kw):
        """The answer conforms to its schema, and each field the web reads (`reads`, a path with [] for any item) is
        declared: an open object lets an undeclared field through, typed in the web as nothing at all."""
        response = getattr(api, method)(path, headers=headers(who), **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        loose = {re.sub(r"\[\d+\]", "[]", f) for f in undeclared(response.json(), schema, document)}
        # Undeclared itself, under a read field, or a parent of one (an object or array the schema leaves out whole).
        missing = sorted(
            f
            for f in loose
            if any(f == r or f.startswith((r + ".", r + "[")) or r.startswith((f + ".", f + "[")) for r in reads)
        )
        assert missing == [], (operation, missing)
        return response.json()

    return check


@pytest.fixture
def acme(api):
    """Acme's books: a bank account and a card program with card spend, a books connection, a software budget and
    spend on its line from a vendor, and a view grant from cara to eve."""
    store = api.app.state.store
    with store.transaction() as c:
        _seed(c)
        assert FA.ensure_setup(c, store.settings.owner_email)
        open_views(c)
        _bank(c)
        SK.insert(
            c,
            "fin_connections",
            {
                "provider": "quickbooks",
                "purpose": "books",
                "status": "active",
                "name": "QuickBooks",
                "created_at": AT,
                "created_by": OWNER,
            },
        )
        line = account(c, "6100")
        vendor = act(c, OWNER, "contact_create", {"name": "Figma", "kind": "vendor"}).result["contact_id"]
        spend(c, "6100", 1_500, vendor=vendor, team="web", teammate="human:eve")
        spend(c, "6100", 700)
        made = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Software", "account_id": line, "amount": 50_000, "effective_from": "2026-10-01"},
        )
        assert made.status == "committed", made.reason
        grant = act(
            c,
            "human:cara",
            "view_grant",
            {"subject": "human:eve", "what": "expenses", "whose": "team", "whose_team": "web"},
        )
        assert grant.status == "committed", grant.reason
    return {"line": line, "bank": account(c, "1000")}


def test_a_line_answers_its_breakdowns_and_entries(acme, call):
    """Before this, the line's answer declared only view_version: the page's account, total, groups and entries were a
    handwritten type (web LineDetail)."""
    out = call(
        "getFinanceLine", "get", f"/api/v2/finance/lines/{acme['line']}", reads=LINE_READS, params={**OCT, "top_n": 1}
    )
    assert out["total"] == 2_200 and out["account"]["code"] == "6100"
    assert {e["amount"] for e in out["entries"]} == {1_500, 700}
    assert out["by_vendor"][-1]["key"] == " other" and out["by_vendor"][-1]["count"] == 1  # folded past top_n
    own = call("getFinanceLine", "get", f"/api/v2/finance/lines/{acme['line']}", who="eve-test", params=OCT)
    assert [e["amount"] for e in own["entries"]] == [1_500]  # eve sees her own expenses only


def test_the_budgets_list_and_budget_vs_actual_answer_each_budget_s_fields(acme, call):
    listed = call(
        "listFinanceBudgets", "get", "/api/v2/finance/budgets", reads=BUDGET_READS, params={"at": "2026-10-15"}
    )
    row = next(b for b in listed["budgets"] if b["name"] == "Software")
    assert row["account_id"] == acme["line"] and row["parent_id"] is None and row["team"] == ""
    assert row["state"]["amount"] == 50_000 and row["state"]["actual"] == 2_200
    report = call(
        "getFinanceReport",
        "get",
        "/api/v2/finance/reports/budget_vs_actual",
        reads=("$.columns", "$.budgets[].id", "$.budgets[].budget", "$.budgets[].actual"),
        params={**OCT, "period": "month", "top_n": 200},
    )
    assert [c["start"] for c in report["columns"]] == ["2026-10-01"]
    software = next(b for b in report["budgets"] if b["name"] == "Software")
    assert software["budget"] == [50_000] and software["actual"] == [2_200]


def test_a_subscriptions_report_is_a_kind_the_answer_declares(acme, call):
    assert call("getFinanceReport", "get", "/api/v2/finance/reports/subscriptions")["kind"] == "subscriptions"


def test_sources_answer_each_row_with_its_sync_and_mirror(acme, call):
    out = call("listFinanceSources", "get", "/api/v2/finance/sources", reads=SOURCE_READS)
    rows = {r["name"]: r for g in out["groups"] for r in g["rows"]}
    assert rows["Acme checking"]["last4"] == "0001" and rows["Acme checking"]["account"]["code"] == "1000"
    assert rows["QuickBooks"]["mirror"] == "native"


def test_access_answers_each_grant_and_the_approver(acme, call):
    out = call("getFinanceAccess", "get", "/api/v2/finance/access", reads=ACCESS_READS)
    eve = next(t for t in out["teammates"] if t["teammate"] == "human:eve")
    assert [(g["what"], g["whose"], g["live"]) for g in eve["grants"]] == [("expenses", "team", True)]
    assert out["finance_approver"] is None


def test_a_tried_decision_answers_its_approver_and_budget_impact(acme, call):
    entry = {
        "date": "2026-10-20",
        "memo": "Figma seats",
        "lines": [{"account_id": acme["line"], "amount": 900}, {"account_id": acme["bank"], "amount": -900}],
    }
    out = call(
        "requestFinanceAction",
        "post",
        "/api/v2/finance/actions",
        reads=("$.approver", "$.impact.budgets"),
        json={"kind": "journal", "payload": entry, "dry_run": True},
    )
    assert out["dry_run"] is True
    assert [b["name"] for b in out["impact"]["budgets"]] == ["Software"]
