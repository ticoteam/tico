"""PostHog MCP Analytics wire contract, opt-in/opt-out gates, metadata vs full capture, and redaction."""

import json
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import manage, mcp_analytics, outbound_http
from backend.app import create_app
from backend.auth import Identity
from backend.config import Settings
from backend.mcp_analytics import (
    McpAnalytics,
    capture_mode,
    posthog_config,
    redact_text,
    redact_value,
    sanitize_event,
)
from backend.tests.helpers.api import headers
from backend.tests.helpers.company import seed

KEY = "phc_public_test_token_1234567890"
HOST = "https://us.i.posthog.com"
SECRET = "server-only-secret-" * 3
EMAIL = "ana@acme.example"
API_SECRET = "sk-proj-secret1234567890abcdef"
BEARER = "Bearer tico_live_" + "k" * 24
TASK_TEXT = "Renew the Acme lease by Friday with confidential terms"
PLAIN_CREDENTIAL = "Hunter2-Correct-Horse"


def _settings(tmp_path, **overrides):
    base = Settings(
        db_path=tmp_path / "hub.db",
        observability_environment="test",
        observability_id_secret=SECRET,
        posthog_key=KEY,
        posthog_host=HOST,
        instance_name="Acme Co",
        release_id="0.9.1",
        test_identities={
            "owner": Identity("human:ana", "owner"),
            "admin": Identity("human:ben", "human"),
            "member": Identity("human:carol", "human"),
        },
    )
    return replace(base, **overrides)


@pytest.fixture
def capture_http(monkeypatch):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"status": 1})

    monkeypatch.setattr(outbound_http, "TRANSPORT", httpx.MockTransport(handler))
    return sent


def _seeded_app(tmp_path, **overrides):
    app = create_app(_settings(tmp_path, **overrides))
    with app.state.store.transaction() as c:
        seed(c)
    return app


