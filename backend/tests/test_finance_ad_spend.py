"""Finance's ad spend (backend/modules/finance/finance/ad_import.py, store/ads.py): the import reads Google Ads' and Meta's daily spend
per campaign through fake platforms (never the network), a restated day overwrites (a later run reads the last 30 days
again), one import per ad account (two tools may share a platform, never an account), a refused login asks to
reconnect, and the default key picker takes one whole set of keys.

Slugs and names echo TIDY's (paid-rental-ads, consumer-google-ad-owner) for realism only; nothing depends on them."""

import json
import sqlite3
import urllib.error
import urllib.parse
from typing import Any

import pytest

from backend.credentials import Vault
from backend.modules.finance.finance import ad_import as AI
from backend.modules.finance.finance.store import ads as SA
from backend.store import Store
from backend.tests.helpers.finance_fixtures import AT, OWNER, books, finance_template, store  # noqa: F401  (fixtures)
from backend.tests.helpers.finance_ad_spend import FakeNet, http, key, meta, setup_import, tool
from datetime import date
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import budgeting
from backend.modules.finance.finance import reads
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core.errors import FinanceError
from backend.modules.finance.finance.store import ap as SAP
from backend.modules.finance.finance.store import budgets as SB
from backend.tests.helpers.finance_fixtures import account, act, spend
from backend.tests.helpers.finance_ad_budgets import ADS, platform_spend, rows_by_name, warn, world
from backend.modules.finance.finance import campaigns as CP
from backend.modules.finance.finance import reads as RD
from backend.modules.finance.finance.store import attribution as ATT
from backend.tests.helpers.finance_platform_share import A, B, by_mate
from backend.tests.helpers.finance_platform_share import google as _ps_google
from backend.modules.finance.finance import attribution
from backend.tests.helpers.finance_platform_share import SOCIAL, _bots


def spends(store: Store) -> dict[tuple[str, str, str], int]:
    with store.read() as c:
        return {
            (r[0], r[1], r[2]): int(r[3])
            for r in c.execute(
                "SELECT a.external_id, s.day, s.campaign_external_id, s.amount_cents FROM fin_ad_spends s "
                "JOIN fin_ad_accounts a ON a.id=s.ad_account_id"
            )
        }


def imp(store: Store, tool_id: str) -> SA.AdImport:
    with store.read() as c:
        found = SA.import_for(c, tool_id)
    assert found is not None
    return found


def test_meta_import_follows_pages_and_stores_cents_per_day_and_campaign(books: Store):
    iid, net, insights = meta(books)
    insights["111"] = [
        {"campaign_id": "c1", "campaign_name": "Spring", "spend": "12.345", "date_start": "2026-10-02"},
        {"campaign_id": "c2", "campaign_name": "Fall", "spend": "100", "date_start": "2026-10-02"},
    ]
    insights["222"] = [{"campaign_id": "c9", "campaign_name": "Social", "spend": "7.5", "date_start": "2026-10-14"}]
    done = AI.run(books, Vault(books), iid, now=AT, http_=http(net))
    assert done.status == "ok" and done.accounts == 2
    assert spends(books) == {
        ("111", "2026-10-02", "c1"): 1235,
        ("111", "2026-10-02", "c2"): 10000,
        ("222", "2026-10-14", "c9"): 750,
    }
    after = imp(books, "meta-ads")
    assert after.status == "ok" and after.last_import_at == AT and after.last_error == ""
    with books.read() as c:
        accounts = {a.external_id: a for a in SA.accounts(c, "meta-ads")}
        assert accounts["111"].name == "Paid rental" and accounts["111"].bot_slug == ""
        # The platform's vendor is there for the books to find a card charge by.
        assert c.execute("SELECT 1 FROM fin_contacts WHERE name='Meta' AND kind='vendor'").fetchone()
    # The first run reads from history_from; the token never lands in the database.
    assert "2026-10-01" in urllib.parse.unquote(net.urls("act_111")[0])
    with books.read() as c:
        dump = "\n".join(
            str(tuple(r))
            for t in ("fin_ad_imports", "fin_ad_accounts", "fin_ad_spends")
            for r in c.execute(f"SELECT * FROM {t}")
        )
    assert "meta-secret-token" not in dump


def test_a_restated_day_overwrites_and_a_gone_campaign_goes(books: Store):
    iid, net, insights = meta(books)
    insights["111"] = [
        {"campaign_id": "c1", "spend": "10", "date_start": "2026-10-10"},
        {"campaign_id": "c2", "spend": "5", "date_start": "2026-10-10"},
    ]
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"
    insights["111"] = [{"campaign_id": "c1", "spend": "12.40", "date_start": "2026-10-10"}]
    later = "2026-10-15T17:00:00.000000Z"
    assert AI.run(books, Vault(books), iid, now=later, http_=http(net)).status == "ok"
    assert spends(books) == {("111", "2026-10-10", "c1"): 1240}


def meta_login(store: Store, tid: str, seen: dict[str, list[dict[str, Any]]]) -> tuple[str, FakeNet]:
    """A Meta Ads tool whose login sees the accounts in `seen` ({account id: insight rows}); insights answer only the
    days asked for (time_range), as Meta does."""
    tool(store, tid, "meta-ads")
    key(store, f"k-{tid}", f"{tid} · META_ACCESS_TOKEN", "META_ACCESS_TOKEN", f"token-{tid}", tool_id=tid)
    iid = setup_import(store, tid, "meta_ads", {"access_token": f"k-{tid}"})
    net = FakeNet()
    listed = [{"account_id": a, "name": "Account " + a, "currency": "USD"} for a in seen]
    net.on("GET", AI.GRAPH + "/me/adaccounts", lambda *_: (200, {"data": listed}))

    def report(_m: str, url: str, _h: dict[str, str], _b: bytes | None) -> tuple[int, Any]:
        account = url.split("/act_")[1].split("/")[0]
        asked = json.loads(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["time_range"][0])
        rows = [r for r in seen[account] if asked["since"] <= r["date_start"] <= asked["until"]]
        return 200, {"data": rows}

    net.on("GET", AI.GRAPH + "/act_", report)
    return iid, net


