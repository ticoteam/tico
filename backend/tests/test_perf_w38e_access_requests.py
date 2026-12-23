"""Wave 38E: the open access requests on a person's Needs you read their bots, tools, keys, pages, repositories and
tasks together, not one request at a time, and no access request reads its task's tags. Who is asked stays as it is."""

import json
import re

import pytest

from backend import access_requests as AR
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import put
from backend.tests.helpers.api_tools import key as add_key
from backend.tests.helpers.api_tools import tool as add_tool
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.pins import task
from backend.tests.helpers.tasks_board import bot_token

AT = "2026-01-01T00:00:00.000Z"
SHARED = ("tools", "credentials", "credential_grants", "pages", "repositories", "bot_config", "tasks", "task_tags")


def reads(seen, table):
    return [s for s in seen if re.search(rf"\b(FROM|JOIN) {table}\b", s)]


def listed(api, person, snapshot=True):
    """(what `person` is asked to approve, the statements that read it). Outside a snapshot nothing is read together."""
    store, auth = api.app.state.store, api.app.state.auth
    seen = []
    with (store.read_transaction if snapshot else store.read)() as c:
        auth.sync_access(c)  # as each request does: Ben is an Admin
        who = auth.identity_for_actor(c, "human:" + person)
        c.set_trace_callback(seen.append)
        try:
            return AR.open_for(c, who, api.app.state.vault, auth), seen
        finally:
            c.set_trace_callback(None)


def bot(c, slug, owner, state="active", also=(), reports_to=None):
    c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,?)", (slug, slug, slug.title(), state))
    c.execute(
        "INSERT INTO bot_config(bot,owner_id,bot_owners,reports_to) VALUES(?,?,?,?)",
        (slug, owner, json.dumps(list(also)), reports_to),
    )


def tool(c, tid, keys=("read_write",), ciphertext=b"sealed"):
    c.execute(
        "INSERT INTO tools(id,name,created_by,created_at,updated_at) VALUES(?,?,'human:ana',?,?)", (tid, tid, AT, AT)
    )
    for level in keys:
        c.execute(
            "INSERT INTO credentials(id,name,kind,ciphertext,created_at,updated_at,updated_by,created_by,tool_id,"
            "access_level) VALUES(?,?,'api_key',?,?,?,'human:ana','human:ana',?,?)",
            (f"{tid}-{level}", tid, ciphertext, AT, AT, tid, level),
        )


def page(c, fid, keeper, archived=0):
    c.execute(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
        "VALUES(?,?,'bot',?,?,'file','text/html','tico_blob',?,?)",
        (fid, keeper, fid, fid, AT, AT),
    )
    c.execute("INSERT INTO pages(file_id,archived,created_at,updated_at) VALUES(?,?,?,?)", (fid, archived, AT, AT))


def repository(c, name):
    c.execute("INSERT INTO repositories(id,full_name,enabled) VALUES(?,?,1)", (name, name))


def request(c, rid, subject, kind, resource, level="read_write", on=None, cards=()):
    """An open request; their ids sort in the order they were made."""
    c.execute(
        "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,requested_by,"
        "task_id,cards,created_at) VALUES(?,?,?,?,?,?,?,'Why','human:ana',?,?,?)",
        (rid, "bot:" + subject, kind, resource, resource, level, kind, on, json.dumps({a: "m" for a in cards}), AT),
    )


def test_each_person_is_asked_exactly_what_they_may_settle(api):
    setup(api)
    # Ana asked both; Ben, an admin, reads neither side of the private one.
    secret = task(api, "bot:finance", "Payroll", private=True)
    shared = task(api, "bot:finance", "Reports", private=False)
    with api.app.state.store.transaction() as c:
        bot(c, "bens", "ben")  # Ben finishes any request of its
        bot(c, "caras", "cara")  # Cara finishes none but on a page she manages
        bot(c, "gones", "nobody")  # its owner left
        bot(c, "led", "ana", reports_to="human:cara")
        bot(c, "retired", "cara", state="archived")
        tool(c, "crm")
        tool(c, "mail")
        tool(c, "read-only", keys=("read",))
        tool(c, "unsealed", ciphertext=None)
        page(c, "handbook", "led")
        page(c, "minutes", "doc-updater")
        page(c, "shelved", "led", archived=1)
        repository(c, "acme/app")
        asked = {
            ("bens", "tool", "crm"): "ben",
            ("bens", "repository", "acme/app", "read", shared): "ben",
            ("bens", "tool", "crm", "read", secret): "ana",
            ("bens", "tool", "mail", "read_write", None, ("human:ana",)): "ana ben",  # Ana holds a card already
            ("caras", "tool", "crm"): "ana ben",
            ("caras", "tool", "crm", "read", shared): "ana ben",
            ("caras", "tool", "mail", "read_write", secret): "ana",
            ("caras", "tool", "read-only", "read"): "ana ben",
            ("caras", "tool", "read-only"): "",
            ("caras", "tool", "unsealed", "read"): "",
            ("caras", "repository", "ACME/App"): "ana ben",  # GitHub's names ignore case
            ("caras", "page", "handbook"): "cara",
            ("caras", "page", "minutes"): "ana ben",
            ("gones", "repository", "acme/app"): "ana ben",
            ("assistant", "repository", "acme/app"): "ana",  # a built-in bot is the owner's alone
            ("retired", "repository", "acme/app"): "",
            ("caras", "tool", "deleted"): "",
            ("caras", "page", "shelved"): "",
            ("caras", "repository", "acme/deleted"): "",
        }
        for n, given in enumerate(asked):
            request(c, f"r{n:02}", *given)
    for person in ("ana", "ben", "cara"):
        found, _ = listed(api, person)
        assert [r["id"] for r in found] == [f"r{n:02}" for n, who in enumerate(asked.values()) if person in who.split()]
        assert found == listed(api, person, snapshot=False)[0]
    assert listed(api, "cara")[0] == [
        {
            "id": "r11",
            "state": "open",
            "subject": "bot:caras",
            "subject_name": "Caras",
            "resource_type": "page",
            "resource_id": "handbook",
            "resource_name": "handbook",
            "level": "read_write",
            "why": "Why",
            "auto": False,
            "by": "",
            "created_at": AT,
        }
    ]


