"""Pairing a Hermes profile with its bot, restoring an archived bot, and what an archived Hermes bot's agent leaves behind."""

from backend.store import H
from backend.tests.helpers.agents import beat, credential, hermes_bot
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.hermes_pairing import approve, pair


def poll(api, pairing, secret=None):
    return api.get(
        "/api/v2/agents/pairings/" + pairing["pairing_id"],
        headers={"X-Pairing-Secret": secret if secret is not None else pairing["secret"]},
    )


def bot_id(api, slug="scout"):
    with api.app.state.store.read() as c:
        return H.resolve_bot(c, slug)["id"]


def openclaw_bot(api, slug="claw"):
    return hermes_bot(api, slug=slug, model="openclaw-own", harness="openclaw", display_name="Claw")


def test_the_pairing_lifecycle_preview_sealing_and_an_upgrade_credential(api):
    hermes_bot(api, status="planned")
    made = pair(api)
    assert made.status_code == 201, made.text
    pairing = made.json()
    code = pairing["code"]
    assert len(code) == 9 and code[4] == "-" and not set(code.replace("-", "")) & set("0O1IL")
    assert pairing["expires_in"] == 600 and pairing["poll_every"] == 3 and len(pairing["secret"]) >= 32
    assert poll(api, pairing).json() == {"state": "pending"}
    # Only someone holding the secret may ask; a wrong one is the same 404 as an unknown pairing.
    assert poll(api, pairing, "wrong").status_code == 404
    assert api.get("/api/v2/agents/pairings/nope", headers={"X-Pairing-Secret": pairing["secret"]}).status_code == 404
    # Approval needs a person's sign-in, and a code nobody asked for is a plain 404.
    assert api.post("/api/v2/agents/pairings/approve", json={"code": code, "bot": "scout"}).status_code == 401
    assert approve(api, "ZZZZ-ZZZZ").status_code == 404
    scout = bot_id(api)
    done = approve(api, code.lower().replace("-", " "))
    assert done.status_code == 200, done.text
    assert done.json() == {"bot": scout, "profile": "scout", "host": "mac-mini"}
    # A code is single use.
    assert approve(api, code).status_code == 404
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM agent_pairings WHERE id=?", (pairing["pairing_id"],)).fetchone()
        assert pairing["secret"] not in tuple(row) and code.replace("-", "") not in tuple(row)
    first = poll(api, pairing).json()
    assert first["state"] == "approved" and first["bot"] == scout and first["token"].startswith("tico-agent-")
    assert first["url"] == api.app.state.store.settings.runner_url
    assert get(api, "me", token=first["token"])["actor"] == H.bot_actor(scout)
    assert poll(api, pairing).json()["token"] == first["token"]  # installation can retry before a heartbeat
    assert beat(api, first["token"])["bot"] == scout
    assert next(bot for bot in get(api, "bots") if bot["slug"] == "scout")["state"] == "active"
    # The token is returned exactly once, and is gone from the row.
    assert poll(api, pairing).json() == {"state": "claimed"}
    with api.app.state.store.read() as c:
        assert c.execute("SELECT token FROM agent_pairings").fetchone()[0] is None
    # Pairing again replaces the standing credential, as Create credential does.
    again = pair(api).json()
    assert approve(api, again["code"]).status_code == 200
    second = poll(api, again).json()["token"]
    assert api.get("/api/v2/me", headers=headers(first["token"])).status_code == 401
    assert get(api, "me", token=second)["actor"] == H.bot_actor(scout)
    # Preview does not rotate a working credential.
    token = credential(api)["token"]
    made = pair(api).json()
    shown = get(api, "agents/pairing-preview?code=" + made["code"])
    assert shown["profile"] == "scout" and shown["host"] == "mac-mini" and shown["harness"] == "hermes"
    assert "token" not in shown
    assert get(api, "me", token=token)["actor"] == H.bot_actor(bot_id(api))
    assert poll(api, made).json()["state"] == "pending"
    # The held credential is sealed with the profile's secret and never in the row.
    pairing = pair(api).json()
    assert approve(api, pairing["code"]).status_code == 200
    with api.app.state.store.read() as c:
        row = dict(c.execute("SELECT * FROM agent_pairings WHERE id=?", (pairing["pairing_id"],)).fetchone())
    token = poll(api, pairing).json()["token"]
    assert token.startswith("tico-agent-") and get(api, "me", token=token)["actor"] == H.bot_actor(bot_id(api))
    # The row holds a sealed form only, and nothing in it is the token or the secret.
    flat = repr(row)
    assert row["token"] and token not in flat and "tico-agent-" not in flat and pairing["secret"] not in flat
    # The server cannot open it without the secret: another secret's key does not.
    from backend import agents

    with api.app.state.store.read() as c:
        assert agents.open_held_token(row, pairing["secret"]) == token
        assert agents.open_held_token(row, "a-different-secret") is None
    # A poll with a wrong secret is still a 404, and collection still clears it.
    assert poll(api, pairing, "wrong").status_code == 404
    beat(api, token)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT token FROM agent_pairings WHERE id=?", (pairing["pairing_id"],)).fetchone()[0] is None
    # A credential held in plaintext before the upgrade is still collected, then wiped.
    from backend.store import Store

    live, stale = pair(api).json(), pair(api).json()
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE agent_pairings SET state='approved',bot='scout',token='tico-agent-legacy-live',token_key='' "
            "WHERE id=?",
            (live["pairing_id"],),
        )
        c.execute(
            "UPDATE agent_pairings SET state='approved',bot='scout',token='tico-agent-legacy-stale',token_key='',"
            "expires_at=? WHERE id=?",
            (H.shift(H.now(), seconds=-1), stale["pairing_id"]),
        )
    Store(api.app.state.store.settings).initialize()
    with api.app.state.store.read() as c:
        assert c.execute("SELECT token FROM agent_pairings WHERE id=?", (stale["pairing_id"],)).fetchone()[0] is None
    assert poll(api, live).json()["token"] == "tico-agent-legacy-live"


