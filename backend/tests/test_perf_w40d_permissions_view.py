"""Wave 40D: a permissions page reads its credentials, website logins, grants and bot repositories together, not once
per credential, repository or person. Who sees what stays as it is, and a caller learns no more from a list than from
asking about one resource alone."""

import json
import re

import pytest

from backend import bot_settings as BS
from backend import permissions_view as PV
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.teammate_access import NOBODY, acme  # noqa: F401 - the fixture these tests ask for
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - applies to every test here

AT = "2026-12-01T10:00:00.000Z"
ANA = Identity("human:ana", "owner", "ana@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
DEE = Identity("human:dee", "human", "dee@acme.example", via_proxy=True, direct_human=True)  # Cara reports to Dee
ANALYST = Identity("bot:analyst", "bot")
ONLY_ANA = json.dumps({"everyone": False, "people": ["ana"], "teams": [], "bots": []})
PRIVATE = json.dumps({"see": NOBODY, "read": NOBODY, "write": NOBODY})


@pytest.fixture
def acme_api(acme):  # noqa: F811 - the imported fixture
    client, _tokens = acme
    settings = client.app.state.store.settings
    settings.credential_admins_follow_owner = False
    settings.credential_admins = ("ana@acme.example", "ben@acme.example")
    settings.github_owner = "acme"
    return client


def ask(api, view, who, *args):
    """What `view` answers `who`, and the statements it ran."""
    store, auth, seen = api.app.state.store, api.app.state.auth, []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        try:
            return view(c, auth, store.settings, who, *args), seen
        finally:
            c.set_trace_callback(None)


def counts(seen, *tables):
    return {table: len([s for s in seen if re.search(rf"\b(FROM|JOIN) {table}\b", s)]) for table in tables}


def tool(c, tid, kind="api", audience=None):
    c.execute(
        "INSERT INTO tools(id,name,kind,audience,created_by,created_at,updated_at) VALUES(?,?,?,?,'human:ana',?,?)",
        (tid, tid, kind, audience, AT, AT),
    )


def credential(c, cid, *grantees, kind="api_key", tool_id=None, holder=None, by="human:ana", member_stored=0):
    c.execute(
        "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by,member_stored,tool_id,holder) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (cid, cid, kind, AT, AT, by, by, member_stored, tool_id, holder),
    )
    for subject in grantees:
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) VALUES(?,?,?,'human:ana',?)",
            (H.new_id(), cid, subject, AT),
        )


def bot(c, slug, repo="", access=None, state="active"):
    c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,?)", (slug, slug, slug, state))
    c.execute(
        "INSERT INTO bot_config(bot,owner_id,bot_owners,access,repo) VALUES(?,'ana','[\"ana\"]',?,?)",
        (slug, access, repo),
    )


def repository(c, name):
    c.execute("INSERT INTO repositories(id,full_name,enabled,bot_repo) VALUES(?,?,1,1)", (name, name))


def seen_alone(api, who, kind, ident):
    try:
        ask(api, PV._load_resource_for_caller, who, kind, ident)
    except Problem as exc:
        assert (exc.status, exc.detail) == (404, "Not found")
        return False
    return True


