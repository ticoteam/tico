"""The Finance tab's reads cut to the viewer: the balance sheet and sources are the owner's unless granted, transactions
and cards follow the lines a manager, a plain bot or a granted bot sees, the transactions cursor pages without gaps or
repeats, the P&L serves day columns and the expenses view by team or teammate, and only the owner views as others."""

import json

import pytest

from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import reads as FR
from backend.modules.finance.finance import tab as TB
from backend.modules.finance.finance.actions import FinanceError
from backend.modules.finance.finance.store import banking as SK
from backend.tests.helpers.api import get, headers
from backend.tests.helpers.finance_fixtures import (
    AT,
    OWNER,
    _seed,
    account,
    act,
    books,
    finance_template,
    open_views,
    spend,
    store,
)
from backend.tests.helpers.finance_tab import _bank


def _all(c, viewer, **kw):
    """Every transaction row through the cursor, a page of `limit` at a time."""
    rows, cursor = [], None
    for _ in range(50):
        page = FR.transactions(c, viewer, cursor=cursor, at=AT, **kw)
        rows += page["rows"]
        cursor = page["next"]
        if not cursor:
            return rows
    raise AssertionError("the cursor never ended")


def test_balance_sheet_and_sources_are_the_owners_unless_granted(books):
    with books.transaction() as c:
        ids = _bank(c)
        spend(c, "6100", 2_000)
        sheet = FR.balance_sheet(c, OWNER, at=AT)
        bank = next(r for r in sheet["assets"] if r["code"] == "1000")
        assert bank["balance"] == -2_000 and bank["sources"][0]["provider_balance"] == 90_000
        cards = next(r for r in sheet["liabilities"] if r["code"] == "2101")
        assert cards["balance"] == 4_600 and cards["entry_sources"] == ["card"]
        t = sheet["totals"]
        assert t["asset"] == t["liability"] + t["equity"] and not sheet["scoped"]
        for who in ("human:ben", "human:cara", "bot:coder"):
            with pytest.raises(FinanceError):
                FR.balance_sheet(c, who, at=AT)
            with pytest.raises(FinanceError):
                FR.sources(c, who, at=AT)
        act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "bs_lines", "account_ids": [ids["cards_gl"]]})
        part = FR.balance_sheet(c, "human:cara", at=AT)
        assert [r["code"] for r in part["liabilities"]] == ["2101"] and part["assets"] == [] and part["equity"] == []
        assert part["scoped"]
        groups = {g["group"]: g for g in FR.sources(c, OWNER, at=AT)["groups"]}
        assert groups["banks"]["count"] == 1 and groups["cards"]["count"] == 1
        assert groups["cards"]["rows"][0]["cards"] == {"active": 2}
        assert groups["banks"]["rows"][0]["feed"] == {"new": 1}
        assert any(a["who"] == "human:cara" for a in groups["cards"]["rows"][0]["access"])
        act(c, OWNER, "view_grant", {"subject": "bot:coder", "what": "sources"})
        only = FR.sources(c, "bot:coder", group="banks", at=AT)["groups"]
        assert [g["count"] for g in only][:2] == [1, 1] and only[1]["rows"] == []


