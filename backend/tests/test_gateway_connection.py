"""Settings > Providers > Tico Gateway (backend/gateway_connection.py), against a fake Gateway on localhost."""

import json
import logging
import shutil
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from backend import login_holds
from backend.credentials import CredentialCipher
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, put, runner  # noqa: F401
from backend.tests.helpers.credentials import FakeKMS  # noqa: F401
from backend.tests.helpers.decide_gateway import answer_all  # noqa: F401
from backend.tests.helpers.judge import QUESTIONS  # noqa: F401
from backend.tests.helpers.run_failures import wait_over
from clients import gateway as G
from backend import bot_settings as BS

KEY = "tgw-synthetic-fixture-key-0042"
OTHER = "tgw-synthetic-fixture-key-0099"
# The Gateway's error table (Dev 181, tico-services PR #11): code -> (HTTP status, message). The same on every endpoint.
ERRORS = {
    "unknown_key": (401, "Unknown gateway key."),
    "revoked_key": (401, "This gateway key was revoked."),
    "rate_limited": (429, "Too many refused keys from this address. Try again later."),
    "cap_reached": (429, "The Tico AI Gateway's monthly cap is reached."),
    "unknown_model": (400, "Unknown model. Tico models: tico-low-1.0, tico-medium-1.0, tico-high-1.0."),
    "unsupported_field": (
        400,
        "Tico models here take text and tools only: no images, audio, files or more than one choice.",
    ),
    "bad_request": (400, "The request is not a chat completion the gateway can send."),
    "upstream_refused": (400, "The model refused this request as it was sent."),
    "no_route": (503, "No route for this model meets the request's filters."),
    "upstream_unavailable": (503, "The model is unavailable. Try again later."),
}


