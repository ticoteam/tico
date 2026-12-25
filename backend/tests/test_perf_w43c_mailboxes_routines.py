"""GET /api/v2/mail/mailboxes reads its tables once however many mailboxes it lists, with the answer it gave when each
mailbox was read alone, and routines.message_bot_mailboxes reads bots and bot_config through the shared roster."""

import pytest

from backend import bot_settings as BS
from backend import google_workspace, read_cache, routines, row_clock
from backend.modules.channels.mail import mail, mailbox_access
from backend.store import H, encode
from backend.tests.helpers.api import get, restrict
from backend.tests.helpers.company import bot
from backend.tests.helpers.google_workspace import personal
from backend.views import roster

AT = "2026-12-01T10:00:00Z"
CARA = "cara@acme.example"
BOXES = [f"box{i}@{'other' if i == 3 else 'acme'}.example" for i in range(8)]
# The bot whose instructions are kept, by mailbox; None is a mailbox with no person or bot. The first two mailboxes reach
# every read the route makes: an agent with instructions, a personal connect and an archived agent.
AGENTS = {0: "ib0", 1: "ib1", 2: "ib2", 4: "bot:ib4", 5: "ib5", 6: "ib6", 7: "ib7"}
STATES = {1: "archived", 5: None}
BY_EMAIL = (
    4,
    5,
)  # matched to their person by email: a `bot:` name finds no declaration, a bot with no state is skipped


def write_roster(c, people):
    c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode({"people": people}),))


def add_bot(c, slug, declares="", state="active"):
    c.execute("INSERT INTO bots(id,slug,state,created_at) VALUES(?,?,?,?)", (slug, slug, state, AT))
    c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (slug,))
    BS.write(c, slug, {"tools": [{"service": "gmail", "identity": declares}]} if declares else {})


@pytest.fixture
def company(api):
    """The default company with a Workspace key, eight people with an inbox bot each and no shared mailbox yet."""
    people = [{"id": p, "name": p.title(), "email": p + "@acme.example"} for p in ("ana", "ben", "cara")]
    with api.app.state.store.transaction() as c:
        for i, name in AGENTS.items():
            slug = H.actor_id(name)
            add_bot(c, slug, declares=BOXES[i], state=STATES.get(i, "active"))
            c.execute(
                "INSERT INTO mail_agent_instructions(bot,content,runner_id,updated_at) VALUES(?,?,'rn',?)",
                (slug, "" if i == 6 else "Sort it.", AT),
            )
            email = BOXES[i] if i in BY_EMAIL else f"p{i}@acme.example"
            people.append({"id": f"p{i}", "name": f"P{i}", "email": email, "inbox_bot": name})
        restrict(c, "ib2", people=["ana"])
        write_roster(c, people)
        c.execute(
            "INSERT INTO google_workspaces(id,domain,client_email,client_id,key_id,key_sealed,status,connected_at,"
            "created_by,created_at,updated_at) VALUES('w','acme.example','sa','1','k','x','connected',?,'ana',?,?)",
            (AT, AT, AT),
        )
    personal(api, "p0", BOXES[0].title())
    personal(api, "p7", BOXES[7], grant=None)
    return api


def add_boxes(api, numbers):
    with api.app.state.store.transaction() as c:
        for i in numbers:
            row = mailbox_access.ensure_mailbox(c, BOXES[i], kind="shared", created_by="human:ana")
            for kind, ident in (("person", "cara"), ("bot", "ops")):
                mailbox_access.give(c, row, kind, ident, "read" if i % 2 else "read_write", "human:ana")
            c.execute(
                "UPDATE mailboxes SET checked_at=?,check_error=? WHERE address=?",
                (AT, "refused" if i % 2 else None, BOXES[i]),
            )


def view_alone(c, address, people, who, auth):
    """The route's answer for one mailbox, each part read by its own statement."""
    row = c.execute("SELECT person_id,checked_at,check_error FROM mailboxes WHERE address=?", (address,)).fetchone()
    person = routines.person_for_mailbox(address, mailbox_access.person_mailboxes(c, people), people)
    slug = (person or {}).get("inbox_bot") or ""
    bot_row = H.bot(c, slug) if slug and who.role != "bot" else None
    slug = slug if bot_row and bot_row["state"] != "archived" and auth.bot_access(c, who, slug)["read"] else ""
    kept = c.execute(
        "SELECT updated_at,length(content) AS size FROM mail_agent_instructions WHERE bot=?", (slug,)
    ).fetchone()
    return {
        "address": address,
        "person_id": (person or {}).get("id") or (row["person_id"] if row else None),
        "name": (person or {}).get("name") or "",
        "synced_at": row["checked_at"] if row else None,
        "message_count": 0,
        "oldest_epoch": None,
        "newest_epoch": None,
        "error": row["check_error"] if row else None,
        "agent_bot": slug or None,
        "agent_instructions": bool(kept and kept["size"]),
        "agent_updated": kept["updated_at"] if kept and kept["size"] else None,
        "level": mailbox_access.level(c, who, address),
        "may": mailbox_access.may(c, who, address),
        "connection": mail.CONNECTIONS.get(google_workspace.authority(c, address), "none"),
    }


def traced(c, fn):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return fn(), seen
    finally:
        c.set_trace_callback(None)


