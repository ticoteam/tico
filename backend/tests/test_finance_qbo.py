"""QuickBooks Online (spec §3.4, §10): webhook signatures and relayed events, the HTTP client's retries and RequestIds, the
mapping of QuickBooks shapes, and the OAuth broker's contract with a fake HQ (the install's tokens live in the vault)."""

import base64
import hashlib
import hmac
import json
import urllib.parse
import uuid

import httpx
import pytest

from backend import hook_relay, outbound_http
from backend import trigger_presets as P
from backend.modules.finance.finance import books_link, books_sync
from backend.modules.finance.finance import qbo as QC
from backend.modules.finance.finance.core import mirror as M
from backend.modules.finance.finance.core import qbo as Q
from backend.modules.finance.finance.store import banking as SK
from backend.modules.finance.finance.store import ledger as SL
from backend.modules.finance.finance.store import mirror as SX
from backend.modules.finance.finance.store import tico as T
from backend.tests.helpers.finance_fixtures import AT, OWNER, books, finance_template, store
from pathlib import Path

LATER = "2026-10-15T12:40:00Z"
BASE = "https://updates.tico.team/v1/gateway"


def _sign(secret: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def test_a_wrong_intuit_or_xero_signature_is_refused_and_the_right_one_kept():
    body = b'{"eventNotifications":[]}'
    assert P.verify("intuit", {"intuit-signature": _sign("verifier", body)}, body, "verifier", 0) == (True, "")
    assert P.verify("intuit", {"intuit-signature": _sign("verifier", body)}, b'{"x":1}', "verifier", 0)[0] is False
    assert P.verify("intuit", {"intuit-signature": _sign("other", body)}, body, "verifier", 0)[0] is False
    assert P.verify("intuit", {}, body, "verifier", 0)[0] is False
    assert P.verify("xero", {"x-xero-signature": _sign("key", body)}, body, "key", 0) == (True, "")
    assert P.verify("xero", {"x-xero-signature": _sign("wrong", body)}, body, "key", 0)[0] is False


def _books_connection(store, cid: str = "conn-qb", company: str = "co_acme") -> None:
    with store.transaction() as c:
        SX.books_connection_insert(c, cid=cid, provider="quickbooks", name="Acme books", by=OWNER, at=AT)
        SX.set_books_settings(c, cid, {"provider": "quickbooks", "company_id": company})


def _envelope(**over) -> dict[str, object]:
    base = {
        "type": "tico.finance.webhook",
        "provider": "quickbooks",
        "company_id": "co_acme",
        "external_id": "evt-1",
        "payload": {"eventNotifications": []},
    }
    return {**base, **over}


def test_a_relayed_event_is_kept_once_for_the_company_it_names(books):
    _books_connection(books)
    with books.transaction() as c:
        assert books_sync.delivery(c, "intuit", _envelope()) == "kept"
        assert books_sync.delivery(c, "intuit", _envelope()) == "seen"  # a replay
        assert books_sync.delivery(c, "intuit", _envelope(company_id="co_other")) == "refused"  # not this company
        assert books_sync.delivery(c, "xero", _envelope()) == "refused"  # wrong provider
        assert books_sync.delivery(c, "intuit", _envelope(type="something.else")) == "refused"


def test_quickbooks_shapes_map_to_mirror_records_with_exact_money():
    bank = Q.account_record(
        {"Id": "55", "SyncToken": "2", "Name": "Checking", "AccountType": "Bank", "AcctNum": "1000", "Active": True}
    )
    assert bank is not None and (bank.code, bank.type, bank.subtype) == ("1000", "asset", "bank")
    assert Q.account_record({"Id": "56", "AccountType": "Not A Type"}) is None
    entry = Q.journal_record(
        {
            "Id": "777",
            "SyncToken": "1",
            "TxnDate": "2026-10-05",
            "PrivateNote": "Acme Software",
            "Line": [
                {
                    "Amount": "15.00",
                    "DetailType": "JournalEntryLineDetail",
                    "Description": "fee",
                    "JournalEntryLineDetail": {
                        "PostingType": "Debit",
                        "AccountRef": {"value": "55"},
                        "Entity": {"Type": "Vendor", "EntityRef": {"value": "9"}},
                    },
                },
                {
                    "Amount": "15.00",
                    "DetailType": "JournalEntryLineDetail",
                    "JournalEntryLineDetail": {"PostingType": "Credit", "AccountRef": {"value": "66"}},
                },
            ],
        }
    )
    assert [(line.account, line.amount, line.party) for line in entry.lines] == [
        ("Account:55", 1500, "Vendor:9"),
        ("Account:66", -1500, ""),
    ]
    cdc = Q.change_records({"CDCResponse": [{"QueryResponse": [{"Account": [{"Id": "55", "status": "Deleted"}]}]}]})
    assert cdc == [M.Ext("Account", "55", "", True)]


class Wire:
    """A fake QuickBooks transport: replies in order, and every request it was sent. The company's Preferences are
    answered here (a company that tracks a class on each line, unless `prefs` says otherwise), not from the replies, and
    are not counted as sent."""

    def __init__(self, *replies: QC.Reply, prefs: QC.Reply | None = None) -> None:
        self.replies, self.sent = list(replies), []
        self.prefs = prefs or QC.Reply(200, {"Preferences": {"AccountingInfoPrefs": {"ClassTrackingPerTxnLine": True}}})

    def __call__(self, method: str, url: str, headers: object, data: bytes | None) -> QC.Reply:
        if method == "GET" and "/preferences?" in url:
            return self.prefs
        self.sent.append((method, url, dict(headers), data))  # type: ignore[call-overload]
        return self.replies.pop(0)


def _client(wire: Wire, tokens=lambda force: "tok") -> QC.QuickBooks:
    return QC.QuickBooks("123", tokens, base="http://127.0.0.1:9", transport=wire, sleep=lambda s: None)


def test_a_401_takes_one_new_token_from_hq_and_the_call_is_tried_again():
    calls: list[bool] = []

    def tokens(force: bool) -> str:
        calls.append(force)
        return "new" if force else "old"

    wire = Wire(
        QC.Reply(401, {"Fault": {"Error": [{"Message": "expired"}]}}),
        QC.Reply(
            200,
            {
                "QueryResponse": {
                    "Account": [{"Id": "55", "Name": "Checking", "AccountType": "Bank", "AcctNum": "1000"}]
                }
            },
        ),
    )
    read = _client(wire, tokens).page("accounts", 1, 10)
    assert read.ok and len(read.records) == 1
    assert calls == [False, True]
    assert [sent[2]["Authorization"] for sent in wire.sent] == ["Bearer old", "Bearer new"]


def test_a_retried_write_carries_the_same_request_id_and_QuickBooks_amounts():
    body = {
        "date": "2026-10-05",
        "memo": "Acme Software",
        "source": "sync",
        "lines": [
            {"account": "Account:55", "party": "Vendor:9", "amount": 1500, "description": "fee", "classes": {}},
            {"account": "Account:66", "party": "", "amount": -1500, "description": "", "classes": {}},
        ],
    }
    wire = Wire(QC.Reply(0), QC.Reply(200, {"JournalEntry": {"Id": "777", "SyncToken": "0"}}))
    client = _client(wire)
    first = client.send("journal.create", body, "outbox-key-1")
    second = client.send("journal.create", body, "outbox-key-1")
    assert first.ok is False and first.final is False  # no answer: tried again later
    assert second.ok and (second.kind, second.external_id, second.revision) == ("JournalEntry", "777", "0")
    want = f"requestid={uuid.uuid5(QC.NAMESPACE, 'outbox-key-1')}"
    assert all(want in url for _, url, _, _ in wire.sent)
    sent = json.loads(wire.sent[1][3] or b"{}")
    debit, credit = sent["Line"]
    assert debit["Amount"] == "15.00" and debit["JournalEntryLineDetail"]["PostingType"] == "Debit"
    assert debit["JournalEntryLineDetail"]["Entity"]["EntityRef"]["value"] == "9"
    assert credit["Amount"] == "15.00" and credit["JournalEntryLineDetail"]["PostingType"] == "Credit"


class FakeHQ:
    """HQ's broker answers, given to the Gateway link's call in place of the network (what the install sends and gets)."""

    def __init__(self, *answers: object) -> None:
        self.answers, self.calls = list(answers), []

    def as_link_call(self):  # type: ignore[no-untyped-def]
        def call(link, method, path, body=None, idempotency=None, *, area="hooks", **_):  # type: ignore[no-untyped-def]
            self.calls.append({"base": link.base, "area": area, "path": path, "body": body})
            answer = self.answers.pop(0)
            if callable(answer):  # a step that changes the vault before HQ answers
                answer = answer()
            if isinstance(answer, Exception):
                raise answer
            return answer

        return call


def _tokens(access: str, refresh: str, expires: str = "2026-10-15T12:30:00Z") -> dict[str, object]:
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": expires,
        "refresh_expires_at": "2026-12-01T00:00:00Z",
        "realm_id": "123",
        "tenant_id": None,
    }


