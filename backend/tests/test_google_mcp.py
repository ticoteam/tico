"""Google MCP transport: JSON-RPC parsing, fallback cache, mode switching, gmail_live and gcal_live integration."""

import base64
import email.mime.base
import email.mime.multipart
import email.mime.text
import json
import os
import time

import httpx
import pytest

from backend import google_mcp, google_tokens, mcp_client
from backend import gmail_live as G
from backend.modules.channels.calendar import gcal_live as C
from backend.store import Problem
from backend.tests.helpers.gmail_live import BOX, gmail_http


@pytest.fixture(autouse=True)
def _clean_mcp(monkeypatch):
    """Reset MCP state for each test."""
    google_mcp.clear_cache()
    monkeypatch.delenv("TICO_GOOGLE_MCP", raising=False)
    yield
    google_mcp.clear_cache()


@pytest.fixture
def minted(monkeypatch):
    calls = []

    def token(c, mailbox, service, write=False):
        calls.append((mailbox, service, write))
        return "mcp-token"

    monkeypatch.setattr(google_tokens, "token", token)
    return calls


def _answer(monkeypatch, outcome):
    """google_mcp.mcp_call answers `outcome`, or raises it when it is an exception."""

    def call(*a, **kw):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(google_mcp, "mcp_call", call)


def _gmail_answers(monkeypatch, outcome):
    """MCP is on and google_mcp.gmail answers every tool with `outcome`, or raises it when it is an exception."""
    monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
    tried = []

    def gmail(tool, args, **kw):
        tried.append(tool)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(google_mcp, "gmail", gmail)
    return tried


def _reply(monkeypatch, status, content=b"", *, text=None, content_type=None):
    """Every outbound HTTP call gets one reply with this status and body."""
    from backend import outbound_http

    class Reply:
        ok = 200 <= status < 300
        headers = {"content-type": content_type} if content_type else {}

    reply = Reply()
    reply.status, reply.content = status, content
    reply.text = content.decode() if text is None else text
    monkeypatch.setattr(outbound_http, "send", lambda *a, **kw: reply)


def _b64(msg):
    return base64.urlsafe_b64encode(msg.as_bytes()).rstrip(b"=").decode()


def _mime(text="Hello", **headers):
    """A plain-text email, base64url as Gmail takes it; header names use _ for -."""
    msg = email.mime.text.MIMEText(text)
    for name, value in headers.items():
        msg[name.replace("_", "-")] = value
    return _b64(msg)


def _fallback(*a, **kw):
    raise google_mcp.McpFallback()


OK_LABELS = {"result": {"structuredContent": {"labels": []}}}
FORBIDDEN = {"error": {"code": 403, "message": "forbidden"}}
UNAVAILABLE = Problem("google_mcp_unavailable", "nope", 502)


class TestMcpClientMessage:
    @pytest.mark.parametrize(
        "body, content_type, request_id, expected",
        [
            (
                json.dumps({"jsonrpc": "2.0", "id": "abc", "result": {"ok": True}}),
                "application/json",
                "abc",
                {"ok": True},
            ),
            (
                "data: " + json.dumps({"jsonrpc": "2.0", "id": "req1", "result": {"data": 1}}),
                "text/event-stream",
                "req1",
                {"data": 1},
            ),
            (
                "data: "
                + json.dumps({"jsonrpc": "2.0", "id": "other", "result": {}})
                + "\n\n"
                + "data: "
                + json.dumps({"jsonrpc": "2.0", "id": "mine", "result": {"found": True}}),
                "text/event-stream",
                "mine",
                {"found": True},
            ),
        ],
        ids=["json", "sse", "sse_skips_other_ids"],
    )
    def test_reads_the_correlated_result(self, body, content_type, request_id, expected):
        assert mcp_client.message(body, content_type, request_id)["result"] == expected

    @pytest.mark.parametrize(
        "body, content_type",
        [
            (json.dumps({"jsonrpc": "2.0", "id": "other", "result": {"tools": []}}), "application/json"),
            (json.dumps({"jsonrpc": "2.0", "result": {}}), "application/json"),
            (json.dumps({"jsonrpc": "2.0", "id": "mine", "method": "notifications/message"}), "application/json"),
            (
                json.dumps(
                    {"jsonrpc": "2.0", "id": "mine", "result": {}, "error": {"code": -32603, "message": "internal"}}
                ),
                "application/json",
            ),
            (json.dumps({"jsonrpc": "2.0", "id": "mine", "error": "internal error"}), "application/json"),
            (json.dumps({"jsonrpc": "1.0", "id": "mine", "result": {}}), "application/json"),
            ("not json", "application/json"),
            ("data: garbage\n\n", "text/event-stream"),
        ],
    )
    def test_rejects_unrelated_or_invalid_answers(self, body, content_type):
        with pytest.raises(mcp_client.AnswerError):
            mcp_client.message(body, content_type, "mine")

    def test_json_accepts_correlated_error(self):
        reply = {"jsonrpc": "2.0", "id": "mine", "error": {"code": 403, "message": "forbidden"}}
        assert mcp_client.message(json.dumps(reply), "application/json", "mine") == reply


class TestUnpack:
    @pytest.mark.parametrize(
        "result, expected",
        [
            (
                {"structuredContent": {"labels": [{"id": "INBOX"}]}, "content": [{"type": "text", "text": "{}"}]},
                {"labels": [{"id": "INBOX"}]},
            ),
            ({"content": [{"type": "text", "text": '{"id": "m1"}'}]}, {"id": "m1"}),
            (
                {
                    "content": [
                        {"type": "text", "text": "not json at all"},
                        {"type": "image", "data": "abc"},
                        {"type": "text", "text": '{"id": "m1"}'},
                    ]
                },
                {"id": "m1"},
            ),
            (
                {"content": [{"type": "text", "text": "plain string"}]},
                {"content": [{"type": "text", "text": "plain string"}]},
            ),
            ({}, {}),
        ],
        ids=["structured_content_preferred", "text_content", "non_json_text_skipped", "only_non_json_text", "empty"],
    )
    def test_returns_the_payload(self, result, expected):
        assert google_mcp.unpack({"result": result}) == expected

    @pytest.mark.parametrize(
        "response, match, provider_text",
        [
            ({"error": {"code": -32600, "message": "Some provider message"}}, "Google MCP", "provider message"),
            (
                {"result": {"isError": True, "content": [{"type": "text", "text": "Secret provider info"}]}},
                "tool returned an error",
                "secret provider",
            ),
        ],
        ids=["rpc_error", "tool_error"],
    )
    def test_an_error_raises_without_the_providers_text(self, response, match, provider_text):
        with pytest.raises(Problem, match=match) as exc:
            google_mcp.unpack(response)
        assert provider_text not in exc.value.detail.lower()


class TestFallbackDetection:
    @pytest.mark.parametrize(
        "response, expected",
        [
            ({"error": {"code": 403, "message": "forbidden"}}, True),
            ({"error": {"code": 404, "message": "not found"}}, True),
            ({"error": {"code": -1, "message": "Service_Disabled for this project"}}, True),
            (
                {
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "API has not been used in project"}],
                    }
                },
                True,
            ),
            ({"error": {"code": -32600, "message": "bad request"}}, False),
            ({"result": {"content": [{"type": "text", "text": "ok"}]}}, False),
        ],
        ids=["403", "404", "service_disabled_message", "not_enabled_tool_error", "plain_rpc_error", "success"],
    )
    def test_only_a_service_wide_refusal_is_a_fallback(self, response, expected):
        assert google_mcp._is_fallback_error(response) is expected


class TestMode:
    @pytest.mark.parametrize("env, expected", [(None, "auto"), ("on", "on"), ("off", "off"), ("OFF", "off")])
    def test_mode_reads_the_environment_ignoring_case(self, monkeypatch, env, expected):
        if env is not None:
            monkeypatch.setenv("TICO_GOOGLE_MCP", env)
        assert google_mcp.mode() == expected

    @pytest.mark.parametrize(
        "env, patched, expected",
        [("off", False, False), ("on", True, True), (None, False, True), (None, True, False)],
        ids=["off_never", "on_always", "auto_unpatched", "auto_patched_by_a_test"],
    )
    def test_use_mcp(self, monkeypatch, env, patched, expected):
        if env is not None:
            monkeypatch.setenv("TICO_GOOGLE_MCP", env)
        original = object()
        assert google_mcp.use_mcp("gmail", object() if patched else original, original) is expected


class TestFallbackCache:
    def test_record_and_check(self):
        google_mcp._record_fallback("gmail", "user@acme.example")
        assert google_mcp._cached_fallback("gmail", "user@acme.example")

    def test_different_identity_not_cached(self):
        google_mcp._record_fallback("gmail", "a@acme.example")
        assert not google_mcp._cached_fallback("gmail", "b@acme.example")

    def test_clear_cache(self):
        google_mcp._record_fallback("gmail", "user@acme.example")
        google_mcp.clear_cache()
        assert not google_mcp._cached_fallback("gmail", "user@acme.example")

    def test_expired_entry_removed(self, monkeypatch):
        google_mcp._record_fallback("gmail", "user@acme.example")
        future = time.monotonic() + google_mcp._FALLBACK_TTL + 1
        monkeypatch.setattr(google_mcp, "_monotonic", lambda: future)
        assert not google_mcp._cached_fallback("gmail", "user@acme.example")

    def test_forget_clears_mcp_cache(self):
        google_mcp._record_fallback("gmail", "user@acme.example")
        google_tokens.forget()
        assert not google_mcp._cached_fallback("gmail", "user@acme.example")