def test_expiry_decline_who_may_approve_and_which_harness_pairs(api):
    hermes_bot(api)
    late = pair(api).json()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE agent_pairings SET expires_at=?", (H.shift(H.now(), seconds=-1),))
    assert approve(api, late["code"]).status_code == 404
    assert poll(api, late).json() == {"state": "expired"}
    # Approved but never collected is wiped when its time runs out.
    held = pair(api).json()
    assert approve(api, held["code"]).status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE agent_pairings SET expires_at=? WHERE id=?", (H.shift(H.now(), seconds=-1), held["pairing_id"])
        )
    assert poll(api, held).json() == {"state": "expired"}
    with api.app.state.store.read() as c:
        assert c.execute("SELECT token FROM agent_pairings WHERE id=?", (held["pairing_id"],)).fetchone()[0] is None
    refused = pair(api).json()
    declined = api.post("/api/v2/agents/pairings/decline", json={"code": refused["code"]}, headers=headers("cara-test"))
    assert declined.status_code == 200 and declined.json()["declined"] is True
    assert poll(api, refused).json() == {"state": "declined"}
    assert approve(api, refused["code"]).status_code == 404
    # Who may approve and what may be approved.
    code = pair(api).json()["code"]
    # Cara neither owns Scout nor manages it: the server's own rule refuses, and the code stays open.
    assert approve(api, code, token="cara-test").status_code == 403
    # A bot on a computer cannot be paired.
    r = approve(api, code, bot="ops")
    assert r.status_code == 422 and "Hermes" in r.json()["error"]["detail"]
    # An admin may; so may an owner of that bot.
    post(api, "bots/scout/co-owners", {"add": ["cara"]})
    assert approve(api, code, token="cara-test").status_code == 200
    # A bot's own credential is not a person: it cannot approve a pairing for itself.
    token = post(api, "bots/scout/agent-credential", {})["token"]
    other = pair(api).json()["code"]
    assert approve(api, other, token=token).status_code == 403
    assert approve(api, other, token="ben-test").status_code == 200
    # An archived bot is not paired.
    hermes_bot(api, slug="old", status="planned")
    post(api, "bots/old/archive", {"expected_revision": get(api, "bots/old/access")["revision"]})
    assert approve(api, pair(api).json()["code"], bot="old").status_code == 409
    # An OpenClaw profile pairs only with an OpenClaw bot.
    openclaw_bot(api)
    code = pair(api, profile="claw", harness="openclaw").json()["code"]
    # A Hermes bot cannot take an OpenClaw profile's code, and the code stays open.
    refused = approve(api, code, bot="scout")
    assert refused.status_code == 422 and "OpenClaw" in refused.json()["error"]["detail"]
    done = approve(api, code, bot="claw")
    assert done.status_code == 200 and done.json()["profile"] == "claw"
    # And the other way round.
    wrong = pair(api, harness="hermes").json()["code"]
    refused = approve(api, wrong, bot="claw")
    assert refused.status_code == 422 and "Hermes" in refused.json()["error"]["detail"]
    # An unknown harness is not accepted at all.
    assert pair(api, harness="other").status_code == 422
    # The credential the profile collects is the OpenClaw bot's.
    pairing = pair(api, profile="claw", harness="openclaw").json()
    assert approve(api, pairing["code"], bot="claw").status_code == 200
    token = poll(api, pairing).json()["token"]
    assert get(api, "me", token=token)["agent"] == "openclaw"


def test_pairing_requests_are_rate_limited_per_address_and_capped_overall(api):
    from fastapi.testclient import TestClient

    api.app.state.store.settings.client_ip_header = 'cf-connecting-ip'
    proxy = TestClient(api.app, client=('127.0.0.1', 1234))
    try:
        for _ in range(10):
            assert pair(proxy, ip="10.0.0.1").status_code == 201
        limited = pair(proxy, ip="10.0.0.1")
        assert limited.status_code == 429 and limited.json()["error"]["code"] == "rate_limited"
        for _ in range(10):
            assert pair(proxy, ip="10.0.0.2").status_code == 201
        assert pair(proxy, ip="10.0.0.3").status_code == 429
    finally:
        proxy.close()