def _link() -> hook_relay.Link:
    return hook_relay.Link("gk_test", BASE, "fp")


def test_claim_stores_the_pair_in_the_vault_and_refresh_rotates_it_before_use(books, monkeypatch):
    hq = FakeHQ(_tokens("access-1", "ref-1"), _tokens("access-2", "ref-2", "2026-10-15T13:30:00Z"))
    monkeypatch.setattr(hook_relay.Link, "call", hq.as_link_call())
    vault = books.credential_vault
    cid = books_link.connect_claim(
        books,
        vault,
        _link(),
        provider="quickbooks",
        company_id="co_acme",
        claim_id="clm_1",
        name="Acme books",
        by=OWNER,
        now=AT,
    )
    with books.read() as c:
        settings = SX.books_settings(c, cid)
        assert T.credential_secret(c, vault, str(settings["refresh"])) == "ref-1"
        # Ids, not secrets. Each fake secret has a non-hex letter, so no random uuid id can contain it.
        assert "ref-1" not in json.dumps(settings) and "access-1" not in json.dumps(settings)
    assert books_link.access_token(books, vault, _link(), cid, "quickbooks", now=AT) == "access-1"  # not due: no call
    assert hq.calls[0]["base"] == "https://updates.tico.team/v1" and hq.calls[0]["area"] == "finance"
    assert hq.calls[0]["path"] == "oauth/quickbooks/claim" and len(hq.calls) == 1
    with books.read() as c:
        old_refresh = str(SX.books_settings(c, cid)["refresh"])
    assert books_link.access_token(books, vault, _link(), cid, "quickbooks", now=LATER) == "access-2"
    assert hq.calls[1]["path"] == "oauth/quickbooks/refresh" and hq.calls[1]["body"] == {
        "company_id": "co_acme",
        "refresh_token": "ref-1",
    }
    with books.read() as c:
        settings = SX.books_settings(c, cid)
        assert T.credential_secret(c, vault, str(settings["refresh"])) == "ref-2"
        assert not T.credential_exists(c, old_refresh)


