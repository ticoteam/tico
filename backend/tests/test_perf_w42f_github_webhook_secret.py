"""Wave 42F: cache GitHubApp.webhook_secret() in memory and check static secret first."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import Settings


def _sig(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _conversion(secret: str, app_id: int = 4242) -> dict[str, Any]:
    return {
        "id": app_id,
        "slug": f"acme-tico-{app_id}",
        "client_id": f"Iv1.{app_id}",
        "client_secret": "cs",
        "webhook_secret": secret,
        "pem": "-----BEGIN RSA PRIVATE KEY-----\ntest\n-----END RSA PRIVATE KEY-----\n",
        "html_url": f"https://github.com/apps/acme-tico-{app_id}",
        "owner": {"login": "acme", "type": "Organization", "id": 1001},
    }


def _client(tmp_path, *, webhook_secret: str = "") -> TestClient:
    tmp_path.mkdir(parents=True, exist_ok=True)
    app = create_app(
        Settings(
            db_path=tmp_path / "hub.sqlite",
            github_webhook_secret=webhook_secret,
        )
    )
    return TestClient(app)


def test_webhook_secret_caches_empty_and_saved_values_and_invalidates_on_save_and_forget(tmp_path, monkeypatch):
    with _client(tmp_path) as client:
        service = client.app.state.github_app
        reads = 0
        opens = 0
        orig_row = service.row
        orig_open = service.open_sealed

        def counted_row(c=None):
            nonlocal reads
            reads += 1
            return orig_row(c)

        def counted_open(*args, **kwargs):
            nonlocal opens
            opens += 1
            return orig_open(*args, **kwargs)

        monkeypatch.setattr(service, "row", counted_row)
        monkeypatch.setattr(service, "open_sealed", counted_open)

        # Empty app table caches "" so repeated probes do not re-read SQLite.
        assert service.webhook_secret() == ""
        assert service.webhook_secret() == ""
        assert reads == 1
        assert opens == 0

        # save() clears live cache via _forget_memory(c, live=True); next call decrypts once.
        with service.store.transaction() as c:
            service.save(c, "human:ana", "acme", True, _conversion("whs-one", 4242))
        assert service.webhook_secret() == "whs-one"
        assert service.webhook_secret() == "whs-one"
        assert service.webhook_secret() == "whs-one"
        assert reads == 2
        assert opens == 1

        # Replacing the App invalidates immediately and caches the new secret.
        with service.store.transaction() as c:
            service.save(c, "human:ana", "acme", True, _conversion("whs-two", 4243))
        assert service.webhook_secret() == "whs-two"
        assert service.webhook_secret() == "whs-two"
        assert reads == 3
        assert opens == 2

        # forget() invalidates immediately and caches "" again.
        with service.store.transaction() as c:
            service.forget(c)
        assert service.webhook_secret() == ""
        assert service.webhook_secret() == ""
        assert reads == 4
        assert opens == 2


def test_webhook_secret_does_not_cache_missing_key_errors_or_stale_generation(tmp_path, monkeypatch):
    with _client(tmp_path) as client:
        service = client.app.state.github_app
        with service.store.transaction() as c:
            service.save(c, "human:ana", "acme", True, _conversion("whs-real"))

        orig_open = service.open_sealed

        # Missing key (open_sealed -> None) returns "" and is NOT cached.
        monkeypatch.setattr(service, "open_sealed", lambda *a, **kw: None)
        assert service.webhook_secret() == ""
        assert "webhook-secret" not in service.live

        # Transient decrypt failure returns "" and is NOT cached.
        def boom(*a, **kw):
            raise RuntimeError("transient kms failure")

        monkeypatch.setattr(service, "open_sealed", boom)
        assert service.webhook_secret() == ""
        assert "webhook-secret" not in service.live

        # Concurrent save/forget bumping generation mid-read prevents caching stale value.
        def racing_open(*a, **kw):
            service.generation += 1
            return orig_open(*a, **kw)

        monkeypatch.setattr(service, "open_sealed", racing_open)
        assert service.webhook_secret() == "whs-real"
        assert "webhook-secret" not in service.live

        # Recovery works cleanly and caches on the next call.
        monkeypatch.setattr(service, "open_sealed", orig_open)
        assert service.webhook_secret() == "whs-real"
        assert service.live["webhook-secret"] == "whs-real"


def test_webhook_handler_evaluates_static_secret_lazily_and_caches_app_secret(tmp_path, monkeypatch):
    # Static secret configured: valid static signature never calls app.state.github_app.webhook_secret().
    with _client(tmp_path / "static", webhook_secret="env-secret") as client:
        service = client.app.state.github_app
        calls = 0

        def fail_if_called():
            nonlocal calls
            calls += 1
            return "app-secret"

        monkeypatch.setattr(service, "webhook_secret", fail_if_called)
        body = b"{}"
        r = client.post(
            "/api/v2/github/webhook",
            content=body,
            headers={"x-github-event": "ping", "x-hub-signature-256": _sig("env-secret", body)},
        )
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert calls == 0

        # Invalid signature falls through to app_secret and returns 403 when static secret is set.
        bad = client.post(
            "/api/v2/github/webhook",
            content=body,
            headers={"x-github-event": "ping", "x-hub-signature-256": _sig("wrong", body)},
        )
        assert bad.status_code == 403
        assert calls == 1

    # App secret only: second delivery does 0 DB reads and 0 decrypts; bad signature returns 404.
    with _client(tmp_path / "app-only", webhook_secret="") as client:
        service = client.app.state.github_app
        with service.store.transaction() as c:
            service.save(c, "human:ana", "acme", True, _conversion("whs-app"))

        opens = 0
        orig_open = service.open_sealed

        def counted_open(*a, **kw):
            nonlocal opens
            opens += 1
            return orig_open(*a, **kw)

        monkeypatch.setattr(service, "open_sealed", counted_open)
        body = b"{}"
        headers = {"x-github-event": "ping", "x-hub-signature-256": _sig("whs-app", body)}
        assert client.post("/api/v2/github/webhook", content=body, headers=headers).status_code == 200
        assert client.post("/api/v2/github/webhook", content=body, headers=headers).status_code == 200
        assert client.post("/api/v2/github/webhook", content=body, headers=headers).status_code == 200
        assert opens == 1

        bad = client.post(
            "/api/v2/github/webhook",
            content=body,
            headers={"x-github-event": "ping", "x-hub-signature-256": _sig("wrong", body)},
        )
        assert bad.status_code == 404
