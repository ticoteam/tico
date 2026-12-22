"""The Tools list and the Contacts reads take a fixed number of statements however many bots, tools and contacts there
are, and what they read together is what each would read alone: who sees a tool, a grant or a contact never changes."""

import contextlib
import json

import pytest

from backend import api_tools, bot_tools, website_tools
from backend import bot_settings as BS
from backend.auth import Identity
from backend.entities import store as ES
from backend.entities import visible as V
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import visible as FV
from backend.modules.finance.finance.context import load
from backend.modules.finance.finance.core.attribution import Split
from backend.modules.finance.finance.store import access as SA
from backend.modules.finance.finance.store import ap as SAP
from backend.modules.finance.finance.store import attribution as SATT
from backend.modules.finance.finance.store import contacts as SC
from backend.modules.finance.finance.store import ledger as SL
from backend.store import H, encode
from backend.tests.helpers.api import as_member, get, restrict
from backend.tests.helpers.finance_fixtures import OWNER, account, books, finance_template, store  # noqa: F401 - fixtures

AT = "2026-01-01T00:00:00.000000Z"


def day(n):
    return f"2026-01-01T{n // 60 % 24:02d}:{n % 60:02d}:00.000000Z"


def insert(c, table, **row):
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


def grant(c, key, subject, n, *, by="human:ana", level="read_write", revoked=False):
    insert(
        c,
        "credential_grants",
        id=f"g-{key}-{subject}-{int(revoked)}",
        credential_id=key,
        subject=subject,
        granted_by=by,
        created_at=day(n),
        access_level=level,
        revoked_at=day(n + 1) if revoked else None,
        revoked_by=by if revoked else None,
    )


def credential(c, cid, tool_id, n, **row):
    values = {
        "name": cid,
        "kind": "token",
        "ciphertext": b"x",
        "nonce": b"n",
        "created_at": day(n),
        "updated_at": day(n),
        "updated_by": "human:ana",
        "created_by": "human:ana",
        **row,
    }
    insert(c, "credentials", id=cid, tool_id=tool_id, **values)


def add_bots(c, bots, first=0):
    """Bots of every shape the list reads: on a shared computer, external, archived, private, in a group, with declared
    tools the computer reports and requests still waiting."""
    if not first:
        insert(
            c, "runners", id="r-1", label="Test Mac", owner_id="ana", token_hash="h-1", created_at=AT, platform="test"
        )
    stored = c.execute("SELECT readiness FROM runner_states WHERE runner_id='r-1'").fetchone()
    reported = json.loads(stored[0] or "{}").get("bots", {}) if stored else {}
    for i in range(first, bots):
        bot = f"bot-{i:03d}"
        insert(c, "bots", id=bot, slug=f"slug-{i:03d}", display_name=f"Bot {i}", state="active", created_at=day(i))
        c.execute(
            "INSERT INTO bot_config(bot,team,owner_id,repo) VALUES(?,?,?,?)",
            (bot, "eng" if i % 3 == 0 else None, "cara" if i % 5 == 0 else "ana", f"acme-co/emp-{i}" if i % 2 else ""),
        )
        harness = {"runtime": "hermes"} if i % 7 == 3 else {"runtime": "codex", "model": "gpt-6-luna"}
        BS.write(c, bot, {"name": bot, "team": "eng" if i % 3 == 0 else None, **harness})
        if i % 4 == 1:
            restrict(c, bot, people=["ben"])
        if i % 11 == 10:
            c.execute("UPDATE bots SET state='archived' WHERE id=?", (bot,))
        tools = [
            {"service": f"svc{i % 6}", "env": f"SVC{i % 6}_KEY", "credential": "missing"},
            {"service": "gsuite", "env": "GOOGLE_SA_KEY", "credential": "present", "held": True},
            {"service": "github", "env": "GH_TOKEN", "credential": "missing"},
            {"service": f"set{i % 3}", "env": f"HOST_{i % 3}", "credential": "missing"},
        ]
        if i % 7 == 3:
            insert(
                c,
                "agents",
                bot=bot,
                harness="hermes",
                token_hash="a-" + bot,
                created_at=AT,
                created_by="human:ana",
                profile=f"profile {i}",
            )
            c.execute(
                "INSERT INTO registry_metadata(key,value) VALUES(?,?)", ("agent-tools:" + bot, encode({"tools": tools}))
            )
        else:
            insert(c, "assignments", bot=bot, runner_id="r-1", generation=1, updated_at=AT, updated_by="human:ana")
            reported[bot] = {"ready": True, "repository_present": bool(i % 2), "tools": tools}
        if i % 6 == 2:
            insert(
                c,
                "bot_tool_requests",
                id=f"q-{i}",
                bot=bot,
                kind="add",
                service=f"asked{i % 4}",
                entry=encode({"service": f"asked{i % 4}"}),
                requested_by="human:ana",
                created_at=day(i),
            )
    readiness = {"schema_version": 1, "runtimes": {"codex": {"installed": True, "authenticated": "ready"}}}
    c.execute(
        "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id='r-1'",
        (H.now(), encode({**readiness, "bots": reported})),
    )


