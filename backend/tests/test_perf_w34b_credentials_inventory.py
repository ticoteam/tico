"""GET /api/v2/credentials reads who holds each credential and its newest use once for the whole list. What it answers
an administrator, a member and a bot is what the rules answer asked one credential and one grant at a time."""

import re

import pytest

from backend import credentials as C
from backend import tool_access as TA
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.helpers.api import get, setup_attempt, unrelated_task_managers
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
AT = "2026-12-01T10:00:00Z"
NEVER = {"last_used_at": None, "last_used_by": ""}


def tool(c, tid, audience=None):
    c.execute(
        "INSERT INTO tools(id,name,created_by,created_at,updated_at,audience,everyone_reads) VALUES(?,?,?,?,?,?,0)",
        (tid, tid, ANA.actor, AT, AT, audience),
    )


def credential(c, cid, by=ANA.actor, tool_id=None, member_stored=0, kind="api_key"):
    c.execute(
        "INSERT INTO credentials(id,name,kind,env,ciphertext,created_at,updated_at,updated_by,created_by,"
        "member_stored,tool_id) VALUES(?,?,?,?,x'00',?,?,?,?,?,?)",
        (cid, cid.title(), kind, cid.upper() + "_KEY", AT, AT, by, by, member_stored, tool_id),
    )


def grant(c, cid, *subjects, by=ANA.actor, revoked=None):
    for subject in subjects:
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,revoked_at) "
            "VALUES(?,?,?,?,?,?)",
            (H.new_id(), cid, subject, by, AT, revoked),
        )


def use(c, cid, actor, bot, at):
    c.execute("INSERT INTO credential_uses(credential_id,actor,bot,used_at) VALUES(?,?,?,?)", (cid, actor, bot, at))


def few_credentials(c):
    """A company key Cara holds and one she stored, beside the key of a tool only Ana sees."""
    unrelated_task_managers(c)
    c.execute("UPDATE bot_config SET owner_id=CASE bot WHEN 'cpo' THEN 'cara' ELSE 'ana' END")
    tool(c, "crm")
    tool(c, "payroll", encode({"everyone": False, "people": ["ana"], "teams": [], "bots": []}))
    credential(c, "crm", tool_id="crm")
    grant(c, "crm", CARA.actor)
    use(c, "crm", "bot:ops", "ops", "2026-12-02T10:00:00Z")
    credential(c, "payroll", tool_id="payroll")
    grant(c, "payroll", "bot:cpo")
    use(c, "payroll", "bot:gone", "gone", AT)
    credential(c, "own", CARA.actor, member_stored=1)
    grant(c, "own", "bot:cpo", by=CARA.actor)


def more_credentials(c):
    grant(c, "crm", "bot:ops", "bot:cpo", "computer:mac")
    grant(c, "crm", "bot:finance", "bot:ops", by=CARA.actor, revoked=AT)
    use(c, "crm", "runner:mac", "", "2026-12-01T10:00:00Z")
    use(c, "crm", "bot:cpo", "cpo", "2026-12-03T10:00:00Z")
    grant(c, "own", "bot:ops")
    use(c, "own", "runner:mac", "", "2026-12-04T10:00:00Z")
    credential(c, "gave")
    grant(c, "gave", CARA.actor, "bot:ops")
    grant(c, "gave", "bot:cpo", by=CARA.actor)
    for bot in ("ops", "finance"):  # at one instant
        use(c, "gave", "bot:" + bot, bot, AT)
    credential(c, "added", CARA.actor)
    grant(c, "added", "bot:ops")
    credential(c, "lapsed")
    grant(c, "lapsed", CARA.actor, "bot:ops", revoked=AT)
    credential(c, "minted", "bot:ops")
    credential(c, "website", kind="login")
    credential(c, "internal", kind="service")
    H.rename_bot(c, "cpo", "product")


def seed(api, *parts):
    with api.app.state.store.transaction() as c:
        for part in parts:
            part(c)


def one_by_one(api, who):
    """A person's list from the rules for one credential and one grant."""
    vault, rows = api.app.state.vault, []
    with api.app.state.store.read_transaction() as c:
        admin, own = C.administrator(c, who, vault.admins), C.owned(c, who)
        for row in c.execute("SELECT * FROM credentials ORDER BY lower(name),id").fetchall():
            cid = row["id"]
            if row["kind"] in ("login", "service") or C.key_hidden(c, who, cid, vault.admins):
                continue
            reveal, mine = C.permitted(c, who, cid, vault.admins), cid in own
            remove = admin or C.adder_may_remove(c, who, row, vault.admins, vault.auth)
            if not (reveal or mine):
                if remove:
                    rows.append(
                        {k: row[k] for k in ("id", "name", "kind", "env", "tool_id")}
                        | {"stored": True, "added_by": row["created_by"], "can_reveal": False}
                        | {"can_remove": True, "remove_only": True, "grants": []}
                    )
                continue
            grants = [
                dict(g)
                | {
                    "can_revoke": admin
                    or TA.may_change_access(
                        c, who, TA.key(cid, g), action=TA.REVOKE, admins=vault.admins, auth=vault.auth
                    )
                }
                for g in c.execute(
                    "SELECT id,subject,granted_by,created_at FROM credential_grants WHERE credential_id=? "
                    "ORDER BY subject,id",
                    (cid,),
                ).fetchall()
                if (C.effective_grant(c, cid, g["subject"]) or {"id": ""})["id"] == g["id"]
                and (admin or mine or who.actor in (g["subject"], g["granted_by"]))
            ]
            rows.append(
                vault.brief(row)
                | {"can_reveal": reveal, "can_remove": remove, "tool_id": row["tool_id"], "grants": grants}
                | C.last_used(c, cid)
            )
    return rows