def test_transactions_and_cards_follow_the_lines_each_viewer_sees(books):
    with books.transaction() as c:
        ids = _bank(c)
        spend(c, "6100", 700, team="web", teammate="bot:coder", day="2026-10-05")
        spend(c, "6100", 800, team="sales", day="2026-10-06")
        owner = _all(c, OWNER, limit=50)
        assert [(r["kind"], r["amount"]) for r in owner] == [
            ("feed", -500),
            ("feed", -3_400),
            ("feed", -1_200),
            ("entry", 800),
            ("entry", 700),
        ]
        assert all("raw" not in str(r) for r in owner)
        assert owner[2]["lines"][0]["tags"] == {"teammate": "human:eve", "team": "web"}
        cara = _all(c, "human:cara")  # leads Web: eve's card, the coder's line; no bank, no sales
        assert sorted((r["kind"], r["amount"]) for r in cara) == [("entry", 700), ("feed", -1_200)]
        assert _all(c, "human:ben") == cara  # Eng covers Web
        dan = _all(c, "human:dan")
        assert [(r["kind"], r["amount"]) for r in dan] == [("feed", -3_400), ("entry", 800)]
        coder = _all(c, "bot:coder")  # a plain bot: its own line only
        assert [(r["kind"], r["amount"]) for r in coder] == [("entry", 700)]
        act(
            c, OWNER, "view_grant", {"subject": "bot:coder", "what": "expenses", "whose": "team", "whose_team": "sales"}
        )
        granted = _all(c, "bot:coder")
        assert sorted((r["kind"], r["amount"]) for r in granted) == [("entry", 700), ("entry", 800), ("feed", -3_400)]
        assert sorted(x["last4"] for x in FR.cards(c, OWNER, at=AT)["cards"]) == ["1111", "2222"]
        assert [x["id"] for x in FR.cards(c, "human:cara", at=AT)["cards"]] == [ids["eve"]]
        assert [x["id"] for x in FR.cards(c, "human:eve", at=AT)["cards"]] == [ids["eve"]]
        assert FR.cards(c, "human:fay", at=AT)["cards"] == []
        card = FR.cards(c, "human:eve", at=AT)["cards"][0]
        assert card["limit"] == 50_000 and not {"number", "pan", "cvc"} & set(card)
        assert _all(c, OWNER, money_account_id=ids["bank"]) == owner[:1]
        assert [r["amount"] for r in _all(c, OWNER, q="supplies")] == [-3_400, -1_200]
        assert [r["amount"] for r in _all(c, OWNER, status="new")] == [-500]


def test_the_transactions_cursor_pages_without_gaps_or_repeats(books):
    with books.transaction() as c:
        _bank(c)
        for i in range(23):
            spend(
                c,
                "6100" if i % 2 else "5100",
                100 + i,
                team="web" if i % 3 else "sales",
                day=f"2026-10-{1 + i % 9:02d}",
            )
        for viewer in (OWNER, "human:cara", "human:dan"):
            whole = FR.transactions(c, viewer, limit=200, at=AT)
            assert whole["next"] is None
            for size in (1, 3, 7):
                paged = _all(c, viewer, limit=size)
                assert [r["id"] for r in paged] == [r["id"] for r in whole["rows"]]
        with pytest.raises(FinanceError):
            FR.transactions(c, OWNER, cursor="not-a-cursor", at=AT)


def test_a_cursor_names_no_line_the_viewer_cannot_see(books):
    """The entry scan stops below a full page of feed rows. Where it stopped goes into the cursor: a feed row the viewer
    sees, never the Sales line it last read for a Web lead, and paging still hands back every row once, in order."""
    with books.transaction() as c:
        ids = _bank(c)
        bank_gl = account(c, "1000")
        assert act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "bs_lines", "account_ids": [bank_gl]})
        sales = [str(spend(c, "6100", 500 + i, team="sales", day="2026-10-13")["entry_id"]) for i in range(5)]
        for i in range(4):
            SK.insert(
                c,
                "fin_feed_txns",
                {
                    "money_account_id": ids["bank"],
                    "provider_id": f"fee-{i}",
                    "txn_date": "2026-10-15",
                    "amount": -10 - i,
                    "currency": "USD",
                    "status": "new",
                    "counterparty": "Example Fee",
                    "created_at": AT,
                    "created_by": "system:finance",
                },
            )
        hidden = {
            str(r[0]) for r in c.execute(f"SELECT id FROM fin_lines WHERE entry_id IN ({','.join('?' * 5)})", sales)
        }
        page = FR.transactions(c, "human:cara", limit=2, at=AT)
        assert page["next"] and not hidden & set(TB.decode_cursor(page["next"]))
        whole = FR.transactions(c, "human:cara", limit=200, at=AT)["rows"]
        assert not hidden & {r["id"] for r in whole}
        assert [r["id"] for r in _all(c, "human:cara", limit=2)] == [r["id"] for r in whole]