def test_a_later_run_rereads_the_trailing_30_days_and_replaces_them(books: Store):
    """Platforms restate the last ~30 days: a run a month on reads the 30 days back again and replaces those days (a
    restated day is not added on top); a day before the window stays as it was."""
    seen = {
        "111": [
            {"campaign_id": "c1", "spend": "10", "date_start": "2026-10-02"},
            {"campaign_id": "c1", "spend": "20", "date_start": "2026-10-20"},
        ]
    }
    iid, net = meta_login(books, "meta-a", seen)
    assert AI.run(books, Vault(books), iid, now="2026-10-25T12:00:00.000000Z", http_=http(net)).status == "ok"
    seen["111"] = [
        {"campaign_id": "c1", "spend": "99", "date_start": "2026-10-02"},  # outside the window: not asked for
        {"campaign_id": "c1", "spend": "25", "date_start": "2026-10-20"},
        {"campaign_id": "c1", "spend": "7", "date_start": "2026-11-04"},
    ]
    assert AI.run(books, Vault(books), iid, now="2026-11-05T12:00:00.000000Z", http_=http(net)).status == "ok"
    assert '"since":"2026-10-07"' in urllib.parse.unquote(net.urls("act_111")[-1])
    assert spends(books) == {
        ("111", "2026-10-02", "c1"): 1000,
        ("111", "2026-10-20", "c1"): 2500,
        ("111", "2026-11-04", "c1"): 700,
    }


def live_total(store: Store) -> tuple[int, int]:
    """(counting accounts, their spend) over October and November."""
    with store.read() as c:
        rows = SA.live_spend(c, "2026-10-01", "2026-11-30")
    return len(rows), sum(r.amount for r in rows)


def test_an_account_two_logins_see_is_imported_once(books: Store):
    """An agency's manager login and the account's own both list act_222: the import that read it first keeps it,
    the other leaves it (and says so), and its spend is stored and counted once."""
    day = "2026-10-02"
    a, net_a = meta_login(
        books,
        "meta-a",
        {
            "111": [{"campaign_id": "c1", "spend": "10", "date_start": day}],
            "222": [{"campaign_id": "c2", "spend": "20", "date_start": day}],
        },
    )
    b, net_b = meta_login(
        books,
        "meta-agency",
        {
            "222": [{"campaign_id": "c2", "spend": "20", "date_start": day}],
            "333": [{"campaign_id": "c3", "spend": "5", "date_start": day}],
        },
    )
    assert AI.run(books, Vault(books), a, now=AT, http_=http(net_a)).accounts == 2
    second = AI.run(books, Vault(books), b, now=AT, http_=http(net_b))
    assert second.status == "ok" and second.accounts == 1
    after = imp(books, "meta-agency")
    assert after.status == "ok" and after.last_error == "Account act_222 already imports from meta-a"
    assert spends(books) == {("111", day, "c1"): 1000, ("222", day, "c2"): 2000, ("333", day, "c3"): 500}
    assert live_total(books) == (3, 3500)


def test_switching_on_a_tool_whose_account_another_import_reads_is_refused(books: Store):
    from backend.modules.finance.finance import ads
    from backend.modules.finance.finance.core.errors import CONFLICT, FinanceError

    a, net_a = meta_login(books, "meta-a", {"111": [{"campaign_id": "c1", "spend": "10", "date_start": "2026-10-02"}]})
    c_, net_c = meta_login(books, "meta-c", {"111": [{"campaign_id": "c1", "spend": "10", "date_start": "2026-10-02"}]})
    assert AI.run(books, Vault(books), a, now=AT, http_=http(net_a)).accounts == 1
    with books.transaction() as c:
        c.execute("UPDATE fin_ad_imports SET enabled=0 WHERE tool_id='meta-a'")
    # With meta-a off, meta-c reads act_111; switching meta-a back on would count it twice.
    assert AI.run(books, Vault(books), c_, now=AT, http_=http(net_c)).accounts == 1
    with books.transaction() as c:
        with pytest.raises(FinanceError) as refused:
            ads.configure(c, OWNER, "meta-a", enabled=True, history_from=None, account_id=None, credentials=None, at=AT)
        assert refused.value.code == CONFLICT
        assert str(refused.value.message) == "Account act_111 already imports from meta-c"
        assert ads.view(c, OWNER, "meta-a", AT)["elsewhere"] == {
            "tool_id": "meta-c",
            "tool_name": "meta-c",
            "account": "act_111",
        }
    assert live_total(books) == (1, 1000)


def test_an_account_two_enabled_imports_hold_counts_once(books: Store):
    """Older data (before one import per ad account) with the same account active under two enabled imports: the
    budgets' read counts it once."""
    for tid in ("meta-a", "meta-b"):
        tool(books, tid, "meta-ads")
        setup_import(books, tid, "meta_ads", {})
    with books.transaction() as c:
        for tid in ("meta-a", "meta-b"):
            aid = SA.upsert_account(c, tid, "meta_ads", "111", "Same account", "USD", AT)
            SA.replace_spend(c, aid, "2026-10-01", "2026-10-31", [SA.SpendRow("2026-10-02", "c1", "", 1000, "USD")], AT)
    assert live_total(books) == (1, 1000)


def test_meta_error_190_asks_to_reconnect_and_keeps_what_was_imported(books: Store):
    iid, net, insights = meta(books)
    insights["111"] = [{"campaign_id": "c1", "spend": "10", "date_start": "2026-10-10"}]
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"
    net.on(
        "GET",
        AI.GRAPH + "/me/adaccounts",
        lambda *_: (
            400,
            {
                "error": {
                    "message": "Error validating access token: Session has expired",
                    "type": "OAuthException",
                    "code": 190,
                }
            },
        ),
    )
    done = AI.run(books, Vault(books), iid, now="2026-10-15T17:00:00.000000Z", http_=http(net))
    assert done.status == "reconnect"
    after = imp(books, "meta-ads")
    assert after.status == "reconnect" and "Session has expired" in after.last_error and after.last_import_at == AT
    assert spends(books) == {("111", "2026-10-10", "c1"): 1000}


def test_a_next_page_on_another_host_is_not_followed(books: Store):
    iid, net, _ = meta(books)
    net.on(
        "GET",
        AI.GRAPH + "/me/adaccounts",
        lambda *_: (
            200,
            {
                "data": [{"account_id": "111", "name": "A", "currency": "USD"}],
                "paging": {"next": "https://evil.example/me/adaccounts?after=x"},
            },
        ),
    )
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"
    assert not net.urls("evil.example")


