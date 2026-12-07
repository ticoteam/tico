"""A Finance connection reads only a credential its creator may use (backend/credentials.py `usable`, the rule the
vault's own list follows): the connect route refuses before its probe sends the key anywhere, connection_create refuses
on every path (the route and the generic actions route alike, a bot by its own grants), and a sync refuses, logged, a
connection whose creator may no longer use its key, without reading it."""

import json
import logging
from typing import Any

import pytest

from backend import hubdb as H
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import banking, sync
from backend.modules.finance.finance.store import tico as FT
from backend.store import Store
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.finance_fixtures import (  # noqa: F401
    AT,
    OWNER,
    FakeMercury,
    act,
    books,
    finance_template,
    store,
    store_keys,
)
from backend.credentials import Vault
from backend.modules.finance.finance import ad_import as AI
from backend.modules.finance.finance import ads as FAds
from backend.modules.finance.finance.core.errors import FinanceError
from backend.modules.finance.finance.store import ads as SA
from backend.tests.helpers.finance_ad_spend import http, key, meta, tool
from backend.tests.helpers.tool_visibility import SECRET_R, bank, finance_source

CARA = "human:cara"
BOT = "bot:finance-owner"
STRIPE_FOUND = {"account": "acct_test000001", "balances": [{"currency": "USD", "available": 0, "pending": 0}]}
STRIPE = {"provider": "stripe", "credential_id": "cred-stripe"}


def grant(c: Any, credential: str, subject: str) -> str:
    gid = H.new_id()
    c.execute(
        "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) VALUES(?,?,?,?,?)",
        (gid, credential, subject, OWNER, AT),
    )
    return gid


def finance_admin(c: Any, teammate: str) -> None:
    assert act(c, OWNER, "right_grant", {"teammate": teammate, "right": "finance.admin"}).status == "committed"