class TestToolCall:
    @pytest.mark.parametrize("off", [True, False], ids=["off_mode", "cached_fallback"])
    def test_falls_back_before_asking_mcp(self, monkeypatch, off):
        if off:
            monkeypatch.setenv("TICO_GOOGLE_MCP", "off")
        else:
            google_mcp._record_fallback("gmail", "u")
        with pytest.raises(google_mcp.McpFallback):
            google_mcp.gmail("list_labels", {}, token="t", identity="u")

    @pytest.mark.parametrize(
        "env, outcome, raises, match, status, cached",
        [
            (None, UNAVAILABLE, google_mcp.McpFallback, None, None, False),
            ("on", UNAVAILABLE, Problem, "nope", 502, False),
            (None, FORBIDDEN, google_mcp.McpFallback, None, None, True),
            ("on", FORBIDDEN, Problem, "not enabled", 403, True),
            (
                None,
                google_mcp._McpHttpError(401, is_auth=True, is_fallback=True),
                google_mcp.McpFallback,
                None,
                None,
                False,
            ),
            (
                "on",
                google_mcp._McpHttpError(401, is_auth=True, is_fallback=True),
                Problem,
                "refused access",
                403,
                False,
            ),
            (
                None,
                google_mcp._McpHttpError(403, is_auth=False, is_fallback=True),
                google_mcp.McpFallback,
                None,
                None,
                True,
            ),
            ("on", google_mcp._McpHttpError(403, is_auth=False, is_fallback=True), Problem, "not enabled", 403, True),
            (
                None,
                google_mcp._McpHttpError(400, is_auth=False, is_fallback=False),
                Problem,
                "returned an error",
                502,
                False,
            ),
            (
                "on",
                google_mcp._McpHttpError(400, is_auth=False, is_fallback=False),
                Problem,
                "returned an error",
                502,
                False,
            ),
        ],
        ids=[
            "auto_transport_error",
            "on_transport_error",
            "auto_disabled_answer",
            "on_disabled_answer",
            "auto_http_401",
            "on_http_401",
            "auto_http_403",
            "on_http_403",
            "auto_http_400",
            "on_http_400",
        ],
    )
    def test_a_failure_falls_back_in_auto_and_surfaces_when_on(
        self, monkeypatch, env, outcome, raises, match, status, cached
    ):
        """Auto sends the call to REST and remembers a mailbox whose MCP is off; on surfaces the error."""
        if env is not None:
            monkeypatch.setenv("TICO_GOOGLE_MCP", env)
        _answer(monkeypatch, outcome)
        with pytest.raises(raises, match=match) as exc:
            google_mcp.gmail("list_labels", {}, token="t", identity="u")
        if status is not None:
            assert exc.value.status == status
        assert google_mcp._cached_fallback("gmail", "u") is cached

    def test_a_transport_error_without_transport_fallback_surfaces(self, monkeypatch):
        _answer(monkeypatch, UNAVAILABLE)
        with pytest.raises(Problem, match="nope"):
            google_mcp.gmail("send_message", {}, token="t", identity="u", fallback_on_transport_error=False)
        assert not google_mcp._cached_fallback("gmail", "u")

    @pytest.mark.parametrize(
        "service, tool, payload",
        [("gmail", "list_labels", {"labels": []}), ("calendar", "list_calendars", {"calendars": []})],
    )
    def test_success_returns_unpacked(self, monkeypatch, service, tool, payload):
        _answer(monkeypatch, {"result": {"structuredContent": payload}})
        assert getattr(google_mcp, service)(tool, {}, token="t", identity="u") == payload


class TestMcpMessageToRest:
    def test_basic_conversion(self):
        mcp_msg = {
            "id": "m1",
            "threadId": "t1",
            "internalDate": "100000",
            "labelIds": ["INBOX", "UNREAD"],
            "snippet": "Hello",
            "sender": "alice@acme.example",
            "toRecipients": ["bob@acme.example"],
            "ccRecipients": [],
            "subject": "Test",
            "plaintextBody": "Hello world",
            "htmlBody": "<p>Hello world</p>",
            "addressDisplayNames": [{"emailAddress": "alice@acme.example", "displayName": "Alice"}],
        }
        rest = google_mcp.mcp_message_to_rest(mcp_msg)
        assert rest["id"] == "m1"
        assert rest["threadId"] == "t1"
        assert rest["labelIds"] == ["INBOX", "UNREAD"]
        assert rest["snippet"] == "Hello"
        headers = {h["name"]: h["value"] for h in rest["payload"]["headers"]}
        assert headers["From"] == "Alice <alice@acme.example>"
        assert headers["To"] == "bob@acme.example"
        assert headers["Subject"] == "Test"
        assert len(rest["payload"]["parts"]) == 2
        assert rest["payload"]["parts"][0]["mimeType"] == "text/plain"
        assert rest["payload"]["parts"][1]["mimeType"] == "text/html"

    def test_attachments_converted(self):
        mcp_msg = {
            "id": "m2",
            "threadId": "t1",
            "attachments": [{"filename": "doc.pdf", "mimeType": "application/pdf", "id": "att1"}],
        }
        rest = google_mcp.mcp_message_to_rest(mcp_msg)
        parts = rest["payload"]["parts"]
        assert len(parts) == 1
        assert parts[0]["filename"] == "doc.pdf"
        assert parts[0]["body"]["attachmentId"] == "att1"


class TestMcpDraftToRest:
    def test_draft_shape(self):
        mcp_draft = {"id": "r-abc", "messageId": "m1", "threadId": "t1"}
        rest = google_mcp.mcp_draft_to_rest(mcp_draft)
        assert rest == {"id": "r-abc", "message": {"id": "m1", "threadId": "t1"}}


class TestProbe:
    @pytest.mark.parametrize(
        "service, env, outcome, expected",
        [
            ("gmail", None, OK_LABELS, "enabled"),
            ("gmail", None, FORBIDDEN, "disabled"),
            ("gmail", "on", Problem("network", "boom", 502), "unknown"),
            ("calendar", None, {"result": {"structuredContent": {"calendars": []}}}, "enabled"),
            ("calendar", None, FORBIDDEN, "disabled"),
        ],
    )
    def test_probe(self, monkeypatch, service, env, outcome, expected):
        if env is not None:
            monkeypatch.setenv("TICO_GOOGLE_MCP", env)
        _answer(monkeypatch, outcome)
        assert google_mcp.probe(service, "tok") == expected


def _mcp_message(mid="m1", thread_id="t1", epoch=100):
    """A realistic MCP message response."""
    return {
        "id": mid,
        "threadId": thread_id,
        "internalDate": str(epoch * 1000),
        "labelIds": ["INBOX", "UNREAD"],
        "snippet": "A &amp; B",
        "sender": "sender@acme.example",
        "toRecipients": [BOX],
        "subject": "A contract",
        "plaintextBody": "Live contract body.",
        "addressDisplayNames": [{"emailAddress": "sender@acme.example", "displayName": "Sender"}],
        "attachments": [{"filename": "contract.pdf", "mimeType": "application/pdf", "id": "a1"}],
    }


@pytest.fixture
def mcp_gmail(monkeypatch, minted):
    """Route gmail_live through MCP by patching google_mcp.gmail."""
    monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
    calls = []

    def gmail_mcp(tool, args, *, token, identity, timeout=30.0, fallback_on_transport_error=True):
        calls.append({"tool": tool, "args": args, "token": token, "identity": identity})
        if tool == "get_thread":
            return {"id": args["threadId"], "messages": [_mcp_message("m1"), _mcp_message("m2", epoch=200)]}
        if tool == "get_message" and args.get("messageFormat") == "RAW":
            import base64 as b64

            raw = b64.urlsafe_b64encode(b"From: x\r\nTo: y\r\n\r\nraw body").rstrip(b"=").decode()
            return {"raw": raw, "id": args["messageId"], "threadId": "t1"}
        if tool == "get_message":
            return _mcp_message(args["messageId"])
        if tool == "list_labels":
            return {
                "labels": [
                    {
                        "labelId": "INBOX",
                        "name": "INBOX",
                        "labelType": "system",
                        "messagesTotal": 100,
                        "messagesUnread": 5,
                        "threadsTotal": 80,
                        "threadsUnread": 3,
                    },
                    {"labelId": "UNREAD", "name": "UNREAD", "labelType": "system"},
                    {"labelId": "STARRED", "name": "STARRED", "labelType": "system"},
                    {
                        "labelId": "Label_1",
                        "name": "Receipts",
                        "labelType": "user",
                        "messagesTotal": 10,
                        "messagesUnread": 0,
                        "threadsTotal": 8,
                        "threadsUnread": 0,
                    },
                ]
            }
        if tool == "create_label":
            return {"labelId": "Label_new", "name": args.get("displayName", ""), "labelType": "user"}
        if tool == "update_label":
            return {"labelId": args["labelId"], "name": args.get("displayName", ""), "labelType": "user"}
        if tool == "update_message_labels":
            return {}
        if tool == "get_draft" and args.get("messageFormat") == "RAW":
            import base64 as b64

            raw = b64.urlsafe_b64encode(b"From: x\r\nTo: y\r\n\r\ndraft raw").rstrip(b"=").decode()
            return {"raw": raw, "id": args["draftId"], "messageId": "m-draft-raw", "threadId": "t1"}
        if tool == "trash_message":
            return {}
        if tool == "untrash_message":
            return {}
        if tool == "mark_message_spam":
            return {}
        if tool == "unmark_message_spam":
            return {}
        if tool == "get_draft":
            return {"id": args["draftId"], "messageId": "m-draft", "threadId": "t1"}
        if tool == "send_message":
            return {"id": "sent-id", "threadId": args.get("replyThreadId") or "new-thread"}
        if tool == "create_draft":
            return {"id": "r-new", "messageId": "m-new", "threadId": "t1"}
        if tool == "update_draft":
            return {"id": args["draftId"], "messageId": "m-updated", "threadId": "t1"}
        raise google_mcp.McpFallback()

    monkeypatch.setattr(google_mcp, "gmail", gmail_mcp)
    return calls