def test_more_credentials_and_repositories_read_no_more_statements(acme_api):
    """Dee manages Cara and administers nothing: of what Cara holds she sees only what she could open herself."""
    with acme_api.app.state.store.transaction() as c:
        for n in range(6):
            bot(c, f"bot{n}", f"Acme/R{n}", PRIVATE if n % 2 else None)
        bot(c, "gone-open", "acme/gone-open", state="archived")
        bot(c, "gone-private", "acme/gone-private", PRIVATE, state="archived")
        # Two bots share a repository: the first one decides.
        bot(c, "open-first", "acme/open-first")
        bot(c, "private-second", "acme/open-first", PRIVATE)
        bot(c, "private-first", "acme/private-first", PRIVATE)
        bot(c, "open-second", "acme/private-first")
        for name in ("gone-open", "gone-private", "open-first", "private-first"):
            repository(c, f"acme/{name}")
        c.execute("UPDATE bot_config SET repo='acme/analyst' WHERE bot='analyst'")
        BS.write(c, "analyst", {**json.loads(BS.one(c, "analyst")[0] or "{}"), "repo_access_mode": "chosen"})

    def fill(numbers):
        with acme_api.app.state.store.transaction() as c:
            for n in numbers:
                credential(c, f"key{n}", "human:cara", *(["human:dee"] if n % 2 else []))
                credential(c, f"stored{n}", "human:cara", by="human:dee", member_stored=1)
                tool(c, f"private{n}", audience=ONLY_ANA)
                credential(c, f"hidden{n}", "human:cara", tool_id=f"private{n}")
                tool(c, f"site{n}", kind="website")
                credential(c, f"login{n}", "human:cara" if n % 2 else "group:legal", kind="login", tool_id=f"site{n}")
                credential(c, f"other{n}", "human:eve", kind="login", tool_id=f"site{n}")
                repository(c, f"acme/r{n}")
                c.execute(
                    "INSERT INTO bot_repo_access(bot,full_name,access) VALUES('analyst',?,'read')", (f"acme/r{n}",)
                )

    ran = []
    for numbers in (range(2), range(2, 6)):
        fill(numbers)
        ns = range(numbers.stop)
        odd = [n for n in ns if n % 2]
        hers = {f"{name}{n}" for n in ns for name in ("key", "stored", "hidden")} | {f"login{n}" for n in odd}
        sites = {(f"site{n}", "read_write", "Direct grant" if n % 2 else "Group grant") for n in ns}
        privates = {(f"private{n}", "read_write", "Direct grant") for n in ns}
        shown = {"acme/gone-open", "acme/open-first"} | {f"acme/r{n}" for n in ns if not n % 2}
        every = {"acme/gone-open", "acme/gone-private", "acme/open-first", "acme/private-first"}
        every |= {f"acme/r{n}" for n in ns}
        expected = {
            ANA: (hers, sites | privates, every),
            CARA: (hers, sites | privates, shown),
            DEE: ({f"key{n}" for n in odd} | {f"stored{n}" for n in ns}, sites, shown),
        }
        for who, (credentials, tools, repos) in expected.items():
            ask(acme_api, PV._subject_view, who, "human:cara")  # what requests share is warm
            found, seen = ask(acme_api, PV._subject_view, who, "human:cara")
            assert [k["id"] for k in found["credentials"]] == sorted(credentials)
            assert {(k["level"], k["source"]) for k in found["credentials"]} == {("read_write", "Direct grant")}
            assert {(t["id"], t["level"], t["source"]) for t in found["tools"]} == tools
            assert [r["full_name"] for r in found["repos"]] == sorted(repos)
            ran.append((who.actor, counts(seen, "credentials", "credential_grants", "tools", "bot_config")))
        # The list hides exactly what asking for one resource answers 404 to.
        assert {k for k in hers if seen_alone(acme_api, DEE, "credential", k)} == expected[DEE][0]
        assert {r for r in every if seen_alone(acme_api, DEE, "repo", r)} == shown

        ask(acme_api, PV._subject_view, ANALYST, "me")
        found, seen = ask(acme_api, PV._subject_view, ANALYST, "me")
        assert [r["full_name"] for r in found["repos"]] == ["acme/analyst", *(f"acme/r{n}" for n in ns if not n % 2)]
        ran.append((ANALYST.actor, counts(seen, "bot_config", "bot_repo_access", "repositories")))
    assert ran[:4] == ran[4:]


def test_an_agent_acting_for_an_administrator_opens_no_credential_as_one(acme_api):
    with acme_api.app.state.store.transaction() as c:
        credential(c, "key", "human:cara")
    lent = Identity("human:ana", "owner", "ana@acme.example", via="assistant", task_actor="bot:analyst", agent="hermes")
    assert seen_alone(acme_api, ANA, "credential", "key")
    assert not seen_alone(acme_api, lent, "credential", "key")