def add_tools(c, tools, bots, first=0):
    """API tools: public and private, on the proxy and on computers, with checks, calls and grants that were revoked."""
    now = H.now()
    for i in range(first, tools):
        tool = f"t-{i:03d}"
        insert(
            c,
            "tools",
            id=tool,
            name=f"Tool {i:03d}",
            service=f"tool{i}" if i % 3 else "",
            base_url=f"https://api{i}.acme.example/v1",
            check_path="/me" if i % 2 else "",
            delivery="computer" if i % 3 == 0 else "proxy",
            created_by="human:ana",
            created_at=day(i),
            updated_at=day(i),
            audience=encode({"people": ["ben"], "teams": ["eng"], "bots": []}) if i % 5 == 4 else None,
            everyone_reads=int(i % 4 == 0),
            mcp_url=f"https://mcp{i}.acme.example/" if i % 6 == 5 else "",
        )
        for lv in ("read", "read_write") if i % 2 else ("read_write",):
            key = f"k-{i:03d}-{lv}"
            stored = {} if i % 9 != 8 else {"ciphertext": None, "nonce": None}
            credential(c, key, tool, i, env=f"SVC{i}_KEY", access_level=lv, **stored)
            if i % 7 == 6:
                c.execute("UPDATE credentials SET created_by='human:cara' WHERE id=?", (key,))
            for b in range(0, bots, 3):
                grant(c, key, f"bot:bot-{(b + i) % bots:03d}", b, level="read" if b % 2 else lv, revoked=b % 4 == 1)
            grant(c, key, "human:cara", 3, revoked=i % 3 != 0)
            grant(c, key, "human:ben", 4, by="human:cara", level="read")
            for n in range(12):
                insert(
                    c,
                    "tool_calls",
                    id=f"c-{key}-{n}",
                    tool_id=tool,
                    credential_id=key,
                    actor="human:ana",
                    bot=f"bot-{n % bots:03d}",
                    access_level=lv,
                    method="GET",
                    path="/me",
                    status_code=401 if i % 4 == 1 else 200 if i % 4 == 2 else 500,
                    result="sent",
                    created_at=H.shift(now, seconds=-3600 - n),
                )
            for n in range(3):
                insert(
                    c,
                    "tool_checks",
                    id=f"h-{key}-{n}",
                    tool_id=tool,
                    credential_id=key,
                    ok=int(i % 4 != 1),
                    status_code=401 if i % 4 == 1 else 200,
                    detail="Key rejected" if i % 4 == 1 else "",
                    checked_at=H.shift(now, seconds=-60 * n),
                )
        insert(
            c,
            "tool_settings",
            id=f"set-{i}",
            tool_id=tool,
            name=f"HOST_{i}",
            value="acme.example",
            created_by="human:ana",
            created_at=AT,
            updated_by="human:ana",
            updated_at=AT,
        )