class TestGmailMcpThread:
    def test_thread_via_mcp(self, mcp_gmail):
        result = G.thread(None, BOX, "t1")
        assert len(result) == 2
        assert result[0]["id"] == "m1"
        assert result[1]["id"] == "m2"
        assert mcp_gmail[0]["tool"] == "get_thread"
        assert mcp_gmail[0]["args"]["threadId"] == "t1"

    def test_thread_mcp_fallback_uses_rest(self, monkeypatch, minted, gmail_http):
        """When MCP raises McpFallback, gmail_live falls through to REST."""
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")

        def raise_fallback(*a, **kw):
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "gmail", raise_fallback)
        result = G.thread(None, BOX, "t1")
        assert len(result) == 2


class TestGmailMcpMessage:
    def test_message_via_mcp(self, mcp_gmail):
        result = G.message(None, BOX, "m1")
        assert result["id"] == "m1"
        assert result["from"] == "sender@acme.example"
        assert mcp_gmail[0]["tool"] == "get_message"

    def test_message_with_provider_time(self, mcp_gmail):
        result = G.message(None, BOX, "m1", include_provider_time=True)
        assert result["provider_timestamp_ms"] == 100000


class TestGmailMcpLabels:
    def test_labels_via_mcp(self, mcp_gmail):
        result = G.labels(None, BOX)
        assert any(r["id"] == "INBOX" for r in result)
        assert any(r["id"] == "Label_1" for r in result)
        assert mcp_gmail[0]["tool"] == "list_labels"

    def test_label_create_existing(self, mcp_gmail):
        result = G.label_create(None, BOX, "Receipts")
        assert result["id"] == "Label_1"
        assert result["created"] is False

    def test_label_create_new(self, mcp_gmail):
        result = G.label_create(None, BOX, "New label")
        assert result["created"] is True
        assert result["id"] == "Label_new"
        assert any(c["tool"] == "create_label" for c in mcp_gmail)

    def test_label_rename(self, mcp_gmail):
        result = G.label_rename(None, BOX, "Label_1", "Invoices")
        assert result["name"] == "Invoices"
        assert mcp_gmail[-1]["tool"] == "update_label"


class TestGmailMcpTrashSpam:
    @pytest.mark.parametrize(
        "act, restore, tool",
        [
            ("trash", False, "trash_message"),
            ("trash", True, "untrash_message"),
            ("spam", False, "mark_message_spam"),
            ("spam", True, "unmark_message_spam"),
        ],
    )
    def test_each_message_goes_through_its_mcp_tool(self, mcp_gmail, act, restore, tool):
        getattr(G, act)(None, BOX, ["m1", "m2"], restore=restore)
        assert [(c["tool"], c["args"]["messageId"]) for c in mcp_gmail] == [(tool, "m1"), (tool, "m2")]


class TestGmailMcpDraftGet:
    def test_draft_get_via_mcp(self, mcp_gmail):
        result = G.draft_get(None, BOX, "r-abc")
        assert result["id"] == "r-abc"
        assert result["message"] == "m-draft"
        assert mcp_gmail[-1]["tool"] == "get_draft"


class TestGmailMcpSend:
    def test_send_simple_mime(self, mcp_gmail):
        raw = _mime("Hello world", To="bob@acme.example", Subject="Test")
        state, mid, detail, tid = G.send(BOX, "mcp-token", raw, thread_id="t1")
        assert state == "sent"
        assert mid == "sent-id"
        send_call = next(c for c in mcp_gmail if c["tool"] == "send_message")
        assert send_call["args"]["to"] == ["bob@acme.example"]
        assert send_call["args"]["subject"] == "Test"
        assert send_call["args"]["replyThreadId"] == "t1"


class TestGmailMcpDraftCreate:
    def test_draft_create_simple_mime(self, mcp_gmail):
        result = G.draft_create(None, BOX, _mime("Draft body", To="bob@acme.example", Subject="Draft"))
        assert result["id"] == "r-new"
        create_call = next(c for c in mcp_gmail if c["tool"] == "create_draft")
        assert "replyThreadId" not in create_call["args"]

    def test_draft_create_with_thread_id_skips_mcp(self, mcp_gmail):
        """create_draft has no replyThreadId param, so draft_create with thread_id must skip MCP entirely."""
        raw = _mime("Reply draft", To="bob@acme.example", Subject="Re: Thread")
        with pytest.raises(Exception):
            G.draft_create(None, BOX, raw, thread_id="t1")
        assert not any(c["tool"] == "create_draft" for c in mcp_gmail)


class TestGmailMcpDraftUpdate:
    def test_draft_update_simple_mime(self, mcp_gmail):
        result = G.draft_update(
            None, BOX, "r-existing", _mime("Updated body", To="bob@acme.example", Subject="Updated")
        )
        assert result["id"] == "r-existing"
        update_call = next(c for c in mcp_gmail if c["tool"] == "update_draft")
        assert update_call["args"]["draftId"] == "r-existing"


class TestMonkeypatchDetection:
    def test_patched_gmail_call_skips_mcp(self, monkeypatch, minted):
        """When gmail_call is monkeypatched (by a test fixture), _use_mcp() returns False in auto mode."""
        rest_calls = []

        def patched_call(url, *, token, data=None, max_bytes=G.HTTP_MAX_BYTES, method=None):
            rest_calls.append(url)
            return 200, {"labels": [{"id": "INBOX", "name": "INBOX", "type": "system"}]}

        monkeypatch.setattr(G, "gmail_call", patched_call)
        G.labels(None, BOX)
        assert rest_calls

    def test_unpatched_gmail_call_uses_mcp(self, monkeypatch, minted):
        """When gmail_call is NOT monkeypatched, _use_mcp() returns True in auto mode."""
        mcp_calls = []

        def mcp_gmail(tool, args, *, token, identity, timeout=30.0, fallback_on_transport_error=True):
            mcp_calls.append(tool)
            return {
                "labels": [
                    {"labelId": "INBOX", "name": "INBOX", "labelType": "system"},
                    {"labelId": "Label_1", "name": "Test", "labelType": "user"},
                ]
            }

        monkeypatch.setattr(google_mcp, "gmail", mcp_gmail)
        G.labels(None, BOX)
        assert "list_labels" in mcp_calls


CAL_BOX = "ana@acme.example"
CAL_ID = "ana@acme.example"


def _mcp_event(eid="e1", summary="Meeting", start="2024-01-01T10:00:00Z", end="2024-01-01T11:00:00Z"):
    return {
        "id": eid,
        "summary": summary,
        "status": "confirmed",
        "start": {"dateTime": start},
        "end": {"dateTime": end},
        "attendees": [{"email": CAL_BOX, "self": True, "responseStatus": "accepted"}],
        "htmlLink": "https://calendar.google.com/event?eid=" + eid,
    }


@pytest.fixture
def mcp_gcal(monkeypatch, minted):
    """Route gcal_live through MCP by patching google_mcp.calendar."""
    monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
    calls: list[dict] = []

    def calendar_mcp(tool, args, *, token, identity, timeout=30.0):
        calls.append({"tool": tool, "args": args, "token": token, "identity": identity})
        if tool == "list_calendars":
            return {
                "calendars": [
                    {"id": CAL_ID, "summary": "Ana's Calendar", "primary": True, "timeZone": "America/New_York"},
                    {"id": "team@acme.example", "summary": "Team"},
                ]
            }
        if tool == "list_events":
            events = [
                _mcp_event("e1"),
                _mcp_event("e2", summary="Lunch", start="2024-01-01T12:00:00Z", end="2024-01-01T13:00:00Z"),
            ]
            return {"events": events, "accessRole": "owner", "timeZone": "America/New_York"}
        if tool == "get_event":
            return _mcp_event(args["eventId"])
        if tool == "delete_event":
            return {}
        raise google_mcp.McpFallback()

    monkeypatch.setattr(google_mcp, "calendar", calendar_mcp)
    return calls


class TestGcalMcpCalendarList:
    def test_list_via_mcp(self, mcp_gcal):
        result = C.calendar_list(None, CAL_BOX)
        assert len(result) == 2
        assert result[0]["id"] == CAL_ID
        assert result[0]["primary"] is True
        assert result[0]["name"] == "Ana's Calendar"
        assert mcp_gcal[0]["tool"] == "list_calendars"