class FakeGateway:
    """The Gateway's `GET <base>/key`: what each key answers is set per test (`keys`); every call is kept. An unknown
    key gets 401 `unknown_key`. Errors come in the Gateway's two shapes: nested `{"error": {"code": ...}}` (chat) or a
    flat `{"error": "<code>"}` (decisions)."""

    def __init__(self):
        self.keys, self.calls, self.moved = {}, [], ""
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                key = self.headers.get("Authorization", "").removeprefix("Bearer ")
                owner.calls.append((self.path, key))
                if owner.moved:  # `moved`: every path redirects there
                    self.send_response(302)
                    self.send_header("Location", owner.moved + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status, body = owner.keys.get(key, (401, {"error": {"code": "unknown_key", "message": "Unknown key"}}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):  # `<base>/decisions`: Tico Decide 1.0 answers every question
                key = self.headers.get("Authorization", "").removeprefix("Bearer ")
                owner.calls.append((self.path, key))
                asked = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                data = json.dumps(
                    {
                        "model": "tico-decide-low",
                        "answers": answer_all(asked["questions"]),
                        "usage": {"input_tokens": 120, "output_tokens": 0, "cost_usd": 0.00001},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/gateway"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def active(self, key, used):
        self.keys[key] = (
            200,
            {
                "status": "active",
                "month": "2026-10",
                "cap_usd": 50.0,
                "spent_usd": 50.0 * used,
                "used": used,
                "warning": used >= 0.8,
                "cap_reached": used >= 1,
            },
        )

    def refuse(self, key, status, code, flat=False):
        message = ERRORS.get(code, (status, "Refused"))[1]
        self.keys[key] = (
            status,
            {"error": code} if flat else {"error": {"code": code, "message": message, "type": "invalid_request_error"}},
        )

    def revoked(self, key, flat=False):
        self.refuse(key, 401, "revoked_key", flat)


@contextmanager
def fake_gateway():
    fake = FakeGateway()
    try:
        yield fake
    finally:
        fake.server.shutdown()
        # Closed, not just stopped: a Gateway gone afterwards refuses the connection at once instead of holding it
        # for the client's 8 s timeout. Both land in check's one "unreachable" branch (URLError/TimeoutError/OSError).
        fake.server.server_close()


def ready(api, r, bots):
    """test_api's `ready` from a computer that runs bots as their own user, the only kind a Tico model runs on
    (execution.claim_refusal holds it anywhere else)."""
    row = {"ready": True, "repository_present": True, "configuration_valid": True}
    return post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {"schema_version": 1, "isolated": True, "runtimes": {}, "bots": {bot: row for bot in bots}},
        },
        token=r["token"],
    )


def setup(api, monkeypatch, page_checks=False):
    from backend import gateway_connection

    monkeypatch.setattr(gateway_connection, "_tried", {})
    if not page_checks:  # opening the page asks the Gateway on a thread; only the test about that lets it
        monkeypatch.setattr(gateway_connection, "check_soon", lambda *args, **kwargs: None)
    monkeypatch.delenv("TICO_GATEWAY_KEY", raising=False)
    monkeypatch.delenv("TICO_GATEWAY_URL", raising=False)
    api.app.state.store.settings.credential_kms_key = "test-key"
    api.app.state.vault.cipher = CredentialCipher("test-key", FakeKMS())


def delete(api, path, token="ana-test", expected=200):
    r = api.delete("/api/v2/" + path, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def save(api, fake, key=KEY, token="ana-test", expected=200, revision=None):
    revision = _revision(api) if revision is None else revision
    return put(api, "providers/gateway", {"key": key, "url": fake.url, "expected_revision": revision}, token, expected)


def _revision(api):
    with api.app.state.store.read() as c:
        from backend import gateway_connection

        return int(gateway_connection._row(c).get("revision") or 0)


def everything(api):
    """Every table a key could leak into, as one string."""
    with api.app.state.store.read() as c:
        return " ".join(
            str([tuple(r) for r in c.execute(f"SELECT * FROM {t}")])
            for t in ("registry_metadata", "events", "idempotency", "credentials")
        )


def test_one_key_saves_seals_and_clears_and_is_never_read_back(api, monkeypatch, caplog):
    setup(api, monkeypatch)
    caplog.set_level(logging.DEBUG)
    with fake_gateway() as fake:
        fake.active(KEY, 0.25)
        assert get(api, "providers/gateway")["connected"] is False
        saved = save(api, fake)
        assert saved["connected"] and saved["source"] == "settings" and saved["preview"] == "tgw…042"
        assert saved["state"] == "connected" and saved["working"] and saved["message"] == "Connected."
        assert fake.calls == [("/v1/gateway/key", KEY)]
        # Never in a read, a stored row, an event, a receipt or a log line: only in the vault, and only its preview shown.
        assert KEY not in json.dumps(get(api, "providers/gateway")) and KEY not in json.dumps(saved)
        assert KEY not in everything(api) and KEY not in caplog.text
        with api.app.state.store.read() as c:
            from backend import gateway_connection

            assert gateway_connection._row(c)["key"].startswith("vault:")  # a service row of the vault (D11-11)
            assert gateway_connection.key(c, api.app.state.vault) == KEY
        # The URL alone changes with the key kept; a stale editor is refused.
        again = put(api, "providers/gateway", {"url": fake.url, "expected_revision": _revision(api)})
        assert again["preview"] == "tgw…042"
        put(api, "providers/gateway", {"key": OTHER, "url": fake.url, "expected_revision": 0}, expected=409)
        cleared = delete(api, "providers/gateway")
        assert cleared["connected"] is False and cleared["state"] == "none" and cleared["preview"] == ""
        with api.app.state.store.read() as c:
            assert "key" not in gateway_connection._row(c)


def test_decide_asks_with_the_saved_key_is_off_when_it_is_cleared_and_the_environments_key_wins(api, monkeypatch):
    setup(api, monkeypatch)
    from backend import judge

    settings = api.app.state.store.settings
    monkeypatch.setattr(settings, "gateway_key", "", raising=False)
    monkeypatch.setattr(settings, "typesafe_api_key", "", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic")  # a company model's key is never asked for a decision
    api.app.state.judge = judge.primary_engine(settings, api.app.state.store, api.app.state.vault)  # as at start

    def decide():
        result = api.post(
            "/api/v2/decisions", json={"state": {"subject": "Invoice 4471"}, "questions": QUESTIONS}, headers=headers()
        )
        return result.json()["model"] if result.status_code == 200 else result.status_code

    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        assert decide() == 503  # no key saved: the Gateway is not asked, and nothing else is
        save(api, fake)
        assert decide() == "tico-decide-low" and fake.calls[-1] == ("/v1/gateway/decisions", KEY)
        delete(api, "providers/gateway")
        asked = len(fake.calls)
        assert decide() == 503 and len(fake.calls) == asked  # cleared: Decide is off at once
        # A key the environment sets wins over a saved one, at the environment's URL.
        save(api, fake)
        monkeypatch.setattr(settings, "gateway_key", OTHER, raising=False)
        monkeypatch.setattr(settings, "gateway_url", fake.url + "/decisions", raising=False)
        api.app.state.judge = judge.primary_engine(settings, api.app.state.store, api.app.state.vault)
        assert decide() == "tico-decide-low" and fake.calls[-1] == ("/v1/gateway/decisions", OTHER)


def test_only_the_owner_changes_it_and_only_the_owner_sees_its_state(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.9)
        save(api, fake, token="ben-test", expected=403)
        save(api, fake)
        delete(api, "providers/gateway", "ben-test", expected=403)
        post(api, "providers/gateway/check", {}, "ben-test", expected=403)
        theirs = get(api, "providers/gateway", "ben-test")
        assert theirs["connected"] is True and "preview" not in theirs and "state" not in theirs
        mine = get(api, "providers/gateway")
        assert mine["state"] == "warning" and "90%" in mine["message"]


def test_tico_models_are_on_only_while_a_key_is_set(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        assert "tico" not in get(api, "providers")["enabled"]
        assert "tico" not in get(api, "models")["enabled_providers"]
        # Ticking it does nothing without a key: it follows the connection, never the owner's list.
        view = get(api, "providers")
        put(api, "providers", {"enabled": ["anthropic", "tico"], "expected_revision": view["revision"]})
        assert get(api, "providers")["enabled"] == ["anthropic"]
        save(api, fake)
        view = get(api, "providers")
        assert view["enabled"] == ["anthropic", "tico"]
        assert "tico" in get(api, "models")["enabled_providers"]
        # Picked like any other model, with Tico names and what runs underneath.
        put(
            api,
            "providers",
            {"enabled": ["anthropic"], "model": "tico-medium-1.0", "expected_revision": view["revision"]},
        )
        view = get(api, "providers")
        assert view["default"] == {"runtime": "pi", "model": "tico-medium-1.0"} and "tico" in view["enabled"]
        rows = {
            m["id"]: m
            for m in get(api, "models")["models"]
            if m["provider"] == "tico" and not m.get("deprecated") and not m.get("meeting")
        }
        assert len(rows) == 10 and all(m.endswith("-1.0") for m in rows)
        assert (rows["tico-medium-1.0"]["label"], rows["tico-medium-1.0"]["description"]) == (
            "Medium 1.0",
            "Claude Sonnet 5.5 underneath",
        )
        assert rows["tico-low-fast-1.0"]["tier"] == {"level": "low", "fast": True, "version": "1.0", "auto": False}
        delete(api, "providers/gateway")
        assert "tico" not in get(api, "providers")["enabled"]
        with api.app.state.store.read() as c:
            stored = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='providers'").fetchone()[0])
        assert "tico" not in stored["enabled"]


def new_bot(api, slug, expected=200, **choice):
    return post(
        api,
        "bots",
        {
            "slug": slug,
            "display_name": slug.title(),
            "description": "A test bot.",
            "status": "active",
            "repo": "emp-" + slug,
            "thread_mode": "personal",
            "operator": "ana",
            "owners": ["ana"],
            "runner_id": None,
            **choice,
        },
        expected=expected,
    )


def test_an_id_from_before_lineup_3_is_saved_and_run_as_the_id_it_is_now(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
        view = get(api, "providers")
        put(
            api,
            "providers",
            {"enabled": ["anthropic"], "model": "tico-sales-medium-1.0", "expected_revision": view["revision"]},
        )
        assert get(api, "providers")["default"] == {"runtime": "pi", "model": "tico-medium-1.0"}
        # A bot an older peer left on a first-lineup id runs on the level it is now.
        put_bot_on(api, "ops", "tico-cheap-1.1")
        machine = runner(api)
        assign(api, machine, "ops")
        ready(api, machine, ["ops"])
        post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
        config = claim(api, machine, "ops")["config"]
        assert (config["runtime"], config["model"]) == ("pi", "tico-low-1.0")


def test_openrouter_never_serves_a_tico_model_and_no_default_fallback_spends_the_key(api, monkeypatch):
    from backend import providers

    tico = providers.MODEL_BY_ID["tico-medium-1.0"]
    assert not providers.serves("openrouter", tico) and providers.serves("tico", tico)
    assert providers.serves("openrouter", providers.MODEL_BY_ID["kimi-k3"])
    record = {"enabled": ["tico"], "runtime": "pi", "model": "tico-medium-1.0", "auto_fallback": True}
    assert providers.default_fallbacks(record) == []
    # A Tico company default doesn't reach the fallbacks through another provider on pi: that one's own model does.
    record = {**record, "enabled": ["anthropic", "openrouter", "tico"]}
    fallbacks = providers.default_fallbacks(record)
    assert not any(providers.gateway_model(row["model"]) for row in fallbacks), fallbacks
    assert {"runtime": "pi", "harness": "pi", "model": providers.recommended("openrouter")["id"]} in fallbacks


def test_a_key_the_environment_sets_shows_as_connected_and_is_not_edited_here(api, monkeypatch):
    setup(api, monkeypatch)
    monkeypatch.setenv("TICO_GATEWAY_KEY", KEY)
    with fake_gateway() as fake:
        monkeypatch.setenv("TICO_GATEWAY_URL", fake.url + "/decisions")  # Dev 178 names the decisions URL
        fake.active(KEY, 0.5)
        shown = get(api, "providers/gateway")
        assert shown["connected"] and shown["source"] == "environment" and shown["env"] == "TICO_GATEWAY_KEY"
        assert shown["editable"] is False and shown["preview"] == "" and shown["url"] == fake.url
        assert "tico" in get(api, "providers")["enabled"]
        save(api, fake, expected=409)
        delete(api, "providers/gateway", expected=409)
        assert post(api, "providers/gateway/check", {})["state"] == "connected"
        assert fake.calls == [("/v1/gateway/key", KEY)]
        # A restart with another key in the environment: the old key's word is not shown for it, and the stored check
        # names neither key.
        fake.revoked(OTHER)
        monkeypatch.setenv("TICO_GATEWAY_KEY", OTHER)
        assert get(api, "providers/gateway")["state"] == "unchecked"
        assert post(api, "providers/gateway/check", {})["state"] == "revoked"
        assert KEY not in everything(api) and OTHER not in everything(api)


def test_the_key_goes_only_to_an_https_or_exact_loopback_url_and_never_follows_a_redirect(api, monkeypatch):
    setup(api, monkeypatch)
    from backend import gateway_connection

    with fake_gateway() as fake, fake_gateway() as elsewhere:
        for lookalike in (
            "http://localhost.acme.example/v1/gateway",
            "http://127.0.0.1.acme.example/v1/gateway",
            "http://localhost@acme.example/v1/gateway",
            "http://acme.example/v1/gateway",
            "https://",
        ):
            put(api, "providers/gateway", {"key": KEY, "url": lookalike, "expected_revision": 0}, expected=422)
        # A redirect to another origin is not followed: the key reaches only the URL it was saved for.
        fake.active(KEY, 0.1)
        fake.moved = elsewhere.url.removesuffix("/v1/gateway")
        assert save(api, fake)["state"] == "not_ready"
        assert fake.calls == [("/v1/gateway/key", KEY)] and elsewhere.calls == []
        # The environment's URL is held to the same rule: no check is sent and no run is handed the key.
        monkeypatch.setenv("TICO_GATEWAY_KEY", KEY)
        monkeypatch.setenv("TICO_GATEWAY_URL", "http://localhost.acme.example/v1/gateway/decisions")
        shown = post(api, "providers/gateway/check", {})
        assert shown["state"] == "bad_url" and shown["working"] is False
        with api.app.state.store.read() as c:
            assert gateway_connection.run_credentials(c, api.app.state.vault, None, "tico-medium-1.0") == []
        assert len(fake.calls) == 1 and elsewhere.calls == []


@pytest.mark.parametrize(
    "answer,state,status,words",
    [
        (lambda f: f.active(KEY, 0.79), "connected", None, "Connected."),
        (lambda f: f.active(KEY, 0.8), "warning", "warn", "80% of its monthly Agent Tools cap"),
        (lambda f: f.revoked(KEY), "revoked", "bad", "Not working: key not recognised"),
        # Every other state reaches settings and health the same way; the key check's own test reads each one.
    ],
)
def test_the_gateways_word_on_the_key_reaches_settings_and_the_owners_health(
    api, monkeypatch, answer, state, status, words
):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        answer(fake)
        shown = save(api, fake)
        assert shown["state"] == state and words in shown["message"]
        assert shown["working"] is (state not in ("revoked", "unknown"))
        rows = {r["id"]: r for r in get(api, "health")["checks"]}
        assert (
            (rows["gateway"]["status"], words in rows["gateway"]["summary"]) == (status, True)
            if status
            else "gateway" not in rows
        )
        # The connection's people only: an admin who does not own it is not told.
        assert "gateway" not in {r["id"] for r in get(api, "health", "ben-test")["checks"]}


def test_every_gateway_code_on_the_key_endpoint_reads_plainly(subtests):
    """Every code in both shapes against one fake Gateway (each refuse() replaces what the key answers), and the spent
    cap and an unknown key as the key check reads them."""
    with fake_gateway() as fake:
        fake.active(KEY, 1.0)
        assert G.check(KEY, fake.url)["state"] == "cap_reached"
        seen = G.check(OTHER, fake.url)
        assert (seen["state"], seen["working"]) == ("unknown", False)
        for code in ERRORS:
            for flat in (True,):
                with subtests.test(code=code, flat=flat):
                    _every_gateway_code_on_the_key_endpoint_reads_plainly(fake, code, flat)


def _every_gateway_code_on_the_key_endpoint_reads_plainly(fake, code, flat):
    """Each row of the Gateway's table, in both its shapes: only a refused key says the connection is not working,
    the cap says so, and the rest say nothing about the key (never the Gateway's raw text, never the key)."""
    fake.refuse(KEY, ERRORS[code][0], code, flat)
    seen = G.check(KEY, fake.url)
    state = {
        "unknown_key": "unknown",
        "revoked_key": "revoked",
        "cap_reached": "cap_reached",
        "rate_limited": "busy",
    }.get(code, "unreachable")
    assert seen["state"] == state and seen["working"] is (code not in ("unknown_key", "revoked_key"))
    assert seen["message"] == G.MESSAGES[state] or state == "cap_reached"
    assert ERRORS[code][1] not in seen["message"] and KEY not in json.dumps(seen)


def test_an_unreachable_gateway_is_not_called_broken(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        url = fake.url
    shown = put(api, "providers/gateway", {"key": KEY, "url": url, "expected_revision": 0})
    assert shown["state"] == "unreachable" and shown["working"] is True


def test_a_busy_or_down_gateway_never_replaces_what_it_said_about_the_key(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.85)
        assert save(api, fake)["state"] == "warning"
        fake.refuse(KEY, 429, "rate_limited", False)  # 6 a minute per key; past that, rate_limited
        assert post(api, "providers/gateway/check", {})["state"] == "warning"
        url = fake.url
    assert post(api, "providers/gateway/check", {})["state"] == "warning"  # and the Gateway gone altogether
    # With nothing known yet, a busy Gateway says so, without calling the key broken.
    with fake_gateway() as fake:
        fake.refuse(OTHER, 429, "rate_limited", False)
        shown = put(api, "providers/gateway", {"key": OTHER, "url": fake.url, "expected_revision": _revision(api)})
        assert shown["state"] == "busy" and shown["working"] is True
    assert url


def test_opening_the_page_asks_the_gateway_at_most_once_a_minute(api, monkeypatch):
    setup(api, monkeypatch, page_checks=True)
    from backend import gateway_connection

    clock = [1000.0]
    monkeypatch.setattr(gateway_connection, "_monotonic", lambda: clock[0])
    earlier = set(threading.enumerate())  # another test's threads are not waited for
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)  # the save's own check

        def asked():
            """How often the Gateway was asked, once every check a page load started has ended."""
            for thread in set(threading.enumerate()) - earlier:
                if thread.name == "gateway-check":
                    thread.join(timeout=30)
                    assert not thread.is_alive(), "a check of the key never ended"
            return len(fake.calls)

        get(api, "providers/gateway")
        assert asked() == 2  # the owner opened the page: asked once
        get(api, "providers/gateway")
        get(api, "providers/gateway", "ben-test")  # a member's view never asks
        clock[0] += 59
        get(api, "providers/gateway")
        assert asked() == 2  # not again within the minute
        clock[0] += 1
        fake.active(KEY, 0.8)
        get(api, "providers/gateway")
        assert asked() == 3
        assert get(api, "providers/gateway")["state"] == "warning"


def test_a_check_is_about_the_key_it_was_made_with(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.revoked(KEY)
        assert save(api, fake)["state"] == "revoked"
        fake.active(OTHER, 0.1)
        with api.app.state.store.transaction() as c:
            from backend import gateway_connection

            fingerprint = gateway_connection._fingerprint(c)
        put(api, "providers/gateway", {"key": OTHER, "url": fake.url, "expected_revision": _revision(api)})
        # An answer about the old key that lands after the new one was saved is dropped.
        with api.app.state.store.transaction() as c:
            gateway_connection.record_check(c, {"state": "revoked", "message": "old"}, fingerprint, H.now())
        assert get(api, "providers/gateway")["state"] == "connected"


def test_a_plain_http_check_to_this_computer_never_goes_through_a_proxy(monkeypatch):
    """Plain HTTP is allowed only to this computer, so the key must go straight there: an environment HTTP proxy that
    does not list loopback in no_proxy would otherwise receive the request, Authorization header and all, in clear."""
    with fake_gateway() as fake, fake_gateway() as proxy:
        fake.active(KEY, 0.1)
        proxy.active(KEY, 0.1)  # a proxy that answers as if it were the Gateway
        for name in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(name, proxy.url.removesuffix("/v1/gateway"))
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        # The control: urllib's own opener sends it to the proxy.
        with pytest.raises(urllib.error.HTTPError):  # no key: the proxy answers 401
            urllib.request.build_opener().open(urllib.request.Request(fake.url + "/key"), timeout=5)
        assert proxy.calls and fake.calls == []
        proxy.calls.clear()
        assert G.check(KEY, fake.url)["state"] == "connected"
        assert fake.calls == [("/v1/gateway/key", KEY)] and proxy.calls == []


def put_bot_on(api, bot, model):
    with api.app.state.store.transaction() as c:
        config = BS.read(c, bot)
        BS.write(c, bot, {**config, 'runtime': 'pi', 'harness': 'pi', 'model': model})


def handed_to(api, machine, attempt, expected=200):
    """What the computer running `attempt` is handed for the Gateway, by env name."""
    got = get(api, f"runner-gateway-credentials?attempt={attempt['id']}", machine["token"], expected=expected)
    return {r["env"]: r for r in got["credentials"]} if expected == 200 else got


def test_only_a_run_on_a_tico_model_is_handed_the_key(api, monkeypatch):
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
        put_bot_on(api, "ops", "tico-medium-1.0")
        put_bot_on(api, "finance", "kimi-k3")
        machine = runner(api)
        for bot in ("ops", "finance"):
            assign(api, machine, bot)
        ready(api, machine, ["ops", "finance"])
        post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
        attempt = claim(api, machine, "ops")
        assert attempt["gateway"] is True and attempt["config"]["model"] == "tico-medium-1.0"
        handed = handed_to(api, machine, attempt)
        assert handed["TICOAI_GATEWAY_KEY"]["value"] == KEY
        assert handed["TICOAI_GATEWAY_URL"]["value"] == fake.url
        post(api, "chat/finance", {"text": "Use only the synthetic fixture"})
        other = claim(api, machine, "finance")
        assert other["gateway"] is False and other["credential_vault"] is False
        assert handed_to(api, machine, other) == {}
        # Clearing the key takes it from the next fetch; nothing about it is in an event.
        delete(api, "providers/gateway")
        assert handed_to(api, machine, attempt) == {}
        assert KEY not in everything(api)


@pytest.mark.parametrize("on", ["pi_on_tico", "claude_with_a_tico_fallback"])
def test_the_key_goes_to_the_runner_alone_never_to_the_run(api, monkeypatch, on):
    """The run's own token (HUB_TOKEN, readable by every command the run starts) never gets the Gateway's key, whether
    its own model or only its fallback is a Tico model: only the computer running it does, while it runs, with the
    computer's own token."""
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
        put_bot_on(api, "ops", "tico-medium-1.0")
        if on == "claude_with_a_tico_fallback":
            with api.app.state.store.transaction() as c:
                config = BS.read(c, 'ops')
                BS.write(
                    c,
                    'ops',
                    {
                        **config,
                        'runtime': 'claude',
                        'harness': 'claude',
                        'model': 'opus-5-5',
                        'fallback': {'harness': 'pi', 'model': 'tico-medium-1.0'},
                    },
                )
        machine, stranger = runner(api), runner(api, label="Other Mac")
        assign(api, machine, "ops")
        ready(api, machine, ["ops"])
        post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
        attempt = claim(api, machine, "ops")
        assert attempt["gateway"] is True and attempt["config"]["harness"] == on.split("_")[0]
        assert attempt["credential_vault"] is False  # nothing granted, so the run fetches nothing
        assert get(api, "credential-runtime", attempt["token"])["credentials"] == []
        handed_to(api, stranger, attempt, expected=403)  # a computer not running it
        handed_to(api, {"token": attempt["token"]}, attempt, expected=403)  # the run itself
        handed_to(api, {"token": "ana-test"}, attempt, expected=403)  # a person
        handed_to(api, machine, {"id": "no-such-attempt"}, expected=403)
        assert handed_to(api, machine, attempt)["TICOAI_GATEWAY_KEY"]["value"] == KEY
        finish(api, machine, attempt, "Tico AI Gateway: no Tico route for this request (no_route)")
        handed_to(api, machine, attempt, expected=409)  # not once it has ended
        assert KEY not in everything(api)


@pytest.mark.parametrize("change", ["bot_to_tico", "bot_from_tico", "default_to_tico", "check_to_tico"])
def test_the_key_follows_what_the_run_was_handed_not_a_later_setting(api, monkeypatch, change):
    """A run gets the key by the model its claim handed it out on: a setting changed while it runs (the bot's model,
    the company default it inherits, or its task's check model) neither hands the key to a run that started on
    another model nor takes it from one that started on a Tico model."""
    from backend import check_models

    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
    started_on_tico = change == "bot_from_tico"
    put_bot_on(api, "ops", "tico-medium-1.0" if started_on_tico else "kimi-k3")
    if change == "default_to_tico":
        with api.app.state.store.transaction() as c:
            config = BS.read(c, 'ops')
            BS.write(c, 'ops', {k: v for k, v in config.items() if k not in ('runtime', 'harness', 'model')})
        record = get(api, "providers")
        put(
            api,
            "providers",
            {"enabled": ["openrouter"], "runtime": "pi", "model": "kimi-k3", "expected_revision": record["revision"]},
        )
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    if change == "check_to_tico":
        post(api, "tasks", {"owner": "ops", "title": "Synthetic check", "body": "Use only the synthetic fixture"})
    else:
        post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    attempt = claim(api, machine, "ops")
    assert attempt["config"]["model"] == ("tico-medium-1.0" if started_on_tico else "kimi-k3")
    # While the run is under way, the setting moves.
    if change == "bot_to_tico":
        put_bot_on(api, "ops", "tico-medium-1.0")
    elif change == "bot_from_tico":
        put_bot_on(api, "ops", "kimi-k3")
    elif change == "default_to_tico":
        record = get(api, "providers")
        put(
            api,
            "providers",
            {
                "enabled": ["openrouter", "tico"],
                "runtime": "pi",
                "model": "tico-medium-1.0",
                "expected_revision": record["revision"],
            },
        )
    else:
        monkeypatch.setattr(
            check_models, "of", lambda c, task_id, bot: {"runtime": "pi", "model": "tico-medium-1.0", "harness": "pi"}
        )
    assert attempt["gateway"] is started_on_tico
    handed = handed_to(api, machine, attempt)
    assert ("TICOAI_GATEWAY_KEY" in handed) is started_on_tico, (change, list(handed))
    # Its outcome is read the same way: a refusal by code only for a run that was on a Tico model.
    finish(api, machine, attempt, "Tico AI Gateway: no Tico route for this request (no_route)")
    with api.app.state.store.read() as c:
        assert ("No Tico route" in H.status(c, "ops")["focus"]) is started_on_tico
        assert c.execute("SELECT count(*) FROM registry_metadata WHERE key LIKE 'gateway-attempt:%'").fetchone()[0] == 0


def test_a_tico_bot_is_ready_with_the_connection_not_an_openrouter_grant(api, monkeypatch):
    setup(api, monkeypatch)
    from backend import readiness

    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "readiness": {
                "schema_version": 1,
                "isolated": True,
                "runtimes": {"pi": {"installed": True}},
                "bots": {"ops": {"ready": True}},
            },
        },
        token=machine["token"],
    )
    with api.app.state.store.read() as c:
        verdict = readiness.can_run(c, "ops", "pi", model="tico-medium-1.0")
    assert verdict["can_run"] is False and "Tico Agent Tools is not connected" in verdict["problem"]
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
    with api.app.state.store.read() as c:
        assert readiness.can_run(c, "ops", "pi", model="tico-medium-1.0")["can_run"] is True


def finish(api, machine, attempt, error, **result):
    if result.get("limited") and login_holds.gateway_notice(error) and G.run_code(error) != G.UNAVAILABLE:
        result.setdefault("failure", {"kind": "usage_limit", "code": "api_error_429"})
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "gateway"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            "events": [
                {
                    "seq": 1,
                    "kind": "error",
                    "payload": {
                        "error": error,
                        "limit": bool(result.get("limited")),
                        "code": (result.get("failure") or {}).get("code"),
                    },
                }
            ],
        },
        machine["token"],
    )
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "failed", "last_seq": 1, "text": "", **result},
        machine["token"],
    )


@pytest.mark.parametrize(
    "at, retry_after",
    [
        # A monthly cap can report a far-away reset. The shared hold still ends after 30 minutes.
        ("2026-10-15T12:00:00.000000Z", "2026-10-15 12:30 UTC"),
        # Last minutes of the month: the next month's start is 10 minutes off, so the minimum wait (LIMIT_COOLDOWN,
        # 30 minutes, execution.reset_cooldown) is what holds the bot, and the retry lands at 00:20.
        ("2026-10-31T23:50:00.000000Z", "2026-11-01 00:20 UTC"),
    ],
)
def test_at_the_cap_the_bot_says_gateway_cap_reached(api, monkeypatch, at, retry_after):
    # The clock is pinned so the retry time does not depend on when the suite runs.
    monkeypatch.setattr(H, "now", lambda: at)
    setup(api, monkeypatch)
    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    attempt = claim(api, machine, "ops")
    # The Gateway's Retry-After (here as the reset the runner reported) is not believed for the cap.
    soon = H.shift(H.now(), seconds=60)
    finish(
        api,
        machine,
        attempt,
        "Gateway cap reached: this gateway key has used its monthly spend limit (cap_reached)",
        limited=True,
        limit_resets_at=soon,
    )
    with api.app.state.store.read() as c:
        status = H.status(c, "ops")
    assert status["state"] == "limited" and status["focus"].startswith("Agent Tools cap reached at ")
    assert "usage limit" not in status["focus"]
    # The next attempt waits no more than 30 minutes.
    assert status["focus"].endswith(f"retrying after {retry_after}"), status["focus"]
    assert claim(api, machine, "ops") is None


def tico_run(api, monkeypatch):
    setup(api, monkeypatch)
    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    return machine, claim(api, machine, "ops")


def ended(api, attempt):
    """The bot's status focus and what became of the run's job."""
    with api.app.state.store.read() as c:
        job = c.execute(
            "SELECT j.state FROM jobs j JOIN attempts a ON a.job_id=j.id WHERE a.id=?", (attempt["id"],)
        ).fetchone()[0]
        return H.status(c, "ops"), job


def test_gateway_credit_refusal_after_an_outside_action_waits_for_review(api, monkeypatch):
    from backend.execution import STALL_MAX
    from backend.tests.helpers.run_failures import at

    machine, attempt = tico_run(api, monkeypatch)
    now = H.now()
    at(monkeypatch, api, now)
    finish(api, machine, attempt, OUT_OF_CREDIT[0], limited=True)
    at(monkeypatch, api, H.shift(now, seconds=63))
    ready(api, machine, ["ops"])
    retry = claim(api, machine, "ops")
    assert retry and retry["job_id"] == attempt["job_id"]
    attempt = retry
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "gateway"}, machine["token"])
    post(
        api,
        f"attempts/{aid}/events",
        {
            "events": [
                {"seq": 1, "kind": "tool", "payload": {"tool": "send_email", "status": "completed"}},
                {
                    "seq": 2,
                    "kind": "error",
                    "payload": {"error": OUT_OF_CREDIT[0], "limit": True, "code": "api_error_429"},
                },
            ]
        },
        machine["token"],
    )
    post(api, f"attempts/{aid}/complete", {"outcome": "failed", "last_seq": 2, "limited": True}, machine["token"])
    status, job = ended(api, attempt)
    assert job == "uncertain"
    assert status["state"] == "limited" and status["focus"].startswith(G.PAUSED_MESSAGE)
    at(monkeypatch, api, H.shift(now, seconds=63 + max(63, STALL_MAX) + 1))
    ready(api, machine, ["ops"])
    with api.app.state.store.transaction() as c:
        api.app.state.execution.auto_reconcile(c, attempt_id=aid)
    assert ended(api, attempt)[1] == "uncertain"
    assert claim(api, machine, "ops") is None


