"""Only the person can mint an interaction. Provider keys and error bodies stay off the wire."""

import json

import httpx

from backend import live_voice
from backend.tests.helpers.api import get, post
from backend.tests.helpers.assistant import assistant_turn


def test_live_session_is_scoped_and_person_only(api, monkeypatch):
    settings = api.app.state.auth.settings
    assert not get(api, "assistant/info").get("live_voice")
    post(api, "assistant/live", {}, expected=409)
    monkeypatch.setattr(settings, "live_voice_key", "server-only")
    assert get(api, "assistant/info")["live_voice"]
    seen = []

    def google(request):
        assert request.headers["x-goog-api-key"] == "server-only"
        seen.append(str(request.url))
        if len(seen) == 1:
            body = json.loads(request.content)
            assert body["model"] == "gemini-live-1" and body["store"] is False
            return httpx.Response(200, json={"id": "session"})
        return httpx.Response(200, json={"auth_token": "auth_tokens/short"})

    start = live_voice.start
    monkeypatch.setattr(live_voice, "start", lambda key: start(key, httpx.MockTransport(google)))
    assert post(api, "assistant/live", {}) == {"interaction": "session", "token": "auth_tokens/short"}
    personal = post(api, "me/tokens", {"label": "Automation"})["token"]
    post(api, "assistant/live", {}, token=personal, expected=403)
    monkeypatch.setattr(settings, "local_owner_email", "ana@acme.example")
    monkeypatch.setattr(settings, "local_owner_token", "local-owner-bearer-token-32chars!!")
    post(api, "assistant/live", {}, token=settings.local_owner_token, expected=403)
    _, attempt = assistant_turn(api, "ben-test")
    post(api, "assistant/live", {}, token=attempt["token"], expected=403)
    monkeypatch.setattr(settings, "rehearsal", True)
    post(api, "assistant/live", {}, expected=409)
    assert seen == [live_voice.API, live_voice.API + "/session/auth_tokens"]


def test_provider_failure_does_not_leak(api, monkeypatch):
    monkeypatch.setattr(api.app.state.auth.settings, "live_voice_key", "server-only")
    start = live_voice.start
    failed = httpx.MockTransport(lambda _: httpx.Response(403, text="server-only"))
    monkeypatch.setattr(live_voice, "start", lambda key: start(key, failed))
    assert "server-only" not in str(post(api, "assistant/live", {}, expected=502))