class TestGcalMcpEvents:
    def test_events_via_mcp(self, mcp_gcal):
        result = C.events(None, CAL_BOX, CAL_ID, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z")
        assert len(result) == 2
        assert result[0]["title"] == "Meeting"
        assert result[1]["title"] == "Lunch"
        assert mcp_gcal[0]["tool"] == "list_events"
        assert mcp_gcal[0]["args"]["calendarId"] == CAL_ID

    def test_events_with_q(self, mcp_gcal):
        C.events(None, CAL_BOX, CAL_ID, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z", q="Lunch")
        assert mcp_gcal[0]["args"]["fullText"] == "Lunch"

    def test_events_with_bot_skips_mcp(self, mcp_gcal):
        """bot filter requires privateExtendedProperty which MCP cannot express."""
        with pytest.raises(Problem):
            C.events(None, CAL_BOX, CAL_ID, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z", bot="mybot")


class TestGcalMcpEvent:
    def test_event_via_mcp(self, mcp_gcal):
        result = C.event(None, CAL_BOX, CAL_ID, "e1")
        assert result["title"] == "Meeting"
        assert result["occurrence_id"] == "google:" + CAL_ID + ":e1"
        assert mcp_gcal[0]["tool"] == "get_event"
        assert mcp_gcal[0]["args"]["eventId"] == "e1"

    def test_event_cancelled_not_found(self, monkeypatch, minted):
        """A cancelled event normalizes to None, which raises not_found."""
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")

        def cancelled(*a, **kw):
            return {**_mcp_event(), "status": "cancelled"}

        monkeypatch.setattr(google_mcp, "calendar", cancelled)
        with pytest.raises(Problem, match="could not find"):
            C.event(None, CAL_BOX, CAL_ID, "e1")


class TestGcalMcpDelete:
    def test_delete_via_mcp(self, mcp_gcal):
        C.delete(None, CAL_BOX, CAL_ID, "e1")
        assert mcp_gcal[-1]["tool"] == "delete_event"
        assert mcp_gcal[-1]["args"]["eventId"] == "e1"
        assert mcp_gcal[-1]["args"]["calendarId"] == CAL_ID
        assert mcp_gcal[-1]["args"]["notificationLevel"] == "ALL"

    @pytest.mark.parametrize("send_updates, level", [("externalOnly", "EXTERNAL_ONLY"), ("none", "NONE")])
    def test_delete_maps_send_updates_to_its_notification_level(self, mcp_gcal, send_updates, level):
        C.delete(None, CAL_BOX, CAL_ID, "e1", send_updates=send_updates)
        assert mcp_gcal[-1]["args"]["notificationLevel"] == level


class TestGmailMcpLabelsCounted:
    def test_labels_counted_via_mcp(self, mcp_gmail):
        result = G.labels_counted(None, BOX)
        assert any(r["id"] == "INBOX" and r["messages_total"] == 100 for r in result)
        assert any(r["id"] == "Label_1" and r["messages_total"] == 10 for r in result)
        assert mcp_gmail[0]["tool"] == "list_labels"


class TestGmailMcpOrganize:
    def test_organize_via_mcp(self, mcp_gmail):
        G.organize(None, BOX, ["m1", "m2"], add=("INBOX",), remove=("UNREAD",))
        label_calls = [c for c in mcp_gmail if c["tool"] == "update_message_labels"]
        assert len(label_calls) == 2
        assert label_calls[0]["args"]["messageId"] == "m1"
        assert label_calls[0]["args"]["addLabelIds"] == ["INBOX"]
        assert label_calls[0]["args"]["removeLabelIds"] == ["UNREAD"]


class TestGmailMcpRawMessage:
    def test_raw_message_via_mcp(self, mcp_gmail):
        result = G.raw_message(None, BOX, "m1")
        assert b"raw body" in result
        get_call = next(c for c in mcp_gmail if c["tool"] == "get_message")
        assert get_call["args"]["messageFormat"] == "RAW"


class TestGmailMcpDraftRaw:
    def test_draft_raw_via_mcp(self, mcp_gmail):
        result = G.draft_raw(None, BOX, "r-abc")
        assert result["message"] == "m-draft-raw"
        assert result["thread"] == "t1"
        get_call = next(c for c in mcp_gmail if c["tool"] == "get_draft")
        assert get_call["args"]["messageFormat"] == "RAW"


class TestGmailMcpSendSafety:
    @pytest.mark.parametrize(
        "reply, matching_id, expected",
        [
            ({"result": {"content": []}}, True, "unknown"),
            ({"result": {"structuredContent": {"id": " "}}}, True, "unknown"),
            ({"result": {"structuredContent": {"id": ["not-a-message-id"]}}}, True, "unknown"),
            ({"result": {"structuredContent": {"id": "unrelated"}}}, False, "unknown"),
            (
                {"result": {"isError": True, "content": [{"type": "text", "text": "permission denied"}]}},
                True,
                "unknown",
            ),
            ({"error": {"code": -32603, "message": "confirmation not enabled"}}, True, "unknown"),
            ({"error": {"code": 403, "message": "forbidden"}}, True, "sent"),
        ],
    )
    def test_mcp_send_only_falls_back_after_definitive_refusal(self, monkeypatch, reply, matching_id, expected):
        from backend import outbound_http

        calls = []

        def send(method, url, *, content, **kwargs):
            calls.append(url)
            if url == google_mcp.GMAIL_MCP:
                body = json.loads(content)
                assert body["params"]["name"] == "send_message"
                response = {"jsonrpc": "2.0", "id": body["id"] if matching_id else "other", **reply}
            else:
                assert url.endswith("/messages/send")
                response = {"id": "rest-id"}
            return outbound_http.Reply(
                200, httpx.Headers({"content-type": "application/json"}), json.dumps(response).encode()
            )

        monkeypatch.setattr(outbound_http, "send", send)
        result = G.send(BOX, "mcp-token", base64.urlsafe_b64encode(b"To: bob@acme.example\r\n\r\nHello").decode())
        assert result[:2] == (expected, "rest-id" if expected == "sent" else "")
        assert len(calls) == (2 if expected == "sent" else 1)
        assert calls[0] == google_mcp.GMAIL_MCP

    def test_send_transport_error_no_double_send(self, monkeypatch, minted):
        """A transport error on send_message returns unknown instead of falling back to REST."""
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        called = []

        def gmail_mcp(tool, args, *, token, identity, timeout=30.0, fallback_on_transport_error=True):
            called.append(tool)
            if tool == "send_message":
                raise Problem("google_mcp_unavailable", "nope", 502)
            if tool == "list_labels":
                return {
                    "labels": [
                        {"labelId": "INBOX", "name": "INBOX", "labelType": "system"},
                    ]
                }
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "gmail", gmail_mcp)
        state, mid, detail, tid = G.send(BOX, "mcp-token", _mime(To="bob@acme.example", Subject="Test"))
        assert state == "unknown"
        assert mid == ""


class TestGmailMcpAddressParsing:
    def test_display_name_addresses(self, mcp_gmail):
        G.send(BOX, "mcp-token", _mime(To="Bob Smith <bob@acme.example>, alice@acme.example", Subject="Test"))
        send_call = next(c for c in mcp_gmail if c["tool"] == "send_message")
        assert send_call["args"]["to"] == ["bob@acme.example", "alice@acme.example"]

    @pytest.mark.parametrize(
        "header, value",
        [("From", "alias@other.example"), ("Reply-To", "team@acme.example"), ("Message-ID", "<frozen@acme.example>")],
    )
    def test_mime_mcp_cannot_represent_goes_directly_to_rest(self, mcp_gmail, monkeypatch, header, value):
        raw = _mime(To="bob@acme.example", **{header.replace("-", "_"): value})
        rest_calls = []

        def rest_send(url, *, body, **kwargs):
            rest_calls.append(url)
            assert json.loads(body)["raw"] == raw
            return 200, {"id": "rest-id"}

        monkeypatch.setattr(G, "send_call", rest_send)
        assert G.send(BOX, "mcp-token", raw)[:2] == ("sent", "rest-id")
        assert not mcp_gmail
        assert len(rest_calls) == 1 and rest_calls[0].endswith("/messages/send")


class TestGmailMcpAttachments:
    def test_attachment_in_send(self, mcp_gmail):
        msg = email.mime.multipart.MIMEMultipart()
        msg["To"] = "bob@acme.example"
        msg["Subject"] = "With attachment"
        msg.attach(email.mime.text.MIMEText("Body"))
        att = email.mime.base.MIMEBase("application", "pdf")
        att.set_payload(b"fake-pdf-bytes")
        att.add_header("Content-Disposition", "attachment", filename="doc.pdf")
        msg.attach(att)
        state, mid, detail, tid = G.send(BOX, "mcp-token", _b64(msg))
        assert state == "sent"
        send_call = next(c for c in mcp_gmail if c["tool"] == "send_message")
        att_arg = send_call["args"]["attachments"][0]
        assert att_arg["filename"] == "doc.pdf"
        assert att_arg["mimeType"] == "application/pdf"


class TestGmailMcpLabelFieldNames:
    def test_create_label_uses_displayName(self, mcp_gmail):
        G.label_create(None, BOX, "New label")
        create_call = next(c for c in mcp_gmail if c["tool"] == "create_label")
        assert "displayName" in create_call["args"]
        assert "name" not in create_call["args"]

    def test_rename_label_uses_displayName(self, mcp_gmail):
        G.label_rename(None, BOX, "Label_1", "Invoices")
        update_call = next(c for c in mcp_gmail if c["tool"] == "update_label")
        assert "displayName" in update_call["args"]
        assert update_call["args"]["displayName"] == "Invoices"

    def test_labels_read_labelId(self, mcp_gmail):
        result = G.labels(None, BOX)
        assert any(r["id"] == "Label_1" for r in result)


class TestGcalMonkeypatchDetection:
    def test_patched_gcal_call_skips_mcp(self, monkeypatch, minted):
        rest_calls: list[str] = []

        def patched(url, *, token, method="GET", data=None):
            rest_calls.append(url)
            return 200, {
                "items": [{"id": CAL_ID, "summary": "Test", "primary": True, "accessRole": "owner"}],
            }

        monkeypatch.setattr(C, "gcal_call", patched)
        C.calendar_list(None, CAL_BOX)
        assert rest_calls


class TestMcpCallTransport:
    def test_outbound_failed_raises_unavailable(self, monkeypatch):
        from backend import outbound_http

        def fail(*a, **kw):
            raise outbound_http.Failed("timeout")

        monkeypatch.setattr(outbound_http, "send", fail)
        with pytest.raises(Problem, match="did not answer") as exc:
            google_mcp.mcp_call("https://test.example/mcp", token="t", body={"id": "1"})
        assert (exc.value.status, exc.value.retryable) == (502, True)

    @pytest.mark.parametrize(
        "status, content, text, is_auth",
        [
            (401, b'{"message": "unauthorized"}', None, True),
            (403, b'{"message": "forbidden"}', None, False),
            (404, b"", None, False),
            (403, b'{"message": "Service_Disabled for this project"}', None, False),
            (403, b"not json", None, False),
            (403, b"\x80\x81\x82", "", False),
        ],
        ids=["401", "403", "404", "403_service_disabled", "403_not_json", "403_not_utf8"],
    )
    def test_auth_and_not_enabled_statuses_raise_a_fallback_http_error(
        self, monkeypatch, status, content, text, is_auth
    ):
        _reply(monkeypatch, status, content, text=text)
        with pytest.raises(google_mcp._McpHttpError) as exc:
            google_mcp.mcp_call("https://test.example/mcp", token="t", body={"id": "1"})
        assert (exc.value.is_auth, exc.value.is_fallback) == (is_auth, True)

    def test_http_429_raises_retryable_quota(self, monkeypatch):
        _reply(monkeypatch, 429)
        with pytest.raises(Problem, match="quota") as exc:
            google_mcp.gmail("list_labels", {}, token="t", identity="u")
        assert (exc.value.status, exc.value.retryable) == (503, True)
        assert not google_mcp._cached_fallback("gmail", "u")

    def test_http_500_raises_problem(self, monkeypatch):
        _reply(monkeypatch, 500)
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        with pytest.raises(Problem, match="did not answer") as exc:
            google_mcp.gmail("list_labels", {}, token="t", identity="u")
        assert (exc.value.status, exc.value.retryable) == (502, True)

    def test_answer_error_raises_problem(self, monkeypatch):
        _reply(monkeypatch, 200, b"not valid json rpc", content_type="application/json")
        with pytest.raises(Problem, match="did not answer"):
            google_mcp.mcp_call("https://test.example/mcp", token="t", body={"id": "1"})


class TestMcpMessageToRestExtended:
    def test_cc_header(self):
        mcp_msg = {
            "id": "m1",
            "threadId": "t1",
            "toRecipients": ["alice@acme.example"],
            "ccRecipients": ["bob@acme.example", "carol@acme.example"],
            "subject": "CC test",
        }
        rest = google_mcp.mcp_message_to_rest(mcp_msg)
        headers = {h["name"]: h["value"] for h in rest["payload"]["headers"]}
        assert headers["Cc"] == "bob@acme.example, carol@acme.example"

    def test_date_header(self):
        mcp_msg = {
            "id": "m1",
            "threadId": "t1",
            "date": "Mon, 01 Jan 2024 10:00:00 +0000",
            "toRecipients": ["alice@acme.example"],
        }
        rest = google_mcp.mcp_message_to_rest(mcp_msg)
        headers = {h["name"]: h["value"] for h in rest["payload"]["headers"]}
        assert headers["Date"] == "Mon, 01 Jan 2024 10:00:00 +0000"


class TestParseMimeForMcp:
    def test_malformed_base64_raises_fallback(self):
        with pytest.raises(google_mcp.McpFallback):
            G._parse_mime_for_mcp("!!!invalid-base64!!!")

    def test_cc_and_bcc(self):
        result = G._parse_mime_for_mcp(
            _mime("Body", To="alice@acme.example", Cc="bob@acme.example", Bcc="carol@acme.example", Subject="Test")
        )
        assert result["cc"] == ["bob@acme.example"]
        assert result["bcc"] == ["carol@acme.example"]

    def test_html_body(self):
        msg = email.mime.multipart.MIMEMultipart("alternative")
        msg["To"] = "alice@acme.example"
        msg["Subject"] = "HTML"
        msg.attach(email.mime.text.MIMEText("Plain", "plain"))
        msg.attach(email.mime.text.MIMEText("<p>Rich</p>", "html"))
        result = G._parse_mime_for_mcp(_b64(msg))
        assert result["body"] == "Plain"
        assert result["htmlBody"] == "<p>Rich</p>"

    def test_inline_attachment_flag(self):
        msg = email.mime.multipart.MIMEMultipart()
        msg["To"] = "alice@acme.example"
        msg["Subject"] = "Inline"
        msg.attach(email.mime.text.MIMEText("Body"))
        att = email.mime.base.MIMEBase("image", "png")
        att.set_payload(b"PNG-BYTES")
        att.add_header("Content-Disposition", "inline", filename="logo.png")
        msg.attach(att)
        result = G._parse_mime_for_mcp(_b64(msg))
        assert result["attachments"][0]["inline"] is True
        assert result["attachments"][0]["filename"] == "logo.png"

    def test_non_bytes_attachment_part_skipped(self):
        msg = email.mime.multipart.MIMEMultipart()
        msg["To"] = "alice@acme.example"
        msg["Subject"] = "Empty"
        msg.attach(email.mime.text.MIMEText("Body"))
        raw_bytes = msg.as_bytes()
        raw_bytes += b"\r\n--" + msg.get_boundary().encode() + b"\r\n"
        raw_bytes += b"Content-Type: application/octet-stream\r\n"
        raw_bytes += b"Content-Disposition: attachment; filename=\"test.bin\"\r\n"
        raw_bytes += b"Content-Transfer-Encoding: base64\r\n\r\n"
        raw_bytes += b"\r\n--" + msg.get_boundary().encode() + b"--\r\n"
        raw_b64 = base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode()
        result = G._parse_mime_for_mcp(raw_b64)
        atts = result.get("attachments", [])
        assert all(a.get("content") for a in atts)

    def test_oversize_attachment_raises_fallback(self):
        msg = email.mime.multipart.MIMEMultipart()
        msg["To"] = "alice@acme.example"
        msg["Subject"] = "Big"
        msg.attach(email.mime.text.MIMEText("Body"))
        att = email.mime.base.MIMEBase("application", "pdf")
        att.set_payload(b"X" * (26 * 1024 * 1024))
        att.add_header("Content-Disposition", "attachment", filename="big.pdf")
        msg.attach(att)
        with pytest.raises(google_mcp.McpFallback):
            G._parse_mime_for_mcp(_b64(msg))

    def test_no_recipients_raises_fallback(self):
        with pytest.raises(google_mcp.McpFallback):
            G._parse_mime_for_mcp(_mime("Body", Subject="No recipients"))


class TestGmailMcpFallbackBranches:
    @pytest.mark.parametrize(
        "read, outcome, check",
        [
            (lambda: G.thread(None, BOX, "t1"), {"messages": []}, lambda r: len(r) == 2),
            (lambda: G.message(None, BOX, "m1"), {}, lambda r: r["id"] == "m1"),
            (lambda: G.labels(None, BOX), google_mcp.McpFallback(), lambda r: any(x["id"] == "INBOX" for x in r)),
            (lambda: G.organize(None, BOX, ["m1"], add=("INBOX",)), google_mcp.McpFallback(), lambda r: True),
        ],
        ids=["thread_bad_answer", "message_bad_answer", "labels_fallback", "organize_fallback"],
    )
    def test_a_read_mcp_cannot_answer_comes_from_rest(self, monkeypatch, minted, gmail_http, read, outcome, check):
        _gmail_answers(monkeypatch, outcome)
        assert check(read())

    def test_labels_mcp_malformed_items_skipped(self, monkeypatch, minted):
        _gmail_answers(
            monkeypatch,
            {
                "labels": [
                    "not-a-dict",
                    {"labelId": "", "name": "empty-id"},
                    {"labelId": "INBOX", "name": "INBOX", "labelType": "system"},
                    {"labelId": "Label_1", "name": "Test", "labelType": "user"},
                ]
            },
        )
        assert [r["id"] for r in G.labels(None, BOX)] == ["INBOX", "Label_1"]

    @pytest.mark.parametrize(
        "label_id, name, kind",
        [("STARRED", "STARRED", "system"), ("Label_x", "Custom", "user")],
        ids=["uppercase_is_system", "otherwise_user"],
    )
    def test_an_unknown_label_type_is_read_from_its_name(self, monkeypatch, minted, label_id, name, kind):
        _gmail_answers(monkeypatch, {"labels": [{"labelId": label_id, "name": name, "labelType": "bogus"}]})
        assert G.labels(None, BOX)[0]["type"] == kind

    @pytest.mark.parametrize(
        "act, tool",
        [
            (lambda: G.trash(None, BOX, ["m1"]), "trash_message"),
            (lambda: G.spam(None, BOX, ["m1"]), "mark_message_spam"),
            (lambda: G.labels_counted(None, BOX), "list_labels"),
        ],
        ids=["trash", "spam", "labels_counted"],
    )
    def test_a_fallback_tries_mcp_then_rest(self, monkeypatch, minted, act, tool):
        tried = _gmail_answers(monkeypatch, google_mcp.McpFallback())
        with pytest.raises(Exception):
            act()
        assert tool in tried

    @pytest.mark.parametrize("created", [google_mcp.McpFallback(), {}], ids=["fallback", "bad_result"])
    def test_label_create_without_an_mcp_answer_creates_over_rest(self, monkeypatch, minted, gmail_http, created):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")

        def answer(tool, args, **kw):
            if tool == "list_labels":
                return {"labels": [{"labelId": "INBOX", "name": "INBOX", "labelType": "system"}]}
            if tool == "create_label" and not isinstance(created, BaseException):
                return created
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "gmail", answer)
        assert G.label_create(None, BOX, "NewLabel")["created"] is True

    @pytest.mark.parametrize("updated", [google_mcp.McpFallback(), {}], ids=["fallback", "bad_result"])
    def test_label_rename_without_an_mcp_answer_goes_to_rest(self, monkeypatch, minted, updated):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        tried = []

        def answer(tool, args, **kw):
            tried.append(tool)
            if tool == "list_labels":
                return {"labels": [{"labelId": "Label_1", "name": "Old", "labelType": "user"}]}
            if tool == "update_label" and not isinstance(updated, BaseException):
                return updated
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "gmail", answer)
        with pytest.raises(Exception):
            G.label_rename(None, BOX, "Label_1", "New")
        assert "update_label" in tried