def test_access_shows_each_viewer_their_part_and_only_the_owner_views_as(books):
    with books.transaction() as c:
        act(
            c,
            "human:cara",
            "view_grant",
            {"subject": "human:eve", "what": "expenses", "whose": "team", "whose_team": "web"},
        )
        owner = FR.access(c, OWNER, at=AT)
        assert owner["can_view_as"] and {"human:ana", "human:gus", "bot:coder"} <= {
            m["teammate"] for m in owner["teammates"]
        }
        mates = {m["teammate"]: m for m in owner["teammates"]}
        assert mates["human:ana"]["default"] == "everything" and mates["human:cara"]["default"] == "team_expenses"
        assert len(mates["human:eve"]["grants"]) == 1
        # A manager (Ben leads Engineering, so Web under it too) sees his own row and his teams', never Sales.
        ben = FR.access(c, "human:ben", at=AT)
        assert {m["teammate"] for m in ben["teammates"]} == {
            "human:ben",
            "human:cara",
            "human:eve",
            "human:fay",
            "bot:finance-owner",
            "bot:coder",
        }
        assert not ben["can_view_as"]
        mine = next(m for m in ben["teammates"] if m["teammate"] == "human:ben")
        assert mine["default"] == "team_expenses" and mine["rights"] == []
        assert next(m for m in ben["teammates"] if m["teammate"] == "human:cara")["rights"] is None
        eve = FR.access(c, "human:eve", at=AT)
        assert [m["teammate"] for m in eve["teammates"]] == ["human:eve"] and not eve["can_view_as"]
        assert [g["subject"] for g in eve["teammates"][0]["grants"]] == ["human:eve"]
        assert act(c, OWNER, "right_grant", {"teammate": "human:fay", "right": "finance.admin"}).status == "committed"
        fay = [m["teammate"] for m in FR.access(c, "human:fay", at=AT)["teammates"]]
        owner = {m["teammate"] for m in FR.access(c, OWNER, at=AT)["teammates"]}
        assert fay == ["human:fay"] and {"human:ana", "human:gus", "bot:coder"} <= owner  # finance.admin adds no view
        assert FR.view_as(c, OWNER, "human:cara", at=AT) == "human:cara"
        with pytest.raises(FinanceError):
            FR.view_as(c, "human:ben", "human:cara", at=AT)
        with pytest.raises(FinanceError):
            FR.view_as(c, OWNER, "human:nobody", at=AT)


def test_tab_routes_answer_in_the_callers_view(api):
    store = api.app.state.store
    with store.transaction() as c:
        assert FA.ensure_setup(c, store.settings.owner_email)
    assert {g["group"] for g in get(api, "finance/sources")["groups"]} >= {"banks", "cards", "tico"}
    assert "totals" in get(api, "finance/balance-sheet") and "rows" in get(api, "finance/transactions")
    assert "cards" in get(api, "finance/cards") and get(api, "finance/access")["can_view_as"]
    assert len(get(api, "finance/pnl?period=week&start=2026-10-01&end=2026-10-31")["columns"]) >= 4
    get(api, "finance/balance-sheet", token="ben-test", expected=403)
    get(api, "finance/sources", token="ben-test", expected=403)
    assert get(api, "finance/access", token="ben-test")["can_view_as"] is False
    get(api, "finance/pnl?view_as=human:nobody", expected=404)
    get(api, "finance/pnl?view_as=human:ana", token="ben-test", expected=403)


# The Finance tab's later asks, cut to the viewer: the owner edits the view defaults; the expenses view filters by
# several teams and teammates, bots or people, and Unattributed (company-wide viewers only); a line opens per vendor
# with how it was paid and next month's projection; budgets read at a date; Sources' sync / disconnect / map are a
# finance admin's; Mercury's users are for teammates who may issue cards, emails masked and only for whoever sees
# everything; view_as reaches lines, expenses and budgets.
OCT = ("2026-10-01", "2026-10-31")