def test_a_refused_refresh_asks_for_a_reconnect_once_and_nothing_retries_it(books, monkeypatch):
    hq = FakeHQ(
        _tokens("acc-1", "ref-1"), hook_relay.Failed("reconnect_required", 409, {"error": "reconnect_required"})
    )
    monkeypatch.setattr(hook_relay.Link, "call", hq.as_link_call())
    vault = books.credential_vault
    cid = books_link.connect_claim(
        books,
        vault,
        _link(),
        provider="quickbooks",
        company_id="co_acme",
        claim_id="clm_2",
        name="Acme books",
        by=OWNER,
        now=AT,
    )
    with pytest.raises(books_link.ReconnectRequired):
        books_link.access_token(books, vault, _link(), cid, "quickbooks", now=LATER, force=True)
    with books.read() as c:
        assert SX.books_status(c, cid) == "reconnect"
    assert [call["path"] for call in hq.calls] == ["oauth/quickbooks/claim", "oauth/quickbooks/refresh"]


def test_disconnect_drops_the_vault_rows_only_after_hq_confirms(books, monkeypatch):
    hq = FakeHQ(_tokens("acc-1", "ref-1"), {"ok": True, "disconnected": True})
    monkeypatch.setattr(hook_relay.Link, "call", hq.as_link_call())
    vault = books.credential_vault
    cid = books_link.connect_claim(
        books,
        vault,
        _link(),
        provider="quickbooks",
        company_id="co_acme",
        claim_id="clm_3",
        name="Acme books",
        by=OWNER,
        now=AT,
    )
    with books.read() as c:
        before = dict(SX.books_settings(c, cid))
    books_link.drop(books, vault, _link(), cid, by=OWNER)
    assert hq.calls[1]["path"] == "oauth/quickbooks/disconnect"
    with books.read() as c:
        assert not T.credential_exists(c, str(before["access"]))
        assert not T.credential_exists(c, str(before["refresh"]))
        assert SX.books_status(c, cid) == "disconnected"


