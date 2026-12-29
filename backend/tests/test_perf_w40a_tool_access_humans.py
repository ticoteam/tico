"""Wave 40A: a Tools access check reads everyone's name only to word a refusal, and who is a credential administrator
is read once a snapshot. The answers, and the words of every refusal, stay what they were."""

import re
from dataclasses import replace

import pytest

from backend import access_requests as AR
from backend import credentials as C
from backend import tool_access as TA
from backend.auth import Identity
from backend.credentials import CredentialWrite
from backend.tests.helpers.api import post, put
from backend.tests.helpers.api_tools import key, level, tool
from backend.tests.helpers.tool_visibility import bank

NAMES = re.compile(r"SELECT name,email FROM humans")
EMAIL = re.compile(r"SELECT email FROM humans WHERE id=")
BOTS = re.compile(r"\bFROM bots\b")
ASK = "Only a credential administrator can {}. Ask Ana, Ben"
STORE_WHY = "Only a credential admin, or someone who manages this bot, can store credentials for it. Ask Ana, Ben"
OWNER_WHY = "The Tools Owner holds none of the keys it connects: give the level to the bot that needs it"
ITSELF_WHY = "An agent never gives itself access: a person adds it under Who may use it"

# (who, resource, subject, action, the refusal's words or None when allowed). "tools" is no tool in particular, "crm" one
# with a key of Ana's ("crm key"), "cara key" a key Cara stored for ops, which she manages; product-design owns the page.
CASES = [
    ("support", "tools", "", TA.EDIT, ASK.format("authorize this change")),
    ("admin", "crm", "", TA.EDIT, None),
    ("admin", "tools", "", TA.EDIT, None),
    ("member", "tools", "", TA.EDIT, ASK.format("authorize this change")),
    ("ops", "tools", "", TA.EDIT, ASK.format("authorize this change")),
    ("tools owner", "tools", "", TA.EDIT, ASK.format("authorize this change")),
    ("admin", "crm", "bot:ops", TA.GRANT, None),
    ("member", "tools", "bot:ops", TA.GRANT, ASK.format("authorize this change")),
    ("tools owner", "crm", "bot:product-design", TA.GRANT, OWNER_WHY),
    ("admin via tools owner", "crm", "bot:product-design", TA.GRANT, OWNER_WHY),
    ("admin via botops", "crm", "bot:botops", TA.GRANT, ITSELF_WHY),
    ("ops", "crm", "bot:ops", TA.GRANT, ASK.format("authorize this change")),  # its own run, no person's rights lent
    ("admin", "cara key", "bot:cpo", TA.GRANT, None),
    ("member", "cara key", "bot:ops", TA.GRANT, None),
    (
        "member",
        "cara key",
        "bot:cpo",
        TA.GRANT,
        "You can share a credential you added only with bots you own or manage. " + ASK.format("give it to cpo"),
    ),
    (
        "member",
        "crm key",
        "bot:ops",
        TA.GRANT,
        ASK.format("give a bot a credential") + ", or give a bot you manage a credential you added",
    ),
    ("admin", "crm grant", "", TA.REVOKE, None),
    ("member", "cara grant", "", TA.REVOKE, None),
    (
        "member",
        "crm grant",
        "",
        TA.REVOKE,
        ASK.format("take this away") + ", or take a credential you added away from a bot you manage",
    ),
    ("admin", "", "bot:cpo", TA.STORE, None),
    ("member", "", "bot:ops", TA.STORE, None),
    ("member", "", "bot:cpo", TA.STORE, STORE_WHY),
    ("ops", "", "bot:ops", TA.STORE, None),
    ("ops", "", "bot:cpo", TA.STORE, STORE_WHY),
    ("ops", "ops", "", TA.NOTE, None),
    ("admin", "cpo", "", TA.NOTE, None),
    ("member", "ops", "", TA.NOTE, None),
    ("tools owner", "cpo", "", TA.NOTE, None),
    (
        "member",
        "cpo",
        "",
        TA.NOTE,
        "Only {0} itself, Agent Ops, the Tools Owner, a credential admin, or someone who manages {0} changes its "
        "tools. Ask the Tools Owner in its chat (or Agent Ops): it makes the change for you",
    ),
]