def test_gateway_credit_refusals_give_back_the_task_run_reservation(api, monkeypatch):
    from backend.tests.helpers.run_failures import at

    def charged(c, scope, action):
        """The runs the limits hold against `scope` (turn_budgets.charge): one per run handed out and not given back."""
        return c.execute("SELECT COUNT(*) FROM limit_hits WHERE scope=? AND action=?", (scope, action)).fetchone()[0]

    setup(api, monkeypatch)
    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    now = H.now()
    task = post(api, "tasks", {"owner": "ops", "title": "Review change", "body": "Please review it."})["id"]
    original_job = None
    for n in range(8):
        attempt = claim(api, machine, "ops")
        assert attempt, f"claim {n + 1}"
        original_job = original_job or attempt["job_id"]
        assert attempt["job_id"] == original_job
        with api.app.state.store.read() as c:
            assert charged(c, f"task:{task}", "task.auto_run") == 1
            assert charged(c, "bot:ops", "bot.run") == 1
        if n == 7:
            break
        finish(api, machine, attempt, OUT_OF_CREDIT[0], limited=True)
        with api.app.state.store.read() as c:
            assert charged(c, f"task:{task}", "task.auto_run") == 0
            assert charged(c, "bot:ops", "bot.run") == 0
        now = H.shift(now, seconds=63)
        at(monkeypatch, api, now)
        ready(api, machine, ["ops"])