def test_only_the_owner_edits_view_defaults_and_unbacked_grants_are_suspended(books):
    with books.transaction() as c:
        spend(c, "6100", 1_000, team="web", teammate="human:eve")
        grant = act(
            c,
            "human:cara",
            "view_grant",
            {"subject": "human:eve", "what": "expenses", "whose": "team", "whose_team": "web"},
        )
        assert grant.status == "committed"
        assert act(c, "human:cara", "view_defaults_set", {"member": "none"}).code == "denied"
        assert act(c, OWNER, "view_defaults_set", {}).code == "invalid"
        assert act(c, OWNER, "view_defaults_set", {"member": "everything"}).code == "invalid"
        done = act(c, OWNER, "view_defaults_set", {"member": "none", "manager": "own_expenses"})
        assert done.status == "committed"
        assert done.result["defaults"] == {"manager": "own_expenses", "member": "none", "manager_payroll": "totals"}
        assert done.result["suspended_grants"] == [grant.result["grant_id"]]
        assert FR.access(c, OWNER, at=AT)["defaults"]["member"] == "none"
        assert FR.pnl(c, "human:eve", *OCT, view="expenses", at=AT)["expense"] == [0]  # her own spend is gone


def test_sources_actions_are_a_finance_admins_and_mercury_users_are_cut_to_the_viewer(books):
    with books.transaction() as c:
        ids = _bank(c)
        cid = SK.insert(
            c,
            "fin_connections",
            {
                "provider": "mercury",
                "purpose": "bank",
                "status": "active",
                "name": "Mercury",
                "created_at": AT,
                "created_by": OWNER,
            },
        )
        SK.update(c, "fin_money_accounts", ids["bank"], {"connection_id": cid})
        SK.set_provider_users(
            c,
            cid,
            [
                {"id": "user-ana", "name": "Ana Acme", "email": "ana@acme.example"},
                {"id": "user-eve", "name": "Eve Acme", "email": "eve@acme.example"},
            ],
            AT,
        )
        users = FR.provider_users(c, OWNER, at=AT)["users"]
        assert [(u["id"], u["name"], u["email"]) for u in users] == [
            ("user-ana", "Ana Acme", "a•••@acme.example"),
            ("user-eve", "Eve Acme", "e•••@acme.example"),
        ]
        with pytest.raises(FinanceError):
            FR.provider_users(c, "human:ben", at=AT)
        act(c, OWNER, "right_grant", {"teammate": "human:ben", "right": "finance.cards"})
        assert {u["email"] for u in FR.provider_users(c, "human:ben", at=AT)["users"]} == {None}

        assert act(c, "human:ben", "connection_sync", {"connection_id": cid}).code == "denied"
        assert act(c, OWNER, "connection_sync", {"connection_id": cid}).result["next_sync_at"] == AT
        asset = str(
            act(c, OWNER, "account_create", {"code": "1010", "name": "Acme savings", "type": "asset"}).result[
                "account_id"
            ]
        )
        assert (
            act(c, OWNER, "connection_map", {"money_account_id": ids["bank"], "account_id": ids["cards_gl"]}).code
            == "invalid"
        )
        assert (
            act(c, OWNER, "connection_map", {"money_account_id": ids["bank"], "account_id": account(c, "1000")}).status
            == "committed"
        )
        # N7: a finance admin acts only on sources they see (finance.admin grants no view).
        act(c, OWNER, "right_grant", {"teammate": "human:dan", "right": "finance.admin"})
        to_savings = {"money_account_id": ids["bank"], "account_id": asset}
        assert act(c, "human:dan", "connection_map", to_savings).code == "denied"  # no sources view
        assert act(c, "human:dan", "connection_sync", {"connection_id": cid}).code == "denied"
        act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "sources"})
        assert act(c, "human:dan", "connection_map", to_savings).code == "not_found"  # nor the bank line
        assert act(c, "human:dan", "connection_disconnect", {"connection_id": cid}).code == "not_found"
        act(c, OWNER, "view_grant", {"subject": "human:dan", "what": "bs_lines", "account_ids": [account(c, "1000")]})
        assert act(c, "human:dan", "connection_map", to_savings).code == "not_found"  # nor the savings line
        assert act(c, "human:dan", "connection_sync", {"connection_id": cid}).status == "committed"
        moved = act(c, OWNER, "connection_map", to_savings)
        assert moved.status == "committed" and moved.result["account_id"] == asset
        SK.insert(
            c,
            "fin_outbox",
            {"connection_id": cid, "op": "card_sync", "idempotency_key": "o1", "created_at": AT, "created_by": OWNER},
        )
        assert act(c, OWNER, "connection_disconnect", {"connection_id": cid}).code == "conflict"
        c.execute("UPDATE fin_outbox SET status='sent'")
        assert act(c, OWNER, "connection_disconnect", {"connection_id": cid}).result["status"] == "disconnected"
        assert FR.provider_users(c, OWNER, at=AT)["users"] == []
        assert act(c, OWNER, "connection_sync", {"connection_id": cid}).code == "conflict"
        sheet = FR.balance_sheet(c, OWNER, at=AT)
        assert sheet["closed_through"] is None
        act(c, OWNER, "close_period", {"month": "2026-09"})
        assert FR.balance_sheet(c, OWNER, at=AT)["closed_through"] == "2026-09-30"