class TestGmailDraftGetFallbacks:
    @pytest.mark.parametrize(
        "outcome",
        [{}, Problem("gmail_query", "bad query", 400)],
        ids=["empty_answer", "gmail_query_refusal"],
    )
    def test_draft_get_is_none_when_mcp_finds_no_draft(self, monkeypatch, minted, outcome):
        _gmail_answers(monkeypatch, outcome)
        assert G.draft_get(None, BOX, "r-missing") is None

    @pytest.mark.parametrize(
        "result",
        [
            {"isError": True, "content": [{"type": "text", "text": "Invalid argument"}]},
            {"isError": True, "_meta": {"google.com/error": {"code": 404, "status": "NOT_FOUND"}}},
        ],
        ids=["refused_draft_id", "not_found"],
    )
    def test_draft_get_is_none_when_google_says_it_is_no_draft(self, monkeypatch, minted, result):
        """A message id Google refuses as a draft id (INVALID_ARGUMENT), or a draft it cannot find, is no draft."""
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, {"result": result})
        assert G.draft_get(None, BOX, "m-not-a-draft") is None

    def test_draft_get_mcp_unknown_tool_error_raises(self, monkeypatch, minted):
        """An unrecognized tool error is not evidence the draft is gone."""
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, {"result": {"isError": True, "content": [{"type": "text"}]}})
        with pytest.raises(Problem) as exc:
            G.draft_get(None, BOX, "r-1")
        assert exc.value.code == "google_mcp_error"

    def test_draft_get_mcp_other_problem_re_raised(self, monkeypatch, minted):
        _gmail_answers(monkeypatch, Problem("gmail_unavailable", "nope", 502))
        with pytest.raises(Problem, match="nope"):
            G.draft_get(None, BOX, "r-missing")

    def test_raw_message_mcp_bad_data_raises_fallback(self, monkeypatch, minted):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        mcp_tried = []

        def bad_raw(tool, args, **kw):
            mcp_tried.append(tool)
            if tool == "get_message" and args.get("messageFormat") == "RAW":
                return {"raw": ""}
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "gmail", bad_raw)
        with pytest.raises(Exception):
            G.raw_message(None, BOX, "m1")
        assert "get_message" in mcp_tried

    @pytest.mark.parametrize("outcome", [google_mcp.McpFallback(), {"id": "r-abc"}], ids=["fallback", "no_raw"])
    def test_draft_raw_without_an_mcp_answer_goes_to_rest(self, monkeypatch, minted, outcome):
        tried = _gmail_answers(monkeypatch, outcome)
        with pytest.raises(Exception):
            G.draft_raw(None, BOX, "r-abc")
        assert tried == ["get_draft"]