def test_the_connect_route_refuses_a_key_the_finance_admin_may_not_use_before_probing_it(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        finance_admin(c, CARA)
        store_keys(c, "cred-stripe")
    probed: list[str] = []

    def stripe_probe(_store: Any, _vault: Any, credential_id: str) -> tuple[dict[str, object], str]:
        probed.append(credential_id)
        return STRIPE_FOUND, ""

    monkeypatch.setattr(FA, "stripe_probe", stripe_probe)
    refused = api.post("/api/v2/finance/connections", json=STRIPE, headers=headers("cara-test"))
    assert refused.status_code == 403 and FA.KEY_NOT_YOURS in refused.text, refused.text
    assert probed == []  # the key never reached Stripe
    with store.transaction() as c:
        grant(c, "cred-stripe", CARA)
    done = api.post("/api/v2/finance/connections", json=STRIPE, headers=headers("cara-test"))
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "committed", done.json()
    assert probed == ["cred-stripe"]
    with store.read() as c:
        assert c.execute("SELECT created_by FROM fin_connections").fetchone()[0] == CARA


def test_the_actions_route_refuses_connection_create_with_a_key_the_caller_may_not_use(api):
    store = api.app.state.store
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        finance_admin(c, CARA)
        store_keys(c, "cred-stripe")
    payload = {**STRIPE, "probe": STRIPE_FOUND}  # a probe the caller wrote: no provider was ever asked
    forged = post(api, "finance/actions", {"kind": "connection_create", "payload": payload}, token="cara-test")
    assert (forged["status"], forged["code"], forged["reason"]) == ("denied", "denied", FA.KEY_NOT_YOURS), forged
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM fin_connections").fetchone()[0] == 0
    # The owner, a credential administrator, keeps the reach the vault gives them.
    done = post(api, "finance/actions", {"kind": "connection_create", "payload": payload})
    assert done["status"] == "committed", done


def test_a_bot_connects_only_a_key_it_is_granted(books: Store):
    payload = {**STRIPE, "probe": STRIPE_FOUND}
    with books.transaction() as c:
        finance_admin(c, BOT)
        refused = act(c, BOT, "connection_create", payload)
        assert (refused.status, refused.reason) == ("denied", FA.KEY_NOT_YOURS), refused
        grant(c, "cred-stripe", BOT)
        allowed = act(c, BOT, "connection_create", payload)
        assert allowed.status in ("committed", "needs_approval"), allowed


def test_a_person_who_has_left_may_use_no_key(books: Store):
    with books.transaction() as c:
        grant(c, "cred-stripe", CARA)
        assert FT.may_use_credential(c, CARA, "cred-stripe")
        c.execute(  # Cara (third on the roster) leaves
            "UPDATE registry_metadata SET value=json_set(value, '$.people[2].hidden', json('true')) WHERE key='people'"
        )
        assert not FT.may_use_credential(c, CARA, "cred-stripe")
        assert not FT.may_use_credential(c, "system", "cred-stripe")


def test_a_person_uses_a_key_they_stored_for_a_bot_until_someone_else_saves_it(books: Store):
    with books.transaction() as c:
        c.execute(
            "INSERT INTO credentials(id,name,kind,member_stored,created_at,updated_at,updated_by,created_by) "
            "VALUES('cred-cara','cred-cara','token',1,?,?,?,?)",
            (AT, AT, CARA, CARA),
        )
        assert FT.may_use_credential(c, CARA, "cred-cara")  # `owned`, read for this one key
        c.execute("UPDATE credentials SET updated_by=? WHERE id='cred-cara'", (OWNER,))
        assert not FT.may_use_credential(c, CARA, "cred-cara")


def test_a_bot_never_sends_a_default_read_key_it_holds_no_grant_to(books: Store):
    with books.transaction() as c:
        c.execute(
            "INSERT INTO tools(id,name,everyone_reads,created_by,created_at,updated_at) VALUES('bank','Bank',1,?,?,?)",
            (OWNER, AT, AT),
        )
        c.execute("UPDATE credentials SET tool_id='bank' WHERE id='cred-stripe'")
        assert not FT.may_use_credential(c, BOT, "cred-stripe")  # the proxy holds a default read to reads
        grant(c, "cred-stripe", BOT)
        assert FT.may_use_credential(c, BOT, "cred-stripe")


def test_with_no_sign_in_the_credential_administrators_follow_an_ownership_transfer(books: Store):
    assert books.settings.credential_admins_follow_owner
    with books.transaction() as c:
        ana, cara = FT.person_email(c, OWNER), FT.person_email(c, CARA)
        assert books.settings.credential_admins == (ana,)
        assert FT.may_use_credential(c, OWNER, "cred-stripe") and not FT.may_use_credential(c, CARA, "cred-stripe")
        # The transfer is stored (backend/access.py transfer); the settings this worker started with still name Ana.
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('owner',?)",
            (json.dumps({"email": cara, "revision": 2, "source": "transfer"}),),
        )
        assert books.settings.credential_admins == (ana,)
        assert FT.may_use_credential(c, CARA, "cred-stripe")
        assert not FT.may_use_credential(c, OWNER, "cred-stripe")


def _sealed(c: Any, cid: str, value: str) -> None:
    ciphertext, nonce = c.credential_vault.cipher.encrypt(c, cid, value)
    c.execute(
        "INSERT INTO credentials(id,name,kind,ciphertext,nonce,created_at,updated_at,updated_by,created_by) "
        "VALUES(?,?,'token',?,?,?,?,?,?)",
        (cid, cid, ciphertext, nonce, AT, AT, OWNER, OWNER),
    )


def test_a_sync_reads_the_key_while_its_connector_may_use_it_and_refuses_once_they_may_not(books: Store, caplog):
    fake = FakeMercury()
    vault = books.credential_vault
    with books.transaction() as c:
        finance_admin(c, CARA)
        _sealed(c, "cred-live", "mercury-secret-0001")
        gid = grant(c, "cred-live", CARA)
        done = act(
            c,
            CARA,
            "connection_create",
            {"provider": "mercury", "credential_id": "cred-live", "probe": sync.probe(fake)[0]},  # type: ignore[arg-type]
        )
        assert done.status == "committed", done
    cid = str(done.result["connection_id"])
    tokens: list[str] = []

    def make(token: str) -> Any:
        tokens.append(token)
        return fake

    assert sync.connection(books, vault, cid, make=make, at=AT) in ("ok", "failed")
    assert tokens == ["mercury-secret-0001"]
    with books.transaction() as c:
        c.execute("UPDATE credential_grants SET revoked_at=? WHERE id=?", (AT, gid))
        c.execute("UPDATE fin_connections SET next_sync_at=NULL WHERE id=?", (cid,))
    with caplog.at_level(logging.WARNING, logger="backend.modules.finance.finance.key_use"):
        assert sync.connection(books, vault, cid, make=make, at=AT) == "refused"
    assert tokens == ["mercury-secret-0001"]  # never read again
    with books.read() as c:
        row = c.execute("SELECT status, last_error FROM fin_connections WHERE id=?", (cid,)).fetchone()
    assert (row["status"], row["last_error"]) == ("error", banking.KEY_NOT_USABLE_NOW)
    assert "category=credential_not_usable" in caplog.text and f"id={cid}" in caplog.text
    assert "mercury-secret-0001" not in caplog.text