def test_a_next_page_on_graph_is_followed_without_the_token_its_link_carries(books: Store):
    iid, net, _ = meta(books)
    pages = [
        {
            "data": [{"account_id": "111", "name": "A", "currency": "USD"}],
            "paging": {"next": AI.GRAPH + "/me/adaccounts?access_token=EAA-secret&after=x"},
        }
    ]
    net.on("GET", AI.GRAPH + "/me/adaccounts", lambda *_: (200, pages.pop(0) if pages else {"data": []}))
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"
    followed = [(u, h) for _, u, h, _ in net.calls if "after=x" in u]
    assert followed and all(h["authorization"].startswith("Bearer ") for _, h in followed)
    assert not net.urls("EAA-secret")


GOOGLE_KEYS = {
    "client_id": "GOOGLE_ADS_CLIENT_ID",
    "client_secret": "GOOGLE_ADS_CLIENT_SECRET",
    "refresh_token": "GOOGLE_ADS_REFRESH_TOKEN",
    "developer_token": "GOOGLE_ADS_DEVELOPER_TOKEN",
    "login_customer_id": "GOOGLE_ADS_LOGIN_CUSTOMER_ID",
    "customer_ids": "GOOGLE_ADS_CUSTOMER_ID",
}


def google_keys(
    store: Store,
    *,
    label: str = "Google Ads · {env}",
    prefix: str = "g",
    at: str = "2026-10-01T00:00:00Z",
    values: dict[str, str] | None = None,
) -> dict[str, str]:
    values = values or {"login_customer_id": "123-456-7890", "customer_ids": "5550001111"}
    out: dict[str, str] = {}
    for slot, env in GOOGLE_KEYS.items():
        kind = "connection" if "customer" in slot else "api_key"
        out[slot] = key(
            store,
            f"{prefix}-{slot}",
            label.format(env=env),
            env,
            values.get(slot, f"{prefix}-{slot}-v"),
            kind=kind,
            at=at,
        )
    return out


def google(store: Store) -> tuple[str, FakeNet]:
    tool(store, "google-ads", "google-ads")
    iid = setup_import(store, "google-ads", "google_ads", google_keys(store))
    net = FakeNet()

    def token(_m: str, _u: str, _h: dict[str, str], body: bytes | None) -> tuple[int, Any]:
        form = urllib.parse.parse_qs((body or b"").decode())
        assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["g-refresh_token-v"]
        return 200, {"access_token": "ya29.short-lived", "expires_in": 3599}

    def clients(_m: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, Any]:
        assert headers["developer-token"] == "g-developer_token-v"
        assert headers["authorization"] == "Bearer ya29.short-lived"
        if "/customers/1234567890/" in url:
            assert headers["login-customer-id"] == "1234567890"
            return 200, {
                "results": [
                    {"customerClient": {"id": "1234567890", "descriptiveName": "Manager", "manager": True}},
                    {
                        "customerClient": {
                            "id": "5550001111",
                            "descriptiveName": "Consumer",
                            "currencyCode": "USD",
                            "manager": False,
                        }
                    },
                ]
            }
        return 403, {"error": {"status": "PERMISSION_DENIED", "message": "denied"}}

    def stream(_m: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, Any]:
        assert "/customers/5550001111/googleAds:searchStream" in url and headers["login-customer-id"] == "1234567890"
        query = json.loads(body or b"{}")["query"]
        assert "segments.date BETWEEN '2026-10-01' AND '2026-10-15'" in query and "metrics.cost_micros" in query
        return 200, [
            {
                "results": [
                    {
                        "campaign": {"id": "77", "name": "Search"},
                        "segments": {"date": "2026-10-03"},
                        "metrics": {"costMicros": "12345000"},
                    },
                    {
                        "campaign": {"id": "77", "name": "Search"},
                        "segments": {"date": "2026-10-04"},
                        "metrics": {"costMicros": "4995"},
                    },
                ]
            },
            {
                "results": [
                    {
                        "campaign": {"id": "78", "name": "Brand"},
                        "segments": {"date": "2026-10-04"},
                        "metrics": {"costMicros": "1000000"},
                    }
                ]
            },
        ]

    net.on("POST", AI.TOKEN_URL, token)
    net.on(
        "GET",
        AI.GOOGLE_ADS + "/customers:listAccessibleCustomers",
        lambda *_: (200, {"resourceNames": ["customers/1234567890", "customers/9998887777"]}),
    )
    net.on("POST", AI.GOOGLE_ADS + "/customers/", clients)
    net.on("POST", AI.GOOGLE_ADS + "/customers/5550001111/googleAds:searchStream", stream)
    return iid, net


def test_google_import_exchanges_the_refresh_token_and_reads_clients_under_the_manager(books: Store):
    iid, net = google(books)
    done = AI.run(books, Vault(books), iid, now=AT, http_=http(net))
    assert done.status == "ok" and done.accounts == 1
    # micros / 10000 = cents, half up: 12_345_000 -> 1235; 4_995 -> 0.
    assert spends(books) == {
        ("5550001111", "2026-10-03", "77"): 1235,
        ("5550001111", "2026-10-04", "77"): 0,
        ("5550001111", "2026-10-04", "78"): 100,
    }
    with books.read() as c:
        assert [a.name for a in SA.accounts(c, "google-ads")] == ["Consumer"]
        assert c.execute("SELECT 1 FROM fin_contacts WHERE name='Google Ads'").fetchone()
        dump = "\n".join(str(tuple(r)) for r in c.execute("SELECT * FROM fin_ad_imports"))
    assert "ya29" not in dump and "g-refresh_token-v" not in dump


def _down(*_: object) -> tuple[int, Any]:
    raise urllib.error.URLError("unreachable")


@pytest.mark.parametrize(
    "answer,status",
    [
        ((401, {"error": "unauthorized_client"}), "reconnect"),
        ((503, {}), "failed"),
        (None, "failed"),
    ],
)
def test_only_a_refused_token_asks_to_reconnect(books: Store, answer: tuple[int, Any] | None, status: str):
    """A 5xx, a rate limit or the network is tried again next pass (failed); only invalid_grant, 401 and 403 need a
    person to connect again."""
    iid, net = google(books)
    net.on("POST", AI.TOKEN_URL, _down if answer is None else (lambda *_: answer))
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == status
    assert imp(books, "google-ads").status == status


