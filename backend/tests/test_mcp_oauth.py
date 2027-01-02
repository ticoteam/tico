"""OAuth sign-in for the MCP server: an agent that cannot paste a token ends up with the person's own token, once."""

import asyncio
import base64
from contextlib import contextmanager
import hashlib
import re
import secrets
import threading
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from backend import setup_handoff, task_asks, team_rules
from backend.store import H, digest

from backend.tests.helpers.api import get, headers, post, put  # noqa: F401
from backend.tests.helpers.retired_rules import store_retired

REDIRECT = "https://agent.example/callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def register(api):
    r = api.post("/api/v2/oauth/register", json={"client_name": "Dots", "redirect_uris": [REDIRECT]})
    assert r.status_code == 201
    return r.json()["client_id"]


def approve(api, client_id, token="ana-test", decision="allow"):
    page = api.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "s1",
        },
        headers=headers(token),
    )
    assert page.status_code == 200 and "Connect Dots?" in page.text and "agent.example" in page.text
    assert "Settings &gt; Account &gt; API tokens" in page.text  # where the person takes it back
    grant = re.search(r'name="grant" value="([^"]+)"', page.text).group(1)
    r = api.post(
        "/oauth/authorize", data={"grant": grant, "decision": decision}, headers=headers(token), follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"].startswith(REDIRECT + "?")
    return {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}


def token(api, **form):
    return api.post("/api/v2/oauth/token", data=form)


def whoami(api, access):
    r = api.post(
        "/api/v2/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tico_whoami", "arguments": {}}},
        headers={"Authorization": "Bearer " + access},
    )
    return r.status_code, r.text


def test_an_agent_discovers_signs_in_and_works_as_the_person(api):
    r = api.post("/api/v2/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    meta_url = re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"]).group(1)
    meta = api.get(urlsplit(meta_url).path).json()
    assert meta["resource"].endswith("/api/v2/mcp")
    server = api.get(urlsplit(meta["authorization_servers"][0]).path + "/.well-known/openid-configuration").json()
    assert server["code_challenge_methods_supported"] == ["S256"] and server["registration_endpoint"].endswith(
        "/register"
    )

    client_id = register(api)
    answer = approve(api, client_id)
    assert answer["state"] == "s1" and answer["iss"] == server["issuer"]
    assert (
        token(
            api,
            grant_type="authorization_code",
            code=answer["code"],
            client_id=client_id,
            redirect_uri=REDIRECT,
            code_verifier="w" * 50,
        ).json()["error"]
        == "invalid_grant"
    )  # wrong PKCE verifier
    issued = token(
        api,
        grant_type="authorization_code",
        code=answer["code"],
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    ).json()
    status, text = whoami(api, issued["access_token"])
    assert status == 200 and "ana" in text

    # A refresh rotates the one token row: the old access token stops, the list keeps one line for Dots.
    fresh = token(api, grant_type="refresh_token", refresh_token=issued["refresh_token"], client_id=client_id).json()
    assert whoami(api, issued["access_token"])[0] == 401 and whoami(api, fresh["access_token"])[0] == 200
    rows = [t for t in get(api, "me/tokens")["tokens"] if t["label"].startswith("Dots")]
    assert len(rows) == 1

    # Revoke on that line ends the refresh too.
    post(api, "me/tokens/" + rows[0]["id"] + "/revoke", {})
    assert whoami(api, fresh["access_token"])[0] == 401
    assert (
        token(api, grant_type="refresh_token", refresh_token=fresh["refresh_token"], client_id=client_id).json()[
            "error"
        ]
        == "invalid_grant"
    )