@pytest.mark.parametrize("provider", ["stripe", "brex"])
def test_a_stripe_or_brex_sync_refuses_a_key_its_connector_may_not_use(books: Store, provider: str):
    with books.transaction() as c:
        _sealed(c, "cred-held", "provider-secret-0001")
        cid = H.new_id()
        c.execute(
            "INSERT INTO fin_connections(id,provider,purpose,credential_ref,status,created_at,created_by) "
            "VALUES(?,?,'bank','cred-held','active',?,?)",
            (cid, provider, AT, CARA),
        )

    def make(_token: str) -> Any:
        pytest.fail("a key its connector may not use was read")

    assert sync.connection(books, books.credential_vault, cid, make=make, at=AT) == "refused"


def test_an_archived_bot_may_use_no_key_and_its_connection_stops_syncing(books: Store):
    with books.transaction() as c:
        _sealed(c, "cred-bot", "stripe-secret-0001")
        grant(c, "cred-bot", BOT)
        assert FT.may_use_credential(c, BOT, "cred-bot")
        cid = H.new_id()
        c.execute(
            "INSERT INTO fin_connections(id,provider,purpose,credential_ref,status,created_at,created_by) "
            "VALUES(?,'stripe','bank','cred-bot','active',?,?)",
            (cid, AT, BOT),
        )
        # Archiving keeps the bot's grants: bot auth (backend/auth.py bot_identity) is what refuses it.
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (H.actor_id(BOT),))
        assert not FT.may_use_credential(c, BOT, "cred-bot")

    def make(_token: str) -> Any:
        pytest.fail("an archived bot's key reached Stripe")

    assert sync.connection(books, books.credential_vault, cid, make=make, at=AT) == "refused"