def route_statements(api, token, monkeypatch):
    """(mailboxes listed, the SELECTs the route's snapshot ran), once what requests share is warm."""
    store, seen = api.app.state.store, []
    get(api, "mail/mailboxes", token)
    real = store.read_transaction

    class Traced:
        def __enter__(self):
            self.cm = real()
            self.c = self.cm.__enter__()
            self.c.set_trace_callback(seen.append)
            return self.c

        def __exit__(self, *exc):
            self.c.set_trace_callback(None)
            return self.cm.__exit__(*exc)

    with monkeypatch.context() as patch:
        patch.setattr(store, "read_transaction", Traced)
        listed = get(api, "mail/mailboxes", token)["mailboxes"]
    return len(listed), [s for s in seen if s.lstrip().upper().startswith("SELECT")]


def test_the_mailbox_list_runs_as_many_statements_for_eight_mailboxes_as_for_two(company, monkeypatch):
    tokens = {"owner": "ana-test", "admin": "ben-test", "member": "cara-test", "bot": bot(company, "ops")}
    add_boxes(company, range(2))
    few = {name: route_statements(company, token, monkeypatch) for name, token in tokens.items()}
    add_boxes(company, range(2, 8))
    many = {name: route_statements(company, token, monkeypatch) for name, token in tokens.items()}
    # A person's own mailbox is listed too.
    assert {name: found[0] for name, found in few.items()} == {"owner": 3, "admin": 3, "member": 3, "bot": 2}
    assert {name: found[0] for name, found in many.items()} == {"owner": 9, "admin": 9, "member": 9, "bot": 8}
    counts = {name: (len(few[name][1]), len(many[name][1])) for name in tokens}
    assert all(two == eight for two, eight in counts.values()), (counts, many["member"][1])


def test_each_mailbox_reads_as_it_did_alone_for_an_owner_an_admin_a_member_and_a_bot(company):
    add_boxes(company, range(8))
    store, auth = company.app.state.store, company.app.state.auth
    listed = {}
    for token in ("ana-test", "ben-test", "cara-test", bot(company, "ops")):
        who = store.settings.test_identities[token]
        listed[token] = get(company, "mail/mailboxes", token)["mailboxes"]
        with store.read_transaction() as c:
            people = roster(c)
            boxes = mailbox_access.mailboxes_for(c, who)
            alone = [view_alone(c, box["address"], people, who, auth) for box in boxes]
            assert listed[token] == alone, token
            # A caller that preloads nothing gets the same, with the mailbox's level given or not.
            assert [mail.mailbox_view(c, b["address"], people, who, auth, b) for b in boxes] == alone, token
            assert [mail.mailbox_view(c, b["address"], people, who, auth) for b in boxes] == alone, token
    seen = {token: {box["address"]: box for box in found} for token, found in listed.items()}
    agents = {token: [found[address]["agent_bot"] for address in BOXES] for token, found in seen.items()}
    # Archived (1), none (3); ib2 is Ana's alone, which an admin manages and a member may not read.
    assert agents["ana-test"] == ["ib0", None, "ib2", None, "bot:ib4", "ib5", "ib6", "ib7"]
    assert agents["ben-test"] == agents["ana-test"]
    assert agents["cara-test"] == ["ib0", None, None, None, "bot:ib4", "ib5", "ib6", "ib7"]
    assert agents["ops-test"] == [None] * 8
    member = seen["cara-test"]
    assert member[CARA]["level"] == "read_write" and member[CARA]["person_id"] == "cara"
    assert [member[a]["level"] for a in BOXES[:4]] == ["read_write", "read", "read_write", "read"]
    assert [member[a]["connection"] for a in BOXES] == ["personal", "workspace", "workspace", "none"] + [
        "workspace"
    ] * 4
    assert [member[a]["agent_instructions"] for a in BOXES] == [True, False, False, False, False, True, False, True]
    assert (member[BOXES[1]]["synced_at"], member[BOXES[1]]["error"]) == (AT, "refused")


def test_message_bot_mailboxes_reads_no_bot_table_once_the_roster_is_warm(api):
    store = api.app.state.store
    with store.transaction() as c:
        add_bot(c, "declares", declares="desk@acme.example")
        add_bot(c, "shares", declares="desk@acme.example")
        add_bot(c, "falls-back")
        add_bot(c, "prefixed", declares="unread@acme.example")
        add_bot(c, "gone", declares="gone@acme.example", state="archived")
        add_bot(c, "left", declares="left@acme.example")
        names = ("declares", "shares", "falls-back", "bot:prefixed", "gone", "left", "missing")
        write_roster(
            c,
            [
                {"id": f"q{i}", "name": f"Q{i}", "email": f"Q{i}@acme.example", "inbox_bot": n, "hidden": n == "left"}
                for i, n in enumerate(names)
            ],
        )
    with store.read_transaction() as c:
        people = roster(c)
        read_cache.rows(c, row_clock.BOTS)
        read_cache.configs(c)
    with store.read_transaction() as c:
        found, seen = traced(c, lambda: routines.message_bot_mailboxes(c, people))
        none, idle = traced(c, lambda: routines.message_bot_mailboxes(c, {"people": [{"id": "ana"}]}))
    assert [(b["address"], b["person_id"], b["bot"], b["declared"]) for b in found] == [
        ("desk@acme.example", "q0", "declares", True),
        ("q2@acme.example", "q2", "falls-back", False),
        ("q3@acme.example", "q3", "bot:prefixed", False),  # its declaration is kept under the bare id
    ]
    assert not [s for s in seen if "FROM bots" in s or "bot_config" in s], seen
    assert none == [] and idle == []