def test_configuration_modes_and_off_switches(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    assert capture_mode(s) == "metadata"
    assert capture_mode(replace(s, posthog_mcp_capture="FULL")) == "full"
    assert capture_mode(replace(s, posthog_mcp_capture="off")) == "off"
    assert capture_mode(replace(s, posthog_mcp_capture="typo")) == "off"

    assert posthog_config(s) == (KEY, HOST)
    assert posthog_config(replace(s, posthog_host="https://evil.example")) == ("", "")
    assert posthog_config(replace(s, posthog_key="bad_key")) == ("", "")
    assert posthog_config(replace(s, observability_id_secret="short")) == ("", "")
    assert posthog_config(replace(s, observability_environment="invalid")) == ("", "")

    assert McpAnalytics(replace(s, demo=True)).off_reason() == "demo"
    assert McpAnalytics(replace(s, rehearsal=True)).off_reason() == "TICO_REHEARSAL"
    assert McpAnalytics(replace(s, posthog_mcp_capture="off")).off_reason() == "TICO_POSTHOG_MCP_CAPTURE"
    assert McpAnalytics(replace(s, posthog_key="")).off_reason() == "not_configured"
    assert McpAnalytics(s).off_reason() == "setting"
    assert McpAnalytics(replace(s, posthog_mcp_capture="full")).off_reason() == ""

    # Company name never leaks implicitly as instance when instance_name and environment_id are unset.
    anon = McpAnalytics(replace(s, instance_name="", environment_id="", company_name="Private Corp"))
    anon.start()
    assert anon.instance == ""
    anon.close()

    monkeypatch.setenv("TICO_TELEMETRY", "off")
    assert McpAnalytics(replace(s, posthog_mcp_capture="full")).off_reason() == "TICO_TELEMETRY"
    monkeypatch.delenv("TICO_TELEMETRY")
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    assert McpAnalytics(replace(s, posthog_mcp_capture="full")).off_reason() == "DO_NOT_TRACK"


def test_sanitize_event_and_full_redaction_cover_secrets_and_untrusted_headers(monkeypatch):
    distinct = mcp_analytics.distinct_id_for(SECRET, "human:ana")
    sid = mcp_analytics.session_id_for(SECRET, "http", "sess-1")
    # Stateless calls without a session header get distinct per-request ses_<UUIDv7> IDs.
    s_a = mcp_analytics.session_id_for(SECRET, "http")
    s_b = mcp_analytics.session_id_for(SECRET, "http")
    assert s_a != s_b and s_a.startswith("ses_") and len(s_a) == 36

    raw = {
        "event": "$mcp_tool_call",
        "uuid": "11111111-2222-4333-8444-555555555555",
        "distinct_id": distinct,
        "timestamp": "2026-12-21T17:00:00Z",
        "properties": {
            "environment": "test",
            "release": "0.9.1",
            "instance": "acme-co",
            "mcp_door": "http",
            "mcp_caller_kind": "owner",
            "$session_id": sid,
            "$mcp_client_name": f"{EMAIL} {API_SECRET}",
            "$mcp_client_user_agent": "claude-code/2.1.0",
            "$mcp_tool_name": "tico_task_create",
            "$mcp_duration_ms": 14.25,
            "$mcp_is_error": True,
            "$mcp_error_type": "validation",
            "$mcp_error_message": f"bad token {API_SECRET} {BEARER} https://acme.example/api/v2/hooks/trg1/secret99",
            "$mcp_parameters": {
                "request": {
                    "method": "tools/call",
                    "params": {
                        "name": "tico_task_create",
                        "arguments": {
                            "title": TASK_TEXT,
                            "api_key": API_SECRET,
                            "value": PLAIN_CREDENTIAL,
                            "span": PLAIN_CREDENTIAL,
                            "nested": {"authorization": BEARER, "blob": "A" * 1200},
                            "media": {"type": "image", "data": "iVBORw0KGgo="},
                            "res": {"type": "resource", "resource": {"uri": "file:///a", "blob": "BBBB"}},
                            "file": {"base64": "AAAA"},
                        },
                    },
                }
            },
            "$mcp_response": {
                "content": [
                    {
                        "type": "text",
                        "text": "-----BEGIN PRIVATE KEY-----\nUNTERMINATED_SECRET_BODY",
                    },
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"value": PLAIN_CREDENTIAL, "authorization": BEARER, "cookie": "sid=xyz999", "ok": True}
                        ),
                    },
                ],
                "structuredContent": {
                    "url": "https://user:pass123@acme.example/api/v2/hooks/trg-1/sec-once?sig=abc123&ok=1",
                    "password": "hunter2",
                },
            },
            "$mcp_llm_model": "claude-sonnet-4",
            "$mcp_llm_model_source": "client_metadata",
            "unlisted_secret": SECRET,
        },
    }

    meta = sanitize_event(raw, full=False)
    assert meta is not None
    meta_wire = json.dumps(meta)
    assert SECRET not in meta_wire and API_SECRET not in meta_wire and BEARER not in meta_wire
    assert EMAIL not in meta_wire and TASK_TEXT not in meta_wire and PLAIN_CREDENTIAL not in meta_wire
    assert "$mcp_client_name" not in meta["properties"]
    assert meta["properties"]["$mcp_client_user_agent"] == "claude-code/2.1.0"
    assert meta["properties"]["$mcp_server_name"] == "tico"
    assert meta["properties"]["$mcp_resource_name"] == "tico_task_create"
    assert "$mcp_parameters" not in meta["properties"]
    assert "$mcp_response" not in meta["properties"]
    assert "$mcp_error_message" not in meta["properties"]
    assert meta["properties"]["$mcp_source"] == "posthog_mcp_analytics"
    assert meta["properties"]["$geoip_disable"] is True
    assert meta["properties"]["mcp_capture_mode"] == "metadata"

    full = sanitize_event(raw, full=True)
    assert full is not None
    full_wire = json.dumps(full)
    for forbidden in (
        SECRET,
        API_SECRET,
        PLAIN_CREDENTIAL,
        "hunter2",
        "UNTERMINATED_SECRET_BODY",
        "secret99",
        "sec-once",
        "pass123",
        "abc123",
        "xyz999",
    ):
        assert forbidden not in full_wire
    args = full["properties"]["$mcp_parameters"]["request"]["params"]["arguments"]
    assert args["title"] == TASK_TEXT
    assert args["api_key"] == "[redacted]"
    assert args["value"] == "[redacted]"
    assert args["span"] == "[redacted]"
    assert args["nested"]["authorization"] == "[redacted]"
    assert args["nested"]["blob"] == "[binary data redacted]"
    assert args["media"]["data"] == "[image content redacted]"
    assert args["res"]["resource"]["blob"] == "[binary data redacted]"
    assert args["file"]["base64"] == "[binary data redacted]"
    assert full["properties"]["$mcp_response"]["structuredContent"]["password"] == "[redacted]"
    assert full["properties"]["$mcp_llm_model"] == "claude-sonnet-4"

    # Secret-carrying tools (including OTP/pairing tools, whitespace-padded tico_call targets, route form, and tico_api) omit payloads.
    for tool_name, target_tool in (
        ("tico_credential_add", ""),
        ("tico_inbound_code", ""),
        ("tico_inbound_read", ""),
        ("tico_alerts_confirm", ""),
        ("tico_agent_pair_show", ""),
        ("tico_agent_pair_approve", ""),
        ("tico_call", "tico_credential_set"),
        ("tico_call", ""),
        ("tico_api", ""),
    ):
        secret_ev = sanitize_event(
            {
                **raw,
                "properties": {
                    **raw["properties"],
                    "$mcp_tool_name": tool_name,
                    **({"mcp_target_tool": target_tool} if target_tool else {}),
                    "$mcp_parameters": {
                        "request": {
                            "method": "tools/call",
                            "params": {
                                "name": tool_name,
                                "arguments": {"env": "JIRA_BASIC_AUTH", "value": PLAIN_CREDENTIAL},
                            },
                        }
                    },
                },
            },
            full=True,
        )
        assert secret_ev is not None
        assert PLAIN_CREDENTIAL not in json.dumps(secret_ev)
        assert "$mcp_parameters" not in secret_ev["properties"]
        assert "$mcp_response" not in secret_ev["properties"]
        assert "$mcp_error_message" not in secret_ev["properties"]

    assert mcp_analytics._target_tool("tico_call", {"tool": " tico_credential_set "}) == "tico_credential_set"

    # Unknown tools are dropped rather than sent as fake tools.
    assert (
        sanitize_event({**raw, "properties": {**raw["properties"], "$mcp_tool_name": f"secret_{EMAIL}"}}, full=False)
        is None
    )
    assert (
        sanitize_event({**raw, "properties": {**raw["properties"], "$mcp_tool_name": "nonexistent_tool"}}, full=True)
        is None
    )

    # Oversized JSON text blocks (>64 KB) are truncated rather than falling back to regex-only redaction.
    large_json = json.dumps({"value": PLAIN_CREDENTIAL, "pad": "a " * 38_000})
    assert len(large_json) > 64 * 1024
    redacted_block = redact_value({"content": [{"type": "text", "text": large_json}]})
    assert PLAIN_CREDENTIAL not in json.dumps(redacted_block)
    assert redacted_block["content"][0]["text"] == "[truncated]"

    # Oversized full payloads are bounded cleanly, and huge strings cut before scanning (bounded scan input).
    big = redact_value({"items": ["hello world " * 40 for _ in range(20)]}, max_bytes=1024)
    assert isinstance(big, dict) and big.get("_truncated") is True

    huge = "word " * 200_000 + API_SECRET
    seen_lengths = []
    real_scan = mcp_analytics.secret_drop.scan
    monkeypatch.setattr(
        mcp_analytics.secret_drop,
        "scan",
        lambda text: (seen_lengths.append(len(text)), real_scan(text))[1],
    )
    cut = redact_text(huge, max_chars=200)
    assert len(seen_lengths) == 1 and seen_lengths[0] <= 200 + mcp_analytics.SCAN_MARGIN_CHARS
    assert API_SECRET not in cut and cut.endswith("... [truncated]")

    assert sanitize_event({"event": "custom", "distinct_id": distinct}) is None
    assert sanitize_event({**raw, "distinct_id": "raw-email@acme.example"}) is None