class TestGmailDraftWriteFallbacks:
    @pytest.mark.parametrize(
        "write, tool",
        [
            (lambda raw: G.draft_create(None, BOX, raw), "create_draft"),
            (lambda raw: G.draft_update(None, BOX, "r1", raw), "update_draft"),
        ],
        ids=["create", "update"],
    )
    @pytest.mark.parametrize("outcome", [{}, google_mcp.McpFallback()], ids=["bad_result", "fallback"])
    def test_a_draft_write_without_an_mcp_answer_goes_to_rest(self, monkeypatch, minted, write, tool, outcome):
        tried = _gmail_answers(monkeypatch, outcome)
        with pytest.raises(Exception):
            write(_mime("Body", To="bob@acme.example", Subject="Test"))
        assert tool in tried


class TestGcalMcpEventsPagination:
    def test_events_pagination(self, monkeypatch, minted):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        page_count = [0]

        def paged_calendar(tool, args, **kw):
            page_count[0] += 1
            if tool == "list_events":
                if args.get("pageToken") == "page2":
                    return {
                        "events": [_mcp_event("e3")],
                        "accessRole": "owner",
                        "timeZone": "UTC",
                    }
                return {
                    "events": [_mcp_event("e1"), _mcp_event("e2")],
                    "accessRole": "owner",
                    "timeZone": "UTC",
                    "nextPageToken": "page2",
                }
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "calendar", paged_calendar)
        result = C.events(None, CAL_BOX, CAL_ID, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z", limit=10)
        assert len(result) == 3
        assert page_count[0] == 2


class TestGcalMcpFallsBackToRest:
    @pytest.mark.parametrize(
        "read",
        [
            lambda: C.calendar_list(None, CAL_BOX),
            lambda: C.events(None, CAL_BOX, CAL_ID, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z"),
            lambda: C.event(None, CAL_BOX, CAL_ID, "e1"),
            lambda: C.delete(None, CAL_BOX, CAL_ID, "e1"),
        ],
        ids=["calendar_list", "events", "event", "delete"],
    )
    def test_a_fallback_goes_to_rest(self, monkeypatch, minted, read):
        """With MCP refusing and no REST mocked, the REST call is what fails."""
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        monkeypatch.setattr(google_mcp, "calendar", _fallback)
        with pytest.raises(Problem):
            read()


class TestGcalMcpEventArgs:
    def test_basic_event_args(self):
        body = {"title": "Meeting", "actor": "bot"}
        google = {
            "summary": "Meeting",
            "description": "A meeting",
            "location": "Room 1",
            "start": {"dateTime": "2024-01-01T10:00:00Z", "timeZone": "America/New_York"},
            "end": {"dateTime": "2024-01-01T11:00:00Z"},
            "attendees": [{"email": "alice@acme.example"}],
            "visibility": "default",
        }
        result = C._mcp_event_args(body, google, CAL_ID, "all")
        assert result is not None
        assert result["summary"] == "Meeting"
        assert result["description"] == "A meeting"
        assert result["location"] == "Room 1"
        assert result["startTime"] == "2024-01-01T10:00:00Z"
        assert result["timeZone"] == "America/New_York"
        assert result["endTime"] == "2024-01-01T11:00:00Z"
        assert result["attendees"] == [{"email": "alice@acme.example"}]
        assert result["visibility"] == "default"
        assert result["calendarId"] == CAL_ID
        assert result["notificationLevel"] == "ALL"

    def test_all_day_event(self):
        body = {"title": "Holiday", "actor": "bot"}
        google = {
            "summary": "Holiday",
            "start": {"date": "2024-01-01"},
            "end": {"date": "2024-01-02"},
        }
        result = C._mcp_event_args(body, google, CAL_ID, "none")
        assert result is not None
        assert result["allDay"] is True
        assert result["startTime"] == "2024-01-01"
        assert result["notificationLevel"] == "NONE"

    @pytest.mark.parametrize(
        "extra",
        [
            {"extendedProperties": {"private": {"key": "val"}}},
            {"recurrence": ["RRULE:FREQ=DAILY"]},
            {"conferenceData": {"createRequest": {"requestId": "x"}}},
        ],
        ids=["extended_properties", "recurrence", "conference_data"],
    )
    def test_returns_none_for_what_mcp_cannot_carry(self, extra):
        assert C._mcp_event_args({"actor": "bot"}, {"summary": "Test", **extra}, CAL_ID, "all") is None

    def test_send_updates_external_only(self):
        body = {"title": "Test", "actor": "bot"}
        google = {
            "summary": "Test",
            "start": {"dateTime": "2024-01-01T10:00:00Z"},
            "end": {"dateTime": "2024-01-01T11:00:00Z"},
        }
        result = C._mcp_event_args(body, google, CAL_ID, "externalOnly")
        assert result["notificationLevel"] == "EXTERNAL_ONLY"


class TestGcalMcpInsertRaw:
    def test_insert_raw_mcp_happy_path(self, monkeypatch, minted):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        mcp_calls = []

        def calendar_mcp(tool, args, **kw):
            mcp_calls.append({"tool": tool, "args": args})
            if tool == "create_event":
                return _mcp_event()
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "calendar", calendar_mcp)
        body = {"title": "Test", "actor": "bot", "start": "2024-01-01T10:00:00Z", "end": "2024-01-01T11:00:00Z"}
        google = {
            "summary": "Test",
            "start": {"dateTime": "2024-01-01T10:00:00Z"},
            "end": {"dateTime": "2024-01-01T11:00:00Z"},
        }
        monkeypatch.setattr(C, "google_body", lambda b, **kw: google)
        C.insert_raw(None, CAL_BOX, CAL_ID, body)
        assert any(c["tool"] == "create_event" for c in mcp_calls)

    def test_insert_raw_mcp_fallback_to_rest(self, monkeypatch, minted):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")

        def calendar_mcp(tool, args, **kw):
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "calendar", calendar_mcp)
        body = {"title": "Test", "actor": "bot", "start": "2024-01-01T10:00:00Z", "end": "2024-01-01T11:00:00Z"}
        google = {
            "summary": "Test",
            "start": {"dateTime": "2024-01-01T10:00:00Z"},
            "end": {"dateTime": "2024-01-01T11:00:00Z"},
        }
        monkeypatch.setattr(C, "google_body", lambda b, **kw: google)
        with pytest.raises(Exception):
            C.insert_raw(None, CAL_BOX, CAL_ID, body)