def test_the_check_reads_by_key_and_scans_no_table(books: Store):
    """Credential checks at connect and during sync seek persistent tables by key."""
    with books.read() as c:
        seen: list[str] = []
        c.set_trace_callback(seen.append)
        try:
            for actor in (OWNER, CARA, BOT):
                FT.may_use_credential(c, actor, "cred-stripe")
        finally:
            c.set_trace_callback(None)
        plans = {
            sql: [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
            for sql in dict.fromkeys(seen)
            if sql.lstrip().upper().startswith("SELECT")
        }
    assert plans
    # json_each's virtual index 1 binds the JSON value from the keyed bot_config row.
    # The plan calls iterating that row's co-owners a scan.
    scanned = {
        sql: plan
        for sql, plan in plans.items()
        if any(p.startswith("SCAN") and p != "SCAN bo VIRTUAL TABLE INDEX 1:" for p in plan)
    }
    assert not scanned, scanned


def configure(c: Any, viewer: str, **change: Any) -> dict[str, object]:
    base: dict[str, Any] = {"enabled": False, "history_from": None, "account_id": None, "credentials": None}
    return FAds.configure(c, viewer, "meta-ads", **{**base, **change}, at=AT)


def meta_key(store: Store) -> None:
    tool(store, "meta-ads", "meta-ads")
    key(store, "k-meta", "Meta · META_ACCESS_TOKEN", "META_ACCESS_TOKEN", "meta-secret-token", tool_id="meta-ads")


def test_a_finance_admin_binds_only_a_key_they_may_use(books: Store):
    meta_key(books)
    with books.transaction() as c:
        finance_admin(c, CARA)
        with pytest.raises(FinanceError) as refused:
            configure(c, CARA, credentials={"access_token": "k-meta"})
        assert (refused.value.code, str(refused.value)) == ("denied", banking.KEY_NOT_YOURS)
        assert SA.import_for(c, "meta-ads") is None
        # The picker's default set is a binding too: saving it binds those keys.
        with pytest.raises(FinanceError, match="not one you may use"):
            configure(c, CARA)
        grant(c, "k-meta", CARA)
        configure(c, CARA, credentials={"access_token": "k-meta"})
        saved = SA.import_for(c, "meta-ads")
        assert saved is not None and saved.credentials == {"access_token": "k-meta"} and saved.created_by == CARA


def test_a_run_refuses_a_key_its_binder_may_no_longer_use_before_reading_it(books: Store, caplog, monkeypatch):
    iid, net, insights = meta(books)
    insights["111"] = [{"campaign_id": "c1", "spend": "10", "date_start": "2026-10-02"}]
    with books.transaction() as c:
        gid = grant(c, "k-meta", CARA)
        c.execute("UPDATE fin_ad_imports SET created_by=? WHERE id=?", (CARA, iid))
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"  # while Cara holds the key
    sent = len(net.calls)
    with books.transaction() as c:
        c.execute("UPDATE credential_grants SET revoked_at=? WHERE id=?", (AT, gid))

    def read(*_a: Any) -> str:
        raise AssertionError("a key its binder may not use was read")

    monkeypatch.setattr(AI.tico, "credential_secret", read)
    with caplog.at_level(logging.WARNING):
        done = AI.run(books, Vault(books), iid, now="2026-10-15T17:00:00.000000Z", http_=http(net))
    assert (done.status, done.error) == ("failed", banking.KEY_NOT_USABLE_NOW)
    assert len(net.calls) == sent  # nothing went to Meta
    with books.read() as c:
        after = SA.import_for(c, "meta-ads")
    assert after is not None and (after.status, after.last_error) == ("failed", banking.KEY_NOT_USABLE_NOW)
    assert "category=credential_not_usable" in caplog.text and f"id={iid}" in caplog.text
    assert "meta-secret-token" not in caplog.text


def test_an_owner_made_import_keeps_running(books: Store):
    """The owner is a credential administrator: the imports they set up keep reading their keys."""
    iid, net, insights = meta(books)
    insights["111"] = [{"campaign_id": "c1", "spend": "10", "date_start": "2026-10-02"}]
    assert AI.run(books, Vault(books), iid, now=AT, http_=http(net)).status == "ok"


def test_whoever_changes_the_keys_binds_them_and_other_settings_leave_them_bound(books: Store):
    meta_key(books)
    key(books, "k-cara", "Cara · META_ACCESS_TOKEN", "META_ACCESS_TOKEN", "cara-secret-token", tool_id="meta-ads")
    with books.transaction() as c:
        finance_admin(c, CARA)
        configure(c, OWNER, credentials={"access_token": "k-meta"})
        # Cara can't use the owner's key, but a change that binds no key is hers to make: the owner still binds them.
        configure(c, CARA, history_from="2026-09-01")
        saved = SA.import_for(c, "meta-ads")
        assert saved is not None and saved.history_from == "2026-09-01" and saved.created_by == OWNER
        grant(c, "k-cara", CARA)
        configure(c, CARA, credentials={"access_token": "k-cara"})
        saved = SA.import_for(c, "meta-ads")
        assert saved is not None and saved.created_by == CARA  # the run now reads with Cara's rights


def test_a_key_finance_reads_cannot_be_deleted_until_the_source_is_disconnected(api):
    tid, rw, ro = bank(api, None)
    finance_source(api, ro, "Acme checking")
    detail = "Finance uses this key. Disconnect Acme checking in Finance › Sources first."
    for r in (
        api.delete(f"/api/v2/api-tools/{tid}/keys/{ro}", headers=headers()),
        api.delete(f"/api/v2/api-tools/{tid}", headers=headers()),
        api.delete(f"/api/v2/credentials/{ro}", headers=headers()),
    ):
        assert r.status_code == 409 and r.json()["error"]["code"] == "key_in_use", r.text
        assert r.json()["error"]["detail"] == detail
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM credentials WHERE tool_id=?", (tid,)).fetchone()[0] == 2
    # Replacing its value is fine, and the other key still goes.
    r = api.patch(f"/api/v2/api-tools/{tid}/keys/{ro}", json={"value": SECRET_R + "-new"}, headers=headers())
    assert r.status_code == 200, r.text
    assert api.delete(f"/api/v2/api-tools/{tid}/keys/{rw}", headers=headers()).status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE fin_connections SET status='disconnected' WHERE id='fc1'")
    assert api.delete(f"/api/v2/api-tools/{tid}", headers=headers()).json()["deleted"]