def test_a_finance_admin_adds_no_view_of_its_own_so_emails_tax_ids_and_sync_errors_stay_with_the_owner(books):
    """finance.admin is rights (§7.4), not view (§7.5): Fay, an admin with payables, reads the vendor's tax id last 4,
    the Mercury emails and the failed-sync inbox only as the owner would, which is not at all here."""
    with books.transaction() as c:
        ids = _bank(c)
        cid = SK.insert(
            c,
            "fin_connections",
            {
                "provider": "mercury",
                "purpose": "bank",
                "status": "error",
                "name": "Mercury",
                "last_error": "token expired",
                "created_at": AT,
                "created_by": OWNER,
            },
        )
        SK.update(c, "fin_money_accounts", ids["bank"], {"connection_id": cid})
        SK.set_provider_users(c, cid, [{"id": "user-eve", "name": "Eve Acme", "email": "eve@acme.example"}], AT)
        made = act(c, OWNER, "contact_create", {"name": "Acme Supplies", "kind": "vendor", "tax_id": "98-7654321"})
        assert made.status == "committed", made
        assert act(c, OWNER, "right_grant", {"teammate": "human:fay", "right": "finance.admin"}).status == "committed"
        assert act(c, OWNER, "view_grant", {"subject": "human:fay", "what": "payables"}).status == "committed"
    with books.read() as c:
        assert FR.provider_users(c, OWNER, at=AT)["users"][0]["email"] == "e•••@acme.example"
        assert FR.provider_users(c, "human:fay", at=AT)["users"][0]["email"] is None
        assert [x["id"] for x in FR.inbox(c, OWNER, kind="sync_failed", at=AT)["items"]] == [cid]
        assert FR.inbox(c, "human:fay", kind="sync_failed", at=AT)["items"] == []
        for who, last4 in ((OWNER, "4321"), ("human:fay", None)):
            row = next(x for x in FR.contacts(c, who, at=AT)["contacts"] if x["name"] == "Acme Supplies")
            assert row["tax_id_last4"] == last4, who
        assert [m["teammate"] for m in FR.access(c, "human:fay", at=AT)["teammates"]] == ["human:fay"]


def test_the_bills_address_and_a_books_disconnect_are_actions_only_a_finance_admin_may_ask_for(books):
    """Spec §5: the bills address and a books connection's local part change only through actions. A teammate without
    finance.admin is refused; a bad address is refused with its reason."""
    with books.transaction() as c:
        assert act(c, "human:dan", "bills_address_set", {"address": "bills@acme.example"}).code == "denied"
        assert act(c, OWNER, "bills_address_set", {"address": "not-an-address"}).code == "invalid"
        assert act(c, OWNER, "bills_address_set", {"address": "Bills@Acme.example"}).status == "committed"
        assert act(c, "human:dan", "books_disconnect", {"connection_id": "nope"}).code == "denied"
        assert act(c, OWNER, "books_disconnect", {"connection_id": "nope"}).code == "not_found"
    with books.read() as c:
        assert FR.bills_email(c) == "bills@acme.example"


