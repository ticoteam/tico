"""Wave 39C: a list of rules, or of their due dates, answers from one snapshot and reads its cited files, its proofs and
the tasks behind its dates once, however many rows it has. The routes that show one row read each of these by itself, so
they are what every list is held to."""

import contextlib
import json

import pytest

from backend import org_rules as O
from backend.store import H
from backend.tests.helpers.api import get, post, restrict
from backend.tests.helpers.org_rules import edit, org
from backend.tests.helpers.statement_scope import belongs, measuring, recorder

THEN = "2026-01-15T00:00:00Z"
PRIVATE = ("ana-test", "cara-test")  # who reads the private task, and who does not
ONE_TASK = H.TASK_SQL.partition("?")[0]
READABLE = "SELECT id FROM (SELECT id FROM tasks WHERE ("  # rule_due.readable


def answered(api, monkeypatch, path, token):
    """What `token` gets at `path`, the statements it ran, and those on rules or their dates outside a snapshot."""
    store, seen, loose = api.app.state.store, [], []
    opened = store.read

    @contextlib.contextmanager
    def traced():
        with opened() as c:
            record = recorder(seen)

            def note(sql):
                record(sql)
                if belongs(seen) and ("org_rules" in sql or "rule_due" in sql) and not c.in_transaction:
                    loose.append(sql)

            c.set_trace_callback(note)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    with monkeypatch.context() as patched:
        patched.setattr(store, "read", traced)
        with measuring(seen):
            body = get(api, path, token)
    return body, seen, loose


def ran(seen, text):
    return [sql for sql in seen if text in sql]


def add(c, table, **row):
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def add_file(c, ident, task_id=None, state="ready"):
    """A file of ops: read by whoever reads the bot, or only by its task's readers."""
    add(
        c,
        "bot_files",
        id=ident,
        bot_id="ops",
        scope="task:" + task_id if task_id else "bot",
        identity=ident,
        title=ident + ".pdf",
        kind="file",
        locator="",
        task_id=task_id,
        state=state,
        first_activity_at=THEN,
        last_activity_at=THEN,
    )


def add_page(c, ident, **more):
    add(c, "pages", file_id=ident, created_at=THEN, updated_at=THEN, **more)


def add_due(c, ident, rule_id, first="2026-01-15", task_id=None):
    add(
        c,
        "rule_due_dates",
        id=ident,
        rule_id=rule_id,
        first_due_on=first,
        repeats="once",
        timezone="UTC",
        owner="bot:ops",
        created_by="human:ana",
        created_at=THEN,
        title=ident,
        task_id=task_id,
    )


def add_rule(c, ident, status="active", cite=None):
    add(
        c,
        "org_rules",
        id=ident,
        kind="external",
        text=f"Keep {ident}.",
        cite=json.dumps(cite) if cite else None,
        who=json.dumps({"people": ["cara", "ana", "gone"], "bots": ["ops"]}),
        reviewer="cara",
        status=status,
        suggested_by="human:ana",
        created_at=THEN,
        updated_at=THEN,
    )


@pytest.fixture
def world(api):
    """The Acme roster, with ops open to all and one private task of Ana's, which Cara does not read."""
    org(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Murphy claim", "body": "AAA.", "private": True})["id"]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", everyone=True)
    return api, task


def seed_rules(world, numbers):
    """Per number: a rule in force with an open date, a date of the private task and a cite, and a suggestion bound to a
    private clerk task. The cites: a deleted page, a file of the private task, one all read, a missing one, a page
    listed to Ana, and the private task's again. The first two need every kind of read, so both sizes make them all."""
    api, task = world
    clerks = {
        i: post(api, "tasks", {"owner": "ops", "title": f"Clerk {i}", "body": "A rule.", "private": True})["id"]
        for i in numbers
    }
    with api.app.state.store.transaction() as c:
        for i in numbers:
            cited = f"cited-{i}"
            if i != 3:
                add_file(c, cited, task_id=task if i in (1, 5) else None, state="ready" if i else "deleted")
            if i == 0:
                add_page(c, cited, deleted_at=THEN)
            if i == 4:
                add_page(c, cited, audience=json.dumps({"everyone": False, "people": ["ana"]}), own_permissions=1)
            add_rule(c, f"rule-{i}", cite={"file_id": cited, "version": 1, "section": "", "quote": f"Quote {i}."})
            add_due(c, f"open-{i}", f"rule-{i}")
            add_due(c, f"private-{i}", f"rule-{i}", task_id=task)
            add_rule(c, f"draft-{i}", status="suggested")
            H.event(c, "bot:ops", "org_rule.added", f"org_rule:draft-{i}", {"clerk_task": clerks[i]})
    return clerks


