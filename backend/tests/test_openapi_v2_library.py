"""The answers the web app's Library queries read declare (backend/api_schemas/files.py, inbound.py,
email_sending.py, api_answers/webhooks.py), checked against what the routes return: each route the typed web client calls
(web/src/features/library/queries.ts) answers its declared shape, and each field the web reads from it is declared."""

import re

import pytest

from backend.tests.helpers.api import headers
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.inbound import no_live_inbound, page, seed  # noqa: F401 - fixture
from backend.tests.helpers.openapi_v2 import conforms, undeclared
from backend.tests.helpers.webhooks import URL, net  # noqa: F401 - fixture


@pytest.fixture
def call(api):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, who="ana-test", key=None, reads=(), **kw):
        """`reads`: the fields the web reads (a path with [] for any item), each declared, not let through an open
        object untyped."""
        sent = headers(who) | ({"Idempotency-Key": key} if key else {})
        response = getattr(api, method)(path, headers=sent, **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        loose = {re.sub(r"\[\d+\]", "[]", f) for f in undeclared(response.json(), schema, document)}
        # A field is undeclared with what it holds, or under a parent that is (an untyped array or open object).
        missing = sorted(
            f
            for f in loose
            for r in reads
            if f == r or r.startswith((f + ".", f + "[")) or f.startswith((r + ".", r + "["))
        )
        assert missing == [], (operation, missing)
        return response.json()

    return check


def test_a_files_info_and_versions_answer_their_declared_shape(api, call):
    """Info is the file's row and nothing else: the edit, upload and link answers keep their own shape."""
    _, attempt = turn(api)
    fid = publish(api, attempt).json()["file"]["id"]
    shown = call(
        "getBotFile",
        "get",
        f"/api/v2/files/{fid}/info",
        who="ben-test",
        reads=["$.file.id", "$.file.title", "$.file.may_edit"],
    )
    assert shown["file"]["id"] == fid and shown["file"]["may_edit"] is True
    listed = call(
        "listFileVersions",
        "get",
        f"/api/v2/files/{fid}/versions",
        who="ben-test",
        reads=[
            f"$.versions[].{k}"
            for k in ("version", "current", "name", "size", "mime", "actor", "created_at", "url", "signed")
        ],
    )
    (first,) = listed["versions"]
    assert listed["file"] == fid and first["version"] == 1 and first["current"] is True
    assert first["signed"] is None and first["media_state"] in ("ready", "pending", "none")


def test_the_inboxes_messages_and_a_code_answer_their_declared_shape(api, call):
    """A message's flags are the 0/1 its table stores, and a code says it is untrusted."""
    svc = seed(api)
    svc.ingest(page())
    inboxes = call("listInboundInboxes", "get", "/api/v2/inbound/inboxes", reads=["$.inboxes"])["inboxes"]
    assert {i["inbox_id"] for i in inboxes} == {"ibx_a", "ibx_b", "ibx_c"}
    assert {i["audience"] for i in inboxes} == {"company"} and all(i["group_id"] is None for i in inboxes)
    (message,) = call("listInboundMessages", "get", "/api/v2/inbound/messages", reads=["$.messages"])["messages"]
    assert message["has_code"] == 1 and message["spam"] == 0
    read = call("readInboundMessage", "get", f"/api/v2/inbound/messages/{message["message_id"]}")
    assert "123456" in read["text"]
    code = call("readInboundCode", "get", f"/api/v2/inbound/messages/{message["message_id"]}/code")
    assert code == {"code": "123456", "untrusted": True}


def test_a_new_inbox_answers_its_id(api, call):
    svc = seed(api)

    def remote(method, path, body=None):
        return {
            "inbox_id": "ibx_new",
            "kind": "email",
            "name": body["name"],
            "address": "agent-acme-login@acme.example",
            "state": "active",
            "created_by": body["created_by"],
            "period_end": None,
            "cancel_pending": 0,
        }

    svc.remote = remote
    made = call(
        "createInboundInbox",
        "post",
        "/api/v2/inbound/inboxes",
        json={"kind": "email", "name": "Login"},
        reads=["$.inbox_id"],
    )
    assert made["inbox_id"] == "ibx_new"


def test_a_webhooks_secret_is_declared_where_it_is_shown_once(api, call, net):
    """A create and a rotate show the secret once; a replay of the create says so and shows none."""
    sent = {"name": "Acme hook", "url": URL, "events": ["*"]}
    once = call("createWebhook", "post", "/api/v2/webhooks", json=sent, key="hook-once", reads=["$.webhook.secret"])
    assert once["webhook"]["secret"] and once["webhook"]["replayed"] is False
    replay = call("createWebhook", "post", "/api/v2/webhooks", json=sent, key="hook-once")
    assert replay["webhook"]["replayed"] is True and "secret" not in replay["webhook"]
    rotated = call("rotateWebhookSecret", "post", f"/api/v2/webhooks/{once['webhook']['id']}/rotate", json={})
    assert rotated["webhook"]["secret"] and rotated["webhook"]["secret"] != once["webhook"]["secret"]


def test_a_phone_request_list_answers_the_inbound_services_rows(api, call):
    """The rows come from the inbound service (tico-services inbound/requests.py view): a quoted one carries its price
    and expiry, an asked-for one nulls in their place."""
    svc = seed(api)
    row = {
        "request_id": "req_a",
        "name": "Front desk",
        "state": "requested",
        "created_by": "human:ana",
        "created_at": 1790000000.5,
        "updated_at": 1790000000.5,
        "country": "US",
        "duration_days": 30,
        "price_micros": None,
        "quoted_until": None,
        "accepted_by": None,
        "approved_by": None,
        "approved_at": None,
        "inbox_id": None,
    }
    quoted = {**row, "request_id": "req_b", "state": "quoted", "price_micros": 2500000, "quoted_until": 1790003600.0}
    svc.remote = lambda method, path, body=None: {"phone_requests": [row, quoted], "next": None}
    listed = call(
        "listInboundPhoneRequests",
        "get",
        "/api/v2/inbound/phone-requests",
        reads=[f"$.phone_requests[].{k}" for k in ("request_id", "name", "state", "price_micros", "quoted_until")],
    )
    assert [r["price_micros"] for r in listed["phone_requests"]] == [None, 2500000]


def test_the_sending_policy_answers_each_layer_as_saved_and_the_one_in_effect(api, call):
    """A layer that saved nothing is empty, its mode absent so the layer above applies; the policy in effect has every
    setting, and the layer each one comes from."""
    reads = ["$.company.mode", "$.company.daily_cap", "$.effective.mode", "$.effective.blocked_recipients"]
    inherited = call("getEmailSendingPolicy", "get", "/api/v2/email/sending-policy", reads=reads)
    assert inherited["company"] == {} and inherited["effective"]["mode"] == "ask_first"
    assert inherited["effective"]["company_restrictions_set"] is False
    saved = call(
        "setEmailSendingPolicy",
        "put",
        "/api/v2/email/sending-policy",
        json={"mode": "never", "daily_cap": 5, "blocked_recipients": ["rival.example"]},
        reads=reads,
    )
    assert saved["company"]["mode"] == "never" and saved["company"]["updated_by"] == "human:ana"
    assert saved["effective"]["sources"]["mode"] == "company" and saved["effective"]["blocked_recipients"] == [
        "rival.example"
    ]
    path = "/api/v2/bots/ops/email-sending-policy"
    own = ["$.bot.mode"]
    assert "mode" not in call("getBotEmailSendingPolicy", "get", path, reads=own)["bot"]
    set_ = call("setBotEmailSendingPolicy", "put", path, json={"mode": "ask_first"}, reads=own)
    assert set_["bot"]["mode"] == "ask_first" and set_["effective"]["mode"] == "never"  # the company's Never holds
    back = call("setBotEmailSendingPolicy", "put", path, json={"inherit": True}, reads=own)
    assert back["bot"] == {}