def test_a_slot_takes_only_its_own_variable_or_a_key_on_the_tool(books: Store):
    from backend.modules.finance.finance import ads as FAds
    from backend.modules.finance.finance.core.errors import FinanceError

    tool(books, "google-ads", "google-ads")
    key(books, "right", "Google Ads · GOOGLE_ADS_CLIENT_ID", "GOOGLE_ADS_CLIENT_ID", "v")
    key(
        books, "named", "GOOGLE_ADS_CLIENT_SECRET (old copy)", "OTHER_SECRET", "v"
    )  # its name says so; its variable not
    key(books, "stripe", "Stripe", "STRIPE_SECRET_KEY", "v")
    key(books, "mine", "GOOGLE_ADS_CLIENT_SECRET (tool)", "CLIENT_SECRET", "v", tool_id="google-ads")
    key(books, "loose", "Ads login", "TOKEN", "v", tool_id="google-ads")
    with books.read() as c:
        offered = {(x.slot, x.id) for x in AI.candidates(c, "google_ads", "google-ads")}
        assert ("client_id", "right") in offered and ("client_secret", "mine") in offered
        assert ("client_id", "loose") in offered and ("developer_token", "loose") in offered
        assert not {x for x in offered if x[1] in ("named", "stripe")}
        assert ("client_secret", "right") not in offered
        assert AI.default_mapping(c, "google_ads", "google-ads") == {"client_secret": "mine"}
    for slot, cid, ok in (
        ("client_id", "right", True),
        ("client_secret", "stripe", False),
        ("developer_token", "loose", True),
    ):
        with books.transaction() as c:
            if ok:
                FAds.configure(
                    c,
                    OWNER,
                    "google-ads",
                    enabled=False,
                    history_from=None,
                    account_id=None,
                    credentials={slot: cid},
                    at=AT,
                )
                assert SA.import_for(c, "google-ads").credentials[slot] == cid  # type: ignore[union-attr]
            else:
                with pytest.raises(FinanceError, match="Pick a"):
                    FAds.configure(
                        c,
                        OWNER,
                        "google-ads",
                        enabled=False,
                        history_from=None,
                        account_id=None,
                        credentials={slot: cid},
                        at=AT,
                    )


def _api_setup(api: Any) -> Store:
    from backend.modules.finance.finance import actions as FA
    from backend.modules.finance.finance.core.ledger import Account
    from backend.modules.finance.finance.store import ledger as SL

    store = api.app.state.store
    with store.transaction() as c:
        assert FA.ensure_setup(c, store.settings.owner_email)
        book = SL.book(c)
        assert book is not None
        six = str(c.execute("SELECT id FROM fin_accounts WHERE code='6000'").fetchone()[0])
        SL.insert_account(
            c,
            Account(
                id="acct-ads",
                book_id=book.id,
                code="6300",
                name="Advertising",
                type="expense",
                subtype="",
                parent_id=six,
            ),
            OWNER,
            AT,
        )
    return store


def test_the_ad_spend_api_is_for_finance_admins_and_keeps_one_import_per_ad_account(api):
    from backend import openapi_v2
    from backend.tests.helpers.api import headers
    from backend.tests.helpers.openapi_v2 import conforms

    store = _api_setup(api)
    tool(store, "google-ads", "google-ads")
    tool(store, "google-ads-2", "google-ads")
    keys = google_keys(store)
    document = openapi_v2.generate()

    def answer(response: Any, schema: str) -> dict[str, Any]:
        assert response.status_code == 200, response.text
        body = response.json()
        assert conforms(body, document["components"]["schemas"][schema], document) is None
        return body

    refused = api.get("/api/v2/finance/ad-accounts", params={"tool_id": "google-ads"}, headers=headers("cara-test"))
    assert refused.status_code == 403 and "finance admins" in refused.text
    assert (
        api.post(
            "/api/v2/finance/ad-imports", json={"tool_id": "google-ads", "enabled": True}, headers=headers("cara-test")
        ).status_code
        == 403
    )
    first = answer(
        api.get("/api/v2/finance/ad-accounts", params={"tool_id": "google-ads"}, headers=headers()), "FinanceAdAccounts"
    )
    assert first["platform"] == "google_ads" and first["import"]["saved"] is False
    assert first["import"]["history_from"].endswith("-01-01") and first["import"]["account_id"] == "acct-ads"
    assert {s["slot"]: s["credential_id"] for s in first["slots"]} == keys
    on = answer(
        api.post(
            "/api/v2/finance/ad-imports",
            json={"tool_id": "google-ads", "enabled": True, "history_from": "2026-01-01"},
            headers=headers(),
        ),
        "FinanceAdAccounts",
    )
    assert on["import"]["enabled"] and on["import"]["run_requested"] and on["import"]["every_hours"] == 4
    # One import per ad account: a second Google Ads tool whose login lists an account the first reads can't import
    # (the same spend would count twice); with accounts of its own it can.
    with store.transaction() as c:
        SA.upsert_account(c, "google-ads", "google_ads", "5550001111", "Consumer", "USD", AT)
        SA.upsert_account(c, "google-ads-2", "google_ads", "5550001111", "Consumer", "USD", AT)
    twice = api.post("/api/v2/finance/ad-imports", json={"tool_id": "google-ads-2", "enabled": True}, headers=headers())
    assert twice.status_code == 409 and "Account 555-000-1111 already imports from google-ads" in twice.text
    other = answer(
        api.get("/api/v2/finance/ad-accounts", params={"tool_id": "google-ads-2"}, headers=headers()),
        "FinanceAdAccounts",
    )
    assert other["elsewhere"] == {"tool_id": "google-ads", "tool_name": "google-ads", "account": "555-000-1111"}
    with store.transaction() as c:
        c.execute("UPDATE fin_ad_accounts SET active=0 WHERE tool_id='google-ads-2'")
    alone = answer(
        api.post("/api/v2/finance/ad-imports", json={"tool_id": "google-ads-2", "enabled": True}, headers=headers()),
        "FinanceAdAccounts",
    )
    assert alone["import"]["enabled"] and alone["elsewhere"] is None
    # Not a key the platform can use: refused; clearing a required one and switching on: refused.
    assert (
        api.post(
            "/api/v2/finance/ad-imports",
            json={"tool_id": "google-ads", "enabled": True, "credentials": {"client_id": "nope"}},
            headers=headers(),
        ).status_code
        == 422
    )
    gap = api.post(
        "/api/v2/finance/ad-imports",
        json={"tool_id": "google-ads", "enabled": True, "credentials": {"developer_token": None}},
        headers=headers(),
    )
    assert gap.status_code == 422 and "Developer token" in gap.text
    assert api.get("/api/v2/finance/ad-accounts", params={"tool_id": "acme"}, headers=headers()).status_code == 404
    with store.transaction() as c:
        aid = SA.upsert_account(c, "google-ads", "google_ads", "5550001111", "Consumer", "USD", AT)
        SA.replace_spend(c, aid, "2026-01-01", "2026-12-31", [SA.SpendRow(AT[:10], "77", "Search", 4200, "USD")], AT)
    patched = answer(
        api.patch(f"/api/v2/finance/ad-accounts/{aid}", json={"bot_slug": "ops"}, headers=headers()), "FinanceAdAccount"
    )
    assert patched["bot_slug"] == "ops"
    assert (
        api.patch(f"/api/v2/finance/ad-accounts/{aid}", json={"bot_slug": "nobody"}, headers=headers()).status_code
        == 422
    )
    # A bot whose slug is not its id (a custom or renamed bot): its slug finds it, and the account keeps its id, the
    # teammate attribution reads (bot:<id>).
    from backend import hubdb

    with store.transaction() as c:
        hubdb.rename_bot(c, "ops", "paid-rental-ads")
    for ref in ("paid-rental-ads", "ops", "bot:ops"):
        got = api.patch(f"/api/v2/finance/ad-accounts/{aid}", json={"bot_slug": ref}, headers=headers())
        assert got.status_code == 200 and got.json()["bot_slug"] == "ops", (ref, got.text)
    assert (
        api.patch(
            f"/api/v2/finance/ad-accounts/{aid}", json={"bot_slug": "ops"}, headers=headers("cara-test")
        ).status_code
        == 403
    )
    cleared = api.patch(f"/api/v2/finance/ad-accounts/{aid}", json={"bot_slug": None}, headers=headers()).json()
    assert cleared["bot_slug"] is None
    run = answer(
        api.post("/api/v2/finance/ad-imports/run", json={"tool_id": "google-ads"}, headers=headers()),
        "FinanceAdAccounts",
    )
    assert run["import"]["run_requested"] and [a["external_id"] for a in run["accounts"]] == ["5550001111"]
    off = api.post("/api/v2/finance/ad-imports", json={"tool_id": "google-ads", "enabled": False}, headers=headers())
    assert off.json()["import"]["enabled"] is False and off.json()["import"]["run_requested"] is False


