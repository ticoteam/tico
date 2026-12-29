"""The run's and the watcher's credential delivery hold the write lock while they decide how each key is sent, so what
they read must not grow with the keys a bot holds, no stored value is opened twice, and what they answer and record is
the same as deciding one key at a time."""

import json
import re
from types import SimpleNamespace
from typing import Any, cast

from backend import credentials as C
from backend import relationship_runs
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, post, ready, runner
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.task_privacy_reads import traced

AT = "2026-12-01T10:00:00Z"
TABLES = ("tools", "credential_grants", "bots", "registry_metadata")
KINDS = ("id", "default", "read", "proxied")


def add_tool(c, tid, delivery="proxy", base_url="", everyone_reads=0, service="", mcp_url=""):
    c.execute(
        "INSERT INTO tools(id,name,service,base_url,delivery,mcp_url,created_by,created_at,updated_at,everyone_reads) "
        "VALUES(?,?,?,?,?,?,'human:ana',?,?,?)",
        (tid, tid.title(), service, base_url, delivery, mcp_url, AT, AT, everyone_reads),
    )


def add_key(api, c, cid, env, value, tool_id=None, level="read_write", kind="api_key", held=None, at="read_write"):
    sealed, nonce = api.app.state.vault.cipher.encrypt(c, cid, value)
    c.execute(
        "INSERT INTO credentials(id,name,kind,env,ciphertext,nonce,tool_id,access_level,created_at,updated_at,"
        "updated_by) VALUES(?,?,?,?,?,?,?,?,?,?,'human:ana')",
        (cid, cid.title(), kind, env, sealed, nonce, tool_id, level, AT, AT),
    )
    if held:
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) "
            "VALUES(?,?,?,'human:ana',?,?)",
            (H.new_id(), cid, held, AT, at),
        )


def add_keys(api, bot, numbers):
    """One key of each kind in turn: an id granted on a proxied tool (it goes as its value), a write key read by default
    on a tool whose keys go to computers (a proxy token), a read key read by default (its value), and a proxied key."""
    with api.app.state.store.transaction() as c:
        for n in numbers:
            kind, tid, cid = KINDS[n % 4], f"acme-{n}", f"key-{n}"
            address = f"https://api{n}.acme.example"
            if kind == "id":
                add_tool(c, tid, base_url=address)
                add_key(api, c, cid, f"ACME{n}_PROJECT_ID", f"1234{n}", tid, held=bot)
            elif kind == "default":
                mcp = f"{address}/mcp" if n == 1 else ""
                add_tool(c, tid, "computer", base_url=address, everyone_reads=1, mcp_url=mcp)
                add_key(api, c, cid, f"ACME{n}_API_KEY", f"synthetic-write-{n}", tid)
            elif kind == "read":
                add_tool(c, tid, "computer", everyone_reads=1)
                add_key(api, c, cid, f"ACME{n}_API_KEY", f"synthetic-read-{n}", tid, "read")
            else:
                add_tool(c, tid, base_url=address)
                add_key(api, c, cid, f"ACME{n}_API_KEY", f"synthetic-proxied-{n}", tid, held=bot)
        if 0 in numbers:
            c.execute(
                "INSERT INTO tool_settings VALUES('region','acme-0','ACME_REGION','eu','human:ana',?,'human:ana',?)",
                (AT, AT),
            )


def expected_values(numbers):
    """{credential id: the value handed, None for a proxy token}."""
    return {
        f"key-{n}": {"id": f"1234{n}", "read": f"synthetic-read-{n}"}.get(KINDS[n % 4]) for n in sorted(numbers)
    } | {"setting:region": "eu"}


def values_of(items):
    return {i["id"]: None if str(i["value"]).startswith("tpx1.") else i["value"] for i in items}


def recorded(api):
    """The credential audit rows, in order, and the credentials whose newest use is kept."""
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT actor,action,target,detail FROM events WHERE action LIKE 'credential.%' ORDER BY rowid"
        )
        events = [(r["actor"], r["action"], r["target"], json.loads(r["detail"])) for r in rows]
        return events, {tuple(r) for r in c.execute("SELECT credential_id,actor,bot FROM credential_uses")}


def forget_uses(api):
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM credential_uses")
        c.execute("DELETE FROM events WHERE action LIKE 'credential.%'")


def measured(api, monkeypatch, path, token):
    """(reply, {table: statements that read it}, {credential id: times its value was opened}), the caches warm."""
    get(api, path, token)
    forget_uses(api)
    cipher, opened = api.app.state.vault.cipher, []
    decrypt = cipher.decrypt
    with monkeypatch.context() as patch:
        patch.setattr(cipher, "decrypt", lambda c, row: opened.append(row["id"]) or decrypt(c, row))
        reply, statements = traced(api, lambda: get(api, path, token))
    reads = {t: sum(bool(re.search(rf"(FROM|JOIN) {t}\b", s)) for s in statements) for t in TABLES}
    return reply, reads, {cid: opened.count(cid) for cid in opened}


