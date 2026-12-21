"""Credentials shared between bots work by default (docs/credential-vault.md): the vault needs no KMS key, Agent Ops grants and
revokes as the administrator who asked, a bot's own secrets file can be moved into the vault by its computer, and a granted
credential reaches the grantee's runs as its variable, and only the grantee's.

Ana owns the company, Ben is an admin, Cara is a member (the base fixture).
"""

import json
import os

import pytest

from backend import credentials
from backend.credentials import CredentialCipher
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner  # noqa: F401  (fixture)
from backend.tests.helpers.agent_ops_parity import act, everything
from backend.tests.helpers.mcp import call as mcp
from backend.tests.helpers.member_bots import agent_ops, finish, turn  # noqa: F401  (fixture)
from backend.tests.helpers.credential_sharing import JIRA, KMSWithEncrypt, jira, local


def test_watchers_receive_only_live_grants_for_active_bots_on_their_computer(api):
    local(api)
    computer, other = runner(api), runner(api)
    assign(api, computer, "ops")
    row = jira(api)
    grant = post(api, f"credentials/{row['id']}/grants", {"subject": "bot:ops"})
    path = "runner-watcher-credentials?bot=ops"
    values = get(api, path, computer["token"])["credentials"]
    assert values == [{"id": row["id"], "env": "JIRA_BASIC_AUTH", "kind": "api_key", "value": JIRA}]
    assert get(api, path, other["token"], expected=403)["error"]["code"] == "forbidden"
    assert get(api, path, "ana-test", expected=403)["error"]["code"] == "forbidden"
    with api.app.state.store.read() as c:
        event = c.execute("SELECT actor,detail FROM events WHERE action='credential.sent_to_computer'").fetchone()
        assert event["actor"] == "runner:" + computer["runner_id"] and '"use": "watcher"' in event["detail"]
        assert JIRA not in event["detail"]
    post(api, f"credentials/{row['id']}/grants/{grant['id']}/revoke", {})
    assert get(api, path, computer["token"])["credentials"] == []
    post(api, f"credentials/{row['id']}/grants", {"subject": "bot:finance"})
    assert get(api, path, computer["token"])["credentials"] == []
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='quarantined' WHERE slug='ops'")
    assert get(api, path, computer["token"], expected=403)["error"]["code"] == "forbidden"