def test_platform_spend_stands_in_for_the_card_charge_never_both(books: Store):
    w = world(books)
    platform_spend(books, w["google_ads"], [("2026-10-03", 50_000), ("2026-10-14", 26_000)], "2026-10-01", "2026-10-15")
    platform_spend(books, w["meta_ads"], [("2026-10-05", 12_000)], "2026-10-01", "2026-10-15")
    with books.transaction() as c:
        # The card charges for that spend: the bot's own, filed under the Google Ads contact; a company card's, under
        # the names the card feeds give; and an ad bought elsewhere, which stays in the books' figure.
        spend(c, "6300", 40_000, day="2026-10-12", teammate="bot:paid-rental-ads", vendor=w["google_ads_vendor"])
        spend(c, "6300", 30_000, day="2026-10-12", vendor="GOOGLE *ADS 4421")
        spend(c, "6300", 9_000, day="2026-10-13", vendor="FACEBK *8FJ2KL")
        spend(c, "6300", 5_000, day="2026-10-13", vendor="Billboard Co")
    with books.read() as c:
        rows = rows_by_name(c, OWNER)
        google, meta, marketing = rows["Rental Google Ad Owner"], rows["Rental Social Ads Owner"], rows["Marketing"]
        gs, ms, mk = google["state"], meta["state"], marketing["state"]
        assert isinstance(gs, dict) and isinstance(ms, dict) and isinstance(mk, dict)
        assert google["platform"] == "google_ads" and meta["platform"] == "meta_ads" and marketing["platform"] == ""
        # The bot's budget: Google's 76,000 and not the 40,000 charge on top.
        assert gs["actual"] == 76_000 and gs["spent_from"] == "platform" and gs["as_of"] == AT
        assert gs["reported"] is None and mk["reported"] is None  # swapped: nothing beside it
        assert ms["actual"] == 12_000 and ms["spent_from"] == "platform"
        # The whole line names no platform, so it reads the books: the expense of record, every charge in it.
        assert mk["actual"] == 40_000 + 30_000 + 9_000 + 5_000 and mk["spent_from"] == "books" and mk["as_of"] is None
        # Pace: 76,000 over the 14.5 days from October 1 to the import's as_of (Oct 15 12:00), times 31.
        assert gs["pace_end"] == 162_483
        # Enforcement reads the books alone, and an ad budget only warns anyway.
        ctx = load(c, AT)
        assert budgeting.state(ctx, w["google"], date(2026, 10, 15)).actual == 40_000
        assert budgeting.state(ctx, w["marketing"], date(2026, 10, 15)).actual == 84_000
        # The metrics read the same, with the pace.
        m = reads.metric(c, OWNER, "budget_remaining", budget_id=w["google"], at=AT)
        assert m["value"] == 300_000 - 76_000 and m["pace_month_end"] == 162_483
        assert m["spent_from"] == "platform" and m["platform"] == "google_ads" and m["platform_as_of"] == AT
        pct = reads.metric(c, OWNER, "budget_pct_used", budget_id=w["marketing"], at=AT)
        assert pct["spent_from"] == "books" and pct["platform"] == ""


def google_state(store: Store, on: str | None = None) -> dict[str, object]:
    with store.read() as c:
        row = rows_by_name(c, OWNER, on=on)["Rental Google Ad Owner"]
        assert row["platform"] == "google_ads"
        found = row["state"]
        assert isinstance(found, dict)
        return found  # type: ignore[return-value]


@pytest.mark.parametrize("why", ["failed", "stale", "no bot", "EUR"])
def test_never_cut_without_the_platforms_figure(books: Store, why: str):
    """An import that failed or last succeeded over 12 hours ago, or an ad account with no bot or in another currency:
    the charges stay and the budget reads the books."""
    w = world(books)
    platform_spend(books, w["google_ads"], [("2026-10-03", 50_000)], "2026-10-01", "2026-10-15")
    with books.transaction() as c:
        spend(c, "6300", 40_000, day="2026-10-12", teammate="bot:paid-rental-ads", vendor=w["google_ads_vendor"])
        change = {
            "failed": "status='failed'",
            "stale": "last_import_at='2026-10-14T23:59:00.000000Z'",
        }.get(why)
        if change:
            c.execute(f"UPDATE fin_ad_imports SET {change} WHERE tool_id='gads'")
        elif why == "no bot":
            SA.set_bot(c, w["google_ads"], None, AT)
        else:
            c.execute("UPDATE fin_ad_accounts SET currency='EUR' WHERE id=?", (w["google_ads"],))
            c.execute("UPDATE fin_ad_spends SET currency='EUR' WHERE ad_account_id=?", (w["google_ads"],))
    g = google_state(books)
    assert g["actual"] == 40_000 and g["spent_from"] == "books" and g["as_of"] is None