def test_a_limited_turn_that_already_wrote_keeps_its_run_charge(api, monkeypatch):
    setup(api, monkeypatch)
    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "tasks", {"owner": "ops", "title": "Review change", "body": "Please review it."})
    attempt = claim(api, machine, "ops")
    with api.app.state.store.transaction() as c:  # the turn wrote before the limit stopped it
        c.execute("UPDATE attempts SET writes=1 WHERE id=?", (attempt["id"],))
    finish(api, machine, attempt, OUT_OF_CREDIT[0], limited=True)
    with api.app.state.store.read() as c:
        hits = c.execute("SELECT COUNT(*) FROM limit_hits WHERE action_id=?", (attempt["id"],)).fetchone()[0]
        state = c.execute("SELECT state FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0]
    assert (state, hits) == ("queued", 2)


def test_health_reports_gateway_credit_and_only_the_owner_can_add_it(api, monkeypatch):
    from backend import queue_refusals
    from backend.tests.helpers.run_failures import at

    machine, attempt = tico_run(api, monkeypatch)
    now = H.now()
    at(monkeypatch, api, now)
    with api.app.state.store.transaction() as c:
        job = attempt["job_id"]
        old = H.shift(now, seconds=-180)
        c.execute("UPDATE jobs SET created_at=? WHERE id=?", (old, job))
        c.execute("UPDATE messages SET created_at=? WHERE id=(SELECT message_id FROM jobs WHERE id=?)", (old, job))
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
        finish(api, machine, attempt, OUT_OF_CREDIT[0], limited=True)
        owner = get(api, "health")
        check = next(row for row in owner["checks"] if row["id"] == "gateway")
        assert check["status"] == "bad"
        assert [fix["label"] for fix in check["fixes"]] == ["Add credit"]
        blocked = next(row for row in owner["stuck"] if row["bot"] == "ops")
        assert blocked["reason"] == "cooling_off" and blocked["why"] == G.PAUSED_MESSAGE
        assert all(row["id"] != "gateway" for row in get(api, "health", "ben-test")["checks"])
        store = api.app.state.store
        with store.read() as c:
            refusal = queue_refusals.current(c, store.settings, "ops")
            assert refusal["reason"] == "cooling_off"
            assert refusal["payer"]["cause"] == G.OUT_OF_CREDIT
        at(monkeypatch, api, H.shift(now, seconds=63))
        assert all(row["id"] != "gateway" for row in get(api, "health")["checks"])


def test_a_rate_limited_gateway_waits_its_retry_after_and_is_not_called_a_cap(api, monkeypatch):
    """With no reset reported, the bot still waits the Gateway's floor: an early retry with a refused key would extend
    the address block."""
    reported = False
    machine, attempt = tico_run(api, monkeypatch)
    # The clock is pinned so the reset and the attempt's finish share one instant: a whole second passing between them
    # reads the reported wait a second short.
    at = H.now()
    monkeypatch.setattr(H, "now", lambda: at)
    finish(
        api,
        machine,
        attempt,
        "Tico AI Gateway: rate limited after too many refused keys from this address; wait an hour (rate_limited)",
        limited=True,
        **({"limit_resets_at": H.shift(at, seconds=3600)} if reported else {}),
    )
    status, job = ended(api, attempt)
    assert status["state"] == "limited" and job == "queued"
    assert status["focus"].startswith("Tico models rate limited at ") and "cap" not in status["focus"]
    # Never a tight retry: an early one with a refused key would extend the address block.
    with api.app.state.store.read() as c:
        from backend.execution import limit_cooldown

        assert limit_cooldown(c, "ops") == login_holds.MAX_HOLD_SECONDS
    assert claim(api, machine, "ops") is None


def test_gateway_work_resumes_after_the_reported_rate_window(api, monkeypatch):
    machine, attempt = tico_run(api, monkeypatch)
    wait = 42
    at = H.now()
    monkeypatch.setattr(H, "now", lambda: at)
    reset = H.shift(at, seconds=wait)
    finish(
        api,
        machine,
        attempt,
        "Tico AI Gateway: rate limited; retrying after the Gateway's requested wait (rate_limited)",
        limited=True,
        limit_resets_at=reset,
    )
    status, job = ended(api, attempt)
    assert job == "queued" and "refused keys" not in status["focus"]
    with api.app.state.store.read() as c:
        from backend.execution import limit_cooldown

        assert wait <= limit_cooldown(c, "ops") <= wait + 1
    assert claim(api, machine, "ops") is None
    at = H.shift(at, seconds=wait + 2)
    ready(api, machine, ["ops"])
    retried = claim(api, machine, "ops")
    assert retried and retried["job_id"] == attempt["job_id"] and retried["id"] != attempt["id"]


# What a company out of credit ends a Tico run with: the runner's plain words (runner-rs/src/hosts/pi.rs `plain_error`),
# or the Gateway's own 429 as an older runner passes it on (tico-services gateway/chat.py ERRORS).
OUT_OF_CREDIT = [
    "Tico models are paused: this company is out of credit. Your bots use their other models until credit is added "
    "(out_of_credit)",
    '429: {"code":"out_of_credit","message":"Tico models are paused: this company is out of credit.",'
    '"type":"insufficient_quota","param":null}',
]


@pytest.mark.parametrize(
    "error, reported", [(OUT_OF_CREDIT[0], False), (OUT_OF_CREDIT[1], True)], ids=["plain", "older_runner_reported"]
)
def test_out_of_credit_is_the_gateways_wait_and_tico_models_are_back_within_a_minute(api, monkeypatch, error, reported):
    """Waitlist spec v3 tests 9 and 12 h (app side): a company out of credit is not a provider login's limit. No
    login is held past the Gateway's minute; the bot asks the Gateway again after its Retry-After (a minute), so it is back on
    Tico models within about a minute of credit landing, and says so plainly."""
    from backend.execution import billing_limit, limit_cooldown

    machine, attempt = tico_run(api, monkeypatch)
    at = H.now()
    monkeypatch.setattr(H, "now", lambda: at)
    finish(
        api,
        machine,
        attempt,
        error,
        limited=True,
        **({"limit_resets_at": H.shift(at, seconds=G.OUT_OF_CREDIT_WAIT)} if reported else {}),
    )
    status, job = ended(api, attempt)
    assert status["state"] == "limited" and job == "queued"
    assert status["focus"].startswith(G.PAUSED_MESSAGE + " at "), status["focus"]
    assert "{" not in status["focus"] and "usage limit" not in status["focus"] and "cap" not in status["focus"]
    with api.app.state.store.read() as c:
        # The Tico login waits only the Gateway's minute, never the 30-minute backoff.
        holds = login_holds.every(c)
        assert all(hold["until"] <= H.shift(at, seconds=G.OUT_OF_CREDIT_WAIT + 1) for hold in holds), holds
        assert G.OUT_OF_CREDIT_WAIT <= limit_cooldown(c, "ops") <= G.OUT_OF_CREDIT_WAIT + 1
        # Not an API key's plan or billing: Health doesn't send the person to check one.
        assert not billing_limit(c, "ops")
    assert claim(api, machine, "ops") is None
    at = H.shift(at, seconds=G.OUT_OF_CREDIT_WAIT + 2)
    with api.app.state.store.transaction() as c:
        # The computer has been reporting in all along, not waking from a silence.
        c.execute("UPDATE runner_states SET last_seen_at=?,awake_since=NULL", (at,))
    ready(api, machine, ["ops"])
    retried = claim(api, machine, "ops")
    assert retried and retried["job_id"] == attempt["job_id"] and retried["config"]["model"] == "tico-medium-1.0"


def test_a_rate_limited_bot_its_fallback_finished_for_is_back_on_tico_models_after_a_minute(api, monkeypatch):
    """Dev 351: the Gateway rate-limited the bot's Tico model and its other model finished the turn. The Tico login
    is held only the Gateway's minute, not a provider login's 30 minutes, so the bot's next turn after it is on Tico
    models again."""
    machine, attempt = tico_run(api, monkeypatch)
    at = H.now()
    monkeypatch.setattr(H, "now", lambda: at)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "gateway"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            "events": [
                {
                    "seq": 1,
                    "kind": "error",
                    "payload": {
                        "error": "Tico AI Gateway: rate limited; retrying after the Gateway's "
                        "requested wait (rate_limited)",
                        "limit": True,
                        "code": "api_error_429",
                    },
                },
                {
                    "seq": 2,
                    "kind": "diagnostic",
                    "payload": {"text": "pi hit its usage limit; running this turn on codex"},
                },
            ]
        },
        machine["token"],
    )
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 2, "text": "Done.", "fallback": "codex", "primary_limited": True},
        machine["token"],
    )
    with api.app.state.store.read() as c:
        holds = login_holds.every(c)
    assert holds and all(hold["until"] <= H.shift(at, seconds=G.GATEWAY_WAIT + 1) for hold in holds), holds
    at = H.shift(at, seconds=G.GATEWAY_WAIT + 2)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET last_seen_at=?,awake_since=NULL", (at,))
    post(api, "chat/ops", {"text": "Use only the synthetic fixture again"})
    ready(api, machine, ["ops"])
    again = claim(api, machine, "ops")
    assert again and again["config"]["model"] == "tico-medium-1.0" and not again["config"].get("primary_held")