def test_a_watcher_with_nothing_to_send_answers_from_a_read_while_the_write_lock_is_held(api):
    # TK-INSRN53V: this poll waited up to 11 s behind a claim's write. It writes only to record a value it sends.
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from backend.tests.helpers.api import headers

    local(api)
    computer = runner(api)
    assign(api, computer, "ops")
    row = jira(api)
    post(api, f"credentials/{row['id']}/grants", {"subject": "bot:finance"})
    holder = sqlite3.connect(api.app.state.store.settings.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(
                api.get, "/api/v2/runner-watcher-credentials?bot=ops", headers=headers(computer["token"])
            )
            try:
                answer = pending.result(timeout=2)
            finally:
                holder.rollback()
    finally:
        holder.close()
    assert answer.status_code == 200 and answer.json() == {"credentials": []}
    # A grant arriving makes the same poll send the value, and record that it did.
    post(api, f"credentials/{row['id']}/grants", {"subject": "bot:ops"})
    assert get(api, "runner-watcher-credentials?bot=ops", computer["token"])["credentials"][0]["value"] == JIRA
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM events WHERE action='credential.sent_to_computer'").fetchone()[0] == 1


# ------------------------------------------------------------------ a vault with no KMS key
def test_the_vault_works_with_a_local_key_and_reads_it_back_after_a_restart(api):
    path = local(api)
    assert get(api, "credentials")["configured"] is True and get(api, "credentials")["key_storage"] == "local"
    row = jira(api)
    assert row["stored"] and row["preview"] == "jir…789"
    assert path.stat().st_mode & 0o777 == 0o600 and len(path.read_bytes()) == 32
    with api.app.state.store.read() as c:
        marker = c.execute("SELECT kms_key,wrapped_key FROM credential_keys WHERE id='v1'").fetchone()
        assert marker["kms_key"] == "local" and path.read_bytes() not in bytes(marker["wrapped_key"])
        assert JIRA.encode() not in bytes(c.execute("SELECT ciphertext FROM credentials").fetchone()[0])
    # A restart is a new cipher over the same database and file.
    api.app.state.vault.cipher = CredentialCipher("", key_file=path)
    assert post(api, f"credentials/{row['id']}/reveal", {})["value"] == JIRA
    assert path.read_bytes() == path.read_bytes() and len(path.read_bytes()) == 32
    # The key is never generated a second time: without the file, or with another one, nothing decrypts (and nothing is lost).
    kept = path.read_bytes()
    path.unlink()
    api.app.state.vault.cipher = CredentialCipher("", key_file=path)
    failed = post(api, f"credentials/{row['id']}/reveal", {}, expected=503)
    assert "key file" in failed["error"]["detail"] and not path.exists()
    path.write_bytes(os.urandom(32))
    api.app.state.vault.cipher = CredentialCipher("", key_file=path)
    assert "does not belong" in post(api, f"credentials/{row['id']}/reveal", {}, expected=503)["error"]["detail"]
    path.write_bytes(kept)
    api.app.state.vault.cipher = CredentialCipher("", key_file=path)
    assert post(api, f"credentials/{row['id']}/reveal", {})["value"] == JIRA


def test_setting_a_kms_key_later_keeps_what_was_stored_and_a_kms_install_is_untouched(api):
    path = local(api)
    row = jira(api)
    kms = KMSWithEncrypt()
    api.app.state.vault.cipher = CredentialCipher("alias/tico", kms, key_file=path)
    assert post(api, f"credentials/{row['id']}/reveal", {})["value"] == JIRA
    with api.app.state.store.read() as c:
        assert c.execute("SELECT kms_key FROM credential_keys").fetchone()[0] == "alias/tico"
    # From here the key file is not needed: KMS alone decrypts.
    path.unlink()
    api.app.state.vault.cipher = CredentialCipher("alias/tico", kms, key_file=path)
    assert post(api, f"credentials/{row['id']}/reveal", {})["value"] == JIRA
    assert not path.exists()
    # An install that began with KMS never reads or makes a key file; taking the KMS key away is refused, not a new key.
    api.app.state.vault.cipher = CredentialCipher("", key_file=path)
    assert (
        "AWS KMS" in post(api, f"credentials/{row['id']}/reveal", {}, expected=503)["error"]["detail"]
        and not path.exists()
    )


# ------------------------------------------------------------------ Agent Ops grants and revokes as the requester
def test_agent_ops_grants_a_bot_at_once_for_an_admin_and_refuses_a_member_without_a_card(api, agent_ops):
    local(api)
    row = jira(api)
    ana = turn(api, agent_ops, person="ana-test", text="Grant ops the Jira credential")
    done = act(api, ana, "POST", f"credentials/{row['id']}/grants", {"subject": "bot:ops"})
    assert done.status_code == 200, done.text
    assert (
        "needs_confirm" not in done.json()
        and done.json()["credential"] == "Jira"
        and done.json()["env"] == "JIRA_BASIC_AUTH"
    )
    with api.app.state.store.read() as c:
        event = c.execute("SELECT actor,detail FROM events WHERE action='credential.granted'").fetchone()
        assert event["actor"] == "human:ana" and '"via": "botops"' in event["detail"]  # hers, via Agent Ops
        assert c.execute("SELECT count(*) FROM assistant_actions").fetchone()[0] == 0
    assert (
        act(api, ana, "POST", f"credentials/{row['id']}/grants", {"subject": "bot:ops"}).json()["id"]
        == done.json()["id"]
    )
    # A grant to a person is the administrator's own tap: a card, and no grant until it.
    card = act(api, ana, "POST", f"credentials/{row['id']}/grants", {"subject": "human:cara"}).json()
    assert card["needs_confirm"] and card["action"]["owner"] == "human:ana"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM credential_grants WHERE subject='human:cara'").fetchone()[0] == 0
    post(api, f"assistant/actions/{card['action']['id']}/confirm", {}, token=ana["token"], expected=403)
    assert (
        post(api, f"assistant/actions/{card['action']['id']}/confirm", {}, token="ana-test")["action"]["status"]
        == "done"
    )
    # Computers get model keys in Settings > Providers, not from a grant: refused, and no card is left behind.
    refused = act(api, ana, "POST", f"credentials/{row['id']}/grants", {"subject": "computers"})
    assert refused.status_code == 422 and "Settings > Providers" in refused.json()["error"]["detail"]
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM credential_grants WHERE subject='human:cara' AND revoked_at IS NULL"
            ).fetchone()[0]
            == 1
        )
    finish(api, agent_ops, ana)
    # A member is refused, in words that say who to ask, and no card is left behind.
    cara = turn(api, agent_ops, person="cara-test", text="Grant ops the Jira credential")
    refused = act(api, cara, "POST", f"credentials/{row['id']}/grants", {"subject": "bot:finance"})
    assert refused.status_code == 403 and "credential administrator" in refused.json()["error"]["detail"]
    assert "Ana" in refused.json()["error"]["detail"] or "ana@acme.example" in refused.json()["error"]["detail"]
    assert act(api, cara, "POST", f"credentials/{row['id']}/grants/{done.json()['id']}/revoke", {}).status_code == 403
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM credential_grants WHERE subject='bot:finance'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM assistant_actions WHERE summary LIKE '%finance%'").fetchone()[0] == 0
    finish(api, agent_ops, cara)
    # The revoke is direct for an admin.
    ben = turn(api, agent_ops, person="ben-test", text="Take Jira away from ops")
    assert act(api, ben, "POST", f"credentials/{row['id']}/grants/{done.json()['id']}/revoke", {}).status_code == 200
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM credential_grants WHERE subject='bot:ops' AND revoked_at IS NULL"
            ).fetchone()[0]
            == 0
        )
    finish(api, agent_ops, ben)
    # A member who stored a credential for their bot shares it with their other bot through Agent Ops, at once, and nobody else's.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot IN ('finance','cpo')")
    mine = post(
        api, "credential-set", {"env": "SENTRY_TOKEN", "for_bot": "cpo", "value": JIRA, "name": "Sentry"}, "cara-test"
    )["id"]
    cara = turn(api, agent_ops, person="cara-test", text="Give finance my Sentry token")
    given = act(api, cara, "POST", f"credentials/{mine}/grants", {"subject": "bot:finance"})
    assert given.status_code == 200 and "needs_confirm" not in given.json(), given.text
    assert act(api, cara, "POST", f"credentials/{mine}/grants", {"subject": "bot:ops"}).status_code == 403
    assert act(api, cara, "POST", f"credentials/{mine}/grants/{given.json()['id']}/revoke", {}).status_code == 200