def test_view_as_reaches_lines_and_budgets_and_only_for_the_owner(api):
    store = api.app.state.store
    with store.transaction() as c:
        from backend.modules.finance.finance import actions as FA

        assert FA.ensure_setup(c, store.settings.owner_email)
        open_views(c)  # ben sees his own expenses, so viewing as him reads something
        line = account(c, "6100")
    for path in (f"finance/lines/{line}", "finance/budgets"):
        get(api, f"{path}?view_as=human:ben")
        get(api, f"{path}?view_as=human:ana", token="ben-test", expected=403)
    assert get(api, "finance/budgets?at=2026-12-15")["on"] == "2026-12-15"
    picked = get(api, "finance/pnl?view=expenses&teammates=human:ben&teammates=human:ana&who=people")["filter"]
    assert picked["teammates"] == ["human:ben", "human:ana"] and picked["who"] == "people"
    lined = get(api, f"finance/lines/{line}?teammates=human:ben&teammates=human:ana&who=people")["filter"]
    assert lined == {"teams": [], "teammates": ["human:ben", "human:ana"], "who": "people", "unattributed": False}
    assert "rows" in get(api, "finance/transactions?teammates=human:ben&who=people")
    get(api, "finance/transactions?teams=nope", expected=404)
    get(api, "finance/transactions?who=nobody", expected=422)
    get(api, "finance/mercury-users", token="ben-test", expected=403)
    assert get(api, "finance/mercury-users")["users"] == []


def test_each_column_of_a_lines_breakdown_adds_up_to_its_projection(books):
    import random

    rng = random.Random(7)
    mates = {
        "human:eve": "web",
        "human:fay": "web",
        "human:gus": "sales",
        "bot:coder": "web",
        "": "eng",
        "human:ben": "",
    }
    with books.transaction() as c:
        for _ in range(60):
            mate = rng.choice(sorted(mates))
            code = rng.choice(["4000", "5100", "6100", "6900"])
            amount = rng.randint(101, 9_999) * (-1 if code == "4000" else 1)
            spend(
                c,
                code,
                amount,
                day=f"2026-{rng.randint(4, 10):02d}-{rng.randint(1, 28):02d}",
                team=mates[mate],
                teammate=mate,
                vendor=rng.choice(["acme-tools", "acme-cloud", ""]),
            )
        assert (
            act(
                c,
                OWNER,
                "projection_set",
                {"account_id": account(c, "4000"), "month": "2026-11", "teammate": "human:gus", "amount": 9_000},
            ).status
            == "committed"
        )
        assert (
            act(
                c,
                OWNER,
                "projection_set",
                {"account_id": account(c, "6100"), "month": "2026-11", "team": "web", "amount": 7_777},
            ).status
            == "committed"
        )
        for viewer in (OWNER, "human:ben", "human:cara"):
            for code in ("4000", "5000", "5100", "6000", "6100", "6900"):
                if viewer != OWNER and code == "4000":
                    continue
                got = FR.line_detail(c, viewer, account(c, code), *OCT, at=AT)
                total = got["next_month"]["projection"] or 0
                for by, rows in got["next_by"].items():
                    assert sum(rows.values()) == total, (viewer, code, by, rows, total)


def test_a_projection_is_shared_out_by_largest_remainder():
    keys = [("l", v, "", "") for v in ("a", "b", "c")]
    assert list(FR._largest_remainder(10, dict.fromkeys(keys, 1)).values()) == [4, 3, 3]
    assert list(FR._largest_remainder(10, dict(zip(keys, (1, 2, 3)))).values()) == [2, 3, 5]
    assert list(FR._largest_remainder(2, dict.fromkeys(reversed(keys), 1)).values()) == [0, 1, 1]  # ties by key