def test_a_refused_key_says_the_connection_is_not_working(api, monkeypatch):
    for refused in ("revoked_key", "unknown_key"):
        assert G.key_refused(f"Tico AI Gateway: key not recognised (api key invalid: {refused})")
    code = "revoked_key"
    machine, attempt = tico_run(api, monkeypatch)
    finish(
        api,
        machine,
        attempt,
        f"Tico AI Gateway: key not recognised (api key invalid: {code})",
        auth_rejected={"runtime": "pi", "reason": f"key not recognised (api key invalid: {code})"},
    )
    assert ended(api, attempt)[0]["focus"].startswith("The Agent Tools key is not working")


REFUSED = "Tico AI Gateway refused the request as sent: {message} ({code})"


def test_the_gateways_run_errors_are_read_to_one_code_and_its_plain_words():
    """What the runner ends a Tico run with (runner-rs/src/hosts/pi.rs `plain_error`), an older runner's raw answers
    included: each reads to the Gateway's code and the words the bot's status starts with, and only an outage is asked
    again."""
    cases = [
        (
            "Tico AI Gateway: this model isn't offered. Choose another in the agent's Model controls (unknown_model)",
            "unknown_model",
            "Tico doesn't offer this model. Choose another in the agent's Model controls",
        ),
        *(
            (
                REFUSED.format(code=code, message=ERRORS[code][1]),
                code,
                "Tico models refused the request as sent: " + ERRORS[code][1],
            )
            for code in ("unsupported_field", "bad_request", "upstream_refused")
        ),
        ("Tico AI Gateway: no Tico route for this request (no_route)", "no_route", "No Tico route for this request"),
        (
            "404 status code (no body)",
            G.NOT_FOUND,
            G.NOT_SERVED + ". Check the Agent Tools address in Settings > Providers",
        ),
        (
            "Tico AI Gateway is unavailable, try again (upstream_unavailable)",
            G.UNAVAILABLE,
            "Tico models are unavailable, try again",
        ),
        (CLOUDFLARE_502, G.UNAVAILABLE, "Tico models are unavailable, try again"),
    ]
    for error, code, words in cases:
        assert G.run_code(error) == code, error
        assert G.run_status(code, error) == words, error
        assert (code in G.FINAL) is (code != G.UNAVAILABLE), "only an outage is worth asking again"
    assert all(G.out_of_credit(error) for error in OUT_OF_CREDIT)
    assert G.rate_limited("Tico models: rate limited; retrying after the requested wait (rate_limited)")
    # A runner from before the rename still says the old name.
    assert G.rate_limited("Tico AI Gateway: rate limited; retrying after the Gateway's requested wait (rate_limited)")
    assert not G.rate_limited(OUT_OF_CREDIT[0])
    assert G.run_code("Model error: context window exceeded") == ""


