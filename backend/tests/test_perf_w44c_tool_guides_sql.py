"""Wave 44C: the Tools registry reads every tool's keys and grants together in one snapshot, so its statements do not
grow with the tools in Tools, and answers what it answered reading them one tool at a time."""

import contextlib

import pytest

from backend import tool_guides
from backend.store import H, encode
from backend.tests.helpers.api import get
from backend.tests.helpers.company import bot
from backend.tests.helpers.credentials import setup

ONLY = encode({"people": ["cara"], "teams": [], "bots": ["ops"]})  # an Only listed tool Cara and ops may see
READERS = ("human:cara", "bot:ops")


def add_tool(c, tid, delivery="proxy", audience=None, held=READERS):
    """A tool that is its own vendor, `tid`, with one key granted to `held`; no agent reads it by default."""
    now = H.now()
    c.execute(
        "INSERT INTO tools(id,name,service,delivery,audience,everyone_reads,created_by,created_at,updated_at) "
        "VALUES(?,?,?,?,?,0,'human:ana',?,?)",
        (tid, tid, tid, delivery, audience, now, now),
    )
    c.execute(
        "INSERT INTO credentials(id,name,kind,env,ciphertext,nonce,created_at,updated_at,updated_by,tool_id) "
        "VALUES(?,?,'api_key',?,X'01',X'01',?,?,'human:ana',?)",
        ("k-" + tid, tid, tid.upper().replace("-", "_"), now, now, tid),
    )
    for subject in held:
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) VALUES(?,?,?,'human:ana',?)",
            (H.new_id(), "k-" + tid, subject, now),
        )


def called(c, tid, actor, bot, at):
    c.execute(
        "INSERT INTO tool_calls(id,tool_id,actor,bot,access_level,method,path,status_code,result,created_at) "
        "VALUES(?,?,?,?,'read','GET','/v1/x',200,'sent',?)",
        (H.new_id(), tid, actor, bot, at),
    )


def key_read(c, tid, actor, bot, at):
    c.execute(
        "INSERT INTO credential_uses(credential_id,actor,bot,used_at) VALUES(?,?,?,?)", ("k-" + tid, actor, bot, at)
    )


def count_registry_reads(store, monkeypatch, opener):
    """Has the routes read on `opener`'s connections; answers the statements of each block that read the registry."""
    blocks = []

    @contextlib.contextmanager
    def watched():
        seen = []
        with opener() as c:
            c.set_trace_callback(seen.append)
            try:
                yield c
            finally:
                c.set_trace_callback(None)
        if any("FROM tools WHERE kind='api'" in sql for sql in seen):
            blocks.append(seen)

    monkeypatch.setattr(store, "read_transaction", watched)
    return blocks


@pytest.mark.parametrize("reader", ["cara", "ops"])
def test_the_registrys_statements_do_not_grow_with_the_tools(api, monkeypatch, reader):
    setup(api)
    store = api.app.state.store
    token = bot(api, "ops") if reader == "ops" else "cara-test"
    blocks = count_registry_reads(store, monkeypatch, store.read_transaction)

    def statements(tools):
        rows = {r["slug"]: r for r in get(api, "tool-guides", token)["tool_guides"]}
        assert sum(slug.startswith("acmetool") for slug in rows) == tools
        blocks.clear()
        get(api, "tool-guides", token)
        (seen,) = blocks
        return len(seen)

    with store.transaction() as c:
        add_tool(c, "acmetool0")
        add_tool(c, "acmetool1", audience=ONLY)
    two = statements(2)
    with store.transaction() as c:
        for n in range(2, 8):
            add_tool(c, f"acmetool{n}", audience=ONLY if n % 2 else None)
    assert statements(8) == two


@pytest.fixture
def used(api):
    """proxied: called through the proxy; keyed: its key goes to computers; closed: neither Cara nor ops holds it, one
    grant revoked. Answers the times uses were at."""
    setup(api)
    now = H.now()
    at = {n: H.shift(now, days=-n) for n in (1, 2, 3, 4, 31)}
    with api.app.state.store.transaction() as c:
        add_tool(c, "proxied")
        add_tool(c, "keyed", delivery="env", audience=ONLY)
        add_tool(c, "closed", held=("human:cara",))
        c.execute("UPDATE credential_grants SET revoked_at=? WHERE credential_id='k-closed'", (now,))
        for actor, by, days in (
            ("bot:ops", "ops", 3),
            ("bot:ops", "ops", 2),
            ("bot:ops", "", 1),  # as itself, in no run
            ("bot:cpo", "cpo", 4),
            ("human:ana", "", 1),  # a person's own: no agent's
            ("bot:ops", "ops", 31),  # before the 30 days
        ):
            called(c, "proxied", actor, by, at[days])
        called(c, "keyed", "bot:ops", "ops", at[4])
        called(c, "closed", "bot:ops", "ops", at[1])
        key_read(c, "keyed", "bot:ops", "ops", at[2])
        key_read(c, "keyed", "bot:cpo", "cpo", at[3])
        key_read(c, "keyed", "bot:finance", "finance", at[31])
        key_read(c, "proxied", "bot:finance", "finance", at[1])  # a proxied tool counts its calls alone
    return at


def test_usage_counts_proxy_calls_and_key_reads(api, used):
    vrows = [{"tool_id": "proxied", "delivery": "proxy"}, {"tool_id": "keyed", "delivery": "env"}]
    ops = {"proxied": {"ops": [3, used[1]]}, "keyed": {"ops": [2, used[2]]}}
    with api.app.state.store.read() as c:
        assert tool_guides.usage(c, vrows, "ops") == ops
        assert tool_guides.usage(c, vrows) == {
            "proxied": {**ops["proxied"], "cpo": [1, used[4]]},
            "keyed": {**ops["keyed"], "cpo": [1, used[3]]},
        }
        assert tool_guides.usage(c, []) == {}


def test_the_pages_answer_as_they_did_reading_one_tool_at_a_time(api, used, monkeypatch):
    store = api.app.state.store
    tokens = {"ana": "ana-test", "cara": "cara-test", "ops": bot(api, "ops")}
    paths = ("tool-guides", "tool-guides?bot=ops", "tool-guides/proxied", "tool-guides/keyed", "bots/ops/tool-guides")

    def pages():
        return {(who, path): get(api, path, token) for who, token in tokens.items() for path in paths}

    together = pages()
    monkeypatch.setattr(store, "read_transaction", store.read)  # no snapshot: nothing is primed
    assert together == pages()

    listed = {who: {r["slug"]: r for r in together[who, "tool-guides"]["tool_guides"]} for who in tokens}
    for rows in listed.values():
        assert (rows["proxied"]["connections"], rows["proxied"]["last_used_at"]) == (1, used[1])
        assert (rows["keyed"]["connections"], rows["keyed"]["last_used_at"]) == (1, used[2])
    # A revoked grant opens nothing: only the company's owner sees the tool, and that ops used it.
    assert listed["ana"]["closed"]["used_by"] == 1
    assert "closed" not in listed["cara"] and "closed" not in listed["ops"]
    for who in tokens:
        for slug, uses, at in (("proxied", 3, used[1]), ("keyed", 2, used[2])):
            users = {u["id"]: (u["uses"], u["last_used_at"]) for u in together[who, f"tool-guides/{slug}"]["used_by"]}
            assert users["ops"] == (uses, at)
    mine = {r["slug"]: r for r in together["ops", "bots/ops/tool-guides"]["tool_guides"]}
    assert [(mine[s]["access"], mine[s]["uses"]) for s in ("proxied", "keyed")] == [("proxy", 3), ("key", 2)]