def test_relayed_quickbooks_events_are_kept_for_the_realm_the_connection_holds(books):
    _books_connection(books)
    with books.transaction() as c:
        SX.set_books_settings(c, "conn-qb", {"realm_id": "123"})
    with books.transaction() as c:
        assert (
            books_sync.delivery(
                c,
                "intuit",
                _envelope(external_id="evt-cloud", payload={"cloudEvents": [{"intuitaccountid": "123", "id": "a"}]}),
            )
            == "kept"
        )
        assert (
            books_sync.delivery(
                c, "intuit", _envelope(external_id="evt-other", payload={"cloudEvents": [{"intuitaccountid": "999"}]})
            )
            == "refused"
        )
        assert (
            books_sync.delivery(
                c,
                "intuit",
                _envelope(
                    external_id="evt-mixed",
                    payload={"cloudEvents": [{"intuitaccountid": "123"}, {"intuitaccountid": "999"}]},
                ),
            )
            == "refused"
        )
        assert (
            books_sync.delivery(
                c, "intuit", _envelope(external_id="evt-legacy", payload={"eventNotifications": [{"realmId": "123"}]})
            )
            == "kept"
        )
        assert books_sync.delivery(c, "intuit", _envelope(external_id="evt-junk", payload={"events": []})) == "refused"


CLOUD = {
    "specversion": "1.0",
    "id": "e-1",
    "source": "//intuit.com/qbo",
    "type": "qbo.bill.created.v1",
    "time": "2026-10-15T12:30:00Z",
    "intuitentityid": "9",
    "intuitaccountid": "123",
    "data": {},
}
LEGACY = {"eventNotifications": [{"realmId": "123", "dataChangeEvent": {"entities": []}}]}


def _realm_123(books) -> None:
    _books_connection(books)
    with books.transaction() as c:
        SX.set_books_settings(c, "conn-qb", {"realm_id": "123"})


def test_a_relayed_quickbooks_event_naming_another_realm_is_refused_in_either_shape(books, monkeypatch):
    _realm_123(books)
    rung: list[int] = []
    monkeypatch.setattr(books_sync, "ring", lambda: rung.append(1))
    other = {**CLOUD, "intuitaccountid": "999"}
    with books.transaction() as c:
        assert books_sync.delivery(c, "intuit", _envelope(external_id="evt-o1", payload=other)) == "refused"
        assert books_sync.delivery(c, "intuit", _envelope(external_id="evt-o2", payload=[CLOUD, other])) == "refused"
        assert (
            books_sync.delivery(c, "intuit", _envelope(external_id="evt-o3", payload=LEGACY)) == "kept"
        )  # its own realm
    assert rung == [1]