def test_a_key_stays_hidden_when_the_tools_cannot_be_listed(acme_api):
    """A file from before one of the columns the list reads: no tools, and still no key of one the caller may not see."""
    with acme_api.app.state.store.transaction() as c:
        tool(c, "private", audience=ONLY_ANA)
        credential(c, "hidden", "human:cara", tool_id="private")
        credential(c, "open", "human:cara", "human:dee")
        c.execute("ALTER TABLE tools DROP COLUMN central_only")
    for who, credentials in ((ANA, ["hidden", "open"]), (DEE, ["open"])):
        found, _ = ask(acme_api, PV._subject_view, who, "human:cara")
        assert found["tools"] == []
        assert [k["id"] for k in found["credentials"]] == credentials


# The first two are the small company. Fay and Counsel are in Contracts, a group inside Legal, which Cara is in.
BOTS = ("counsel", "analyst")
ACTORS = ["cara", "counsel", "dee", "ana", "ben", "eve", "fay", "analyst"]
CANDIDATES = [("bot:" + a, "bot", a) if a in BOTS else ("human:" + a, "person", a) for a in ACTORS]
NO, READ, FULL = (False, False, False), (True, True, False), (True, True, True)
IN_LEGAL = {name: (READ, "Group grant") for name in ("cara", "fay", "counsel")}


@pytest.mark.parametrize(
    "kind,ident,audience,expected",
    [
        (
            "tool",
            "site",
            ONLY_ANA,
            {"dee": (READ, "Direct grant"), "ana": (FULL, "Tool admin"), "eve": (READ, "Account holder"), **IN_LEGAL},
        ),
        (
            "tool",
            "site",
            None,
            {
                "dee": (READ, "Direct grant"),
                "ana": (FULL, "Tool admin"),
                "ben": (FULL, "Tool admin"),
                "eve": (READ, "Account holder"),
                "analyst": (NO, "Visible"),
                **IN_LEGAL,
            },
        ),
        # A login of a tool Ben and the Analyst may not see: being an administrator does not show it to Ben.
        (
            "credential",
            "shared",
            ONLY_ANA,
            {"dee": (READ, "Direct grant"), "ana": (FULL, "Credential admin"), **IN_LEGAL},
        ),
        (
            "credential",
            "loose",
            None,
            {
                "dee": (FULL, "Credential creator"),
                "ana": (FULL, "Credential admin"),
                "ben": (FULL, "Credential admin"),
                "analyst": (READ, "Direct grant"),
            },
        ),
    ],
)
def test_more_people_read_no_more_statements(acme_api, monkeypatch, kind, ident, audience, expected):
    with acme_api.app.state.store.transaction() as c:
        tool(c, "site", kind="website", audience=audience)
        credential(c, "own", kind="login", tool_id="site", holder="human:eve")
        credential(c, "shared", "human:dee", "group:legal", kind="login", tool_id="site")
        credential(c, "unshared", kind="login", tool_id="site")
        credential(c, "loose", "bot:analyst", by="human:dee", member_stored=1)
    ran = []
    for size in (2, 8):
        monkeypatch.setattr(PV, "_visible_candidate_actors", lambda *_, size=size: CANDIDATES[:size])
        ask(acme_api, PV._resource_view, ANA, kind, ident)  # what requests share is warm
        found, seen = ask(acme_api, PV._resource_view, ANA, kind, ident)
        got = {e["name"]: ((e["read"], e["write"], e["manage"]), e["source"]) for e in found["entries"]}
        assert got == {name: expected[name] for name in ACTORS[:size] if name in expected}
        read = counts(seen, "credentials", "credential_grants")
        if kind == "credential":
            read["administrators"] = len([s for s in seen if "SELECT email FROM humans" in s])
        ran.append(read)
    assert ran[0] == ran[1]