def add_websites(c, sites, bots, first=0):
    """Website tools with shared accounts (granted to a bot, a person, a group, all bots) and a person's own."""
    for i in range(first, sites):
        tool = f"w-{i:03d}"
        insert(
            c,
            "tools",
            id=tool,
            name=f"Site {i:03d}",
            kind="website",
            sites=json.dumps([f"site{i}.acme.example"]),
            created_by="human:ana",
            created_at=day(i),
            updated_at=day(i),
            audience=encode({"people": ["cara"], "teams": [], "bots": []}) if i % 4 == 3 else None,
        )
        for n, holder in enumerate((None, None, "human:cara", "bot:bot-000")):
            key = f"l-{i:03d}-{n}"
            credential(c, key, tool, i + n, kind="login", username=f"user{n}@acme.example", holder=holder)
            if holder:
                continue
            grant(c, key, f"bot:bot-{i % bots:03d}", 1)
            grant(c, key, "human:ben", 2, revoked=i % 2 == 0)
            if n and i % 2:
                grant(c, key, "group:eng", 3)
            if n and i % 3 == 0:
                grant(c, key, "bots", 4)


def add_mailboxes(c, boxes, bots):
    for i in range(boxes):
        insert(
            c,
            "mailboxes",
            id=f"m-{i:03d}",
            address=f"box{i:03d}@acme.example",
            person_id=None if i % 3 else ("ana", "ben", "cara")[i // 3 % 3],
            kind="shared" if i % 3 else "personal",
            status="stopped" if i % 5 == 4 else "active",
            created_by="human:ana",
            created_at=day(i),
            updated_at=day(i),
        )
        for n, (kind, who) in enumerate(
            (("person", "ben"), ("bot", f"bot-{i % bots:03d}"), ("bot", f"bot-{(i + 1) % bots:03d}"))
        ):
            insert(
                c,
                "mailbox_accesses",
                id=f"ma-{i}-{n}",
                mailbox_id=f"m-{i:03d}",
                grantee_type=kind,
                grantee_id=who,
                level="read",
                granted_by="human:ana",
                created_at=day(3 - n),
                updated_at=AT,
            )


def add_connections(c, bots, boxes):
    """The GitHub App, a Workspace key and a personal Google grant, tools named in setup, and what each covers."""
    insert(
        c,
        "github_app",
        id="app",
        app_id=1,
        slug="acme",
        client_id="c",
        org="acme-co",
        administration=1,
        installation_id=7,
        ciphertext=b"x",
        nonce=b"n",
        created_at=AT,
        created_by="human:ana",
    )
    for i in range(0, bots, 4):
        insert(c, "bot_repo_access", bot=f"bot-{i:03d}", full_name=f"acme-co/shared-{i}", access="read")
    insert(
        c,
        "google_connects",
        person_id="cara",
        mailbox="box001@acme.example",
        status="connected",
        created_at=AT,
        updated_at=AT,
        grant_sealed="x",
    )
    named = [{"id": "tool-001", "name": "Tool 001", "row": "other"}, {"id": "zed", "name": "Zed", "row": "other"}]
    c.execute(
        "INSERT INTO registry_metadata(key,value) VALUES('onboarding',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (encode({"tools": {"named": named, "answered": "done"}}),),
    )
    # Cara added these herself and still holds them; a deleted bot left its grant behind.
    c.execute(
        "UPDATE credentials SET member_stored=1, created_by='human:cara', updated_by='human:cara' "
        "WHERE id IN ('k-006-read_write','l-001-0','l-002-1')"
    )
    grant(c, "k-000-read_write", "bot:gone", 9)
    c.execute("UPDATE tools SET auth_template='{}' WHERE id='t-003'")


def workspace(api, bots=12, tools=8, sites=4, boxes=4):
    with api.app.state.store.transaction() as c:
        people = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        people["org_groups"] = {"eng": {"name": "Engineering", "lead": "person:ben"}}
        next(p for p in people["people"] if p["id"] == "ben")["team"] = "eng"
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(people),))
        add_bots(c, bots)
        add_tools(c, tools, bots)
        add_websites(c, sites, bots)
        add_mailboxes(c, boxes, bots)
        add_connections(c, bots, boxes)