def test_documents_and_settlements_map_to_mirror_records_with_their_accounts_and_links():
    items = Q.item_accounts([{"Id": "7", "ExpenseAccountRef": {"value": "66"}, "IncomeAccountRef": {"value": "40"}}])
    bill = Q.records(
        "Bill",
        [
            {
                "Id": "12",
                "SyncToken": "3",
                "DocNumber": "B-12",
                "TxnDate": "2026-10-05",
                "DueDate": "2026-11-05",
                "TotalAmt": "30.50",
                "VendorRef": {"value": "9"},
                "PrivateNote": "seats",
                "Line": [
                    {
                        "Amount": "15.25",
                        "DetailType": "ItemBasedExpenseLineDetail",
                        "Description": "seat",
                        "ItemBasedExpenseLineDetail": {"ItemRef": {"value": "7"}},
                    },
                    {
                        "Amount": "15.25",
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "Description": "fee",
                        "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "55"}},
                    },
                    {"Amount": "30.50", "DetailType": "SubTotalLineDetail"},
                ],
            }
        ],
        items,
    )[0]
    assert isinstance(bill, M.Document) and bill.ext == M.Ext("Bill", "12", "3")
    assert (bill.party, bill.number, bill.day, bill.due, bill.total) == (
        "Vendor:9",
        "B-12",
        "2026-10-05",
        "2026-11-05",
        3050,
    )
    assert [(line.account, line.amount) for line in bill.lines] == [("Account:66", 1525), ("Account:55", 1525)]
    paid = Q.records(
        "BillPayment",
        [
            {
                "Id": "30",
                "SyncToken": "1",
                "TxnDate": "2026-10-12",
                "TotalAmt": "15.25",
                "VendorRef": {"value": "9"},
                "CheckPayment": {"BankAccountRef": {"value": "35"}},
                "Line": [{"Amount": "15.25", "LinkedTxn": [{"TxnType": "Bill", "TxnId": "12"}]}],
            }
        ],
    )[0]
    assert isinstance(paid, M.Settlement)
    assert (paid.party, paid.bank, paid.total, paid.links) == ("Vendor:9", "Account:35", 1525, (("Bill:12", 1525),))
    assert Q.records("Bill", [{"Id": "12", "SyncToken": "4", "status": "Deleted"}]) == [M.Ext("Bill", "12", "4", True)]


def test_withheld_rehearsal_writes_stay_visible_and_are_not_sent(books):
    _books_connection(books)
    with books.transaction() as c:
        SL.set_book_mode(c, SL.book(c).id, "mirror", "conn-qb")  # type: ignore[union-attr]
        SK.outbox_add(
            c,
            connection_id="conn-qb",
            action_id="",
            op="journal.create",
            payload={"date": "2026-10-05", "memo": "x", "source": "sync", "lines": []},
            key="rehearse-1",
            by=OWNER,
            at=AT,
        )
    assert books_sync.withhold(books, now=AT) == 1
    assert books_sync.withhold(books, now=AT) == 0
    with books.read() as c:
        row = c.execute("SELECT status, last_error FROM fin_outbox WHERE idempotency_key='rehearse-1'").fetchone()
    assert tuple(row) == ("withheld", books_sync.REHEARSAL_WHY)


def test_a_bill_made_here_is_posted_as_an_expense_on_its_account_with_its_vendor_and_number():
    wire = Wire(QC.Reply(200, {"Bill": {"Id": "901", "SyncToken": "0"}}))
    sent = _client(wire).send(
        "bill.create",
        {
            "party": "Vendor:9",
            "number": "B-77",
            "day": "2026-10-05",
            "due": "2026-11-05",
            "memo": "",
            "lines": [{"account": "Account:2", "amount": 1500, "description": "seats"}],
        },
        "bill-key",
    )
    assert (sent.ok, sent.kind, sent.external_id) == (True, "Bill", "901")
    body = json.loads(wire.sent[0][3] or b"{}")
    assert body["VendorRef"] == {"value": "9"} and body["DocNumber"] == "B-77" and body["DueDate"] == "2026-11-05"
    assert body["Line"] == [
        {
            "DetailType": "AccountBasedExpenseLineDetail",
            "Amount": "15.00",
            "Description": "seats",
            "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "2"}},
        }
    ]