def _money_account(c: sqlite3.Connection) -> str:
    book = str(c.execute("SELECT id FROM fin_books").fetchone()[0])
    c.execute(
        "INSERT INTO fin_money_accounts(id,book_id,kind,name,created_at,created_by) "
        "VALUES('ma-chk',?,'bank','Checking',?,?)",
        (book, AT, OWNER),
    )
    return book


def test_every_hold_at_the_platform_comes_out_card_ach_bill_and_order(books: Store):
    """The $3,000 ACH to Google (and a card authorization, a bill and an order line) is in the platform's figure: a
    covered month takes its hold out. A hold for another vendor stays."""
    w = world(books)
    platform_spend(books, w["google_ads"], [("2026-10-03", 50_000)], "2026-10-01", "2026-10-15")
    gv = w["google_ads_vendor"]
    with books.transaction() as c:
        book = _money_account(c)
        other = SAP.insert(
            c,
            "fin_contacts",
            {
                "id": "k-bill",
                "book_id": book,
                "name": "Billboard Co",
                "kind": "vendor",
                "created_at": AT,
                "created_by": OWNER,
                "updated_at": AT,
            },
        )
        c.execute(
            "INSERT INTO fin_feed_txns(id,money_account_id,provider_id,txn_date,amount,currency,counterparty,"
            "created_at,created_by) VALUES('t-card','ma-chk','p1','2026-10-12',-7000,'USD','GOOGLE *ADS 4421',?,?)",
            (AT, OWNER),
        )
        c.execute(
            "INSERT INTO fin_recipients(id,name,method,details_hash,contact_id,created_at,created_by) "
            "VALUES('r-g','Google Ads','ach','h',?,?,?)",
            (gv, AT, OWNER),
        )
        c.execute(
            "INSERT INTO fin_payments(id,book_id,action_id,idempotency_key,recipient_id,recipient_version,"
            "money_account_id,amount,currency,method,account_id,created_at,created_by) "
            "VALUES('p-ach',?,'a1','k1','r-g',1,'ma-chk',300000,'USD','ach',?,?,?)",
            (book, w["adv"], AT, OWNER),
        )
        for bid, vid in (("b-google", gv), ("b-other", other)):
            c.execute(
                "INSERT INTO fin_bills(id,book_id,vendor_id,bill_date,currency,created_at,created_by) "
                "VALUES(?,?,?,'2026-10-10','USD',?,?)",
                (bid, book, vid, AT, OWNER),
            )
        c.execute(
            "INSERT INTO fin_purchase_orders(id,book_id,vendor_id,po_date,currency,created_at,created_by) "
            "VALUES('po-google',?,?,'2026-10-10','USD',?,?)",
            (book, gv, AT, OWNER),
        )
        for source, sid, amount in (
            ("card", "t-card", 7_000),
            ("payment", "p-ach", 300_000),
            ("bill", "b-google:1", 4_000),
            ("purchase_order", "po-google:2", 3_000),
            ("bill", "b-other:1", 2_000),
        ):
            SB.insert_hold(
                c,
                budget_id=w["google"],
                amount=amount,
                currency="USD",
                source=source,
                source_id=sid,
                target="",
                held_on="2026-10-12",
                expires_at=None,
                by=OWNER,
                at=AT,
            )
    g = google_state(books)
    assert g["actual"] == 50_000 and g["held"] == 2_000 and g["spent_from"] == "platform"
    with books.read() as c:
        ctx = load(c, AT)
        assert budgeting.state(ctx, w["google"], date(2026, 10, 15)).held == 316_000  # enforcement: the books
    with books.transaction() as c:
        c.execute("UPDATE fin_ad_imports SET status='reconnect' WHERE tool_id='gads'")
    g = google_state(books)
    assert g["actual"] == 0 and g["held"] == 316_000 and g["spent_from"] == "books"  # nothing vanishes


def test_a_google_card_charge_over_an_ad_budget_is_not_declined_and_freezes_no_card(books: Store):
    from backend.modules.finance.finance import cards
    from backend.tests.helpers.finance_fixtures import FakeMercury, connect

    connect(books, FakeMercury())
    w = world(books)
    with books.transaction() as c:
        made = act(
            c,
            OWNER,
            "card_create",
            {"holder": "bot:paid-rental-ads", "budget_id": w["google"], "amount": 20_000, "provider_user_id": "u-ads"},
            at=AT,
        )
        assert made.status == "committed", made
        card = str(made.result["card_id"])
        # As if made before warn only: the data fix sets it to warn, and enforcement reads it as warn regardless.
        c.execute("UPDATE fin_budgets SET at_limit='decline' WHERE id=?", (w["google"],))
        spend(c, "6300", 310_000, day="2026-10-12", teammate="bot:paid-rental-ads", vendor=w["google_ads_vendor"])
        ctx = load(c, AT)
        assert budgeting.state(ctx, w["google"], date(2026, 10, 15)).at_limit
        verdict = budgeting.decide(ctx, w["google"], 5_000)
        assert verdict.allowed and verdict.action != "decline"
        hold = budgeting.place(
            ctx,
            budget_scope=w["google"],
            amount=5_000,
            currency="USD",
            source="card",
            source_id="auth-1",
            expires_at=None,
        )
        assert hold.allowed
        FA.drain_events(c, AT)
        status = c.execute("SELECT status FROM fin_cards WHERE id=?", (card,)).fetchone()[0]
        assert status == "active"
        assert cards.blocking_budget(ctx, w["google"], date(2026, 10, 15)) == ""
        # Paused at 0: still nothing stops it.
        assert act(c, OWNER, "budget_update", {"budget_id": w["google"], "amount": 0}, at=AT).status == "committed"
        assert c.execute("SELECT status FROM fin_cards WHERE id=?", (card,)).fetchone()[0] == "active"
        assert cards.blocking_budget(load(c, AT), w["google"], date(2026, 10, 15)) == ""