# How a vendor of the book is known, by its place in the seed: who paid it, on which account, and what else names it.
CASES = ("web", "sales", "private", "private_and_web", "none", "rule_mate", "rule_team", "alias", "public", "rule_off")


def book_id(c):
    book = SL.book(c)
    assert book is not None
    return book.id


def add_contacts(c, vendors, first=0):
    """Vendors only the book knows (restricted sources), one of each case in turn, with a person at each and the
    organizations and notes everyone or one person sees."""
    book = book_id(c)
    pay, soft = account(c, "6900"), account(c, "6100")
    SA.set_private(c, pay, "totals", ["human:gus"], OWNER, AT)

    def paid(vendor, acct, team, mate, n):
        insert(
            c,
            "fin_rollups",
            book_id=book,
            day=f"2026-0{n % 9 + 1}-10",
            account_id=acct,
            tagset=f"{vendor}-{n}",
            team=team,
            teammate=mate,
            vendor=vendor,
            amount=100,
            line_count=1,
        )

    def rule(vendor, split, enabled=True):
        SATT.put_rule(
            c, rule_id="rule-" + vendor, book_id=book, name=vendor, match_kind="vendor", match_id=vendor,
            splits=[split], enabled=enabled, apply_from=None, by=OWNER, at=AT, exists=False,
        )  # fmt: skip

    for i in range(first, vendors):
        case, vendor = CASES[i % len(CASES)], f"v-{i:04d}"
        SC.create(c, book, {"name": f"Vendor {i:04d}", "kind": "vendor"}, day(i), OWNER, contact_id=vendor)
        if case in ("web", "private_and_web"):
            for n in range(3):
                paid(vendor, soft, "web", "human:eve", n)
        if case in ("private", "private_and_web"):
            paid(vendor, pay, "web", "human:eve", 5)
        if case == "sales":
            paid(vendor, soft, "sales", "human:gus", 1)
        if case == "alias":
            SAP.alias_add(c, book, f"old name {i}", vendor, AT)
            paid(f"old name {i}", soft, "sales", "bot:seller", 1)
        if case == "rule_mate":
            rule(vendor, Split("human:eve", "", 10_000))
        if case == "rule_team":
            rule(vendor, Split("", "sales", 10_000))
        if case == "rule_off":
            rule(vendor, Split("human:eve", "", 10_000), enabled=False)
        if case == "public":
            insert(
                c, "entity_sources", id="s-" + vendor, entity_id=vendor, source_type="sync", source_id="x",
                visibility="company", created_at=AT,
            )  # fmt: skip
        person = f"p-{i:04d}"
        insert(
            c, "entities", id=person, type="person", name=f"Person {i:04d}", name_key=f"person {i:04d}",
            created_by="system", created_at=AT, updated_at=AT,
        )  # fmt: skip
        insert(
            c, "entity_links", id="l-" + person, from_entity_id=person, link_key="works_at", to_entity_id=vendor,
            created_by="system", created_at=AT, updated_at=AT,
        )  # fmt: skip
        if i % 5 == 4:
            insert(
                c, "entity_sources", id="s-" + person, entity_id=person, source_type="note_me",
                source_id="human:cara", visibility="restricted", created_at=AT,
            )  # fmt: skip


@contextlib.contextmanager
def counted(store):
    """A read snapshot and the statements it ran."""
    seen = []
    with store.read_transaction() as c:
        c.set_trace_callback(lambda sql: None if sql.startswith("--") else seen.append(sql))
        try:
            yield c, seen
        finally:
            c.set_trace_callback(None)


def tool_readers(api):
    as_member(api, "ben@acme.example")
    ids = api.app.state.store.settings.test_identities
    return {
        "owner": ids["ana-test"],
        "team lead": ids["ben-test"],
        "member": ids["cara-test"],
        "bot": Identity("bot:bot-000", "bot"),
        "external bot": Identity("bot:bot-003", "bot", agent="hermes"),
    }