def test_voids_and_payments_are_the_quickbooks_writes_they_name_and_apply_to_what_they_settle():
    wire = Wire(
        QC.Reply(200, {"Invoice": {"Id": "901", "SyncToken": "2"}}),
        QC.Reply(200, {"Bill": {"Id": "902", "SyncToken": "1"}}),
        QC.Reply(200, {"Payment": {"Id": "903", "SyncToken": "0"}}),
        QC.Reply(200, {"BillPayment": {"Id": "904", "SyncToken": "0"}}),
    )
    client = _client(wire)
    assert client.send("invoice.void", {"ext": "Invoice:901", "revision": "1"}, "void-1").ok
    assert client.send("bill.void", {"ext": "Bill:902", "revision": "0"}, "void-2").ok
    paid = client.send(
        "payment.invoice",
        {
            "party": "Customer:4",
            "bank": "Account:1",
            "total": 2000,
            "day": "2026-10-12",
            "memo": "",
            "links": [["Invoice:12", 2000]],
        },
        "pay-1",
    )
    settled = client.send(
        "payment.bill",
        {
            "party": "Vendor:9",
            "bank": "Account:1",
            "total": 1500,
            "day": "2026-10-12",
            "memo": "",
            "links": [["Bill:12", 1500]],
        },
        "pay-2",
    )
    assert (paid.kind, paid.external_id) == ("Payment", "903") and (settled.kind, settled.external_id) == (
        "BillPayment",
        "904",
    )
    void_invoice, void_bill, received, sent_bill = wire.sent
    assert "/invoice?" in void_invoice[1] and "operation=void" in void_invoice[1]
    assert json.loads(void_invoice[3] or b"{}") == {"Id": "901", "SyncToken": "1"}
    assert "operation=delete" in void_bill[1] and json.loads(void_bill[3] or b"{}") == {"Id": "902", "SyncToken": "0"}
    got = json.loads(received[3] or b"{}")
    assert (got["CustomerRef"], got["DepositToAccountRef"], got["TotalAmt"]) == (
        {"value": "4"},
        {"value": "1"},
        "20.00",
    )
    assert got["Line"] == [{"Amount": "20.00", "LinkedTxn": [{"TxnId": "12", "TxnType": "Invoice"}]}]
    got = json.loads(sent_bill[3] or b"{}")
    assert got["PayType"] == "Check" and got["CheckPayment"] == {"BankAccountRef": {"value": "1"}}
    assert got["Line"] == [{"Amount": "15.00", "LinkedTxn": [{"TxnId": "12", "TxnType": "Bill"}]}]


def test_a_credit_memo_settles_nothing_itself_its_applications_come_as_payments():
    items = Q.item_accounts([{"Id": "7", "IncomeAccountRef": {"value": "40"}}])
    memo = Q.document_record(
        {
            "Id": "20",
            "SyncToken": "1",
            "DocNumber": "CM-20",
            "TxnDate": "2026-10-10",
            "TotalAmt": "5.00",
            "CustomerRef": {"value": "4"},
            "Line": [
                {
                    "Amount": "5.00",
                    "DetailType": "SalesItemLineDetail",
                    "Description": "consulting",
                    "SalesItemLineDetail": {"ItemRef": {"value": "7"}},
                    "LinkedTxn": [{"TxnType": "Invoice", "TxnId": "12"}],
                }
            ],
        },
        "CreditMemo",
        items,
    )
    assert (memo.party, memo.total, memo.links) == ("Customer:4", 500, ())


WRITE_OFF = {
    "party": "Customer:4",
    "account": "Account:2",
    "day": "2026-10-12",
    "memo": "Uncollectible",
    "total": 2000,
    "invoice": "Invoice:12",
}


def test_a_write_off_is_one_credit_memo_billed_by_the_bad_debt_item_that_sells_to_its_account():
    wire = Wire(
        QC.Reply(200, {"QueryResponse": {"Item": [{"Id": "7", "IncomeAccountRef": {"value": "2"}}]}}),
        QC.Reply(200, {"CreditMemo": {"Id": "901", "SyncToken": "0"}}),
    )
    sent = _client(wire).send("writeoff.create", WRITE_OFF, "wo-key")
    assert (sent.ok, sent.kind, sent.external_id) == (True, "CreditMemo", "901")
    memo = json.loads(wire.sent[1][3] or b"{}")
    assert memo["CustomerRef"] == {"value": "4"} and memo["TxnDate"] == "2026-10-12"
    line = memo["Line"][0]
    assert line["SalesItemLineDetail"] == {"ItemRef": {"value": "7"}, "Qty": 1, "UnitPrice": "20.00"}
    assert line["Amount"] == "20.00" and "LinkedTxn" not in line and len(memo["Line"]) == 1
    assert f"requestid={uuid.uuid5(QC.NAMESPACE, 'wo-key')}" in wire.sent[1][1]