def shares(rows):
    return {r["id"]: {g["subject"]: g["can_revoke"] for g in r["grants"]} for r in rows}


def last_use(row):
    return {k: row[k] for k in NEVER}


@pytest.mark.parametrize("who,token", [(ANA, "ana-test"), (BEN, "ben-test"), (CARA, "cara-test")])
def test_a_person_is_answered_as_by_the_rule_for_each_credential(api, who, token):
    setup(api)
    seed(api, few_credentials, more_credentials)
    rows = get(api, "credentials", token)["credentials"]
    assert rows == one_by_one(api, who)
    found = {r["id"]: r for r in rows}
    if who is CARA:
        assert shares(rows) == {
            "added": {},
            "crm": {"human:cara": False},
            "gave": {"bot:cpo": True, "human:cara": False},
            "own": {"bot:cpo": True, "bot:ops": False},
        }
        assert found["added"]["remove_only"] and "last_used_at" not in found["added"]
        assert {i for i, r in found.items() if r["can_reveal"]} == {"crm", "gave"}
    else:  # the payroll tool lists Ana alone: an administrator it leaves out does not know of its key
        assert set(found) == {"added", "crm", "gave", "lapsed", "minted", "own"} | (
            {"payroll"} if who is ANA else set()
        )
        assert all(r["can_reveal"] and r["can_remove"] for r in rows)
        assert shares(rows)["crm"] == dict.fromkeys(("bot:cpo", "bot:ops", "computer:mac", "human:cara"), True)
        assert found["lapsed"]["grants"] == [] and last_use(found["lapsed"]) == NEVER
    # The bot's name now, not its id; no name for a computer's own use; the id of a bot that is gone.
    assert last_use(found["crm"]) == {"last_used_at": "2026-12-03T10:00:00Z", "last_used_by": "product"}
    assert last_use(found["own"]) == {"last_used_at": "2026-12-04T10:00:00Z", "last_used_by": ""}
    if who is ANA:
        assert last_use(found["payroll"]) == {"last_used_at": AT, "last_used_by": "gone"}


def test_a_bot_sees_what_it_holds_or_added_and_no_grant(api):
    setup(api)
    _, _, attempt = setup_attempt(api)
    assert get(api, "credentials", attempt["token"])["credentials"] == []
    seed(api, few_credentials, more_credentials)
    rows = get(api, "credentials", attempt["token"])["credentials"]
    assert [(r["id"], r["can_remove"]) for r in rows] == [
        ("added", False),
        ("crm", False),
        ("gave", False),
        ("minted", True),
        ("own", False),
    ]
    assert all(r["grants"] == [] and not r["can_reveal"] and "preview" not in r for r in rows)


def test_a_person_with_nothing_to_open_is_refused_unless_they_may_remove_a_key(api):
    setup(api)
    assert get(api, "credentials")["credentials"] == []
    assert get(api, "credentials", "cara-test", expected=403)["error"]["code"] == "forbidden"
    seed(api, lambda c: credential(c, "company"), lambda c: grant(c, "company", "bot:ops"))
    assert get(api, "credentials", "cara-test", expected=403)["error"]["code"] == "forbidden"
    seed(api, lambda c: credential(c, "added", CARA.actor))
    rows = get(api, "credentials", "cara-test")["credentials"]
    assert [(r["id"], r["remove_only"]) for r in rows] == [("added", True)]


def test_more_credentials_and_grants_take_no_more_reads(api):
    setup(api)
    seed(api, few_credentials)

    def reads(token, *tables):
        get(api, "credentials", token)  # what the process shares between requests is read
        rows, seen = traced(api, lambda: get(api, "credentials", token)["credentials"])
        return len(rows), {t: sum(bool(re.search(rf"\bFROM {t}\b", s)) for s in seen) for t in tables}

    tables = ("credential_uses", "credential_grants", "bots")
    everything = (*tables, "credentials", "tools", "humans")
    ana, cara = reads("ana-test", *everything), reads("cara-test", *tables)
    assert (ana[0], cara[0]) == (3, 2)
    assert ana[1]["credential_uses"] == cara[1]["credential_uses"] == 1
    assert ana[1]["credential_grants"] == 2  # what the caller holds, and every listed credential's
    seed(api, more_credentials)
    assert reads("ana-test", *everything) == (7, ana[1])
    assert reads("cara-test", *tables) == (4, cara[1])