def tool_index(api, c, who, access=False):
    st = api.app.state
    return api_tools.index_rows(c, who, st.auth, st.store.settings, st.vault.admins, access=access)


def test_the_tools_list_reads_the_same_together_as_one_row_at_a_time(api, monkeypatch):
    workspace(api)
    store = api.app.state.store
    readers = tool_readers(api)
    alone = {}
    for name, who in readers.items():
        for access in (False, True):
            with store.read() as c:  # no snapshot: nothing is primed, so each row reads its own
                alone[name, access] = tool_index(api, c, who, access)
            with store.read_transaction() as c:
                assert tool_index(api, c, who, access) == alone[name, access], name
    owner = {row["id"]: row for row in alone["owner", True]}
    assert {"api", "website", "mailbox", "declared"} <= {row["kind"] for row in owner.values()}
    # t-002's key was granted to bot-011 and taken back, and is still granted to bot-002.
    named = json.dumps(owner["api:t-002"])
    assert "bot-002" in named and "bot-011" not in named
    # Cara is not in t-004's audience; Ben is.
    assert "api:t-004" not in {row["id"] for row in alone["member", False]}
    assert "api:t-004" in {row["id"] for row in alone["team lead", False]}

    def broken(*_args):
        raise RuntimeError("one bot's stored report cannot be read")

    monkeypatch.setattr(bot_tools, "prime_state", broken)
    with store.read_transaction() as c:  # the list then reads each bot alone, and leaves nothing out
        assert tool_index(api, c, readers["owner"], True) == alone["owner", True]


def test_the_tools_list_takes_as_many_statements_for_more_bots_and_tools(api):
    workspace(api, bots=12, tools=6, sites=4)
    readers = tool_readers(api)
    store = api.app.state.store

    def counts():
        found = {}
        for name, who in readers.items():
            with counted(store) as (c, seen):
                rows = tool_index(api, c, who)
            found[name] = (len(seen), len(rows))
        return found

    before = counts()
    with store.transaction() as c:
        add_bots(c, 36, first=12)
        add_tools(c, 18, 36, first=6)
        add_websites(c, 12, 36, first=4)
    after = counts()
    assert after["owner"][1] > before["owner"][1] + 15
    for name in readers:
        assert after[name][0] <= before[name][0] + 2, (name, before[name], after[name])


def test_what_a_bot_holds_and_its_mailboxes_read_the_same_for_every_bot_at_once(api):
    workspace(api)
    store = api.app.state.store
    with store.read() as c:
        bots = [row["id"] for row in H.bots(c)]
        alone = {bot: (bot_tools._held(c, bot), bot_tools._mailboxes(c, bot)) for bot in bots}
    with store.read_transaction() as c:
        bot_tools.prime_state(c, bots)
        assert {bot: (bot_tools._held(c, bot), bot_tools._mailboxes(c, bot)) for bot in bots} == alone
    assert len({held for (held, _names), _boxes in alone.values()}) > 3
    assert any(names for (_held, names), _boxes in alone.values()) and any(boxes for _held, boxes in alone.values())


def test_a_website_row_reads_the_accounts_the_tool_page_shows(api):
    """The row's slim account view against the page's, which also works out what the reader may change."""
    workspace(api)
    st = api.app.state
    shown = 0
    for name, who in tool_readers(api).items():
        with st.store.read_transaction() as c:
            admin = website_tools._admin(c, who, st.vault.admins)

            def holds(holder, c=c, who=who):
                return website_tools._manages(c, who, holder, st.auth)

            for tool in c.execute("SELECT * FROM tools WHERE kind='website' ORDER BY id").fetchall():
                if not api_tools.visible(c, who, tool, list(st.vault.admins), st.auth):
                    continue
                page = website_tools._accounts_view(c, who, tool, st.vault.admins, st.auth)
                row = website_tools._index_accounts(c, who, tool, admin, holds)
                want = [(a.get("all_bots", False), a.get("access", [])) for a in page]
                assert [(a["all_bots"], a["access"]) for a in row] == want, name
                assert website_tools.status(row, None) == website_tools.status(page, None), name
                shown += len(row)
    assert shown > 20