@pytest.fixture
def world(api):
    bank(api)  # the vault's administrators are Ana and Ben
    crm = tool(api)["id"]
    crm_key = key(api, crm, "acme-w40a-synthetic-rw-0011223344")["id"]
    level(api, crm, "bot:ops", "read")
    put(api, "page-owners/tools", {"bot": "product-design"})
    vault, auth = api.app.state.vault, api.app.state.auth
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
        ben, cara = (auth.identity_for_actor(c, "human:" + p) for p in ("ben", "cara"))
        body = CredentialWrite(name="Cara's key", secret="acme-w40a-member-0099887766", env="ACME_MEMBER_KEY")
        mine = vault.write(c, cara, body, for_bot="ops")["id"]
        vault.grant(c, cara, mine, "bot:ops")

        def grant(cid):
            return c.execute(
                "SELECT id,subject,granted_by FROM credential_grants WHERE credential_id=? AND subject='bot:ops' "
                "AND revoked_at IS NULL",
                (cid,),
            ).fetchone()

        who = {
            "admin": ben,
            "member": cara,
            "support": Identity("human:tico-support", "human", support="app"),
            "ops": Identity("bot:ops", "bot"),
            "tools owner": Identity("bot:product-design", "bot"),
            "admin via tools owner": replace(ben, via="tools-owner", task_actor="bot:product-design"),
            "admin via botops": replace(ben, via="botops", task_actor="bot:botops"),
        }
        what = {
            "tools": TA.tool(),
            "crm": TA.tool(c.execute("SELECT * FROM tools WHERE id=?", (crm,)).fetchone()),
            "crm key": TA.key(crm_key),
            "cara key": TA.key(mine),
            "crm grant": TA.key(crm_key, grant(crm_key)),
            "cara grant": TA.key(mine, grant(mine)),
            "": TA.key(),
            "ops": TA.bot("ops"),
            "cpo": TA.bot("cpo"),
        }
        cpo = c.execute("SELECT display_name FROM bots WHERE id='cpo'").fetchone()[0]
    return who, what, cpo


def run(c, call):
    """What `call` answers and the statements it ran on this connection."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return call(), seen
    finally:
        c.set_trace_callback(None)


def count(seen, pattern):
    return sum(bool(pattern.search(s)) for s in seen)


def test_a_check_reads_every_name_only_to_word_a_refusal(api, world):
    who, what, cpo = world
    given = {"admins": api.app.state.vault.admins, "auth": api.app.state.auth}
    with api.app.state.store.read() as c:  # no snapshot, so nothing is cached and every scan is counted
        for actor, resource, subject, action, why in CASES:
            case = (actor, resource, subject, action)
            args = (c, who[actor], what[resource], subject, action)
            may, asked = run(c, lambda args=args: TA.may_change_access(*args, **given))
            found, worded = run(c, lambda args=args: TA.decide(*args, **given))
            assert (may, found.ok) == (why is None, why is None), case
            assert count(asked, NAMES) == 0, case
            assert count(worded, NAMES) == (why is not None and "Ask Ana, Ben" in why), case
            if why is not None:
                assert found.why == why.format(cpo), case
            if action == TA.NOTE and why is not None:
                assert found.extra["link"] == "#/tools"
                # Only the refusal looks up the bot's name. A warm index answers after checking its clock.
                clock = "SELECT value FROM row_clock WHERE name='bots'"
                assert count(asked, BOTS) == count(worded, BOTS) == 0, case
                assert asked.count(clock) < worded.count(clock), case
                with pytest.raises(TA.Problem) as refused:
                    TA.require(*args, **given)
                assert refused.value.detail == found.why


def test_who_administers_is_read_once_a_snapshot_and_again_after_a_write(api, world):
    who, admins = world[0], api.app.state.vault.admins
    ana = Identity("human:ana", "owner", "ana@acme.example")

    def ask(c):
        return (
            [C.administrator(c, w, admins) for w in (ana, who["admin"], who["member"]) for _ in range(3)],
            [C.admin_names(c, admins) for _ in range(3)],
        )

    expected = ([True] * 6 + [False] * 3, [["Ana", "Ben"]] * 3)
    with api.app.state.store.read_transaction() as c:
        found, seen = run(c, lambda: ask(c))
    assert found == expected
    assert (count(seen, EMAIL), count(seen, NAMES)) == (3, 1)  # one a person, one for the names
    with api.app.state.store.transaction() as c:
        assert ask(c) == expected
        c.execute("UPDATE humans SET name='Bea' WHERE id='ben'")
        assert C.admin_names(c, admins) == ["Ana", "Bea"]
        c.execute("UPDATE humans SET email='gone@acme.example' WHERE id='ben'")
        assert not C.administrator(c, who["admin"], admins)
        assert C.admin_names(c, admins) == ["Ana"]


def test_open_tool_requests_read_no_ones_name(api, world):
    who, vault, auth = world[0], api.app.state.vault, api.app.state.auth
    asked = []
    for n in range(4):
        tid = tool(api, f"Acme Tool {n}")["id"]
        key(api, tid, f"acme-w40a-synthetic-{n}-0011223344")
        asked.append(post(api, "access-requests", {"resource": tid, "level": "read_write", "for_bot": "ops"})["id"])
    with api.app.state.store.read_transaction() as c:
        for person, expected in (("admin", asked), ("member", [])):
            found, seen = run(c, lambda person=person: AR.open_for(c, who[person], vault, auth))
            assert sorted(r["id"] for r in found) == sorted(expected)
            assert count(seen, NAMES) == 0
            assert count(seen, EMAIL) == 1