def test_a_retry_finds_a_bill_the_cut_off_call_made_by_its_tico_reference_and_says_when_it_cannot_tell():
    body = {
        "party": "Vendor:9",
        "number": "B-77",
        "day": "2026-10-05",
        "due": "2026-11-05",
        "memo": "seats",
        "lines": [{"account": "Account:2", "amount": 1500, "description": "seats"}],
    }
    marker = f"[tico:{uuid.uuid5(QC.NAMESPACE, 'bill-key')}]"
    wire = Wire(
        QC.Reply(0),
        QC.Reply(200, {"QueryResponse": {"Bill": [{"Id": "901", "SyncToken": "0", "PrivateNote": f"seats {marker}"}]}}),
    )
    client = _client(wire)
    assert client.send("bill.create", body, "bill-key").ok is False
    assert json.loads(wire.sent[0][3] or b"{}")["PrivateNote"] == f"seats {marker}"
    found = client.find("bill.create", body, "bill-key")
    assert found is not None and (found.ok, found.kind, found.external_id, found.revision) == (True, "Bill", "901", "0")
    assert "TxnDate = '2026-10-05'" in urllib.parse.unquote_plus(wire.sent[1][1])
    assert (
        Q.document_record(
            {
                "Id": "901",
                "SyncToken": "0",
                "PrivateNote": f"seats {marker}",
                "TxnDate": "2026-10-05",
                "TotalAmt": "15.00",
                "VendorRef": {"value": "9"},
                "Line": [],
            },
            "Bill",
            {},
        ).memo
        == "seats"
    )

    assert _client(Wire(QC.Reply(200, {"QueryResponse": {}}))).find("bill.create", body, "bill-key") is None
    unknown = _client(Wire(QC.Reply(400, {"Fault": {"Error": [{"Message": "bad query"}]}}))).find(
        "bill.create", body, "bill-key"
    )
    assert unknown is not None and unknown.final is True and unknown.error.startswith("UNKNOWN")
    assert unknown.unknown is True
    retry = _client(Wire(QC.Reply(503, {}))).find("bill.create", body, "bill-key")
    assert retry is not None and retry.ok is False and retry.final is False
    full = [{"Id": str(n), "PrivateNote": "someone else"} for n in range(1000)]
    capped = _client(Wire(QC.Reply(200, {"QueryResponse": {"Bill": full}}))).find("bill.create", body, "bill-key")
    assert capped is not None and capped.final is True and capped.unknown is True


def test_a_credit_applied_to_an_invoice_is_a_payment_of_nothing_that_links_the_invoice_and_the_credit():
    wire = Wire(QC.Reply(200, {"Payment": {"Id": "930", "SyncToken": "0"}}))
    sent = _client(wire).send(
        "credit.apply",
        {
            "invoice": "Invoice:12",
            "credit": "CreditMemo:20",
            "party": "Customer:4",
            "amount": 500,
            "day": "2026-10-11",
            "memo": "",
            "marker": "",
        },
        "ca-1",
    )
    assert (sent.ok, sent.kind, sent.external_id) == (True, "Payment", "930")
    got = json.loads(wire.sent[0][3] or b"{}")
    assert got["TotalAmt"] == "0.00" and got["CustomerRef"] == {"value": "4"}
    assert got["Line"] == [
        {"Amount": "5.00", "LinkedTxn": [{"TxnId": "12", "TxnType": "Invoice"}]},
        {"Amount": "5.00", "LinkedTxn": [{"TxnId": "20", "TxnType": "CreditMemo"}]},
    ]
    pay = Q.settlement_record(
        {
            "Id": "30",
            "SyncToken": "1",
            "TxnDate": "2026-10-11",
            "TotalAmt": "0",
            "CustomerRef": {"value": "4"},
            "Line": got["Line"],
        },
        "Payment",
    )
    assert (pay.total, pay.links, pay.credits) == (0, (("Invoice:12", 500),), (("CreditMemo:20", 500),))