class TestGcalMcpPatch:
    def test_patch_mcp_happy_path(self, monkeypatch, minted):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        mcp_calls = []

        def calendar_mcp(tool, args, **kw):
            mcp_calls.append({"tool": tool, "args": args})
            if tool == "update_event":
                return _mcp_event()
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "calendar", calendar_mcp)
        body = {"title": "Updated", "actor": "bot"}
        google = {"summary": "Updated"}
        monkeypatch.setattr(C, "google_body", lambda b, **kw: google)
        result = C.patch(None, CAL_BOX, CAL_ID, "e1", body)
        assert any(c["tool"] == "update_event" for c in mcp_calls)
        assert result["title"] == "Meeting"

    def test_patch_mcp_fallback_to_rest(self, monkeypatch, minted):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")

        def calendar_mcp(tool, args, **kw):
            raise google_mcp.McpFallback()

        monkeypatch.setattr(google_mcp, "calendar", calendar_mcp)
        body = {"title": "Updated", "actor": "bot"}
        google = {"summary": "Updated"}
        monkeypatch.setattr(C, "google_body", lambda b, **kw: google)
        with pytest.raises(Exception):
            C.patch(None, CAL_BOX, CAL_ID, "e1", body)


# Provider text, a mailbox, a message id and a token: none of it may reach a Problem or a log line.
SECRET_TEXT = "PRIVATE-PROVIDER-TEXT for ana@acme.example on msg-18c0ffee with tok-abc123"
SECRET_PARTS = ("PRIVATE-PROVIDER-TEXT", "ana@acme.example", "msg-18c0ffee", "tok-abc123")


def _error_info(reason):
    return {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason, "domain": "googleapis.com"}


def _tool_error(text=SECRET_TEXT, meta=None):
    result = {"isError": True, "resultType": "complete", "content": [{"type": "text", "text": text}]}
    if meta is not None:
        result["_meta"] = {"google.com/error": meta}
    return {"jsonrpc": "2.0", "id": "1", "result": result}


def _http(monkeypatch, status, body):
    _reply(monkeypatch, status, json.dumps(body).encode() if body is not None else b"", content_type="application/json")


def _no_secrets(problem):
    shown = problem.detail + json.dumps(problem.extra)
    assert not any(part in shown for part in SECRET_PARTS)


def _call(tool="get_message", **kw):
    return google_mcp.gmail(tool, {"messageId": "msg-18c0ffee"}, token="tok-abc123", identity="ana@acme.example", **kw)


class TestHttpErrorClassification:
    def test_nested_service_disabled_falls_back_and_caches(self, monkeypatch):
        body = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": SECRET_TEXT}}
        body["error"]["details"] = [_error_info("SERVICE_DISABLED")]
        _http(monkeypatch, 403, body)
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_nested_admin_policy_block_is_terminal(self, monkeypatch):
        body = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": SECRET_TEXT}}
        body["error"]["details"] = [{"@type": "type.googleapis.com/google.rpc.Help"}, _error_info("AdminPolicyBlock")]
        _http(monkeypatch, 403, body)
        with pytest.raises(Problem) as exc:
            _call()
        assert (exc.value.code, exc.value.status) == ("google_mcp_policy_blocked", 403)
        assert exc.value.extra["mcp_reason"] == "AdminPolicyBlock"
        assert exc.value.extra["mcp_status"] == "PERMISSION_DENIED"
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")
        _no_secrets(exc.value)

    def test_user_denied_action_needs_approval_without_cache(self, monkeypatch):
        _http(monkeypatch, 403, {"error": {"code": 403, "details": [_error_info("UserDeniedAction")]}})
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == "google_mcp_approval_required"
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_plain_403_on_mode_is_disabled(self, monkeypatch):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _http(monkeypatch, 403, {"error": {"code": 403, "status": "PERMISSION_DENIED"}})
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == "google_mcp_disabled"
        assert google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_endpoint_404_falls_back_and_caches(self, monkeypatch):
        _http(monkeypatch, 404, None)
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_403_quota_does_not_poison_cache(self, monkeypatch):
        _http(monkeypatch, 403, {"error": {"code": 403, "status": "RESOURCE_EXHAUSTED", "message": SECRET_TEXT}})
        with pytest.raises(Problem) as exc:
            _call()
        assert (exc.value.code, exc.value.status, exc.value.retryable) == ("gmail_unavailable", 503, True)
        assert exc.value.extra["mcp_status"] == "RESOURCE_EXHAUSTED"
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_5xx_falls_back_for_this_call_only(self, monkeypatch):
        _http(monkeypatch, 503, {"error": {"code": 503, "status": "UNAVAILABLE"}})
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_5xx_without_transport_fallback_is_unavailable(self, monkeypatch):
        _http(monkeypatch, 502, None)
        with pytest.raises(Problem) as exc:
            _call("send_message", fallback_on_transport_error=False)
        assert (exc.value.code, exc.value.retryable) == ("google_mcp_unavailable", True)
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_400_google_error_body_names_only_its_status(self, monkeypatch):
        _http(monkeypatch, 400, {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": SECRET_TEXT}})
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == "google_mcp_error"
        assert "(INVALID_ARGUMENT)" in exc.value.detail
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")
        _no_secrets(exc.value)

    def test_auth_falls_back_without_cache(self, monkeypatch):
        _http(monkeypatch, 401, {"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")


class TestRpcClassification:
    def test_input_required_is_never_a_payload(self, monkeypatch):
        result = {"resultType": "input_required", "structuredContent": {"id": "msg-18c0ffee"}, "inputRequests": {}}
        _answer(monkeypatch, {"jsonrpc": "2.0", "id": "1", "result": result})
        with pytest.raises(Problem) as exc:
            _call()
        assert (exc.value.code, exc.value.status) == ("google_mcp_approval_required", 403)
        assert exc.value.extra == {"mcp_tool": "get_message", "mcp_classification": "input_required"}
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_unpack_refuses_input_required(self):
        with pytest.raises(Problem, match="interactive approval"):
            google_mcp.unpack({"result": {"resultType": "input_required", "content": [{"type": "text", "text": "{}"}]}})

    def test_missing_client_capability_rpc_error(self, monkeypatch):
        _answer(monkeypatch, {"jsonrpc": "2.0", "id": "1", "error": {"code": -32021, "message": SECRET_TEXT}})
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == "google_mcp_approval_required"
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")
        _no_secrets(exc.value)

    def test_rpc_error_with_google_metadata(self, monkeypatch):
        data = {"google.com/error": {"code": 7, "details": [_error_info("AdminPolicyBlock")]}}
        _answer(monkeypatch, {"error": {"code": -32000, "message": SECRET_TEXT, "data": data}})
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == "google_mcp_policy_blocked"
        assert exc.value.extra["mcp_status"] == "PERMISSION_DENIED"

    def test_rpc_error_not_found_is_not_a_missing_item(self, monkeypatch):
        """A method-level not found says nothing about the message; only a tool result can."""
        _answer(monkeypatch, {"error": {"code": -32601, "message": "Method not found"}})
        with pytest.raises(Problem) as exc:
            _call()
        assert (exc.value.code, exc.value.status) == ("google_mcp_error", 502)

    def test_structured_admin_policy_block_in_tool_result(self, monkeypatch):
        """The live v0.6.444 shape: an isError result whose text says permission denied. It must not fall back."""
        meta = {"code": 403, "status": "PERMISSION_DENIED", "details": [_error_info("AdminPolicyBlock")]}
        _answer(monkeypatch, _tool_error("Permission denied: " + SECRET_TEXT, meta))
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == "google_mcp_policy_blocked"
        assert exc.value.detail.startswith("Google Workspace policy blocked this MCP request (AdminPolicyBlock)")
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")
        _no_secrets(exc.value)

    def test_permission_denied_text_names_its_status(self, monkeypatch):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error("Permission denied. " + SECRET_TEXT))
        with pytest.raises(Problem) as exc:
            _call()
        assert (exc.value.code, exc.value.status) == ("google_mcp_error", 502)
        assert exc.value.detail == "Google MCP tool returned an error (PERMISSION_DENIED); try again"
        assert exc.value.extra["mcp_status"] == "PERMISSION_DENIED"
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")
        _no_secrets(exc.value)

    def test_service_disabled_reason_beats_permission_denied(self, monkeypatch):
        meta = {"status": "PERMISSION_DENIED", "details": [_error_info("SERVICE_DISABLED")]}
        _answer(monkeypatch, _tool_error(SECRET_TEXT, meta))
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert google_mcp._cached_fallback("gmail", "ana@acme.example")

    @pytest.mark.parametrize(
        "text",
        ["Gmail API has not been used in project 123 before or it is disabled", "Client is not an AI-powered agent"],
    )
    def test_service_wide_text_falls_back_and_caches(self, monkeypatch, text):
        _answer(monkeypatch, _tool_error(text))
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_not_found_metadata_is_404(self, monkeypatch):
        _answer(monkeypatch, _tool_error(SECRET_TEXT, {"code": 404, "status": "NOT_FOUND"}))
        with pytest.raises(Problem) as exc:
            _call()
        assert (exc.value.code, exc.value.status) == ("not_found", 404)
        assert exc.value.extra["mcp_status"] == "NOT_FOUND"
        _no_secrets(exc.value)

    def test_not_found_text_is_404(self, monkeypatch):
        _answer(monkeypatch, _tool_error("Requested entity was not found."))
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.status == 404

    def test_resource_exhausted_is_retryable_quota(self, monkeypatch):
        _answer(monkeypatch, _tool_error(SECRET_TEXT, {"code": 8}))
        with pytest.raises(Problem) as exc:
            _call()
        assert (exc.value.code, exc.value.status, exc.value.retryable) == ("gmail_unavailable", 503, True)
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_unavailable_tool_result_falls_back_once(self, monkeypatch):
        _answer(monkeypatch, _tool_error(SECRET_TEXT, {"status": "UNAVAILABLE"}))
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_failed_precondition_from_code(self, monkeypatch):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error(SECRET_TEXT, {"code": 9}))
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.detail == "Google MCP tool returned an error (FAILED_PRECONDITION); try again"
        assert exc.value.extra["mcp_classification"] == "tool_error"

    def test_unknown_tool_error_has_no_tag(self, monkeypatch):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error(SECRET_TEXT))
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.detail == "Google MCP tool returned an error; try again"
        assert exc.value.extra == {"mcp_tool": "get_message", "mcp_classification": "unknown_tool_error"}
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_unlisted_status_word_is_dropped(self, monkeypatch):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error("", {"status": SECRET_TEXT, "details": [{"reason": SECRET_TEXT}]}))
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.extra["mcp_classification"] == "unknown_tool_error"
        _no_secrets(exc.value)

    def test_transport_failure_probe_is_unknown(self, monkeypatch):
        def fail(*a, **kw):
            raise Problem("google_mcp_unavailable", "Google MCP did not answer; try again", 502, retryable=True)

        monkeypatch.setattr(google_mcp, "mcp_call", fail)
        assert google_mcp.probe("gmail", "tok") == "unknown"
        assert not google_mcp._cached_fallback("gmail", "_probe")


