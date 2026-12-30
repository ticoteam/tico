"""The HTTP client's retry rule (clients/tico.py): every 5xx and a 429 that says when retry, the rest do not."""

import hashlib
import io
import json
import unittest
import urllib.error

import pytest

from clients import tico
from clients.tico import APIError, Client, gmail_read_timeout

CLOUDFLARE_530 = {
    "type": "about:blank",
    "title": "Error 1033: Cloudflare Tunnel error",
    "status": 530,
    "detail": "The host is unreachable",
    "retryable": False,
}


class _Opener:
    """Answers each open() from a script of HTTP statuses (with a JSON body) or dict replies."""

    def __init__(self, script):
        self.script, self.calls = list(script), []

    def open(self, req, timeout=None):
        self.calls.append(req)
        step = self.script.pop(0)
        if isinstance(step, dict):
            return _Response(step)
        code, body, *headers = step
        raise urllib.error.HTTPError(
            req.full_url, code, "err", headers[0] if headers else {}, io.BytesIO(json.dumps(body).encode())
        )


class _Response(io.BytesIO):
    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _Files:
    """Answers each open() with the next (bytes, headers)."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def open(self, req, timeout=None):
        data, headers = self.answers.pop(0)
        response = _Response(None)
        response.truncate(0)
        response.seek(0)
        response.write(data)
        response.seek(0)
        response.headers = headers
        return response


class Files(unittest.TestCase):
    def test_a_file_answer_gives_its_bytes_and_a_stray_page_stays_an_error(self):
        client = Client("https://runner.example", "tok", retries=0)
        proof = (b"%PDF-1", {"Content-Type": "application/pdf", "Content-Disposition": "inline"})
        client.opener = _Files(proof, (b"<html>", {"Content-Type": "text/html"}))
        read = client.get("files/b1")
        assert read == {"content_type": "application/pdf", "bytes": 6, "truncated": False, "base64": "JVBERi0x"}
        with pytest.raises(APIError):
            client.get("files/b1")


class Retries(unittest.TestCase):
    def client(self, script, retries=2):
        client = Client("https://runner.example", "tok", retries=retries)
        client.opener = _Opener(script)
        return client

    def test_a_cloudflare_530_is_retried_and_keeps_its_title(self):
        client = self.client([(502, {}), (530, CLOUDFLARE_530), (530, CLOUDFLARE_530)])
        pauses = []
        with pytest.MonkeyPatch.context() as patch, self.assertRaises(APIError) as caught:
            patch.setattr(tico, "_sleep", pauses.append)
            client.post("jobs/claim", {})
        self.assertEqual(len(client.opener.calls), 3)
        self.assertEqual(len(pauses), 2)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.status, 530)
        self.assertEqual(caught.exception.code, "http_error")
        self.assertEqual(caught.exception.detail, "HTTP 530: Error 1033: Cloudflare Tunnel error")
        # Every attempt of one request carries the same idempotency key.
        self.assertEqual(
            {r.get_header("Idempotency-key") for r in client.opener.calls}, {caught.exception.operation_id}
        )

    def test_a_404_is_not_retried(self):
        client = self.client([(404, {"error": {"code": "not_found", "detail": "No such attempt"}})])
        pauses = []
        with pytest.MonkeyPatch.context() as patch, self.assertRaises(APIError) as caught:
            patch.setattr(tico, "_sleep", pauses.append)
            client.post("attempts/x/renew", {})
        self.assertEqual(len(client.opener.calls), 1)
        self.assertEqual(pauses, [])
        self.assertFalse(caught.exception.retryable)
        self.assertEqual((caught.exception.code, caught.exception.detail), ("not_found", "No such attempt"))

    def pauses(self, script):
        """What the client waits, whole seconds, and how many requests it sends."""
        client, pauses = self.client(script, retries=3), []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(tico, "_sleep", pauses.append)
            try:
                client.get("tasks/T1")
            except APIError as failure:
                self.assertEqual(failure.status, 429)
        return [int(p) for p in pauses], len(client.opener.calls)

    def test_a_429_waits_as_long_as_it_says_and_is_not_sent_again_when_it_says_no_time_or_too_long(self):
        limited = {"error": {"code": "rate_limited", "detail": "Retry in 14 s", "retryable": True}}
        self.assertEqual(self.pauses([(429, limited, {"Retry-After": "14"}), {}]), ([14], 2))
        self.assertEqual(self.pauses([(429, limited)]), ([], 1))
        self.assertEqual(self.pauses([(429, limited, {"Retry-After": "3600"})]), ([], 1))
        # a third wait of 25 s would end past the minute
        self.assertEqual(self.pauses([(429, limited, {"Retry-After": "25"})] * 3), ([25, 25], 3))

    def test_a_task_refusal_keeps_its_detail_what_is_missing_and_the_commands_allowed_next(self):
        refusal = {
            "error": "task_not_met",
            "detail": "Not moved. Not met: Owner says done.",
            "missing": ["Owner says done"],
            "next": ['tico task close T1 -m "why" --version 3'],
            "version": 3,
        }
        client = self.client([(409, refusal)])
        with self.assertRaises(APIError) as caught:
            client.post("tasks/T1/move", {"to": "next", "version": 3})
        self.assertEqual(len(client.opener.calls), 1, "a refusal is not retried")
        failure = caught.exception
        self.assertEqual((failure.code, failure.detail, failure.status), ("task_not_met", refusal["detail"], 409))
        self.assertEqual(failure.extra, {k: refusal[k] for k in ("missing", "next", "version")})


def test_live_mail_waits_for_metadata_batches_without_changing_other_routes():
    assert gmail_read_timeout("GET", "/api/v2/mail/messages?mailbox=ana%40acme.example", 15) == 90
    assert gmail_read_timeout("GET", "/api/v2/mail/threads/t1", 60) == 90
    assert gmail_read_timeout("GET", "/api/v2/mail/messages/m1", 120) == 120
    assert gmail_read_timeout("GET", "/api/v2/mail/mailboxes", 15) == 15
    assert gmail_read_timeout("POST", "/api/v2/mail/messages", 15) == 15
    # A queued send reads its draft and waits for the second reviewer: a 15 s wait gave up on a send it had queued.
    assert gmail_read_timeout("POST", "/api/v2/email/sends", 15) == 90
    assert gmail_read_timeout("GET", "/api/v2/mail/drafts?mailbox=ana%40acme.example", 15) == 90
    assert gmail_read_timeout("PATCH", "/api/v2/mail/drafts/r-1", 15) == 90
    assert gmail_read_timeout("POST", "/api/v2/email/sends/s1/cancel", 15) == 15


def test_social_client_waits_past_the_gateway_deadline(monkeypatch):
    class Opener:
        def __init__(self):
            self.timeouts = []

        def open(self, request, timeout=None):
            self.timeouts.append(timeout)
            return _Response({})

    client = Client("https://runner.example", "tok")
    opener = Opener()
    monkeypatch.setattr(client, "opener", opener)
    client.get("social/accounts")
    client.post("social/connect", {"platform": "twitter"})
    client.get("me")
    assert opener.timeouts == [40, 40, 15]


@pytest.mark.parametrize("configured_timeout, expected", [(15, 45), (90, 90)])
def test_slow_post_client_waits_past_the_server_deadline(monkeypatch, configured_timeout, expected):
    def open_query(request, timeout=None):
        assert request.full_url == "https://runner.example/api/v2/decisions"
        assert timeout == expected
        return _Response({"ok": True})

    client = Client("https://runner.example", "tok", timeout=configured_timeout)
    monkeypatch.setattr(client.opener, "open", open_query)
    assert client.post("decisions", {"set": "x"}) == {"ok": True}


if __name__ == "__main__":
    unittest.main()


def test_a_signed_video_redirect_uses_the_route_timeout_and_accepts_a_larger_file():
    contents = b"x" * 50_000_000
    calls = []

    class Redirecting:
        def open(self, req, timeout=None):
            calls.append((timeout, req.has_header("Authorization")))
            if len(calls) == 1:
                headers = {
                    "Location": "https://files.acme.example/video?Signature=s&Expires=1&Key-Pair-Id=k",
                    "X-Content-SHA256": hashlib.sha256(contents).hexdigest(),
                }
                raise urllib.error.HTTPError(req.full_url, 302, "Found", headers, io.BytesIO())
            return io.BytesIO(contents)

    client = Client("https://runner.example", "tok", retries=0)
    client.opener = Redirecting()
    path = "/api/v2/gateway/videos/gv_" + "a" * 24 + "/content"
    assert client.request("GET", path, binary=True) == contents
    assert calls == [(150, True), (150, False)]
    calls.clear()
    with pytest.raises(APIError, match="size or integrity"):
        client.request("GET", path, binary=True, limit=49_999_999)


def test_a_hosted_picture_read_as_a_route_gives_its_bytes_and_the_link_never_gets_the_token():
    sent = []

    class Redirecting:
        def open(self, req, timeout=None):
            sent.append(req.has_header("Authorization"))
            if len(sent) == 1:
                link = "https://files.acme.example/p?e=1&k=k&s=s"
                headers = {"Location": link, "X-Content-SHA256": hashlib.sha256(b"png").hexdigest()}
                raise urllib.error.HTTPError(req.full_url, 302, "Found", headers, io.BytesIO())
            picture = _Files((b"png", {"Content-Type": "image/png"}))
            return picture.open(req)

    client = Client("https://runner.example", "tok", retries=0)
    client.opener = Redirecting()
    read = client.get("files/f1/versions/3")
    assert read == {"content_type": "image/png", "bytes": 3, "truncated": False, "base64": "cG5n"}
    assert sent == [True, False]


def test_a_file_redirect_that_is_not_a_signed_https_link_is_refused():
    """A 302 for a file download must name a signed https link and its digest: anything else is never followed."""

    class Redirecting:
        def __init__(self):
            self.calls = []

        def open(self, req, timeout=None):
            self.calls.append(req.full_url)
            headers = {"Location": "http://files.acme.example/f1", "X-Content-SHA256": "0" * 64}
            raise urllib.error.HTTPError(req.full_url, 302, "Found", headers, io.BytesIO(b""))

    client = Client("https://runner.example", "tok", retries=0)
    client.opener = Redirecting()
    with pytest.raises(APIError, match="invalid file redirect") as caught:
        client.download("F1")
    assert caught.value.code == "file_integrity" and len(client.opener.calls) == 1


def test_local_mcp_marks_only_the_first_api_request_of_each_tool_call(tmp_path, monkeypatch):
    from clients import bot_files as BF
    from clients import hubtools

    monkeypatch.setattr(BF, "checkout_root", lambda cwd=None: tmp_path)
    (tmp_path / "notes.txt").write_text("hello\n")

    client = Client("https://runner.example", "tok", retries=0)
    client.opener = _Opener(
        [
            {"actor": "bot:ops", "kind": "bot"},  # Protocol.kind() lookup before the tool runs
            {"features": {"task_files_multipart": True}},  # request 1 of tico_task_attach
            {"file_id": "f1", "version": 1},  # request 2 of tico_task_attach
            {"actor": "bot:ops", "kind": "bot"},  # tico_whoami after a tool that raised before HTTP
            {"actor": "bot:ops", "kind": "bot"},  # plain Client call outside MCP
            {"actor": "bot:ops", "kind": "bot"},  # server-side Protocol (local=False)
        ]
    )
    local_protocol = hubtools.Protocol(client, api_error=APIError, local=True)
    attach = local_protocol.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "tico_task_attach",
                "arguments": {"id": "T1", "name": "notes.txt", "path": "notes.txt"},
            },
        }
    )
    assert attach["result"]["isError"] is False

    # A tool that fails before making any HTTP call clears its pending header so it cannot leak to the next call.
    bad = local_protocol.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "tico_task_attach", "arguments": {"id": "T1"}},
        }
    )
    assert bad["result"]["isError"] is True

    whoami = local_protocol.handle(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tico_whoami", "arguments": {}}}
    )
    assert whoami["result"]["isError"] is False
    assert client.get("me")["actor"] == "bot:ops"

    server_protocol = hubtools.Protocol(client, api_error=APIError, local=False, kind="bot")
    remote = server_protocol.handle(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "tico_whoami", "arguments": {}}}
    )
    assert remote["result"]["isError"] is False

    seen = [
        (req.full_url.removeprefix("https://runner.example"), req.get_header("X-tico-tool"))
        for req in client.opener.calls
    ]
    assert seen == [
        ("/api/v2/me", None),
        ("/api/v2/config", "local:tico_task_attach"),
        ("/api/v2/tasks/T1/files", None),
        ("/api/v2/me", "local:tico_whoami"),
        ("/api/v2/me", None),
        ("/api/v2/me", None),
    ]


def test_cli_dispatch_marks_only_the_first_request_with_the_cli_door(tmp_path, monkeypatch):
    import argparse
    from clients import bot_files as BF
    from clients import cli_spec, remotecli

    monkeypatch.setattr(BF, "checkout_root", lambda cwd=None: tmp_path)
    (tmp_path / "notes.txt").write_text("hello\n")

    client = Client("https://runner.example", "tok", retries=0)
    client.opener = _Opener(
        [
            {"features": {"task_files_multipart": True}},  # request 1 of cli_spec Command.call
            {"file_id": "f1", "version": 1},  # request 2 of cli_spec Command.call
            {"actor": "bot:ops", "kind": "bot"},  # remotecli.via_tool
        ]
    )

    spec = cli_spec.Command(path="task attach", tool="tico_task_attach")
    spec.call(client, argparse.Namespace(id="T1", name="notes.txt", path="notes.txt"))
    remotecli.via_tool(client, argparse.Namespace(fn="whoami"))

    seen = [
        (req.full_url.removeprefix("https://runner.example"), req.get_header("X-tico-tool"))
        for req in client.opener.calls
    ]
    assert seen == [
        ("/api/v2/config", "cli:tico_task_attach"),
        ("/api/v2/tasks/T1/files", None),
        ("/api/v2/me", "cli:tico_whoami"),
    ]


def test_cli_tool_for_marks_the_actual_tool_for_task_show_and_bot_repos():
    from clients import hubcli

    parser = hubcli.parser()
    client = Client("https://runner.example", "tok", retries=0)
    client.opener = _Opener(
        [
            {"task": {"id": "T1", "title": "One", "status": "open"}},
            {"tasks": [{"id": "T1"}, {"id": "T2"}], "missing": []},
            {"actor": "human:ana", "kind": "owner"},  # _as_person() lookup inside bot_repos_get
            {"mode": "own", "chosen": []},
            {"mode": "all", "chosen": []},
        ]
    )

    for argv in (
        ["task", "show", "T1"],
        ["task", "show", "T1", "T2"],
        ["bot", "repos", "builder"],
        ["bot", "repos", "builder", "--all"],
    ):
        parsed = parser.parse_args(argv)
        parsed._spec.call(client, parsed)

    seen = [
        (req.full_url.removeprefix("https://runner.example"), req.get_header("X-tico-tool"))
        for req in client.opener.calls
    ]
    assert seen == [
        ("/api/v2/tasks/T1?view=detail", "cli:tico_task_show"),
        ("/api/v2/tasks?ids=T1%2CT2", "cli:tico_task_show_many"),
        ("/api/v2/me", "cli:tico_bot_repos_get"),
        ("/api/v2/bots/builder/repositories", None),
        ("/api/v2/bots/builder/repositories", "cli:tico_bot_repos_set"),
    ]


def test_tico_file_hosting_redirect_downloads_bytes_without_the_turn_token():
    contents = b"image bytes"
    target = "https://files.acme.example/blobs/f1?e=123&k=k&s=s"
    calls = []

    class Redirecting:
        def open(self, req, timeout=None):
            calls.append((req.full_url, req.has_header("Authorization")))
            if len(calls) == 1:
                headers = {"Location": target, "X-Content-SHA256": hashlib.sha256(contents).hexdigest()}
                raise urllib.error.HTTPError(req.full_url, 302, "Found", headers, io.BytesIO())
            return io.BytesIO(contents)

    client = Client("https://hub.acme.example", "turn-token", retries=0)
    client.opener = Redirecting()
    assert client.download("f1") == contents
    assert calls == [("https://hub.acme.example/api/v2/files/f1", True), (target, False)]


def test_only_a_gateway_data_post_waits_longer_and_only_it_loads_the_gateway_client():
    import subprocess
    import sys
    from pathlib import Path

    from clients.gateway import DATA_TIMEOUT

    assert tico.gateway_data_timeout("POST", "/api/v2/gateway/data/seo", 30) == DATA_TIMEOUT + 10
    assert tico.gateway_data_timeout("POST", "/api/v2/gateway/data/unknown", 30) == 30
    assert tico.gateway_data_timeout("GET", "/api/v2/gateway/data/seo", 30) == 30
    code = (
        "import sys; from clients import tico;"
        "[tico.gateway_data_timeout(m, p, 30) for m, p in (('GET', '/api/v2/me'), ('POST', '/api/v2/tasks'))];"
        "print('clients.gateway' in sys.modules)"
    )
    root = Path(__file__).resolve().parents[2]
    out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, check=True).stdout
    assert out.strip() == "False"  # every other API call skips its import (tens of ms on a cold start)