def test_only_a_request_that_returns_a_private_line_leaves_a_row_and_only_one(api):
    """Spec 7.5: a full read of a private line is written to events, once per request; a read that returns no private
    line writes nothing. Eve holds full detail of account 6900: her P&L and the line's own detail return it and leave one
    row each; a metric and a contact search do not return it and leave none. Every other route follows the same rule: a
    row exactly when the answer carries the line. The owner's requests add none."""
    from backend.modules.finance.finance import actions as FA
    from backend.tests.helpers.finance_fixtures import _seed

    store = api.app.state.store
    with store.transaction() as c:
        _seed(c)
        assert FA.ensure_setup(c, store.settings.owner_email)
        open_views(c)  # eve sees her own expenses, so her P&L has the line
        private = account(c, "6900")
        payload = {"account_id": private, "private": True, "full_detail": ["human:eve"]}
        done = act(c, OWNER, "private_lines_set", payload)
        assert done.status == "committed"

    def rows(actor):
        with store.read() as c:
            return c.execute(
                "SELECT COUNT(*) FROM events WHERE action='finance.private_read' AND actor=?", (actor,)
            ).fetchone()[0]

    def eve(method, path):
        before = rows("human:eve")
        if method == "GET":
            r = api.get(path, headers=headers("eve-test"))
        else:
            r = api.post(
                path,
                json={"kind": "private_lines_set", "payload": payload, "dry_run": True},
                headers=headers("eve-test"),
            )
        assert r.status_code < 500, (path, r.text)
        return r, rows("human:eve") - before

    for path in ("/api/v2/finance/pnl", f"/api/v2/finance/lines/{private}"):
        r, added = eve("GET", path)
        assert r.status_code == 200 and private in r.text, (path, r.text[:300])
        assert added == 1, path
    with store.read() as c:
        last = c.execute(
            "SELECT target FROM events WHERE action='finance.private_read' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert last[0] == private
    for path in ("/api/v2/finance/metrics/cash", "/api/v2/finance/search?kind=contact"):
        r, added = eve("GET", path)  # cash is the owner's unless granted: a 403 returns no line either
        assert r.status_code in (200, 403) and private not in r.text, (path, r.text[:300])
        assert added == 0, path
    for method, path in (
        ("GET", "/api/v2/finance/search?kind=entry"),
        ("GET", "/api/v2/finance/tax/sales-tax.csv?year=2026"),
        ("GET", "/api/v2/finance/close/2026-10"),
        ("GET", f"/api/v2/finance/actions/{done.action_id}"),
        ("POST", "/api/v2/finance/actions"),
    ):
        r, added = eve(method, path)
        assert added == int(r.status_code < 400 and private in r.text), (path, r.status_code, r.text[:300])
    before = rows(OWNER)
    api.get("/api/v2/finance/close/2026-10", headers=headers("ana-test"))
    api.get("/api/v2/finance/pnl", headers=headers("ana-test"))
    assert rows(OWNER) == before == 0


def test_only_the_owner_reads_who_the_finance_approver_is(books):
    with books.transaction() as c:
        assert TB.access(c, OWNER)["finance_approver"] is None
        assert act(c, OWNER, "finance_approver_set", {"approver": "human:dan"}).status == "committed"
        assert TB.access(c, OWNER)["finance_approver"] == "human:dan"
        assert TB.access(c, "human:dan")["finance_approver"] is None


def test_the_finance_approver_is_the_owner_until_the_owner_names_a_person(books):
    """Spec §16: the finance approver is the owner by default, with a setting to name one person. Only the owner sets it,
    and a bot can't be named."""
    from backend.modules.finance.finance.context import load

    with books.transaction() as c:
        assert load(c, AT).approver_setting() == ""
        assert act(c, "human:dan", "finance_approver_set", {"approver": "human:dan"}).code == "denied"
        assert act(c, OWNER, "finance_approver_set", {"approver": "bot:coder"}).code == "invalid"
        assert act(c, OWNER, "finance_approver_set", {"approver": "human:dan"}).status == "committed"
        assert load(c, AT).approver_setting() == "human:dan"
        assert act(c, OWNER, "finance_approver_set", {"approver": ""}).status == "committed"
        assert load(c, AT).approver_setting() == ""