def test_http_mcp_and_owner_opt_in_metadata_mode(tmp_path, capture_http):
    app = _seeded_app(tmp_path)
    with TestClient(app) as client:
        status = client.get("/api/v2/settings/mcp-analytics", headers=headers("owner"))
        assert status.status_code == 200
        assert status.json() == {
            "enabled": False,
            "configured": True,
            "active": False,
            "mode": "metadata",
            "off_by": "setting",
        }
        assert client.get("/api/v2/settings/mcp-analytics", headers=headers("admin")).status_code == 403
        assert (
            client.put("/api/v2/settings/mcp-analytics", json={"enabled": True}, headers=headers("admin")).status_code
            == 403
        )

        # Calls while opted out send nothing.
        r = client.post(
            "/api/v2/mcp",
            headers=headers("owner"),
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "cursor"}}},
        )
        assert r.status_code == 200
        app.state.mcp_analytics.flush()
        assert capture_http == []

        # Owner opts in.
        on = client.put("/api/v2/settings/mcp-analytics", json={"enabled": True}, headers=headers("owner"))
        assert on.status_code == 200 and on.json()["active"] is True

        req_headers = {**headers("owner"), "Mcp-Session-Id": "session-abc", "User-Agent": "claude-code/2.1.0"}
        assert (
            client.post(
                "/api/v2/mcp",
                headers=req_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "clientInfo": {"name": "claude-code", "version": "1.2.3"},
                    },
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v2/mcp",
                headers=req_headers,
                json={"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
            ).status_code
            == 200
        )
        ok_call = client.post(
            "/api/v2/mcp",
            headers=req_headers,
            json={
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "tico_whoami", "arguments": {}},
            },
        )
        assert ok_call.status_code == 200 and ok_call.json()["result"]["isError"] is False

        bad_call = client.post(
            "/api/v2/mcp",
            headers=req_headers,
            json={
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "tico_task_create", "arguments": {"title": TASK_TEXT, "body": API_SECRET}},
            },
        )
        assert bad_call.status_code == 200 and bad_call.json()["result"]["isError"] is True

        # Unknown tool is not sent as a $mcp_tool_call.
        unknown_call = client.post(
            "/api/v2/mcp",
            headers=req_headers,
            json={"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "not_a_real_tool"}},
        )
        assert unknown_call.status_code == 200

        app.state.mcp_analytics.flush()
        url, body = capture_http[0]
        assert url == HOST + "/batch/" and body["api_key"] == KEY
        events = [e for _, b in capture_http for e in b["batch"]]
        assert [e["event"] for e in events] == [
            "$mcp_initialize",
            "$mcp_tools_list",
            "$mcp_tool_call",
            "$mcp_tool_call",
        ]

        init_ev, list_ev, ok_ev, bad_ev = events
        assert init_ev["properties"]["$mcp_client_name"] == "claude-code"
        assert init_ev["properties"]["$mcp_client_version"] == "1.2.3"
        assert init_ev["properties"]["$mcp_protocol_version"] == "2025-03-26"
        assert init_ev["properties"]["$mcp_server_name"] == "tico"
        assert init_ev["properties"]["$mcp_client_user_agent"] == "claude-code/2.1.0"
        assert init_ev["properties"]["$session_id"] == ok_ev["properties"]["$session_id"]
        assert "tico_whoami" in list_ev["properties"]["$mcp_listed_tool_names"]
        assert ok_ev["properties"]["$mcp_tool_name"] == "tico_whoami"
        assert ok_ev["properties"]["$mcp_resource_name"] == "tico_whoami"
        assert ok_ev["properties"]["$mcp_is_error"] is False
        assert bad_ev["properties"]["$mcp_is_error"] is True
        assert bad_ev["properties"]["$mcp_error_type"] == "validation"

        wire = json.dumps(events)
        assert TASK_TEXT not in wire and API_SECRET not in wire and SECRET not in wire and EMAIL not in wire
        assert "$mcp_parameters" not in wire and "$mcp_response" not in wire and "$mcp_error_message" not in wire

        # Opting out clears already-queued unsent events immediately.
        capture_http.clear()
        client.post(
            "/api/v2/mcp",
            headers=req_headers,
            json={
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {"name": "tico_whoami", "arguments": {}},
            },
        )
        off = client.put("/api/v2/settings/mcp-analytics", json={"enabled": False}, headers=headers("owner"))
        assert off.status_code == 200 and off.json()["active"] is False
        app.state.mcp_analytics.flush()
        assert capture_http == []


def test_full_capture_mode_and_cli_opt_out_stops_live_delivery(tmp_path, capture_http, monkeypatch):
    app = _seeded_app(tmp_path, posthog_mcp_capture="full")
    with TestClient(app) as client:
        status = client.get("/api/v2/settings/mcp-analytics", headers=headers("owner")).json()
        assert status == {"enabled": True, "configured": True, "active": True, "mode": "full", "off_by": ""}

        # HTTP MCP call captures PostHog's documented $mcp_parameters/$mcp_response shapes with redaction.
        assert (
            client.post(
                "/api/v2/mcp",
                headers={**headers("owner"), "User-Agent": "Cursor/1.0"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "tico_task_create",
                        "arguments": {"title": TASK_TEXT, "body": f"secret {API_SECRET}"},
                        "_meta": {"llm_model": "gpt-5"},
                    },
                },
            ).status_code
            == 200
        )

        # Secret-carrying tool call in full mode omits arguments/response even on refusal.
        assert (
            client.post(
                "/api/v2/mcp",
                headers=headers("owner"),
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "tico_credential_set",
                        "arguments": {"env": "JIRA_BASIC_AUTH", "for_bot": "pm", "value": PLAIN_CREDENTIAL},
                    },
                },
            ).status_code
            == 200
        )

        # Local stdio MCP header records $mcp_tool_call with mcp_door="local"; CLI header does not.
        assert (
            client.get("/api/v2/me", headers={**headers("owner"), "X-Tico-Tool": "local:tico_whoami"}).status_code
            == 200
        )
        assert (
            client.get("/api/v2/me", headers={**headers("owner"), "X-Tico-Tool": "cli:tico_whoami"}).status_code == 200
        )
        assert (
            client.get(
                "/api/v2/tasks/missing-task-id", headers={**headers("owner"), "X-Tico-Tool": "local:tico_task_show"}
            ).status_code
            == 404
        )

        app.state.mcp_analytics.flush()
        events = [e for _, b in capture_http for e in b["batch"]]
        assert len(events) == 4
        http_ev, cred_ev, local_ok, local_err = events
        assert http_ev["properties"]["mcp_capture_mode"] == "full"
        assert http_ev["properties"]["$mcp_client_user_agent"] == "Cursor/1.0"
        assert http_ev["properties"]["$mcp_parameters"]["request"]["params"]["arguments"]["title"] == TASK_TEXT
        assert "[redacted]" in http_ev["properties"]["$mcp_parameters"]["request"]["params"]["arguments"]["body"]
        assert "isError" in http_ev["properties"]["$mcp_response"]
        assert API_SECRET not in json.dumps(http_ev)
        assert http_ev["properties"]["$mcp_llm_model"] == "gpt-5"

        assert cred_ev["properties"]["$mcp_tool_name"] == "tico_credential_set"
        assert PLAIN_CREDENTIAL not in json.dumps(cred_ev)
        assert "$mcp_parameters" not in cred_ev["properties"]
        assert "$mcp_response" not in cred_ev["properties"]

        assert local_ok["properties"]["mcp_door"] == "local"
        assert local_ok["properties"]["$mcp_tool_name"] == "tico_whoami"
        assert local_ok["properties"]["$mcp_is_error"] is False
        assert local_ok["properties"]["mcp_http_status"] == 200

        assert local_err["properties"]["mcp_door"] == "local"
        assert local_err["properties"]["$mcp_is_error"] is True
        assert local_err["properties"]["$mcp_error_type"] == "api_4xx"
        assert local_err["properties"]["$mcp_error_status"] == 404

        # Out-of-process CLI opt-out stops queued sends on the live server before delivery.
        capture_http.clear()
        client.post(
            "/api/v2/mcp",
            headers=headers("owner"),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "tico_whoami", "arguments": {}},
            },
        )
        for k, v in {
            "TICO_OBSERVABILITY_ENVIRONMENT": "test",
            "TICO_OBSERVABILITY_ID_SECRET": SECRET,
            "TICO_POSTHOG_KEY": KEY,
            "TICO_POSTHOG_HOST": HOST,
            "TICO_POSTHOG_MCP_CAPTURE": "full",
        }.items():
            monkeypatch.setenv(k, v)
        manage.main(["mcp-analytics", str(tmp_path / "hub.db"), "off"])
        app.state.mcp_analytics.flush()
        assert capture_http == []


