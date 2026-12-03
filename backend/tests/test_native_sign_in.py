"""The iPhone app's sign-in: the system sheet ends on tico://signin with a one-time code (or an error), and the company's
own web view spends it at POST /auth/session for its session cookie (backend/oidc.py SESSION_PATH)."""

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlparse

import pytest

from backend import oidc
from backend.store import H, digest
from backend.tests.helpers.oidc import provider, signin  # noqa: F401  (fixtures)

VERIFIER = "n" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
NATIVE = {"Tico-Native-Sign-In": "1"}
FRONTEND = "http://localhost:5173"


def begin(signin, **query):
    return signin.api.get(
        "/auth/login",
        params={"next": "tico://signin", "code_challenge": CHALLENGE, **query},
        follow_redirects=False,
    )


def native_code(signin, claims=None, **query):
    began = begin(signin, **query)
    assert began.status_code == 302, began.text
    code, state = signin.fake.approve(began.headers["location"], **(claims or {}))
    done = signin.api.get("/auth/callback", params={"code": code, "state": state}, follow_redirects=False)
    assert done.status_code == 302, done.text
    location = urlparse(done.headers["location"])
    assert (location.scheme, location.netloc) == ("tico", "signin")
    assert "tico_session" not in done.headers.get("set-cookie", "")
    return parse_qs(location.fragment)["tico_code"][0]


def spend(signin, code, verifier=VERIFIER, headers=NATIVE, **body):
    return signin.api.post(
        "/auth/session",
        json={"code": code, "code_verifier": verifier, **body},
        headers=headers,
        follow_redirects=False,
    )


def fragment(response):
    assert response.status_code == 302, response.text
    location = urlparse(response.headers["location"])
    assert (location.scheme, location.netloc, location.path, location.query) == ("tico", "signin", "", "")
    return {k: v[0] for k, v in parse_qs(location.fragment).items()}


def test_the_code_becomes_one_session_cookie_replacing_the_web_views_old_one(signin):
    signin.settings.public_url = "https://tico.acme.example"
    signin.start()
    signin.login()
    old = signin.api.cookies.get("__Host-tico_session")
    assert old and len(signin.sessions()) == 1

    began = begin(signin, prompt="select_account")
    sent = {k: v[0] for k, v in parse_qs(urlparse(began.headers["location"]).query).items()}
    assert sent["prompt"] == "select_account" and sent["code_challenge"] != CHALLENGE  # the app's challenge stays here
    code = native_code(signin, prompt="select_account")
    assert len(signin.sessions()) == 1  # the code alone starts no session

    made = spend(signin, code, headers={**NATIVE, "Origin": "https://tico.acme.example"}, next="/tasks?x=1")
    assert made.status_code == 303 and made.headers["location"] == "/tasks?x=1"
    assert made.headers["cache-control"] == "no-store"
    cookie = next(v for v in made.headers.get_list("set-cookie") if v.startswith("__Host-tico_session="))
    assert "HttpOnly" in cookie and "Secure" in cookie and "samesite=lax" in cookie.lower() and "Domain" not in cookie
    new = signin.api.cookies.get("__Host-tico_session")
    assert new and new != old
    rows = signin.sessions()
    assert len(rows) == 1 and rows[0]["human"] == "ben" and rows[0]["id_hash"] != digest(old)
    who = signin.api.get("/api/v2/me")
    assert who.status_code == 200 and who.json()["actor"] == "human:ben"


def test_the_code_is_single_use_bound_to_the_verifier_and_good_for_a_minute(signin):
    code = native_code(signin)
    assert spend(signin, code, verifier="w" * 64).status_code == 400  # a wrong verifier burns it
    assert spend(signin, code).status_code == 400

    code = native_code(signin)
    assert spend(signin, code).status_code == 303
    assert spend(signin, code).status_code == 400  # replay

    code = native_code(signin)
    with signin.auth.store.transaction() as c:
        c.execute("UPDATE oidc_codes SET expires_at=?", (H.shift(H.now(), seconds=-1),))
    assert spend(signin, code).status_code == 400
    assert len(signin.sessions()) == 1