@pytest.mark.parametrize("source", ["oauth", "setup_handoff"])
def test_agent_credentials_cannot_act_as_a_person_directly(api, source):
    store = api.app.state.store
    if source == "oauth":
        client_id = register(api)
        issued = token(
            api,
            grant_type="authorization_code",
            code=approve(api, client_id)["code"],
            client_id=client_id,
            redirect_uri=REDIRECT,
            code_verifier=VERIFIER,
        )
        credential = issued.json()["access_token"]
    else:
        secret = secrets.token_urlsafe(32)
        settings = api.app.state.auth.settings
        settings.setup_handoff_hash = digest(secret)
        setup_handoff.place_first(settings, store)
        issued = api.post("/api/v2/setup/handoff", json={"secret": secret})
        credential = issued.json()["token"]
    assert issued.status_code == 200 and whoami(api, credential)[0] == 200
    personal = post(api, "me/tokens", {"label": "Owner's API token"})["token"]

    with store.transaction() as c:
        private = H.task_create(c, "human:cara", "Private report", "", "human:cara", private=True)
        asked = task_asks.ask_ok(
            c,
            H.TICO_ACTOR,
            "human:ana",
            "Post the reply?",
            shows=[],
            subject="hq_reply:agent-approval",
            content={"text": "Thanks for the update."},
        )
    for path in ("assistant/feed", "me/assistant", "outcome-stats/readers"):
        get(api, path, token=credential, expected=403)
        get(api, path, token=personal)
    get(api, f"tasks/{private['id']}", token=credential, expected=404)
    get(api, f"tasks/{private['id']}", token=personal)

    rid = asked["requirement_id"]
    path = f"tasks/{asked['task_id']}/asks/{rid}"
    # When user opts out of approvals.agents OR company disables personal_token_approvals, agent token cannot OK.
    for disable_company, disable_pref in ((False, True), (True, False)):
        put(api, "access/rules", {team_rules.PERSONAL_TOKEN_APPROVALS: not disable_company})
        post(api, "preferences/approvals.agents", {"value": not disable_pref})
        shown = get(api, f"oks/{rid}", token=credential)
        with store.read() as c:
            assert not c.execute("SELECT 1 FROM ok_shown WHERE requirement_id=?", (rid,)).fetchone()
        refused = post(api, f"{path}/ok", {"shown_hash": shown["shown_hash"]}, token=credential, expected=403)
        assert refused["error"]["code"] == "identity"
        refused = post(api, f"{path}/answer", {"value": "ok"}, token=credential, expected=403)
        assert refused["error"]["code"] == "ok_not_yours"
    # With both enabled (the default), the paired agent credential can approve on the user's behalf.
    put(api, "access/rules", {team_rules.PERSONAL_TOKEN_APPROVALS: True})
    post(api, "preferences/approvals.agents", {"value": True})
    shown = get(api, f"oks/{rid}", token=credential)
    post(api, f"{path}/ok", {"shown_hash": shown["shown_hash"]}, token=credential)


def test_a_code_works_once_and_a_second_use_ends_the_first(api):
    client_id = register(api)
    code = approve(api, client_id)["code"]
    first = token(
        api,
        grant_type="authorization_code",
        code=code,
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    ).json()
    again = token(
        api,
        grant_type="authorization_code",
        code=code,
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    )
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert whoami(api, first["access_token"])[0] == 401


def test_deny_and_unknown_redirects_never_hand_out_a_code(api):
    client_id = register(api)
    assert approve(api, client_id, decision="deny") == {
        "error": "access_denied",
        "state": "s1",
        "iss": api.get("/api/v2/oauth/.well-known/openid-configuration").json()["issuer"],
    }
    r = api.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://evil.example/cb",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
        },
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert api.post("/api/v2/oauth/register", json={"redirect_uris": ["http://agent.example/cb"]}).status_code == 400