# ------------------------------------------------------------------ hub credential grant | revoke | import


# ------------------------------------------------------------------ moving a bot's own secrets file into the vault
def computer_reads(api, machine, values):
    """What the computer does for each import it is asked for (runner-rs/src/credential_imports.rs): the value from
    the bot's own secrets file, or why not."""
    for item in get(api, "runner-credential-imports", machine["token"])["imports"]:
        value = values.get(item["env"])
        body = (
            {"value": value}
            if value
            else {"error": f"{item['env']} is not in that bot's secrets file on this computer"}
        )
        post(api, f"runner-credential-imports/{item['id']}/report", body, machine["token"])


def test_a_bots_own_secret_moves_into_the_vault_over_its_computer_and_is_then_shared_and_reaches_only_the_grantee(
    api, agent_ops
):
    local(api)
    machine = runner(api, label="Jira Mac")
    assign(api, machine, "finance")
    assign(api, machine, "ops")
    ready(api, machine, ["finance", "ops"])
    # Only a credential administrator asks, and never for a name the computer or Tico itself uses.
    post(api, "credential-imports", {"env": "JIRA_BASIC_AUTH", "bot": "finance"}, "cara-test", expected=403)
    post(api, "credential-imports", {"env": "HUB_TOKEN", "bot": "finance"}, "ana-test", expected=422)
    post(
        api, "credential-imports", {"env": "JIRA_BASIC_AUTH", "bot": "doc-updater"}, "ana-test", expected=409
    )  # on no computer
    token = post(api, "me/tokens", {"label": "QA credential admin"}, "ben-test")["token"]
    err, requested = mcp(
        api, "tico_credential_import", {"env": "JIRA_BASIC_AUTH", "from_bot": "finance", "wait": 0}, token=token
    )
    assert not err and requested["state"] == "waiting" and JIRA not in json.dumps(requested)
    asked = post(api, "credential-imports", {"env": "JIRA_BASIC_AUTH", "bot": "finance"}, token)
    assert asked["state"] == "requested" and JIRA not in json.dumps(asked)
    assert (
        post(api, "credential-imports", {"env": "JIRA_BASIC_AUTH", "bot": "finance"}, "ben-test")["id"] == asked["id"]
    )
    assert get(api, "runner-credential-imports", machine["token"])["imports"] == [
        {"id": asked["id"], "bot": "finance", "env": "JIRA_BASIC_AUTH"}
    ]
    other = runner(api, label="Another Mac")
    assert get(api, "runner-credential-imports", other["token"])["imports"] == []  # the bot is not on that computer
    post(api, f"runner-credential-imports/{asked['id']}/report", {"error": "x"}, other["token"], expected=404)
    computer_reads(api, machine, {"JIRA_BASIC_AUTH": JIRA})
    done = get(api, f"credential-imports/{asked['id']}", "ben-test")
    assert done["state"] == "done" and done["credential_id"], done
    get(api, f"credential-imports/{asked['id']}", "cara-test", expected=404)
    # Stored encrypted for that bot alone, and the value nowhere it should not be.
    assert JIRA not in everything(api) and JIRA not in json.dumps(get(api, "credentials"))
    listing = get(api, "credentials")["credentials"]
    assert [(c["name"], c["env"], [g["subject"] for g in c["grants"]]) for c in listing] == [
        ("JIRA_BASIC_AUTH", "JIRA_BASIC_AUTH", ["bot:finance"])
    ]
    assert post(api, f"credentials/{done['credential_id']}/reveal", {})["value"] == JIRA
    # A name that is not in that bot's own file is a failure that says so.
    missing = post(api, "credential-imports", {"env": "OPS_ONLY_KEY", "bot": "finance"}, "ana-test")
    computer_reads(api, machine, {})
    failed = get(api, f"credential-imports/{missing['id']}", "ana-test")
    assert failed["state"] == "failed" and "secrets file" in failed["message"], failed
    # Now Agent Ops, as Ana, gives it to ops; ops's run gets it as its variable.
    ana = turn(api, agent_ops, person="ana-test", text="Grant ops the Jira credential finance has")
    err, granted = mcp(
        api, "tico_credential_grant", {"credential": "JIRA_BASIC_AUTH", "to_bot": "ops"}, token=ana["token"]
    )
    assert not err, granted
    finish(api, agent_ops, ana)
    post(api, "chat/ops", {"text": "Check Jira"})
    ops_run = claim(api, machine, "ops")
    assert ops_run["credential_vault"] is True
    granted = get(api, "credential-runtime", ops_run["token"])["credentials"]
    assert [(c["env"], c["value"]) for c in granted] == [("JIRA_BASIC_AUTH", JIRA)]