ORIGIN = "2026-10-01"


END = "2026-10-31"


def feed(
    store: Store, account_id: str, campaign: str, name: str, day: str, cents: int, clicks: int = 0, conv: float = 0.0
) -> None:
    """The platform's word for one campaign on one ad account for one day (a whole replace of the month)."""
    with store.transaction() as c:
        SA.upsert_campaign(c, account_id, campaign, name, ORIGIN, END, AT)
        SA.replace_spend(c, account_id, ORIGIN, END, [SA.SpendRow(day, campaign, name, cents, "USD", clicks, conv)], AT)


def feed_both(store: Store, account_id: str) -> None:
    """One import for account a: campaign cx (Fall sale) spent 600 on Oct 6 and cy (Spring sale) 400 on Oct 5."""
    with store.transaction() as c:
        SA.upsert_campaign(c, account_id, "cx", "Fall sale", ORIGIN, END, AT)
        SA.upsert_campaign(c, account_id, "cy", "Spring sale", ORIGIN, END, AT)
        rows = [
            SA.SpendRow("2026-10-06", "cx", "Fall sale", 60_000, "USD"),
            SA.SpendRow("2026-10-05", "cy", "Spring sale", 40_000, "USD"),
        ]
        SA.replace_spend(c, account_id, ORIGIN, END, rows, AT)


def campaign_id(store: Store, account_id: str) -> str:
    with store.read() as c:
        return SA.campaigns(c, account_id)[0].id


def line_of(c, entry_id: str) -> str:  # type: ignore[no-untyped-def]
    return str(
        c.execute(
            "SELECT id FROM fin_lines WHERE entry_id=? AND account_id=?", (entry_id, account(c, "6300"))
        ).fetchone()[0]
    )


def test_an_owner_change_resplits_the_platform_charge_and_undo_puts_it_back(books: Store):
    g = _ps_google(books)
    feed(books, g["a"], "c1", "Spring", "2026-10-05", 60_000)  # account a's bot: A
    feed(books, g["b"], "c2", "Fall", "2026-10-06", 40_000)  # account b's bot: B
    with books.transaction() as c:
        posted = spend(c, "6300", 100_000, day="2026-10-12", vendor=g["vendor"])
        line = line_of(c, str(posted["entry_id"]))
        assert ATT.in_force(c, line) is not None
        rows_before = c.execute("SELECT count(*) FROM fin_attributions WHERE line_id=?", (line,)).fetchone()[0]
        assert by_mate(c, "6300") == {A: 60_000, B: 40_000}  # 600 and 400 of 1000 is 6000 and 4000 basis points
    c2 = campaign_id(books, g["b"])
    with books.transaction() as c:
        assert act(c, OWNER, "campaign_owner_set", {"campaign_id": c2, "teammate": A}).status == "committed"
        in_force = ATT.in_force(c, line)
        assert in_force is not None and str(in_force["source"]) == "platform"
        assert [(s.teammate, s.share_bps) for s in ATT.parse_splits(str(in_force["splits"]))] == [(A, 10000)]
        # The re-split is one more row in the charge's history, not a copy of the one before.
        assert (
            c.execute("SELECT count(*) FROM fin_attributions WHERE line_id=?", (line,)).fetchone()[0] == rows_before + 1
        )
        assert by_mate(c, "6300") == {A: 100_000}
    with books.transaction() as c:
        assert act(c, OWNER, "campaign_owner_undo", {"campaign_id": c2}).status == "committed"
        in_force = ATT.in_force(c, line)
        assert in_force is not None
        assert [(s.teammate, s.share_bps) for s in ATT.parse_splits(str(in_force["splits"]))] == [(A, 6000), (B, 4000)]


C = "bot:rental-social-ad-owner"  # a sibling bot under the same boss, owning nothing in these tests


MANAGER = "bot:cmo"  # the boss of A, B and C


def campaign_by_external(store: Store, account_id: str, external: str) -> str:
    with store.read() as c:
        return next(x.id for x in SA.campaigns(c, account_id) if x.external_id == external)


def visible_ids(store: Store, reader: str, month: str = "2026-10") -> dict[str, set[str]]:
    """The campaigns one reader sees, read by each surface that names them: the GET route and its reader, the campaigns
    report, the campaign search kind. The three must agree."""
    first, last = CP.month_window(month)
    with store.read() as c:
        route = {x["id"] for x in CP.read(c, reader, month)["campaigns"]}
        report = {x["id"] for x in RD.report(c, reader, "campaigns", start=first, end=last)["rows"]}
        search = {x["id"] for x in RD.search(c, reader, kind="campaign", q="sale", filters={"month": month})["results"]}
    assert route == report == search, (reader, route, report, search)
    return {"ids": route}


def test_the_campaign_visibility_matrix_across_owners_managers_teams_and_full_detail(books: Store):
    g = _ps_google(books)
    feed(books, g["a"], "cx", "Fall sale", "2026-10-06", 0)  # zero spend this month: still listed, follows its owner
    feed(books, g["a"], "cy", "Spring sale", "2026-10-05", 40_000, clicks=9, conv=1.0)  # inherited: account a's bot A
    x = campaign_by_external(books, g["a"], "cx")
    y = campaign_by_external(books, g["a"], "cy")
    with books.transaction() as c:
        assert act(c, OWNER, "campaign_owner_set", {"campaign_id": x, "teammate": B}).status == "committed"
    # A teammate owner sees its own campaign; a manager sees everyone under it; another bot sees neither.
    assert visible_ids(books, B)["ids"] == {x}
    assert visible_ids(books, MANAGER)["ids"] == {x, y}
    assert visible_ids(books, C)["ids"] == set()
    # Full detail sees both.
    assert visible_ids(books, OWNER)["ids"] == {x, y}
    # A campaign owned by a team: a member of the team sees it, a bot outside the team does not.
    with books.transaction() as c:
        assert act(c, OWNER, "campaign_owner_set", {"campaign_id": x, "team": "sales"}).status == "committed"
    assert x in visible_ids(books, "bot:ten-0")["ids"]
    assert x not in visible_ids(books, "bot:finance-owner")["ids"]


def _bot_budget(store: Store, g: dict[str, str], teammate: str, parent: str) -> str:
    with store.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {
                "name": f"Google {teammate}",
                "teammate": teammate,
                "vendor": g["vendor"],
                "amount": 300_000,
                "account_id": g["adv"],
                "parent_id": parent,
                "at_limit": "warn",
            },
            at=AT,
        )
        assert made.status == "committed", made
        return str(made.result["budget_id"])


