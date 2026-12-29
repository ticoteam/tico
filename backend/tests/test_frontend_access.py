"""A company's own frontend on another origin: CORS, the sign-in redirect allowlist, and the
bearer session it earns through the OIDC flow (docs/custom-frontend.md)."""

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import pytest
import yaml
from fastapi.testclient import TestClient

from backend import cors
from backend.app import create_app
from backend.auth import Identity
from backend.config import Settings
from backend.store import H, encode
from backend.tests.helpers.api import headers
from backend.tests.helpers.oidc import provider, signin  # noqa: F401  (fixtures)
from backend import bot_settings as BS

APP = "http://localhost:5173"
PROD = "https://app.acme.example"
EVIL = "https://evil.example"


@pytest.fixture
def api(tmp_path):
    """The api fixture of test_api, with a frontend allowed to call it. Fixtures that ask for `api` get this one."""
    registry = tmp_path / "hub-registry"
    registry.mkdir()
    (registry / "hub-access.yaml").write_text(
        yaml.safe_dump({"owner": "ana@acme.example", "bot_admins": ["ben@acme.example"]})
    )
    app = create_app(
        Settings(
            db_path=tmp_path / "hub.db",
            registry_dir=registry,
            cors_origins=APP + ", " + PROD,
            test_identities={
                "ana-test": Identity("human:ana", "owner", "ana@acme.example"),
                "ben-test": Identity("human:ben", "human", "ben@acme.example"),
            },
        )
    )
    with TestClient(app) as client:
        with app.state.store.transaction() as c:
            H.sync_registry(
                c,
                {"ops": {"name": "ops", "runtime": "fake", "status": "active"}},
                {"people": [{"id": p, "email": p + "@acme.example"} for p in ("ana", "ben")]},
            )
            c.execute(
                "INSERT INTO registry_metadata VALUES('people',?)",
                (
                    encode(
                        {
                            "people": [
                                {"id": "ana", "email": "ana@acme.example", "primary_for": ["*"]},
                                {"id": "ben", "email": "ben@acme.example"},
                            ]
                        }
                    ),
                ),
            )
            c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('ops','ana')")
            BS.write(c, 'ops', {'name': 'ops', 'runtime': 'fake', 'status': 'active'})
            c.execute(
                "INSERT INTO registry_metadata VALUES('onboarding',?)", (encode({"completed": "2026-01-01T00:00:00Z"}),)
            )
        yield client


