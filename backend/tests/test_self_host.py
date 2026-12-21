"""A self-hosted install with Tico HQ switched off, and one with support on, over real HTTP: `install.sh --local
--offline` sets itself up and sends HQ nothing; with the default (TICO_SUPPORT=on) a person's request arrives."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from backend.tests.helpers.onboarding import draft, environment, machine, signed_in  # noqa: F401  (a fixture)


@pytest.fixture
def hq(monkeypatch):
    """A Tico HQ on this computer, named by TICO_HQ_URL: takes support tickets and keeps every request it gets."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, body))
            filed = (self.command, self.path) == ("POST", "/v1/support")
            answer = {"ticket_id": "TK-AB23CD45", "secret": "s" * 32, "status": "open"} if filed else {"error": "x"}
            out = json.dumps(answer).encode()
            self.send_response(201 if filed else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_POST = answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("TICO_HQ_URL", f"http://127.0.0.1:{server.server_port}")
    yield seen
    server.shutdown()
    thread.join()
    server.server_close()


def ask_for_help(api):
    body = {"message": "Which port does the server use?"}
    return api.post("/api/v2/support/tickets", json=body, headers=signed_in())


def test_an_offline_install_connects_a_key_and_goes_live_and_sends_hq_nothing(environment, hq, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TICO_SUPPORT", "off")
    monkeypatch.setenv("TICO_TELEMETRY", "off")
    api = environment(enabled_providers=())
    machine(api, "Server computer")
    key = {"kind": "anthropic_key", "secret": "sk-ant-api-" + "c" * 24}
    added = api.post("/api/v2/model-subscriptions", json=key, headers=signed_in())
    assert added.status_code == 200, added.text
    assert draft(api).status_code == 200
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200 and done.json()["completed"], done.text
    assert ask_for_help(api).status_code == 409
    assert hq == []


def test_with_support_on_a_persons_request_reaches_hq(environment, hq, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TICO_SUPPORT", "on")
    filed = ask_for_help(environment())
    assert filed.status_code == 200, filed.text
    assert filed.json()["status"] == "open"
    ((method, path, body),) = hq
    assert (method, path) == ("POST", "/v1/support")
    assert json.loads(body)["message"] == "Which port does the server use?"