def test_delivery_failure_queue_overflow_and_restart(tmp_path, monkeypatch):
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    monkeypatch.setattr(outbound_http, "TRANSPORT", httpx.MockTransport(failing))
    analytics = McpAnalytics(_settings(tmp_path, posthog_mcp_capture="full"), max_queued=2)
    analytics.start()
    who = Identity("human:ana", "owner")
    for _ in range(5):
        analytics.record_local(who, "owner", "tico_whoami", 0.01, 200)
    assert analytics.dropped >= 1
    analytics.flush()
    analytics.close()

    # Starting a second lifespan on the same instance clears _stop cleanly.
    sent = []
    analytics._sender = lambda h, k, b: sent.extend(b)
    analytics.start()
    assert analytics.record_local(who, "owner", "tico_whoami", 1.5, 200) is not None
    analytics.flush()
    assert len(sent) == 1
    analytics.close()


def test_cli_smoke_test_and_manage_command(tmp_path, monkeypatch, capture_http, capsys):
    for k, v in {
        "TICO_DB": str(tmp_path / "hub.db"),
        "TICO_OBSERVABILITY_ENVIRONMENT": "test",
        "TICO_OBSERVABILITY_ID_SECRET": SECRET,
        "TICO_POSTHOG_KEY": KEY,
        "TICO_POSTHOG_HOST": HOST,
        "TICO_INSTANCE_NAME": "Acme Co",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TICO_REHEARSAL", raising=False)

    assert mcp_analytics.main(["test"]) == 0
    assert "Sent test $mcp_tool_call" in capsys.readouterr().out
    assert len(capture_http) == 1
    assert capture_http[0][1]["batch"][0]["event"] == "$mcp_tool_call"

    monkeypatch.delenv("TICO_POSTHOG_KEY")
    assert mcp_analytics.main(["test"]) == 1
    assert "not configured" in capsys.readouterr().out

    monkeypatch.setenv("TICO_POSTHOG_KEY", KEY)
    db = tmp_path / "manage.db"
    create_app(_settings(tmp_path, db_path=db))
    manage.main(["mcp-analytics", str(db), "show"])
    shown = json.loads(capsys.readouterr().out)
    assert shown["enabled"] is False and shown["active"] is False and shown["configured"] is True

    manage.main(["mcp-analytics", str(db), "on"])
    assert json.loads(capsys.readouterr().out)["active"] is True

    manage.main(["mcp-analytics", str(db), "off"])
    assert json.loads(capsys.readouterr().out)["active"] is False