def test_neither_exchange_takes_the_others_code(signin):
    signin.start(cors_origins=(FRONTEND,))
    began = signin.api.get(
        "/auth/login", params={"next": FRONTEND + "/", "code_challenge": CHALLENGE}, follow_redirects=False
    )
    approved, state = signin.fake.approve(began.headers["location"])
    done = signin.api.get("/auth/callback", params={"code": approved, "state": state}, follow_redirects=False)
    frontend_code = parse_qs(urlparse(done.headers["location"]).fragment)["tico_code"][0]
    assert spend(signin, frontend_code).status_code == 400
    assert signin.sessions() == []


def test_the_apps_code_offered_to_the_bearer_exchange_is_refused_and_still_good_for_the_app(signin):
    """Anyone may call /auth/token: a try there with the app's code (whatever Origin it claims) must not burn it."""
    signin.start(cors_origins=(FRONTEND,))
    code = native_code(signin)
    for headers in ({"Origin": oidc.NATIVE_ORIGIN}, {"Origin": "TICO-APP"}, {"Origin": FRONTEND}, {}):
        refused = signin.api.post("/auth/token", json={"code": code, "code_verifier": VERIFIER}, headers=headers)
        assert refused.status_code == 400, headers
    assert signin.sessions() == []
    assert spend(signin, code).status_code == 303
    assert len(signin.sessions()) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Tico-Native-Sign-In": "true"},
        {**NATIVE, "Sec-Fetch-Site": "cross-site"},
        {**NATIVE, "Sec-Fetch-Site": "same-site"},
        {**NATIVE, "Origin": "null"},
        {**NATIVE, "Origin": "https://evil.example"},
        {**NATIVE, "Origin": "http://localhost:5173"},
    ],
)
def test_a_request_another_site_could_send_is_refused_before_the_code_is_spent(signin, headers):
    code = native_code(signin)
    refused = spend(signin, code, headers=headers)
    assert refused.status_code == 403 and "set-cookie" not in refused.headers
    assert signin.sessions() == []
    assert spend(signin, code).status_code == 303  # still good for the app's own request


@pytest.mark.parametrize("fetch_site", [None, "none", "same-origin"])
def test_the_web_views_own_load_is_accepted(signin, fetch_site):
    code = native_code(signin)
    headers = {**NATIVE, **({"Sec-Fetch-Site": fetch_site} if fetch_site else {})}
    made = spend(signin, code, headers=headers)
    assert made.status_code == 303 and made.headers["location"] == "/"  # no next: home


def test_a_form_body_is_read_and_a_big_or_odd_one_refused(signin):
    code = native_code(signin)
    big = signin.api.post(
        "/auth/session",
        content=b"code=" + b"x" * (oidc.SESSION_BODY_LIMIT + 1),
        headers={**NATIVE, "Content-Type": "application/x-www-form-urlencoded"},
    )
    assert big.status_code == 413
    odd = signin.api.post("/auth/session", content=b"code=x", headers={**NATIVE, "Content-Type": "text/plain"})
    assert odd.status_code == 400
    made = signin.api.post(
        "/auth/session",
        data={"code": code, "code_verifier": VERIFIER, "next": "https://evil.example/"},
        headers=NATIVE,
        follow_redirects=False,
    )
    assert made.status_code == 303 and made.headers["location"] == "/"  # next is a same-origin path only
    assert len(signin.sessions()) == 1


def test_an_unreachable_provider_sends_the_sheet_back_with_an_error(signin):
    signin.start(issuer="http://127.0.0.1:9/none")
    assert fragment(begin(signin)) == {"error": "unavailable"}
    page = signin.api.get("/auth/login", follow_redirects=False)
    assert page.status_code == 502 and "location" not in page.headers  # the browser's own page is unchanged
    no_challenge = signin.api.get("/auth/login", params={"next": "tico://signin"}, follow_redirects=False)
    assert no_challenge.status_code == 400 and "location" not in no_challenge.headers