def test_restore_and_archiving_a_hermes_bot(api):
    hermes_bot(api)
    assert (
        post(api, "bots/scout/archive", {"expected_revision": get(api, "bots/scout/access")["revision"]})["status"]
        == "archived"
    )
    # Nobody who does not manage it restores it, and a bot that is not archived has nothing to restore.
    assert api.post("/api/v2/bots/scout/restore", json={}, headers=headers("cara-test")).status_code == 403
    assert api.post("/api/v2/bots/ops/restore", json={}, headers=headers()).status_code == 409
    restored = post(api, "bots/scout/restore", {})
    assert restored["status"] == "active" and restored["restored"] is True and restored["agent"]["harness"] == "hermes"
    assert next(b for b in get(api, "bots") if b["slug"] == "scout")["state"] == "active"
    token = post(api, "bots/scout/agent-credential", {})["token"]
    beat(api, token)
    archived = post(api, "bots/scout/archive", {"expected_revision": get(api, "bots/scout/access")["revision"]})
    assert archived["agent"]["harness"] == "hermes" and archived["agent"]["credential_revoked"] is True
    assert "Hermes agent will stop" in archived["agent"]["detail"]
    r = api.post("/api/v2/agents/heartbeat", json={}, headers=headers(token))
    assert r.status_code == 401
    # A bot on a computer says nothing about an agent.
    assert "agent" not in post(api, "bots/cpo/archive", {"expected_revision": get(api, "bots/cpo/access")["revision"]})
    post(api, "bots/scout/restore", {})
    # A bot that was archived before the status was recorded comes back planned.
    post(api, "bots/scout/archive", {"expected_revision": get(api, "bots/scout/access")["revision"]})
    scout = bot_id(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE events SET detail='{}' WHERE action='bot.archived' AND target=?", (scout,))
    assert post(api, "bots/scout/restore", {})["status"] == "planned"
    # Register says where an archived slug went.
    post(api, "bots/scout/archive", {"expected_revision": get(api, "bots/scout/access")["revision"]})
    r = api.post("/api/v2/bots/register", json={"slug": "scout", "model": "hermes"}, headers=headers("cara-test"))
    assert r.status_code == 409 and "restore" in r.json()["error"]["detail"].lower()


def test_pairing_poll_takes_write_lock_only_when_expiring(api, monkeypatch):
    """Unauthenticated pairing polls and 404s stay read-only; only expiring an active pairing takes a write lock."""
    store = api.app.state.store
    hermes_bot(api)
    created = pair(api).json()
    txns = []
    real_txn = store.transaction

    def counted_txn(*args, **kwargs):
        txns.append(1)
        return real_txn(*args, **kwargs)

    monkeypatch.setattr(store, "transaction", counted_txn)

    assert api.get("/api/v2/agents/pairings/missing", headers={"x-pairing-secret": "bad"}).status_code == 404
    assert (
        api.get(f"/api/v2/agents/pairings/{created['pairing_id']}", headers={"x-pairing-secret": "wrong"}).status_code
        == 404
    )
    pending = api.get(
        f"/api/v2/agents/pairings/{created['pairing_id']}", headers={"x-pairing-secret": created["secret"]}
    )
    assert pending.status_code == 200 and pending.json() == {"state": "pending"}
    assert txns == []

    # Approve and verify approved poll stays read-only too.
    post(api, "agents/pairings/approve", {"code": created["code"], "bot": "scout"})
    txns.clear()
    approved = api.get(
        f"/api/v2/agents/pairings/{created['pairing_id']}", headers={"x-pairing-secret": created["secret"]}
    )
    assert approved.status_code == 200 and approved.json()["state"] == "approved" and approved.json()["token"]
    assert txns == []

    # Expire a pending pairing and confirm the write lock is taken once to record expiry, never again after.
    expiring = pair(api).json()
    with real_txn() as c:
        c.execute("UPDATE agent_pairings SET expires_at='2020-01-01T00:00:00Z' WHERE id=?", (expiring["pairing_id"],))
    txns.clear()
    expired = api.get(
        f"/api/v2/agents/pairings/{expiring['pairing_id']}", headers={"x-pairing-secret": expiring["secret"]}
    )
    assert expired.status_code == 200 and expired.json() == {"state": "expired"}
    assert len(txns) == 1
    txns.clear()
    still_expired = api.get(
        f"/api/v2/agents/pairings/{expiring['pairing_id']}", headers={"x-pairing-secret": expiring["secret"]}
    )
    assert still_expired.status_code == 200 and still_expired.json() == {"state": "expired"}
    assert txns == []