def challenge_for(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


VERIFIER = "v" * 64
CHALLENGE = challenge_for(VERIFIER)


# ---- CORS -------------------------------------------------------------------------------


def test_cors_answers_allowed_origins_only(api):
    r = api.get("/api/v2/me", headers={**headers(), "Origin": APP})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == APP
    assert r.headers["access-control-allow-credentials"] == "true"
    for origin in (EVIL, "https://sub.app.acme.example"):
        r = api.get("/api/v2/me", headers={**headers(), "Origin": origin})
        assert not [k for k in r.headers if k.lower().startswith("access-control-")], origin
    ask = {"Origin": EVIL, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"}
    bad = api.options("/api/v2/tasks", headers=ask)
    assert bad.status_code in (400, 401) and not [k for k in bad.headers if k.lower().startswith("access-control-")]
    refused = api.post("/api/v2/chat/ops", json={"text": "hello"}, headers={**headers(), "Origin": EVIL})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "origin"


def test_an_allowed_frontend_can_revalidate_and_read_the_headers_it_needs(api):
    ask = {"Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization,if-none-match"}
    ok = api.options("/api/v2/tasks", headers={**ask, "Origin": APP})
    assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == APP
    assert "If-None-Match" in ok.headers["access-control-allow-headers"].split(", ")
    unlisted = {**ask, "Origin": APP, "Access-Control-Request-Headers": "if-none-match,x-unlisted"}
    for refused in (
        api.options("/api/v2/tasks", headers=unlisted),
        api.options("/api/v2/tasks", headers={**ask, "Origin": EVIL}),
    ):
        assert refused.status_code in (400, 401)
        assert not [k for k in refused.headers if k.lower().startswith("access-control-")]

    first = api.get("/api/v2/tasks", headers={**headers(), "Origin": APP})
    again = api.get("/api/v2/tasks", headers={**headers(), "Origin": APP, "If-None-Match": first.headers["etag"]})
    assert (first.status_code, again.status_code) == (200, 304)
    for r in (first, again):
        assert set(r.headers["access-control-expose-headers"].split(", ")) == {
            "Server-Timing",
            "ETag",
            "Retry-After",
            "Deprecation",
            "Sunset",
        }
    assert (
        "access-control-expose-headers" not in api.get("/api/v2/tasks", headers={**headers(), "Origin": EVIL}).headers
    )


def test_no_allowed_origin_may_send_the_native_sign_in_header(api):
    """POST /auth/session trusts that header because no other site's script can send it: a preflight asking for it is
    refused even for an allowed frontend (backend/oidc.py NATIVE_HEADER)."""
    ask = {"Origin": APP, "Access-Control-Request-Method": "POST"}
    assert (
        api.options("/auth/session", headers={**ask, "Access-Control-Request-Headers": "content-type"}).status_code
        == 200
    )
    bad = api.options(
        "/auth/session", headers={**ask, "Access-Control-Request-Headers": "content-type,tico-native-sign-in"}
    )
    assert bad.status_code == 400 and not [k for k in bad.headers if k.lower().startswith("access-control-")]


@pytest.mark.parametrize("value", ["*"])
def test_the_allowlist_takes_exact_origins_only(value):
    with pytest.raises(RuntimeError, match="TICO_CORS_ORIGINS"):
        cors.parse(value)


# ---- sign-in for a frontend on another origin -----------------------------------------------


def start(signin, target=APP + "/", challenge=CHALLENGE, **query):
    return signin.api.get(
        "/auth/login",
        params={"next": target, **({"code_challenge": challenge} if challenge else {}), **query},
        follow_redirects=False,
    )


def sign_in(signin, target=APP + "/", claims=None):
    began = start(signin, target)
    assert began.status_code == 302, began.text
    code, state = signin.fake.approve(began.headers["location"], **(claims or {}))
    return signin.api.get("/auth/callback", params={"code": code, "state": state}, follow_redirects=False)


def tico_code(response):
    assert response.status_code == 302, response.text
    location = urlparse(response.headers["location"])
    return location, parse_qs(location.fragment)["tico_code"][0]


def exchange(signin, code, verifier=VERIFIER, origin=APP):
    return signin.api.post(
        "/auth/token", json={"code": code, "code_verifier": verifier}, headers={"Origin": origin} if origin else {}
    )


def test_a_frontend_signs_in_and_gets_a_code_then_a_bearer_session(signin):
    done = sign_in(signin, APP + "/app/?tab=tasks")
    location, code = tico_code(done)
    assert (location.scheme, location.netloc, location.path, location.query) == (
        "http",
        "localhost:5173",
        "/app/",
        "tab=tasks",
    )
    assert (
        "tico_session" not in done.headers.get("set-cookie", "") and signin.sessions() == []
    )  # no cookie, no session yet
    assert me_status(signin, {}) == 401

    made = exchange(signin, code)
    assert made.status_code == 200, made.text
    assert made.headers["access-control-allow-origin"] == APP and made.headers["cache-control"].startswith("no-store")
    token = made.json()
    assert token["token_type"] == "Bearer" and token["access_token"].startswith("tico_st_") and token["person"] == "ben"
    assert token["expires_in"] == signin.settings.session_absolute_seconds
    bearer = {"Authorization": "Bearer " + token["access_token"], "Origin": APP}
    who = signin.api.get("/api/v2/me", headers=bearer)
    assert who.status_code == 200 and who.json()["actor"] == "human:ben" and who.json()["role"] == "human"
    assert who.headers["access-control-allow-credentials"] == "true"
    # Only a hash is kept, and the session answers as a cookie session would.
    assert token["access_token"][len("tico_st_") :] not in json.dumps([dict(r) for r in signin.sessions()])
    signin.api.cookies.clear()
    assert signin.api.get("/api/v2/needs-you", headers=bearer).status_code == 200

    out = signin.api.post("/auth/token/revoke", headers=bearer)
    assert out.status_code == 200 and out.json() == {"revoked": True}
    assert signin.api.get("/api/v2/me", headers=bearer).status_code == 401
    assert signin.sessions() == []


def test_alias_entry_preserves_frontend_pkce_without_moving_cookies_or_api_calls(signin, monkeypatch):
    monkeypatch.setenv("TICO_DOMAIN_ALIASES", "old.acme.example")
    public, alias = "https://tico.acme.example", "https://old.acme.example"
    signin.start(public_url=public)
    target = PROD + "/app/?tab=tasks"
    entry = signin.api.get(
        alias + "/auth/login",
        params={"next": target, "code_challenge": CHALLENGE, "fresh": "1", "unknown": "drop-me"},
        follow_redirects=False,
    )
    assert entry.status_code == 302 and "set-cookie" not in entry.headers
    assert parse_qs(urlparse(entry.headers["location"]).query) == {
        "next": [target],
        "code_challenge": [CHALLENGE],
        "fresh": ["1"],
    }
    began = signin.api.get(entry.headers["location"], follow_redirects=False)
    query = parse_qs(urlparse(began.headers["location"]).query)
    assert query["redirect_uri"] == [public + "/auth/callback"] and query["prompt"] == ["select_account"]
    code, state = signin.fake.approve(began.headers["location"])
    done = signin.api.get(query["redirect_uri"][0], params={"code": code, "state": state}, follow_redirects=False)
    location, code = tico_code(done)
    assert (location.scheme, location.netloc, location.path, location.query) == (
        "https",
        "app.acme.example",
        "/app/",
        "tab=tasks",
    )
    assert "tico_session" not in done.headers.get("set-cookie", "")
    made = exchange(signin, code, origin=PROD)
    assert made.status_code == 200
    bearer = {"Authorization": "Bearer " + made.json()["access_token"], "Origin": PROD}
    assert signin.api.get(alias + "/api/v2/me", headers=bearer).status_code == 200
    revoked = signin.api.post(alias + "/auth/token/revoke", headers=bearer)
    assert revoked.status_code == 200 and revoked.json() == {"revoked": True}
    assert signin.api.get(alias + "/api/v2/me", headers=bearer).status_code == 401


def me_status(signin, extra):
    return signin.api.get("/api/v2/me", headers=extra).status_code


def test_the_code_is_single_use_and_bound_to_the_verifier_and_the_origin(signin):
    _, code = tico_code(sign_in(signin))
    assert exchange(signin, code, verifier="w" * 64).status_code == 400  # wrong verifier burns the code
    assert exchange(signin, code).status_code == 400
    _, code = tico_code(sign_in(signin))
    assert exchange(signin, code, origin=EVIL).status_code == 400
    assert signin.sessions() == []


@pytest.mark.parametrize("target", [EVIL + "/", "https://app.acme.example@evil.example/"])
def test_an_open_redirect_is_refused(signin, target):
    began = start(signin, target)
    assert began.status_code == 400 and "location" not in began.headers and "set-cookie" not in began.headers
    assert signin.fake.codes == {}


def test_a_frontend_must_send_a_pkce_challenge(signin):
    assert start(signin, challenge="short").status_code == 400
    assert start(signin, PROD + "/").status_code == 302


def test_a_requesters_withdrawal_link_answers_no_website_even_an_allowed_one(api):
    """Task #4095: the withdrawal link left of the removed public pages has no CORS, so even an allowed origin gets no
    preflight and no access-control headers on it."""
    path = "/public/roadmaps/r/tasks/not-a-task/requesters/" + "x" * 43
    ask = {"Origin": APP, "Access-Control-Request-Method": "DELETE"}
    for r in (api.options(path, headers=ask), api.delete(path, headers={"Origin": APP})):
        assert not [k for k in r.headers if k.lower().startswith("access-control-")], (r.request.method, r.headers)
    assert api.delete(path, headers={"Origin": APP}).status_code == 404