def test_a_request_the_gateway_refused_as_sent_is_not_retried(api, monkeypatch):
    """Refused at once, before anything ran: still not back in the queue, since asking again gets the same answer."""
    code = "unsupported_field"
    machine, attempt = tico_run(api, monkeypatch)
    finish(api, machine, attempt, REFUSED.format(code=code, message=ERRORS[code][1]))
    status, job = ended(api, attempt)
    focus = "Tico models refused the request as sent: " + ERRORS[code][1]
    assert status["focus"] == f"{focus}. This run is saved for later", status["focus"]
    assert job == "uncertain" and status["state"] == "crashed"


def test_a_tico_model_on_a_runner_that_runs_bots_as_itself_says_so_once_and_is_not_retried(api, monkeypatch):
    """The runner refuses the turn before it starts (runner-rs/src/gateway_relay.rs NOT_ISOLATED): the bot says why
    and what to do, and the run waits for a person rather than coming back to the same runner."""
    machine, attempt = tico_run(api, monkeypatch)
    error = (
        "Tico models need a runner that runs bots as their own user (Tico's Docker runner). This computer can't, "
        "so pick another model or move the bot (not_isolated)"
    )
    # Any other turn still says it started before it ends.
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "failed", "last_seq": 0, "text": ""},
        machine["token"],
        expected=409,
    )
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            "events": [
                {"seq": 1, "kind": "error", "payload": {"error": error}},
                {"seq": 2, "kind": "diagnostic", "payload": {"text": f"RuntimeError: execution interrupted ({error})"}},
            ]
        },
        machine["token"],
    )
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "failed", "last_seq": 2, "text": ""}, machine["token"])
    status, job = ended(api, attempt)
    assert status["focus"] == error.removesuffix(" (not_isolated)") + ". This run is saved for later", status["focus"]
    stop = get(api, "status?bot=ops")["status"]["last_stop"]
    assert stop["run_id"] == attempt["id"] and stop["action"] == "review"
    assert "never started" in stop["text"] and "changed something" not in stop["reason"]
    assert "pick another model or move the bot" in stop["reason"]
    assert job == "uncertain" and claim(api, machine, "ops") is None
    # Nor does the review of stopped runs send it back to the same runner, sweep after sweep: it never started and
    # called no tool, so on a harness that reports its tool calls it would count as safe to resume. It waits for a
    # person to move the bot or change its model.
    from backend import execution
    from backend.execution import STALL_MAX

    monkeypatch.setattr(execution, "reports_tools", lambda *_: True)
    for _ in range(2):
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE attempts SET finished_at=? WHERE id=?",
                (H.shift(H.now(), seconds=-STALL_MAX - 1), attempt["id"]),
            )
            assert api.app.state.execution.auto_reconcile(c) == []
        assert ended(api, attempt)[1] == "uncertain" and claim(api, machine, "ops") is None
    # Its owner sees why in Needs you, not a bot that just went quiet.
    issue = next(
        i
        for i in api.get("/api/status", headers=headers()).json()["health_issues"]
        if i["bot"] == "ops" and i["kind"] == "uncertain_work"
    )
    assert issue["needs_person"] and "Docker runner" in issue["action"], issue
    assert issue["detail"].startswith(error.removesuffix(" (not_isolated)") + "."), issue