def turn(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    return machine, claim(api, machine)


def opened_once(numbers):
    return {f"key-{n}": 1 for n in numbers if KINDS[n % 4] in ("id", "read")}


def test_a_watcher_reads_no_more_for_eight_keys_than_for_two(api, monkeypatch):
    setup(api)
    machine = runner(api)
    assign(api, machine, "ops")
    counts = []
    for numbers in (range(2), range(2, 8)):
        add_keys(api, "bot:ops", numbers)
        held = range(numbers.stop)
        reply, reads, opened = measured(api, monkeypatch, "runner-watcher-credentials?bot=ops", machine["token"])
        assert values_of(reply["credentials"]) == expected_values(held)
        assert opened == opened_once(held)
        actor, sent = f"runner:{machine['runner_id']}", {"bot": "ops", "runner": machine["runner_id"], "use": "watcher"}
        assert recorded(api) == (
            [
                (actor, "credential.sent_to_computer", f"key-{n}", sent)
                if KINDS[n % 4] in ("id", "read")
                else (actor, "credential.proxied", f"key-{n}", sent | {"tool": f"acme-{n}"})
                for n in held
            ],
            {(f"key-{n}", actor, "ops") for n in held},
        )
        counts.append(reads)
    assert counts[0] == counts[1]


def test_a_turn_reads_no_more_for_eight_keys_than_for_two(api, monkeypatch):
    setup(api)
    _machine, attempt = turn(api)
    counts = []
    for numbers in (range(2), range(2, 8)):
        add_keys(api, "bot:ops", numbers)
        held = range(numbers.stop)
        reply, reads, opened = measured(api, monkeypatch, "credential-runtime", attempt["token"])
        assert values_of(reply["credentials"]) == expected_values(held)
        assert opened == opened_once(held)
        assert [(s["name"], s["env"], s["proxied"]) for s in reply["mcp_servers"]] == [
            ("acme-1", "ACME1_API_KEY", True)
        ]
        run = {"attempt": attempt["id"]}
        said = {
            "id": lambda n: ("credential.revealed", run),
            "read": lambda n: ("credential.revealed", run | {"default_read": True}),
            "default": lambda n: ("credential.proxied", run | {"tool": f"acme-{n}"}),
            "proxied": lambda n: ("credential.proxied", run | {"tool": f"acme-{n}"}),
        }
        events = [(action, f"key-{n}", detail) for n in held for action, detail in [said[KINDS[n % 4]](n)]]
        assert recorded(api) == (
            [("bot:ops", *event) for event in events],
            {(f"key-{n}", "bot:ops", "ops") for n in held},
        )
        counts.append(reads)
    assert counts[0] == counts[1]


def test_a_write_key_held_at_read_is_left_out_beside_its_read_key(api):
    setup(api)
    machine, attempt = turn(api)
    with api.app.state.store.transaction() as c:
        add_tool(c, "acme", "computer", base_url="https://api.acme.example")
        add_key(api, c, "read", "ACME_API_KEY", "synthetic-read", "acme", "read", held="bot:ops", at="read")
        add_key(api, c, "write", "ACME_API_KEY", "synthetic-write", "acme", held="bot:ops", at="read")
    for path, token in (
        ("credential-runtime", attempt["token"]),
        ("runner-watcher-credentials?bot=ops", machine["token"]),
    ):
        assert values_of(get(api, path, token)["credentials"]) == {"read": "synthetic-read"}
    events, _uses = recorded(api)
    assert {target for _actor, _action, target, _detail in events} == {"read"}


def test_a_sign_in_never_reaches_a_run_and_records_nothing(api):
    """Google Ads calls are signed on the computer, so its key goes as it is: a sign-in's tokens still do not."""
    setup(api)
    _machine, attempt = turn(api)
    with api.app.state.store.transaction() as c:
        add_key(api, c, "a-key", "ACME_API_KEY", "synthetic-key", held="bot:ops")
        add_tool(c, "ads", service="google-ads")
        add_key(api, c, "sign-in", "ADS_TOKEN", '{"access":"synthetic"}', "ads", kind="oauth", held="bot:ops")
    forget_uses(api)
    refused = get(api, "credential-runtime", attempt["token"], expected=403)
    assert "synthetic" not in json.dumps(refused)
    assert recorded(api) == ([], set())


def test_the_relationship_worker_gets_only_its_model_keys(api):
    setup(api)
    who = Identity(relationship_runs.ACTOR, "bot", agent="agent")
    store = api.app.state.store
    with store.transaction() as c:
        relationship_runs.ensure_worker(c, "ana")
        c.execute(
            "INSERT INTO agents(bot,token_hash,harness,created_by,created_at) VALUES(?,'synthetic','test','human:ana',?)",
            (relationship_runs.BOT, AT),
        )
        add_tool(c, "acme", base_url="https://api.acme.example")
        add_key(api, c, "model", "OPENROUTER_API_KEY", "synthetic-model", held=who.actor)
        add_key(api, c, "tool", "ACME_API_KEY", "synthetic-tool", "acme", held=who.actor)
        add_key(api, c, "ungranted", "OPENROUTER_API_KEY", "synthetic-ungranted")
    forget_uses(api)
    request = SimpleNamespace(state=SimpleNamespace(identity=who), app=api.app)
    assert C._runtime(cast(Any, request), cast(Any, SimpleNamespace(store=store)), None) == {
        "credentials": [
            {
                "id": "model",
                "name": "Model",
                "env": "OPENROUTER_API_KEY",
                "kind": "api_key",
                "value": "synthetic-model",
            }
        ]
    }
    assert recorded(api) == (
        [(who.actor, "credential.revealed", "model", {"attempt": None})],
        {("model", who.actor, relationship_runs.BOT)},
    )


def test_a_replaced_key_is_opened_again():
    cipher = SimpleNamespace(decrypt=lambda c, row: row["ciphertext"].decode())
    once = C._OpenOnce(cipher)
    assert [once.decrypt(None, {"id": "key", "ciphertext": value}) for value in (b"old", b"old", b"new")] == [
        "old",
        "old",
        "new",
    ]