def test_a_redirect_uri_the_url_parser_rejects_is_a_registration_error_not_a_server_error(api):
    r = api.post("/api/v2/oauth/register", json={"redirect_uris": ["https://["]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"


def test_bodies_are_capped_and_bad_requests_are_shown_not_redirected(api):
    assert (
        api.post(
            "/api/v2/oauth/token",
            content=b"a=" + b"x" * 30_000,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 413
    )
    client_id = register(api)
    r = api.get(
        "/oauth/authorize",
        params={"response_type": "token", "client_id": client_id, "redirect_uri": REDIRECT},
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 400 and "location" not in r.headers


def test_authorization_code_exchange_rechecks_member_rule_standing_and_synced_access(api):
    from backend import access

    client_id = register(api)

    # 1. Owner turns off member_tokens after Cara approves the grant, before the code is exchanged.
    cara_code = approve(api, client_id, token="cara-test")["code"]
    store_retired(api, "member_tokens")
    refused = token(
        api,
        grant_type="authorization_code",
        code=cara_code,
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    )
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_grant"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM human_tokens WHERE human='cara'").fetchone()[0] == 0

    # 2. A person marked as left or with sign-in turned off after approving cannot redeem their code.
    assert put(api, "access/rules", {"member_tokens": True}, "ana-test")["member_tokens"] is True
    ben_code = approve(api, client_id, token="ben-test")["code"]
    with api.app.state.store.transaction() as c:
        from backend.repositories import save_metadata

        save_metadata(c, "people", {"people": [{"id": "ben", "sign_in": False}]})
    refused = token(
        api,
        grant_type="authorization_code",
        code=ben_code,
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    )
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_grant"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM human_tokens WHERE human='ben'").fetchone()[0] == 0

    # 3. _may_hold syncs access from DB so a demoted admin with stale in-memory bot_admins is refused
    #    on both authorization_code and refresh_token exchanges.
    with api.app.state.store.transaction() as c:
        from backend.repositories import save_metadata
        from backend.store import H

        save_metadata(c, "people", {"people": [{"id": "ben", "sign_in": True}]})
        rev = access.load_access(c, api.app.state.auth.settings)["revision"]
        access.save_access(
            c,
            "human:ana",
            {"expected_revision": rev},
            H.now(),
            bot_admins={"ben@acme.example"},
            settings=api.app.state.auth.settings,
        )
    with api.app.state.store.read() as c:
        api.app.state.auth.sync_access(c)
    store_retired(api, "member_tokens")
    # Ben approves two grants while admin; exchange one now for refresh test, hold the other for code test.
    code_for_refresh = approve(api, client_id, token="ben-test")["code"]
    code_for_exchange = approve(api, client_id, token="ben-test")["code"]
    issued = token(
        api,
        grant_type="authorization_code",
        code=code_for_refresh,
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    )
    assert issued.status_code == 200
    # Demote Ben directly in DB without calling auth.sync_access() in memory (stale auth.bot_admins still has Ben).
    with api.app.state.store.transaction() as c:
        from backend.store import H

        rev = access.load_access(c, api.app.state.auth.settings)["revision"]
        access.save_access(
            c,
            "human:ana",
            {"expected_revision": rev},
            H.now(),
            bot_admins=set(),
            settings=api.app.state.auth.settings,
        )
    assert "ben@acme.example" in api.app.state.auth.bot_admins
    refused_code = token(
        api,
        grant_type="authorization_code",
        code=code_for_exchange,
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    )
    assert refused_code.status_code == 400 and refused_code.json()["error"] == "invalid_grant"
    refused_refresh = token(
        api,
        grant_type="refresh_token",
        refresh_token=issued.json()["refresh_token"],
        client_id=client_id,
    )
    assert refused_refresh.status_code == 400 and refused_refresh.json()["error"] == "invalid_grant"


def test_oauth_handlers_run_sqlite_transactions_off_the_event_loop(api, monkeypatch):
    store = api.app.state.store
    orig_transaction = store.transaction
    tx_threads: list[int | None] = []

    @contextmanager
    def tracked_transaction():
        tx_threads.append(threading.current_thread().ident)
        with orig_transaction() as c:
            yield c

    monkeypatch.setattr(store, "transaction", tracked_transaction)

    async def run():
        loop_thread = threading.current_thread().ident
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            reg = await client.post(
                "/api/v2/oauth/register", json={"client_name": "OffLoop", "redirect_uris": [REDIRECT]}
            )
            assert reg.status_code == 201, reg.text
            client_id = reg.json()["client_id"]

            page = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": REDIRECT,
                    "code_challenge": CHALLENGE,
                    "code_challenge_method": "S256",
                    "state": "s-off",
                },
                headers=headers("ana-test"),
            )
            assert page.status_code == 200
            grant = re.search(r'name="grant" value="([^"]+)"', page.text).group(1)

            decided = await client.post(
                "/oauth/authorize",
                data={"grant": grant, "decision": "allow"},
                headers=headers("ana-test"),
                follow_redirects=False,
            )
            assert decided.status_code == 303
            code = parse_qs(urlsplit(decided.headers["location"]).query)["code"][0]

            issued = await client.post(
                "/api/v2/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": client_id,
                    "redirect_uri": REDIRECT,
                    "code_verifier": VERIFIER,
                },
            )
            assert issued.status_code == 200, issued.text
            refresh_token = issued.json()["refresh_token"]

            revoked = await client.post("/api/v2/oauth/revoke", data={"token": refresh_token})
            assert revoked.status_code == 200

            refused = await client.post(
                "/api/v2/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
            )
            assert refused.status_code == 400 and refused.json()["error"] == "invalid_grant"
        return loop_thread

    loop_thread = asyncio.run(run())
    assert len(tx_threads) >= 5
    assert loop_thread not in tx_threads, f"SQLite transaction ran on event loop thread {loop_thread}: {tx_threads}"


def test_cancelled_oauth_token_exchange_aborts_before_consuming_code(api, monkeypatch):
    import pytest

    client_id = register(api)
    code = approve(api, client_id)["code"]

    store = api.app.state.store
    orig_transaction = store.transaction
    waiting = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    intercepted = False

    @contextmanager
    def gated_transaction():
        nonlocal intercepted
        if not intercepted:
            intercepted = True
            waiting.set()
            assert release.wait(5)
            try:
                with orig_transaction() as c:
                    yield c
            finally:
                finished.set()
            return
        with orig_transaction() as c:
            yield c

    monkeypatch.setattr(store, "transaction", gated_transaction)

    async def run():
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            task = asyncio.create_task(
                client.post(
                    "/api/v2/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "client_id": client_id,
                        "redirect_uri": REDIRECT,
                        "code_verifier": VERIFIER,
                    },
                )
            )
            assert await asyncio.to_thread(waiting.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            assert await asyncio.to_thread(finished.wait, 5)

    asyncio.run(run())

    # The cancelled exchange must not have consumed the one-time authorization code or minted a token.
    issued = token(
        api,
        grant_type="authorization_code",
        code=code,
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    )
    assert issued.status_code == 200, issued.text
    assert whoami(api, issued.json()["access_token"])[0] == 200