# Which of the book's vendors each reader sees, by case. Everyone sees one a company-wide source knows too.
SEES = {
    "human:ana": set(CASES),  # Finance's owner
    "system": set(CASES),
    "human:ben": {"web", "private_and_web", "rule_mate", "public"},  # leads Engineering, which Web is under
    "human:cara": {"web", "private_and_web", "rule_mate", "public"},  # leads Web
    "human:eve": {"web", "private_and_web", "rule_mate", "public"},  # it is Eve's spend, or a rule names her
    "human:dan": {"sales", "alias", "rule_team", "public"},  # leads Sales
    "human:gus": {"sales", "public"},
    "bot:seller": {"alias", "public"},
    "bot:coder": {"public"},
    "human:nobody": {"public"},
}


def vendor_cases(ids):
    return {CASES[int(i[2:]) % len(CASES)] for i in ids if i.startswith("v-")}


def test_each_reader_finds_the_vendors_finance_names_to_them(books):  # noqa: F811 - the fixture
    with books.transaction() as c:
        add_contacts(c, 30)
    for who, cases in SEES.items():
        with books.read_transaction() as c:
            page = ES.find(c, who, "organization", limit=100, detail=True)
            ids = [row["id"] for row in page["rows"]]
            everything = [row[0] for row in c.execute("SELECT id FROM entities")]
            assert vendor_cases(ids) == cases and len(ids) == page["count"] == 3 * len(cases), who
            assert ES.visible_ids(c, who, everything) >= set(ids), who
            assert {row["type"]: row["count"] for row in ES.type_counts(c, who)}["organization"] == len(ids), who
            # A public vendor names the book among its sources only to a reader the book names it to.
            public = next(row for row in page["rows"] if row["id"] == "v-0008")
            assert ("finance_book" in public["sources"]) == (who in ("human:ana", "system")), who
            # Two readers at once (a page app): what both see.
            both = ES.find(c, who, "organization", limit=100, also="human:gus")
            assert vendor_cases(row["id"] for row in both["rows"]) == cases & SEES["human:gus"], who
            # Each entity asked about alone answers the same.
            assert {i for i in everything if ES.visible_entity(c, who, i)} == ES.visible_ids(c, who, everything), who


def test_full_detail_follows_the_grant_and_ends_with_it(books):  # noqa: F811 - the fixture
    with books.transaction() as c:
        add_contacts(c, 20)
        granted = FA.act(c, OWNER, "view_grant", {"subject": "human:gus", "what": "everything"}, "give-gus", at=AT)
        assert granted.status == "committed", granted
        # A write moves the snapshot on: the reader built before it is not the one asked for after it.
        assert vendor_cases(r["id"] for r in ES.find(c, "human:gus", "organization")["rows"]) == set(CASES)
        c.execute("UPDATE fin_view_grants SET status='revoked', revoked_at=?", (AT,))
        assert vendor_cases(r["id"] for r in ES.find(c, "human:gus", "organization")["rows"]) == SEES["human:gus"]


def test_a_sensitive_value_shows_to_finances_owner_only_after_any_other_read(books):  # noqa: F811 - the fixture
    """A find's reader claims no sensitive attribute; a card in the same snapshot must still ask for its own."""
    with books.transaction() as c:
        add_contacts(c, 10)
        ES.add_attribute(c, OWNER, "organization", "tax_id", "Tax ID", "text", "The tax identifier.", sensitive=True)
        ES.upsert(c, OWNER, "organization", match={"id": "v-0008"}, values={"tax_id": "12-3456789"})
    for who in ("human:ana", "human:ben", "system"):
        with books.read_transaction() as c:
            assert not V.reader(c, who, need_sensitive=False).sensitive or who == "system"
            assert ES.find(c, who, "organization")["count"]
            sensitive = who != "human:ben"
            card = ES.card(c, who, "v-0008")
            assert card is not None and ("tax_id" in card["values"]) == sensitive, who
            assert ("tax_id" in ES.values_for(c, who, ["v-0008"]).get("v-0008", {})) == sensitive, who
            assert (ES.history(c, who, "v-0008", "tax_id") is not None) == sensitive, who