def test_a_taxed_invoice_keeps_its_tax_apart_from_its_lines():
    items = Q.item_accounts([{"Id": "7", "IncomeAccountRef": {"value": "40"}}])
    doc = Q.document_record(
        {
            "Id": "12",
            "SyncToken": "0",
            "DocNumber": "I-12",
            "TxnDate": "2026-10-05",
            "TotalAmt": "105.00",
            "CustomerRef": {"value": "4"},
            "TxnTaxDetail": {"TotalTax": "5.00"},
            "Line": [
                {
                    "Amount": "100.00",
                    "DetailType": "SalesItemLineDetail",
                    "SalesItemLineDetail": {"ItemRef": {"value": "7"}},
                }
            ],
        },
        "Invoice",
        items,
    )
    assert (doc.total, doc.tax) == (10500, 500)


def test_a_quickbooks_payroll_expenses_account_is_marked_payroll_and_an_ordinary_expense_is_not():
    base = {"Id": "7", "SyncToken": "1", "Name": "Payroll expenses", "AccountType": "Expense", "Active": True}
    assert Q.account_record({**base, "AccountSubType": "PayrollExpenses"}).payroll is True
    assert Q.account_record({**base, "AccountSubType": "OtherMiscellaneousServiceExpense"}).payroll is False


class _CutShort(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"Fault": '
        raise httpx.ReadError("connection dropped")


def test_a_write_whose_429_is_cut_short_is_unknown_and_sent_once(monkeypatch):
    posts: list[str] = []

    def cut(request: httpx.Request) -> httpx.Response:
        posts.append(request.method)
        return httpx.Response(429, headers={"Retry-After": "1"}, stream=_CutShort())

    monkeypatch.setattr(outbound_http, "TRANSPORT", httpx.MockTransport(cut))
    waits: list[float] = []
    client = QC.QuickBooks("123", lambda force: "tok", base="https://qb.example", sleep=waits.append)
    assert client._call("POST", "invoice", body={"Line": []}).status == 0
    assert posts == ["POST"] and waits == []


def test_a_record_in_another_currency_carries_its_currency_even_at_a_rate_of_one():
    row = {
        "Id": "5",
        "SyncToken": "0",
        "TxnDate": "2026-10-10",
        "TotalAmt": "5.00",
        "CustomerRef": {"value": "4"},
        "CurrencyRef": {"value": "EUR"},
        "ExchangeRate": "1",
        "Line": [],
    }
    [made] = Q.records("Invoice", [row], {})
    assert isinstance(made, M.Document) and made.ext.currency == "EUR"


FIXTURES = Path(__file__).parent / "fixtures" / "vendors"


def recorded(name):
    """A fixture's recorded answers, with its source note required."""
    data = json.loads((FIXTURES / name).read_text())
    assert isinstance(data.get("_source"), str) and data["_source"], f"{name} has no source note"
    return {key: value for key, value in data.items() if key != "_source"}


def test_a_quickbooks_account_is_read_by_its_entity_fields():
    [made] = Q.records("Account", [recorded("quickbooks_answers.json")["account"]])
    assert (made.code, made.name, made.type, made.subtype, made.active) == ("1100", "Checking", "asset", "bank", True)
    assert (made.ext.kind, made.ext.external_id, made.ext.revision) == ("Account", "35", "0")


def test_a_quickbooks_vendor_is_a_vendor_with_its_email():
    [made] = Q.records("Vendor", [recorded("quickbooks_answers.json")["vendor"]])
    assert (made.kind, made.name, made.emails, made.active) == (
        "vendor",
        "Acme Supplies",
        ("billing@acme.example",),
        True,
    )
    assert (made.ext.kind, made.ext.external_id, made.ext.revision) == ("Vendor", "56", "1")


def test_a_quickbooks_change_feed_deletion_keeps_only_its_identity():
    [made] = Q.records("Vendor", [recorded("quickbooks_answers.json")["deleted_vendor"]])
    assert isinstance(made, M.Ext)
    assert (made.kind, made.external_id, made.revision, made.deleted) == ("Vendor", "57", "2", True)