def test_a_page_of_rules_reads_its_files_and_tasks_once_and_shows_what_each_rule_shows(world, monkeypatch):
    api, _ = world
    clerks, counts = {}, {}
    for numbers in (range(2), range(2, 6)):
        clerks |= seed_rules(world, numbers)
        for token in PRIVATE:
            get(api, "rules?status=any", token)  # the page identities are shared from here on
            body, seen, loose = answered(api, monkeypatch, "rules?status=any", token)
            found = {r["id"]: r for r in body["rules"]}
            assert not loose
            assert {f"{kind}-{i}" for kind in ("rule", "draft") for i in clerks} <= set(found)
            for ident, shown in found.items():
                assert shown == get(api, f"rules/{ident}", token), ident
            counts[token, len(clerks)] = {
                "cited": len(ran(seen, "SELECT id, bot_id, scope, task_id, conversation_id FROM bot_files")),
                "bot_files": len(ran(seen, "bot_files")),
                "readable": len(ran(seen, READABLE)),
                "one task": len(ran(seen, ONE_TASK)),
                "primed tasks": len(ran(seen, ONE_TASK.replace("id=", "id IN ("))),
            }
    for token in PRIVATE:
        few, many = counts[token, 2], counts[token, 6]
        assert few == many, token
        assert (many["cited"], many["readable"], many["one task"]) == (1, 1, 0), token

    def quote(i):
        return {"file_id": f"cited-{i}", "version": 1, "section": "", "quote": f"Quote {i}."}

    hidden, removed = {"hidden": True}, {"removed": True, "label": "A deleted page"}
    cites = {
        "ana-test": [removed, quote(1), quote(2), hidden, quote(4), quote(5)],
        "cara-test": [removed, hidden, quote(2), hidden, hidden, hidden],
    }
    for token in PRIVATE:
        found = {r["id"]: r for r in get(api, "rules?status=any", token)["rules"]}
        assert [found[f"rule-{i}"]["cite"] for i in range(6)] == cites[token]
        for i in range(6):
            shown, draft = found[f"rule-{i}"], found[f"draft-{i}"]
            assert shown["who"]["people"] == [
                {"id": "cara", "name": "Cara"},
                {"id": "ana", "name": "Ana"},  # the roster names a person given no name by their id
                {"id": "gone", "name": "gone"},
            ]
            assert shown["reviewer"] == {"id": "cara", "name": "Cara"}
            mine = token == "ana-test"
            assert {d["id"] for d in shown["due"]} == {f"open-{i}"} | ({f"private-{i}"} if mine else set())
            assert (draft["bound"], draft["clerk_task"]) == (True, clerks[i] if mine else None)


def add_mark(c, due_id, kind="", ref=""):
    add(
        c,
        "rule_due_status",
        due_date_id=due_id,
        due_on="2026-01-15",
        satisfied_by="human:ana",
        via="person",
        satisfied_at=THEN,
        proof_kind=kind,
        proof_ref=ref,
    )


def add_email(c, ident, actor):
    add(
        c,
        "outbound_actions",
        id=ident,
        channel="email",
        audience="external",
        operation="send",
        destination="legal@acme.example",
        occurrence_key="email:send:" + ident,
        actor=actor,
        metadata=json.dumps({"idempotency_key": "k-" + ident, "subject": "Premium paid"}),
        state="done",
        send_after=THEN,
        next_attempt_at=THEN,
        created_at=THEN,
        updated_at=THEN,
    )