@pytest.mark.slow
def test_the_import_tool_asks_as_the_requester_and_waits_for_the_computer(api, agent_ops):
    local(api)
    machine = runner(api, label="Jira Mac")
    assign(api, machine, "finance")
    ready(api, machine, ["finance"])
    ana = turn(api, agent_ops, person="ana-test", text="Move finance's Jira credential into Credentials")
    err, waiting = mcp(
        api, "tico_credential_import", {"env": "JIRA_BASIC_AUTH", "from_bot": "finance", "wait": 0}, token=ana["token"]
    )
    assert not err and waiting["state"] == "waiting" and JIRA not in json.dumps(waiting), waiting
    computer_reads(api, machine, {"JIRA_BASIC_AUTH": JIRA})
    listing = get(api, "credentials")["credentials"]
    assert [g["subject"] for g in listing[0]["grants"]] == ["bot:finance"]
    with api.app.state.store.read() as c:
        event = c.execute("SELECT actor,detail FROM events WHERE action='credential.import_requested'").fetchone()
        assert event["actor"] == "human:ana" and '"via": "botops"' in event["detail"]
    # A variable that is not in the file is a plain failure the tool reports, not a wait.
    err, still = mcp(
        api, "tico_credential_import", {"env": "MISSING_KEY", "from_bot": "finance", "wait": 0}, token=ana["token"]
    )
    assert not err and still["state"] == "waiting"
    computer_reads(api, machine, {})
    with api.app.state.store.read() as c:
        failed = c.execute("SELECT state,message FROM credential_imports WHERE env='MISSING_KEY'").fetchone()
    assert failed["state"] == "failed" and "not in that bot's secrets file" in failed["message"]
    err, again = mcp(
        api, "tico_credential_import", {"env": "MISSING_KEY", "from_bot": "finance", "wait": 0}, token=ana["token"]
    )
    assert not err and again["state"] == "waiting"  # asking again is a new request, not a stale answer
    assert JIRA not in everything(api)