def test_a_refusal_for_want_of_isolation_is_shown_only_to_who_may_read_its_run(api, monkeypatch):
    """Ben reads the bot and its company task, not Ana's private one: an ordinary held run of the first doesn't let
    the refusal of the second show him its words."""
    setup(api, monkeypatch)
    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "tasks", {"owner": "ops", "title": "Company work", "body": "Use only the synthetic fixture"})
    ordinary = claim(api, machine, "ops")
    post(api, f"attempts/{ordinary['id']}/started", {"thread_id": "company"}, machine["token"])
    post(
        api,
        f"attempts/{ordinary['id']}/events",
        {
            "events": [
                {"seq": 1, "kind": "tool", "payload": {"tool": "Bash", "status": "started", "item_id": "b1"}},
                {"seq": 2, "kind": "error", "payload": {"error": "the harness stopped"}},
            ]
        },
        machine["token"],
    )
    post(api, f"attempts/{ordinary['id']}/complete", {"outcome": "failed", "last_seq": 2, "text": ""}, machine["token"])
    post(api, "tasks", {"owner": "ops", "title": "Ana only", "body": "Private work.", "private": True})
    ready(api, machine, ["ops"])
    with api.app.state.store.transaction() as c:
        wait_over(c)  # the fast failure's wait is over
    refused = claim(api, machine, "ops")
    assert refused and refused["id"] != ordinary["id"]
    error = (
        "Tico models need a runner that runs bots as their own user (Tico's Docker runner). This computer can't, "
        "so pick another model or move the bot (not_isolated)"
    )
    post(
        api,
        f"attempts/{refused['id']}/events",
        {"events": [{"seq": 1, "kind": "error", "payload": {"error": error}}]},
        machine["token"],
    )
    post(api, f"attempts/{refused['id']}/complete", {"outcome": "failed", "last_seq": 1, "text": ""}, machine["token"])
    with api.app.state.store.read() as c:
        assert {
            r[0] for r in c.execute("SELECT state FROM jobs WHERE attempt_id IN (?,?)", (ordinary["id"], refused["id"]))
        } == {"uncertain"}
    held = lambda token: [i for i in get(api, "operations", token=token)["issues"] if i["kind"] == "uncertain_work"]
    assert [i["title"] for i in held("ana-test")] == ["ops can't run on its computer"], held("ana-test")
    seen = held("ben-test")
    assert seen and all("Docker" not in i["detail"] + str(i["action"]) for i in seen), seen


def test_an_unavailable_gateway_says_try_again_and_keeps_a_run_that_acted(api, monkeypatch):
    """A run that had acted is kept for a person, as any interrupted run; one that had not is back in the queue (the
    outage test's first try)."""
    acted = True
    machine, attempt = tico_run(api, monkeypatch)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "gateway"}, machine["token"])
    events = [{"seq": 1, "kind": "tool", "payload": {"name": "read"}}] if acted else []
    events.append(
        {
            "seq": len(events) + 1,
            "kind": "error",
            "payload": {"error": "Tico AI Gateway is unavailable, try again (upstream_unavailable)"},
        }
    )
    post(api, f"attempts/{attempt['id']}/events", {"events": events}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "failed", "last_seq": len(events), "text": ""},
        machine["token"],
    )
    status, job = ended(api, attempt)
    assert status["focus"].startswith("Tico models are unavailable, try again"), status["focus"]
    # Nothing ran: back in the queue. A run that had acted is kept for a person, as any interrupted run.
    assert (job, "back in the queue" in status["focus"]) == (("uncertain", False) if acted else ("queued", True))


# The Gateway's Cloudflare edge answering for it (Tico Team, Nov 18), as pi printed it and an older runner sent it on:
# `limit` set, because its boilerplate says the origin "is overloaded".
CLOUDFLARE_502 = "502 " + json.dumps(
    {
        "type": "https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/"
        "error-502/",
        "title": "Error 502: Bad gateway",
        "status": 502,
        "detail": "The origin web server returned an invalid or incomplete response to Cloudflare. This typically "
        "indicates the origin is overloaded or misconfigured.",
        "error_name": "origin_bad_gateway",
        "ray_id": "a5c90c403eed9ea1",
        "zone": "updates.tico.team",
        "cloudflare_error": True,
        "retryable": True,
        "retry_after": 60,
    }
)


def test_a_cloudflare_502_is_the_gateway_unavailable_not_a_usage_limit(api, monkeypatch):
    from backend import run_diagnostics, run_failures

    assert G.run_code(CLOUDFLARE_502) == G.UNAVAILABLE
    assert not login_holds.capacity(CLOUDFLARE_502) and not run_failures.is_limit(CLOUDFLARE_502)
    assert login_holds.capacity("HTTP 503 overloaded")  # a busy model is still a busy model
    machine, attempt = tico_run(api, monkeypatch)
    finish(api, machine, attempt, CLOUDFLARE_502, limited=True)
    status, job = ended(api, attempt)
    assert job == "queued" and status["focus"].startswith("Tico models are unavailable, try again"), status
    assert "try 1 of 3" in status["focus"]
    with api.app.state.store.read() as c:
        row = c.execute("SELECT usage_reason FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
        assert row["usage_reason"] != "usage_limited"
        result = c.execute("SELECT result FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
        assert json.loads(result).get("limited") is False
        reason = run_diagnostics.metadata(c, attempt["id"])["end_reason"]
    assert reason == "Model error: 502 Bad gateway from updates.tico.team (Cloudflare ray a5c90c403eed9ea1)"


def test_a_gateway_outage_retries_a_run_a_few_times_without_holding_the_login(api, monkeypatch):
    """An outage leaves the shared login free and bounds retries of the failed run."""
    from backend import execution, login_holds

    machine, attempt = tico_run(api, monkeypatch)
    job_id = attempt["job_id"]
    for _ in range(2):
        aid = attempt["id"]
        post(
            api,
            f"attempts/{aid}/events",
            {"events": [{"seq": 1, "kind": "status", "payload": {"yielded": "Draining", "planned_drain": True}}]},
            machine["token"],
        )
        post(
            api,
            f"attempts/{aid}/complete",
            {"outcome": "interrupted", "yielded": True, "last_seq": 1},
            machine["token"],
        )
        attempt = claim(api, machine, "ops")
        assert attempt["job_id"] == job_id and attempt["id"] != aid
    for n in range(1, execution.NO_EFFECT_TRIES + 1):
        finish(api, machine, attempt, "Tico AI Gateway is unavailable, try again (upstream_unavailable)")
        status, job = ended(api, attempt)
        if n == execution.NO_EFFECT_TRIES:
            break
        assert job == "queued" and f"try {n} of 3" in status["focus"]
        with api.app.state.store.read() as c:
            assert not login_holds.get(c, "", login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME)
        attempt = claim(api, machine, "ops")
        assert attempt and attempt["job_id"] == job_id
    assert job == "uncertain" and status["state"] == "crashed"
    assert status["focus"] == "Tico models are unavailable, try again. This run is saved for later"


@pytest.mark.parametrize(
    "error,acted,slow,job,words",
    [
        (
            "Tico AI Gateway: no Tico route for this request (no_route)",
            False,
            False,
            "uncertain",
            "No Tico route for this request. This run is saved for later",
        ),
        (
            "404 status code (no body)",
            False,
            False,
            "uncertain",
            "Tico models aren't served at this Agent Tools URL",
        ),
        (
            "Tico AI Gateway is unavailable, try again (upstream_unavailable)",
            False,
            True,
            "queued",
            "back in the queue",
        ),
        (
            "Tico AI Gateway is unavailable, try again (upstream_unavailable)",
            True,
            False,
            "uncertain",
            "Tico models are unavailable, try again. This run is saved for later",
        ),
    ],
)
def test_a_tico_fallback_the_gateway_refused_reads_as_the_gateway(api, monkeypatch, error, acted, slow, job, words):
    """A bot on another model whose own fallback is a Tico model: when its limit sent the turn to the fallback and the
    Gateway refused that, the run is the Gateway's, as on a Tico primary (and slow to fail is no reason to hold it)."""
    setup(api, monkeypatch)
    with api.app.state.store.transaction() as c:
        config = BS.read(c, 'ops')
        BS.write(
            c,
            'ops',
            {
                **config,
                'runtime': 'claude',
                'harness': 'claude',
                'model': 'opus-5-5',
                'fallback': {'harness': 'pi', 'model': 'tico-medium-1.0'},
            },
        )
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    attempt = claim(api, machine, "ops")
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "gateway"}, machine["token"])
    if slow:
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE attempts SET started_at=? WHERE id=?", (H.shift(H.now(), seconds=-600), attempt["id"]))
    events = [{"seq": 1, "kind": "tool", "payload": {"name": "read"}}] if acted else []
    events.append({"seq": len(events) + 1, "kind": "error", "payload": {"error": error}})
    post(api, f"attempts/{attempt['id']}/events", {"events": events}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "failed", "last_seq": len(events), "text": "", "fallback": "pi", "primary_limited": True},
        machine["token"],
    )
    status, state = ended(api, attempt)
    assert state == job and words in status["focus"], (state, status["focus"])