def test_a_refused_sign_in_sends_the_sheet_back_with_why(signin):
    signin.login()
    assert len(signin.sessions()) == 1
    began = begin(signin)
    code, state = signin.fake.approve(began.headers["location"], email="dan@other.example", sub="acct-dan")
    refused = signin.api.get("/auth/callback", params={"code": code, "state": state}, follow_redirects=False)
    assert fragment(refused) == {"error": "not_on_roster", "email": "dan@other.example"}
    assert signin.sessions() == [] and signin.api.cookies.get("tico_session") is None
    assert signin.api.cookies.get("tico_login") is None

    began = begin(signin)
    denied = signin.api.get("/auth/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert fragment(denied) == {"error": "failed"}
    assert signin.api.cookies.get("tico_login") is None


def test_the_apps_login_cookie_outlives_its_signed_deadline_and_the_browsers_does_not(signin):
    """Safari drops an expired cookie, so the app's must outlast the ten-minute window for a late callback to reach the
    app; the signed deadline inside it stays ten minutes."""
    proxy = signin.auth.proxy
    native = begin(signin)
    assert native.status_code == 302, native.text
    assert f"Max-Age={oidc.LOGIN_WINDOW * 6}" in native.headers["set-cookie"]
    pending = proxy._unsign(signin.api.cookies.get(proxy.login_cookie))
    assert pending["e"] <= time.time() + oidc.LOGIN_WINDOW
    signin.api.cookies.clear()
    browser = signin.api.get("/auth/login", follow_redirects=False)
    assert browser.status_code == 302, browser.text
    assert f"Max-Age={oidc.LOGIN_WINDOW}" in browser.headers["set-cookie"]


def test_a_native_sign_in_past_its_login_window_still_goes_back_to_the_app(signin):
    """The ten-minute login cookie ran out while the person was at the provider: the sheet still ends on the app's
    error, never on a page it cannot leave, and the late login is still refused."""
    proxy = signin.auth.proxy
    began = begin(signin)
    code, state = signin.fake.approve(began.headers["location"])
    pending = proxy._unsign(signin.api.cookies.get(proxy.login_cookie))
    expired = proxy._sign({**pending, "e": time.time() - 1})
    signin.api.cookies.clear()
    late = signin.api.get(
        "/auth/callback",
        params={"code": code, "state": state},
        headers={"Cookie": proxy.login_cookie + "=" + expired},
        follow_redirects=False,
    )
    assert fragment(late) == {"error": "failed"}
    assert signin.sessions() == []
    with signin.auth.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM oidc_codes").fetchone()[0] == 0

    forged = proxy._sign({**pending, "e": time.time() - 1})[:-2] + "xx"
    page = signin.api.get(
        "/auth/callback",
        params={"code": code, "state": state},
        headers={"Cookie": proxy.login_cookie + "=" + forged},
        follow_redirects=False,
    )
    assert page.status_code != 302 and "location" not in page.headers  # an unsigned cookie earns no redirect to the app


def test_health_names_the_native_bridge_on_the_app_host_only(signin, monkeypatch):
    answer = signin.api.get("/healthz").json()
    assert answer["native_bridge"] == 1 and answer["native_sign_in"] is True
    signin.start(auth_proxy="")
    answer = signin.api.get("/healthz").json()
    assert answer["native_bridge"] == 1 and "native_sign_in" not in answer
    visuals = "https://visuals.acme-files.example"
    monkeypatch.setattr(signin.settings, "visual_origin", visuals)
    there = signin.api.get(visuals + "/healthz")
    assert there.status_code == 200 and "native_bridge" not in there.json() and "native_sign_in" not in there.json()
    assert signin.api.get("/healthz").json()["native_bridge"] == 1


def test_health_names_the_native_bridge_on_the_canonical_host_only(signin):
    signin.start(public_url="https://tico.acme.example")
    for host in ("tico.acme.example", "TICO.acme.example", "tico.acme.example:443"):
        answer = signin.api.get("/healthz", headers={"Host": host}).json()
        assert answer["native_bridge"] == 1 and answer["native_sign_in"] is True, host
    for host in ("old.acme.example", "tico.acme.example:8443", "127.0.0.1:8765"):
        answer = signin.api.get("/healthz", headers={"Host": host}).json()
        assert answer["ok"] is True, host
        assert "native_bridge" not in answer and "native_sign_in" not in answer, host