# ------------------------------------------------------------------ readiness counts a vault grant


def test_an_import_completes_with_the_vault_the_routes_were_set_up_with(api, monkeypatch):
    """A whole import, asked for and reported by the computer, writes through the vault the app made where the
    credential routes were added: a later app.state.vault is not the one it reads or writes."""
    local(api)
    machine = runner(api, label="Jira Mac")
    assign(api, machine, "finance")
    ready(api, machine, ["finance"])
    monkeypatch.setattr(api.app.state, "vault", object())
    asked = post(api, "credential-imports", {"env": "JIRA_BASIC_AUTH", "bot": "finance"}, "ana-test")
    computer_reads(api, machine, {"JIRA_BASIC_AUTH": JIRA})
    done = get(api, f"credential-imports/{asked['id']}", "ana-test")
    assert done["state"] == "done" and done["credential_id"], done
    assert post(api, f"credentials/{done['credential_id']}/reveal", {})["value"] == JIRA


def test_co_owner_parent_id_credential_delegation_is_effective(api):
    """Under Wave 3a (`parent_id` sunset), a co-owner in bot_config.bot_owners cannot delegate someone else's credential
    (403), but CAN directly grant a company credential they added, and all three read paths recognize it."""
    local(api)
    other = jira(api)
    # Base fixture: ana (owner, token ana-test), cara (member, token cara-test).
    post(api, f"credentials/{other['id']}/grants", {"subject": "human:cara"})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ana', bot_owners=? WHERE bot='ops'", (json.dumps(["cara"]),))
    refused = api.post(
        f"/api/v2/credentials/{other['id']}/grants",
        json={"subject": "bot:ops"},
        headers=headers("cara-test"),
    )
    assert refused.status_code == 403
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='finance'")
    cred = post(
        api,
        "credential-set",
        {"name": "Cara Jira", "env": "CARA_JIRA", "for_bot": "finance", "value": "s3cr3t-cara-jira-token"},
        "cara-test",
    )
    resp = api.post(
        f"/api/v2/credentials/{cred['id']}/grants",
        json={"subject": "bot:ops"},
        headers=headers("cara-test"),
    )
    assert resp.status_code == 200, resp.text
    with api.app.state.store.read() as c:
        assert credentials.effective_grant(c, cred["id"], "bot:ops") is not None
        assert cred["id"] in credentials.explicitly_granted(c, "bot:ops")
    with api.app.state.store.read() as c:
        credentials.prime_granted(c, ["bot:ops"])
        assert cred["id"] in credentials.explicitly_granted(c, "bot:ops")