def test_a_reply_the_gateway_cut_off_is_posted_with_what_happened(api, monkeypatch):
    """A stream that broke after its first chunk: the runner completes the turn with the partial reply and a note
    (runner-rs/src/hosts/pi.rs), so the bot never stops mid-sentence without a word."""
    machine, attempt = tico_run(api, monkeypatch)
    reply = (
        "Hello there, friend\n\n(Tico models cut this reply off: Tico models are unavailable, try "
        "again (upstream_unavailable))"
    )
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "gateway"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {"events": [{"seq": 1, "kind": "message", "payload": {"text": reply, "final": True}}]},
        machine["token"],
    )
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 1, "text": reply},
        machine["token"],
    )
    status, job = ended(api, attempt)
    assert job == "completed" and status["state"] == "idle"
    with api.app.state.store.read() as c:
        said = [r[0] for r in c.execute("SELECT body FROM messages WHERE sender_id='bot:ops'")]
    assert any("cut this reply off" in body and body.startswith("Hello there") for body in said), said


def test_a_gateway_with_no_chat_endpoint_yet_reads_plainly(api, monkeypatch):
    """Dev 181 not deployed: the key is saved, but the Gateway answers `<base>/key` and `<base>/chat/completions` with
    404. Settings says it is not ready (not broken, not "did not answer"), and the bot says the Gateway doesn't serve
    Tico models yet. Asking again gets the same 404, so the run is saved for later either way."""
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.keys[KEY] = (404, {"error": {"message": "Not Found"}})
        shown = save(api, fake)
        assert shown["state"] == "not_ready" and shown["working"] is True
        assert shown["message"].startswith("Not ready: Agent Tools at this URL doesn't serve Tico models yet")
        assert {r["id"]: r for r in get(api, "health")["checks"]}["gateway"]["status"] == "warn"
    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    attempt = claim(api, machine, "ops")
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "gateway"}, machine["token"])
    events = [{"seq": 1, "kind": "tokens", "payload": {"input": 0, "output": 0, "total": 0}}]
    events.append({"seq": 2, "kind": "error", "payload": {"error": "404 status code (no body)"}})
    post(api, f"attempts/{attempt['id']}/events", {"events": events}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "failed", "last_seq": len(events), "text": ""},
        machine["token"],
    )
    with api.app.state.store.read() as c:
        focus = H.status(c, "ops")["focus"]
    assert focus == (
        "Tico models aren't served at this Agent Tools URL yet. Check the Agent Tools address in "
        "Settings > Providers. This run is saved for later"
    ), focus


def test_a_404_on_another_model_is_not_blamed_on_the_gateway(api, monkeypatch):
    setup(api, monkeypatch)
    put_bot_on(api, "ops", "kimi-k3")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    finish(api, machine, claim(api, machine, "ops"), "404 status code (no body)")
    with api.app.state.store.read() as c:
        assert "Tico models" not in H.status(c, "ops")["focus"]


def test_the_servers_default_gateway_url_does_not_hide_the_saved_one(api, monkeypatch):
    """Dev 178's settings always carry a gateway URL, Tico HQ's decisions endpoint by default; only one the
    environment chose wins over the URL saved here."""
    setup(api, monkeypatch)
    settings = api.app.state.store.settings
    monkeypatch.setattr(settings, "gateway_url", G.decisions_url(), raising=False)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        assert save(api, fake)["url"] == fake.url
        monkeypatch.setattr(settings, "gateway_url", "https://gateway.example.test/v1/gateway/decisions", raising=False)
        assert get(api, "providers/gateway")["url"] == "https://gateway.example.test/v1/gateway"


def test_base_url_takes_one_setting_for_both_endpoints():
    assert G.base_url("") == G.DEFAULT_BASE
    assert G.base_url("https://gw.example/v1/gateway/decisions/") == "https://gw.example/v1/gateway"
    assert G.decisions_url("https://gw.example/v1/gateway") == "https://gw.example/v1/gateway/decisions"
    assert G.cap_reached("429 {\"error\":{\"code\":\"cap_reached\"}}") and not G.cap_reached("429 rate_limited")


def test_a_new_bot_on_the_gateway_default_takes_its_templates_level(api, monkeypatch, tmp_path):
    setup(api, monkeypatch)
    # No shipped template names a Gateway level, so the catalog here adds a Dispatcher that says Low.
    settings = api.app.state.store.settings
    catalog_dir = tmp_path / "catalog"
    shutil.copytree(settings.catalog_dir, catalog_dir)
    shutil.copytree(catalog_dir / "librarian", catalog_dir / "dispatcher")
    card = (catalog_dir / "dispatcher" / "card.yaml").read_text()
    card = card.replace("template: librarian", "template: dispatcher").replace("slug: librarian", "slug: dispatcher")
    (catalog_dir / "dispatcher" / "card.yaml").write_text(card.replace("bootstrap: true", "bootstrap: false"))
    bot = (catalog_dir / "dispatcher" / "bot.yaml").read_text()
    (catalog_dir / "dispatcher" / "bot.yaml").write_text(bot + "\ngateway:\n  level: low\n")
    monkeypatch.setattr(settings, "catalog_dir", catalog_dir)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
        view = get(api, "providers")
        put(
            api,
            "providers",
            {"enabled": ["anthropic"], "model": "tico-medium-1.0", "expected_revision": view["revision"]},
        )
        # The Dispatcher template says Low; a bot with no template, or one that names its own model, is not touched.
        made = new_bot(api, "mailwatch", template="dispatcher")
        plain = new_bot(api, "plain")
        own = new_bot(api, "chosen", template="dispatcher", model="tico-high-1.0", harness="pi", effort="high")
        with api.app.state.store.read() as c:
            models = dict(
                c.execute(
                    "SELECT b.slug, s.model FROM bots b "
                    "JOIN bot_config bc ON bc.bot=b.id LEFT JOIN bot_settings s ON s.bot_id=b.id "
                    "WHERE b.slug IN ('mailwatch','plain','chosen')"
                ).fetchall()
            )
            stored = BS.read(c, H.resolve_bot(c, "mailwatch")["id"])
        assert models == {
            "mailwatch": "tico-low-1.0",
            "plain": "tico-medium-1.0",
            "chosen": "tico-high-1.0",
        }, (made, plain, own)
        assert stored["model"] == "tico-low-1.0" and stored["gateway"] == {"level": "low"}


def test_connecting_or_clearing_the_gateway_tells_every_computer_to_read_its_config_and_a_new_url_does_not(
    api, monkeypatch
):
    from backend import events as E

    setup(api, monkeypatch)
    computers = runner(api, label="A"), runner(api, label="B")

    def newest():
        with api.app.state.store.read() as c:
            return E.latest(c)

    def told(after):
        with api.app.state.store.read() as c:
            return [
                [data["kind"] for _, data in E.runner_read(c, r["runner_id"], "runner:" + r["runner_id"], after)[0]]
                for r in computers
            ]

    with fake_gateway() as fake:
        fake.active(KEY, 0.25)
        start = newest()
        save(api, fake)  # the Tico provider turns on (providers.with_gateway)
        assert told(start) == [["config"], ["config"]]
        start = newest()
        put(api, "providers/gateway", {"url": fake.url, "expected_revision": _revision(api)})
        assert told(start) == [[], []]  # still connected: nothing a computer installs moved
        start = newest()
        delete(api, "providers/gateway")
        assert told(start) == [["config"], ["config"]]