def test_the_due_list_reads_its_proofs_once_and_shows_what_each_date_shows(world, monkeypatch):
    api, task = world
    proofs = [
        ("file", "f-0"),
        ("email", "e-1"),
        ("file", "f-2"),
        ("email", "e-gone"),
        ("file", "f-4"),
        ("email", "e-5"),
    ]
    with api.app.state.store.transaction() as c:
        add_rule(c, "rule-0")
        for ident in ("unmarked", "unproved", "linked"):
            add_due(c, ident, "rule-0")
        add_mark(c, "unproved")
        add_mark(c, "linked", "link", "https://bank.example/r/1")
        add_file(c, "f-0")
        add_file(c, "f-2", task_id=task)
        add_file(c, "f-4", state="deleted")
        add_email(c, "e-1", "human:ana")
        add_email(c, "e-5", "human:cara")
    counts, histories = {}, {}
    for numbers in (range(2), range(2, 6)):
        with api.app.state.store.transaction() as c:
            for i in numbers:
                add_due(c, f"due-{i}", "rule-0")
                add_mark(c, f"due-{i}", *proofs[i])
        for token in PRIVATE:
            body, seen, loose = answered(api, monkeypatch, "rules/due", token)
            assert not loose
            histories[token] = {d["id"]: d["history"] for d in body["due"]}
            assert len(histories[token]) == 3 + numbers.stop
            for ident, history in histories[token].items():
                assert history == get(api, f"rule-due/{ident}", token)["history"], ident
            counts[token, numbers.stop] = {
                "files": len(ran(seen, "SELECT id, bot_id, scope, task_id, conversation_id, title FROM bot_files")),
                "bot_files": len(ran(seen, "bot_files")),
                "emails": len(ran(seen, "outbound_email")),
            }
    for token in PRIVATE:
        few, many = counts[token, 2], counts[token, 6]
        assert few == many, token
        assert (many["files"], many["emails"]) == (1, 1), token

    def shown(token, ident):
        return histories[token][ident][0]["proof"]

    unread = {kind: {"kind": kind, "ref": None, "name": None} for kind in ("file", "email")}
    paid = {"kind": "email", "name": "Premium paid"}
    for token in PRIVATE:
        assert histories[token]["unmarked"] == [] and shown(token, "unproved") is None
        assert shown(token, "linked") == {"kind": "link", "ref": "https://bank.example/r/1", "name": None}
        assert shown(token, "due-0") == {"kind": "file", "ref": "f-0", "name": "f-0.pdf"}
        assert shown(token, "due-3") == unread["email"] and shown(token, "due-4") == unread["file"]
    assert shown("ana-test", "due-1") == {**paid, "ref": "e-1"}
    assert shown("ana-test", "due-2") == {"kind": "file", "ref": "f-2", "name": "f-2.pdf"}
    assert shown("cara-test", "due-1") == unread["email"] and shown("cara-test", "due-2") == unread["file"]
    assert shown("cara-test", "due-5") == {**paid, "ref": "e-5"}


def test_every_rule_read_answers_from_one_snapshot(world, monkeypatch):
    api, _ = world
    seed_rules(world, range(2))

    def read(path, token="ana-test"):
        body, _, loose = answered(api, monkeypatch, path, token)
        assert not loose, path
        return body

    assert read("rules/counts")["due"] == read("rules/counts", "cara-test")["due"] + 2
    people = {p["id"]: p for p in read("rules/by-teammate")["people"]}
    assert {"rule-0", "rule-1"} <= set(people["cara"]["who"])
    assert read("rules/rule-1")["cite"]["quote"] == "Quote 1."
    assert read("rules/rule-0/history") == {"versions": [], "versions_next": None, "holds": [], "holds_next": None}
    assert read("rule-due/private-0")["rule"]["id"] == "rule-0"
    get(api, "rule-due/private-0", "cara-test", expected=404)
    tab = read("bots/ops/rules", "cara-test")
    assert {"rule-0", "rule-1"} <= {r["id"] for r in tab["external"]["rules"]}
    assert "sources" in read("rule-sources")
    # What a write answers with is read afterwards, as any read of the rule is.
    saved = edit(api, "rule-1", {"version": 1, "text": "Keep every receipt."})
    assert saved == get(api, "rules/rule-1") and saved["cite"]["quote"] == "Quote 1."


def test_a_persons_name_is_the_first_the_roster_gives(world):
    with world[0].app.state.store.read() as c:
        ctx = O._ctx(c)
        ctx["people"] = [{"id": "x", "name": "First"}, {"id": "x", "name": "Second"}, {"id": "y"}]
        assert [O._person_name(ctx, pid) for pid in ("x", "y", "z")] == ["First", "y", "z"]