@pytest.mark.parametrize("kind", ["tool", "page", "repository"])
def test_more_open_requests_read_no_more_statements(api, kind):
    """Each request is for its own bot, resource and task, and neither of the bot's owners can finish it."""
    setup(api)

    def fill(numbers):
        for n in numbers:
            tid = task(api, "bot:finance", f"Report {n}", private=False)
            with api.app.state.store.transaction() as c:
                bot(c, f"asker{n}", "cara", also=("cara", "nobody"))
                resource = f"acme/r{n}"
                if kind == "tool":
                    tool(c, resource)
                elif kind == "page":
                    page(c, resource, "doc-updater")
                else:
                    repository(c, resource)
                request(c, f"r{n}", f"asker{n}", kind, resource, on=tid)

    assert listed(api, "ana")[0] == []
    assert not [s for table in (*SHARED, "bots", "humans") for s in reads(listed(api, "ana")[1], table)]
    counts = []
    for numbers in (range(2), range(2, 8)):
        fill(numbers)
        listed(api, "ana")  # what requests share is warm
        found, seen = listed(api, "ana")
        assert len(found) == numbers.stop
        assert not reads(seen, "task_tags")
        # Only the refusal text of a tool's check (tool_access._ask) still reads every person, to name the admins.
        whole = {s for s in seen if "FROM humans" in s and " WHERE " not in s}
        assert whole == ({"SELECT name,email FROM humans"} if kind == "tool" else set())
        assert len([s for s in seen if "FROM humans WHERE id='nobody'" in s]) == 1  # each owner resolved once
        counts.append({table: len(reads(seen, table)) for table in SHARED})
    assert counts[0] == counts[1]


def test_a_request_from_a_task_reads_the_task_without_its_tags(api, monkeypatch):
    setup(api)
    bot_token(api, "ops")  # ops is in a live turn
    with api.app.state.store.transaction() as c:
        bot(c, "keeper-of-tools", "ana")
        c.execute("UPDATE bot_config SET owner_id='ben' WHERE bot='ops'")
    put(api, "page-owners/tools", {"bot": "keeper-of-tools"})
    crm = add_tool(api)["id"]
    add_key(api, crm, "acme-close-synthetic-rw-0011223344")
    first = task(api, "bot:ops", "Update the deal stages", private=False)
    secret = task(api, "bot:ops", "Close the old deals", private=True)
    hers = task(api, "human:ana", "Import the deals", private=False)
    store, auth, vault = api.app.state.store, api.app.state.auth, api.app.state.vault
    seen, woke = [], []
    # Delivering a wake runs the message rules, which read the task's tags themselves.
    monkeypatch.setattr(H, "_wake", lambda c, task, target, *_, **__: woke.append((task["id"], target)))
    with store.transaction() as c:
        auth.sync_access(c)
        ana, ben, cara = (auth.identity_for_actor(c, "human:" + p) for p in ("ana", "ben", "cara"))
        turn = c.execute("SELECT id,job_id FROM attempts WHERE bot_id='ops'").fetchone()
        c.execute(
            "UPDATE messages SET refs=json_object('task',?) WHERE id=(SELECT message_id FROM jobs WHERE id=?)",
            (first, turn["job_id"]),
        )
        c.set_trace_callback(seen.append)

        def ask(who, **more):
            body = AR.AccessRequestBody(resource="tool:" + crm, level="read_write", why="The deals", **more)
            return AR.ask(c, who, body, vault, auth)

        def carded():
            return set(json.loads(c.execute("SELECT cards FROM access_requests").fetchone()[0]))

        # ops asks from its turn's task: Ben, its owner, reads that task and is the only one asked.
        opened = ask(Identity("bot:ops", "bot", attempt_id=turn["id"]))
        assert opened["task_id"] == first and carded() == {"human:ben"}
        # Its private task asks too: Ben cannot read it, so Ana, who can, gets a card.
        assert ask(ana, for_bot="ops", task=secret)["repeat"] is True
        assert carded() == {"human:ana", "human:ben"}
        for who, tid, status in ((cara, secret, 404), (ana, hers, 422)):
            with pytest.raises(Problem) as refused:
                ask(who, for_bot="ops", task=tid)
            assert refused.value.status == status
        # With no wait left open, the grant wakes the task that first asked.
        c.execute("UPDATE task_reconnects SET fixed_at=?, ended='fixed', woke_at=?", (AT, AT))
        assert AR.grant(c, ben, opened["id"], vault, auth)["state"] == "granted"
        c.set_trace_callback(None)
    assert woke == [(first, "bot:ops")]
    assert reads(seen, "tasks")
    assert not reads(seen, "task_tags")