class TestFailureDiagnostics:
    def test_one_safe_warning_per_failure(self, monkeypatch, caplog):
        meta = {"code": 403, "status": "PERMISSION_DENIED", "details": [_error_info("AdminPolicyBlock")]}
        _answer(monkeypatch, _tool_error(SECRET_TEXT, meta))
        with caplog.at_level("WARNING", logger="tico.google_mcp"), pytest.raises(Problem):
            _call()
        records = [r for r in caplog.records if r.name == "tico.google_mcp"]
        assert len(records) == 1
        line = records[0].getMessage()
        for field in (
            "service=gmail",
            "tool=get_message",
            "http_status=None",
            "result_type=complete",
            "google_status=PERMISSION_DENIED",
            "google_reason=AdminPolicyBlock",
            "classification=policy_blocked",
            "duration_ms=",
        ):
            assert field in line
        assert not any(part in line for part in SECRET_PARTS)

    def test_http_failure_logs_status(self, monkeypatch, caplog):
        _http(monkeypatch, 429, {"error": {"code": 429, "message": SECRET_TEXT}})
        with caplog.at_level("WARNING", logger="tico.google_mcp"), pytest.raises(Problem):
            _call()
        line = next(r.getMessage() for r in caplog.records if r.name == "tico.google_mcp")
        assert "http_status=429" in line and "classification=quota" in line
        assert not any(part in line for part in SECRET_PARTS)

    def test_rpc_failure_logs_code(self, monkeypatch, caplog):
        _answer(monkeypatch, {"error": {"code": -32021, "message": SECRET_TEXT}})
        with caplog.at_level("WARNING", logger="tico.google_mcp"), pytest.raises(Problem):
            _call()
        line = next(r.getMessage() for r in caplog.records if r.name == "tico.google_mcp")
        assert "rpc_code=-32021" in line and "classification=approval_required" in line

    def test_success_logs_nothing(self, monkeypatch, caplog):
        _answer(monkeypatch, {"result": {"structuredContent": {"labels": []}}})
        with caplog.at_level("WARNING", logger="tico.google_mcp"):
            _call("list_labels")
        assert not [r for r in caplog.records if r.name == "tico.google_mcp"]


class TestGmailLiveTerminalErrors:
    """A refusal MCP classifies as terminal surfaces as-is: no REST read of the same body."""

    def test_message_input_required_does_not_read_rest(self, monkeypatch, minted, gmail_http):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, {"result": {"resultType": "input_required", "structuredContent": {"id": "m1"}}})
        with pytest.raises(Problem) as exc:
            G.message(None, BOX, "m1")
        assert exc.value.code == "google_mcp_approval_required"
        assert gmail_http["calls"] == []

    def test_thread_policy_block_does_not_read_rest(self, monkeypatch, minted, gmail_http):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error(SECRET_TEXT, {"details": [_error_info("AdminPolicyBlock")]}))
        with pytest.raises(Problem) as exc:
            G.thread(None, BOX, "t1")
        assert exc.value.code == "google_mcp_policy_blocked"
        assert gmail_http["calls"] == []

    def test_raw_message_not_found_is_404(self, monkeypatch, minted, gmail_http):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error(SECRET_TEXT, {"status": "NOT_FOUND"}))
        with pytest.raises(Problem) as exc:
            G.raw_message(None, BOX, "m1")
        assert (exc.value.code, exc.value.status) == ("not_found", 404)
        assert gmail_http["calls"] == []

    def test_message_generic_tool_error_is_not_a_deletion(self, monkeypatch, minted, gmail_http):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error(SECRET_TEXT))
        with pytest.raises(Problem) as exc:
            G.message(None, BOX, "m1")
        assert exc.value.status == 502
        assert gmail_http["calls"] == []


class TestToolErrorCallFallback:
    """In auto, a tool error sends that one call to REST and leaves MCP on for the mailbox's other tools."""

    @pytest.mark.parametrize(
        ("meta", "text", "kind"),
        [
            ({"code": 9}, SECRET_TEXT, "tool_error"),
            (None, SECRET_TEXT, "unknown_tool_error"),
            (None, "Bad Request", "tool_error"),
        ],
    )
    def test_auto_falls_back_for_this_call_without_cache(self, monkeypatch, caplog, meta, text, kind):
        _answer(monkeypatch, _tool_error(text, meta))
        with caplog.at_level("WARNING", logger="tico.google_mcp"), pytest.raises(google_mcp.McpFallback):
            _call()
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")
        line = next(r.getMessage() for r in caplog.records if r.name == "tico.google_mcp")
        assert f"classification={kind}" in line

    def test_healthy_tool_keeps_mcp_after_a_tool_error(self, monkeypatch):
        answers = iter([_tool_error(SECRET_TEXT), {"result": {"structuredContent": {"labels": []}}}])
        monkeypatch.setattr(google_mcp, "mcp_call", lambda *a, **kw: next(answers))
        with pytest.raises(google_mcp.McpFallback):
            _call()
        assert _call("list_labels") == {"labels": []}

    @pytest.mark.parametrize("meta", [{"code": 9}, None])
    def test_no_transport_fallback_keeps_the_error(self, monkeypatch, meta):
        """send_message never retries over REST: the MCP send may have gone out."""
        _answer(monkeypatch, _tool_error(SECRET_TEXT, meta))
        with pytest.raises(Problem) as exc:
            _call("send_message", fallback_on_transport_error=False)
        assert exc.value.code == "google_mcp_error"
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    @pytest.mark.parametrize("meta", [{"code": 9}, None])
    def test_on_mode_keeps_the_error(self, monkeypatch, meta):
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, _tool_error(SECRET_TEXT, meta))
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == "google_mcp_error"

    @pytest.mark.parametrize(
        ("response", "code"),
        [
            (_tool_error(SECRET_TEXT, {"details": [_error_info("AdminPolicyBlock")]}), "google_mcp_policy_blocked"),
            (_tool_error(SECRET_TEXT, {"details": [_error_info("UserDeniedAction")]}), "google_mcp_approval_required"),
            ({"result": {"resultType": "input_required", "content": []}}, "google_mcp_approval_required"),
            (_tool_error(SECRET_TEXT, {"status": "NOT_FOUND"}), "not_found"),
            (_tool_error(SECRET_TEXT, {"status": "RESOURCE_EXHAUSTED"}), "gmail_unavailable"),
        ],
    )
    def test_terminal_failures_never_fall_back(self, monkeypatch, response, code):
        _answer(monkeypatch, response)
        with pytest.raises(Problem) as exc:
            _call()
        assert exc.value.code == code
        assert not google_mcp._cached_fallback("gmail", "ana@acme.example")

    def test_gmail_live_message_reads_rest_after_a_tool_error(self, monkeypatch, minted, gmail_http):
        monkeypatch.setattr(google_mcp, "use_mcp", lambda *a: True)
        _answer(monkeypatch, _tool_error(SECRET_TEXT))
        assert G.message(None, BOX, "m1")["id"] == "m1"
        assert gmail_http["calls"]

    def test_gmail_live_organize_falls_back_to_rest_on_rpc_error_in_auto_mode(self, monkeypatch, minted, gmail_http):
        """Archiving via update_message_labels (removing INBOX) can return a JSON-RPC error on Gmail MCP; in auto mode
        organize falls back to REST messages/batchModify for the remaining messages, while policy errors still raise."""
        monkeypatch.setattr(google_mcp, "use_mcp", lambda *a: True)
        _answer(monkeypatch, {"jsonrpc": "2.0", "id": "1", "error": {"code": -32000, "message": "cannot remove INBOX"}})
        G.organize(None, BOX, ["m1", "m2"], remove=("INBOX",))
        batch = [(path, body) for path, body, _tok in gmail_http["writes"] if path.endswith("/messages/batchModify")]
        assert len(batch) == 1 and batch[0][1]["ids"] == ["m1", "m2"] and batch[0][1]["removeLabelIds"] == ["INBOX"]

        # Policy errors never fall back to REST.
        gmail_http["writes"].clear()
        data = {"google.com/error": {"code": 7, "details": [_error_info("AdminPolicyBlock")]}}
        _answer(monkeypatch, {"error": {"code": -32000, "message": SECRET_TEXT, "data": data}})
        with pytest.raises(Problem) as exc:
            G.organize(None, BOX, ["m1"], remove=("INBOX",))
        assert exc.value.code == "google_mcp_policy_blocked" and gmail_http["writes"] == []

        # Strict MCP=on keeps google_mcp_error without falling back to REST.
        monkeypatch.setenv("TICO_GOOGLE_MCP", "on")
        _answer(monkeypatch, {"jsonrpc": "2.0", "id": "1", "error": {"code": -32000, "message": "cannot remove INBOX"}})
        with pytest.raises(Problem) as exc:
            G.organize(None, BOX, ["m1"], remove=("INBOX",))
        assert exc.value.code == "google_mcp_error" and gmail_http["writes"] == []