def test_finding_contacts_takes_as_many_statements_for_more_of_them(books):  # noqa: F811 - the fixture
    with books.transaction() as c:
        add_contacts(c, 20)

    def counts():
        found = {}
        for who in SEES:
            with counted(books) as (c, seen):
                ES.find(c, who, "organization", limit=100, detail=True)
            found[who] = len(seen)
        return found

    counts()  # the first read of the roster fills a cache the process keeps (row_clock.py)
    before = counts()
    with books.transaction() as c:
        add_contacts(c, 120, first=20)
    assert counts() == before


def test_a_find_reads_finance_only_while_it_hides_a_contact(books, monkeypatch):  # noqa: F811 - the fixture
    asked = []
    real = V._finance
    monkeypatch.setattr(V, "_finance", lambda c, actor: asked.append(actor) or real(c, actor))
    with books.transaction() as c:
        ES.upsert(c, OWNER, "organization", match={"domain": "bright.example"}, name="Bright Homes")
    asked.clear()
    with books.read_transaction() as c:
        assert ES.find(c, "human:gus", "organization")["count"] == 1 and asked == []
    with books.transaction() as c:
        add_contacts(c, 1)
    with books.read_transaction() as c:
        assert ES.find(c, "human:gus", "organization")["count"] == 1 and asked == ["human:gus"]


def test_vendor_keys_and_slices_read_together_match_the_store_layers_own(books):  # noqa: F811 - the fixture
    with books.transaction() as c:
        add_contacts(c, 20)
        book = book_id(c)
        # A vendor merged into another: its own id is an alias of the one it went into.
        SAP.alias_add(c, book, SAP.name_key("v-0001"), "v-0000", AT)
    with books.read() as c:
        ctx = load(c, AT)
        asked = [f"v-{i:04d}" for i in range(20)] + ["Old Name 7", "A Plain Name, Inc.", "v-0000", ""]
        keys = FV._keys_of(ctx, asked)
        assert keys == {i: SAP.vendor_keys(c, book, i) for i in asked}
        assert keys["v-0001"][0] == "v-0000" and "old name 7" in keys["v-0007"]
        slices = FV._slices_of(ctx, [k for found in keys.values() for k in found])
        for found in keys.values():
            assert sorted({s for k in found for s in slices.get(k, [])}) == sorted(SL.vendor_slices(c, book, found))


@pytest.mark.parametrize("path", ["find/organization?detail=true", "counts", "card?ref=v-0008"])
def test_a_contacts_request_reads_one_snapshot_of_the_same_size_for_more_vendors(api, monkeypatch, path):
    store = api.app.state.store
    with store.transaction() as c:
        FA.setup(c, OWNER, AT)
        add_contacts(c, 20)
    snapshots = []
    real = store.read_transaction

    @contextlib.contextmanager
    def traced():
        with real() as c:
            seen = []
            snapshots.append(seen)
            c.set_trace_callback(lambda sql: None if sql.startswith("--") else seen.append(sql))
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    monkeypatch.setattr(store, "read_transaction", traced)

    def asked(token):
        snapshots.clear()
        body = get(api, "entities/" + path, token=token)
        return max(len(seen) for seen in snapshots), body

    asked("ana-test")  # the first read of the roster fills a cache the process keeps (row_clock.py)
    before = {token: asked(token)[0] for token in ("ana-test", "cara-test")}
    monkeypatch.setattr(store, "read_transaction", real)
    with store.transaction() as c:
        add_contacts(c, 80, first=20)
    monkeypatch.setattr(store, "read_transaction", traced)
    assert {token: asked(token)[0] for token in before} == before
    assert before["cara-test"] > 5