def _company_budget(store: Store, g: dict[str, str]) -> str:
    with store.transaction() as c:
        made = act(
            c,
            OWNER,
            "budget_create",
            {"name": "Marketing", "amount": 1_000_000, "account_id": g["adv"], "at_limit": "warn"},
            at=AT,
        )
        assert made.status == "committed", made
        return str(made.result["budget_id"])


def test_a_campaign_owner_is_charged_its_own_spend_and_nothing_is_counted_twice(books: Store):
    g = _ps_google(books)
    feed_both(books, g["a"])  # cx owned by B below; cy inherited: A
    x = campaign_by_external(books, g["a"], "cx")
    with books.transaction() as c:
        assert act(c, OWNER, "campaign_owner_set", {"campaign_id": x, "teammate": B}).status == "committed"
        spend(c, "6300", 100_000, day="2026-10-12", vendor=g["vendor"])  # the books' charge for the month: 1000
    company = _company_budget(books, g)
    budget_a = _bot_budget(books, g, A, company)
    budget_b = _bot_budget(books, g, B, company)
    with books.read() as c:
        ctx = load(c, AT)
        budgets = ctx.budgets()
        live = {
            "b": budgeting.actual(ctx, budgets[budget_b], "2026-10-01", "2026-10-31", live=True),
            "a": budgeting.actual(ctx, budgets[budget_a], "2026-10-01", "2026-10-31", live=True),
            "company": budgeting.actual(ctx, budgets[company], "2026-10-01", "2026-10-31", live=True),
        }
    assert live == {"b": 60_000, "a": 40_000, "company": 100_000}


def put(store: Store, account_id: str, rows: list[tuple[str, int]], start: str, end: str) -> None:
    """The platform's word for [start, end] on one ad account: one campaign's spend per (day, cents)."""
    with store.transaction() as c:
        SA.replace_spend(
            c, account_id, start, end, [SA.SpendRow(day, "c1", "Spring", cents, "USD") for day, cents in rows], AT
        )


def by_team(c: sqlite3.Connection, code: str) -> dict[str, int]:
    rows = c.execute(
        "SELECT team, sum(amount) FROM fin_rollups WHERE account_id=? GROUP BY team", (account(c, code),)
    ).fetchall()
    return {str(t): int(a) for t, a in rows if a}


def _line(c: sqlite3.Connection, entry_id: str, code: str) -> str:
    return str(
        c.execute(
            "SELECT id FROM fin_lines WHERE entry_id=? AND account_id=?", (entry_id, account(c, code))
        ).fetchone()[0]
    )


def test_a_charge_splits_by_each_bots_platform_spend_and_the_team_follows(books: Store):
    g = _ps_google(books)
    put(books, g["a"], [("2026-10-05", 60_000)], "2026-10-01", "2026-10-15")
    put(books, g["b"], [("2026-10-06", 40_000)], "2026-10-01", "2026-10-15")
    with books.transaction() as c:
        posted = spend(c, "6300", 100_000, day="2026-10-12", vendor=g["vendor"])
        line = _line(c, str(posted["entry_id"]), "6300")
        assert by_mate(c, "6300") == {A: 60_000, B: 40_000}  # 600 and 400 of 1000: 6000 and 4000 basis points
        assert by_team(c, "6300") == {"sales": 100_000}
        row = ATT.in_force(c, line)
        assert row is not None and str(row["source"]) == "platform" and row["rule_id"] is None
        assert [(s.teammate, s.share_bps) for s in ATT.parse_splits(str(row["splits"]))] == [(A, 6000), (B, 4000)]


def test_a_book_keeps_at_most_nine_bots_and_the_rest_joins_the_unattributed(books: Store):
    g = _ps_google(books)
    with books.transaction() as c:
        for n in range(10):  # ten-N spends (N+1) x 10.00 on its own account; ten-0 is the smallest
            aid = SA.upsert_account(c, "gads", "google_ads", f"9{n}", f"Ten {n}", "USD", AT)
            SA.set_bot(c, aid, f"ten-{n}", AT)
            SA.replace_spend(
                c, aid, "2026-10-01", "2026-10-15", [SA.SpendRow("2026-10-05", "c", "x", (n + 1) * 1_000, "USD")], AT
            )
        posted = spend(c, "6300", 100_000, day="2026-10-12", vendor=g["vendor"])
        row = ATT.in_force(c, _line(c, str(posted["entry_id"]), "6300"))
        assert row is not None
        mates = [s.teammate for s in ATT.parse_splits(str(row["splits"]))]
        assert len(mates) == 9 and "bot:ten-0" not in mates and "bot:ten-9" in mates


def test_a_restated_import_resplits_the_charge_with_one_history_row_and_an_identical_one_adds_none(books: Store):
    with books.transaction() as c:
        _bots(c)
    iid, net, insights = meta(books)
    insights["111"] = [{"campaign_id": "c1", "campaign_name": "Spring", "spend": "600", "date_start": "2026-10-05"}]
    insights["222"] = [{"campaign_id": "c2", "campaign_name": "Fall", "spend": "400", "date_start": "2026-10-06"}]
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"
    with books.transaction() as c:
        for ext, slug in (("111", "paid-rental-ads"), ("222", "rental-social-ad-owner")):
            aid = str(c.execute("SELECT id FROM fin_ad_accounts WHERE external_id=?", (ext,)).fetchone()[0])
            SA.set_bot(c, aid, slug, AT)
        vendor = SA.platform_contact(c, str(c.execute("SELECT id FROM fin_books").fetchone()[0]), "meta_ads")
        posted = spend(c, "6100", 100_000, day="2026-10-12", vendor=vendor)
        line = _line(c, str(posted["entry_id"]), "6100")
        assert by_mate(c, "6100") == {A: 60_000, SOCIAL: 40_000}
    insights["111"] = [{"campaign_id": "c1", "campaign_name": "Spring", "spend": "700", "date_start": "2026-10-05"}]
    insights["222"] = [{"campaign_id": "c2", "campaign_name": "Fall", "spend": "300", "date_start": "2026-10-06"}]
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"
    with books.read() as c:
        assert by_mate(c, "6100") == {A: 70_000, SOCIAL: 30_000}
        assert len(ATT.history(c, line)) == 2
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"
    with books.read() as c:
        assert len(ATT.history(c, line)) == 2  # the same spend again: no new row
