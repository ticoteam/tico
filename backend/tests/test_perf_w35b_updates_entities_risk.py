"""Wave 35B: an update's references, a contact's documents and a page of merged records are each read together, and
answer what reading each reference, file and record on its own answers."""

import uuid
from types import SimpleNamespace

import pytest

from backend import risk as R
from backend import updates_chat as UC
from backend.entities import routes as ER
from backend.entities import store as ES
from backend.store import H
from backend.tests.helpers.api import restrict
from backend.tests.helpers.pins import page, task

ANA, CARA = "human:ana", "human:cara"


def reads(c, call):
    """What `call` answers and the statements it ran on `c`."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return call(), seen
    finally:
        c.set_trace_callback(None)


def chat(c, people):
    cid = H.new_id()
    c.execute(
        "INSERT INTO conversations(id,kind,subject,participants,created_at,scope) VALUES(?,?,?,json(?),?,?)",
        (cid, "dm", "Chat", str(people).replace("'", '"'), H.now(), "private"),
    )
    return cid


def message(c, conversation, sender=ANA):
    mid = H.new_id()
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,kind,body,refs,created_at) VALUES(?,?,?,'message','Hi','{}',?)",
        (mid, conversation, sender, H.now()),
    )
    return mid


@pytest.fixture
def refs(api):
    """Open and private tasks, chats and messages as Cara meets them, and a bot only Ana may read."""
    open_ids = [task(api, "bot:ops", f"Open {n}") for n in range(4)]
    hidden = task(api, "bot:ops", "Private", private=True)
    with api.app.state.store.transaction() as c:
        restrict(c, "finance", people=["ana"])
        c.execute("UPDATE bots SET display_name='Money Desk' WHERE slug='finance'")
        mine, theirs = chat(c, [CARA, ANA]), chat(c, [ANA, "human:ben"])
        found = {
            "open": open_ids,
            "hidden": hidden,
            "mine": mine,
            "theirs": theirs,
            "said": message(c, mine),
            "secret": message(c, theirs),
            "loose": message(c, None),
        }
        numbers = dict(c.execute("SELECT id, number FROM tasks").fetchall())
    return found | {"numbers": [numbers[i] for i in open_ids], "hidden_number": numbers[hidden]}


def opens(c, api, text, person="cara"):
    who = api.app.state.store.settings.test_identities[person + "-test"]
    return UC.opens_all(c, api.app.state.auth, who, text)


def test_an_update_opens_only_when_every_task_chat_and_bot_it_names_does(api, refs):
    first, second = refs["open"][:2]
    readable = (
        "",
        f"{first} and {second.upper()}, [short](#/task/{first[:8]}) [chat](#/chat/{refs['mine']})",
        f"#{refs['numbers'][0]}, task {refs['numbers'][1]} and [three](#/tasks/{refs['numbers'][2]})",
        f"{refs['said']} {refs['loose']}",
        # Nothing by these names: nothing to leak.
        f"{uuid.uuid4()} #987654321 deadbeefdeadbeef #/chat/gone #/bot/gone #/task/not-an-id",
        "moneydesks and #/bot/ops",
    )
    private = (
        refs["hidden"],
        refs["hidden"].upper(),
        f"[t](#/task/{refs['hidden'][:8]})",
        refs["hidden"][:8],
        f"#{refs['hidden_number']}",
        f"[t](#/tasks/{refs['hidden_number']})",
        refs["secret"],
        refs["theirs"],
        f"#/conversation/{refs['theirs']}",
        "Asked Finance about it",
        "Asked the money desk about it",
        "#/bot/finance",
    )
    with api.app.state.store.read_transaction() as c:
        for text in readable:
            assert opens(c, api, text), text
        for text in private:
            assert not opens(c, api, text), text
            # One that is hidden closes the update whatever it stands among.
            assert not opens(c, api, " ".join((*readable, text))), text
            if text not in (refs["secret"], refs["theirs"], f"#/conversation/{refs['theirs']}"):
                assert opens(c, api, text, "ana"), text


def test_a_task_whose_rule_answers_null_stays_closed(api, refs, monkeypatch):
    monkeypatch.setattr(api.app.state.auth, "task_sql", lambda c, who: "NULL")
    with api.app.state.store.read_transaction() as c:
        assert not opens(c, api, refs["open"][0])
        assert not opens(c, api, f"#{refs['numbers'][0]}")
        assert opens(c, api, "No task at all")


def test_more_references_take_no_more_statements(api, refs):
    def text(n):
        tasks = " ".join([*refs["open"][:n], *(i[:8] for i in refs["open"][:n])])
        numbers = " ".join(f"#{number}" for number in refs["numbers"][:n])
        gone = " ".join(f"{uuid.uuid4()} #/chat/gone-{i}" for i in range(n))
        return f"{tasks} {numbers} {gone} {refs['said']}"

    store = api.app.state.store
    with store.read_transaction() as c:
        assert opens(c, api, text(1))  # the roster is read
    counts = []
    for n in (1, 4):
        with store.read_transaction() as c:
            answer, seen = reads(c, lambda: opens(c, api, text(n)))
        assert answer
        assert not [s for s in seen if s.startswith("SELECT slug, display_name FROM bots")]
        assert len([s for s in seen if s.startswith("SELECT id FROM tasks WHERE id IN")]) == 1
        assert len([s for s in seen if s.startswith("SELECT id, conversation_id FROM messages")]) == 1
        assert len([s for s in seen if "FROM tasks WHERE number IN" in s]) == 1
        assert len([s for s in seen if "FROM tasks WHERE id LIKE" in s]) == 1
        counts.append(len(seen))
    assert counts[0] == counts[1]


def test_a_contacts_documents_are_read_together_and_each_keeps_its_own_answer(api):
    shown = {"plan": page(api, "ops", "Plan"), "terms": page(api, "ops", "Terms"), "file": page(api, "ops", "Scan")}
    hidden = page(api, "ops", "Private terms", task(api, "bot:ops", "Private", private=True))
    deleted = page(api, "ops", "Old terms")
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM pages WHERE file_id=?", (shown["file"],))
        c.execute("UPDATE bot_files SET state='deleted' WHERE id=?", (deleted,))
        files = {**shown, "hidden": hidden, "deleted": deleted, "gone": "file-gone", "none": None}
        for name, fid in files.items():
            if fid:
                c.execute(
                    "INSERT INTO entities(id,type,name,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (name, "document", name, ANA, H.now(), H.now()),
                )
                c.execute(
                    "INSERT INTO entity_external_refs(id,entity_id,system,external_type,external_id) "
                    "VALUES(?,?,'tico','file',?)",
                    ("ref-" + name, name, fid),
                )
    who = api.app.state.store.settings.test_identities["cara-test"]
    request = SimpleNamespace(state=SimpleNamespace(identity=who))

    def linked(names):
        body = {"links": [{"other_id": n, "other_type": "document"} for n in names]}
        body["links"].append({"other_id": "jane", "other_type": "person"})
        with api.app.state.store.read_transaction() as c:
            _, seen = reads(c, lambda: ER._with_document_files(c, request, api.app.state.auth, body))
        assert "file" not in body["links"].pop()
        found = [s for s in seen if "p.file_id AS page_id FROM bot_files" in s]
        return {link["other_id"]: link["file"] for link in body["links"]}, len(found)

    answers, count = linked(files)
    assert answers == {
        "plan": {"id": shown["plan"], "title": "Plan", "page": True},
        "terms": {"id": shown["terms"], "title": "Terms", "page": True},
        "file": {"id": shown["file"], "title": "Scan", "page": False},
        "hidden": None,
        "deleted": None,
        "gone": None,
        "none": None,
    }
    assert count == 1
    assert linked(["none"]) == ({"none": None}, 0)
    assert linked([]) == ({}, 0)


def test_merged_records_are_followed_together_as_each_is_alone(api):
    into = {"A": "B", "C": "D", "D": "E", "F": "E", "G": "E", "H": None, "I": "gone"}
    with api.app.state.store.transaction() as c:
        for name in "ABCDEFGHIJ":
            c.execute(
                "INSERT INTO entities(id,type,name,status,merged_into_id,created_by,created_at,updated_at) "
                "VALUES(?,'organization',?,?,?,?,?,?)",
                (name, name, "merged" if name in into else "active", into.get(name), ANA, H.now(), H.now()),
            )
        # A stored target counts only on a merged record.
        c.execute("UPDATE entities SET merged_into_id='A' WHERE id='J'")
    with api.app.state.store.read_transaction() as c:
        ids = [*"JIHGFEDCBA", "never", "C"]
        now, _ = reads(c, lambda: R._current(c, ids))
        assert now == {ident: ES.follow_merges(c, [ident])[0] for ident in ids}
        assert list(now) == list(dict.fromkeys(ids))
        assert (now["A"], now["C"], now["F"], now["G"], now["I"]) == ("B", "E", "E", "E", "gone")
        assert reads(c, lambda: R._current(c, [])) == ({}, [])
        # Two hops are three reads, for two records or six; a batch that holds a chain's later records needs fewer.
        counts = [len(reads(c, lambda: R._current(c, some))[1]) for some in ("CA", "CABHJF", ids)]
        assert counts[0] == 3 and max(counts) == 3, counts


def test_a_merge_cycle_is_refused(api):
    with api.app.state.store.transaction() as c:
        for name, target in (("X", "Y"), ("Y", "Z"), ("Z", "Y"), ("S", "S")):
            c.execute(
                "INSERT INTO entities(id,type,name,status,merged_into_id,created_by,created_at,updated_at) "
                "VALUES(?,'organization',?,'merged',?,?,?,?)",
                (name, name, target, ANA, H.now(), H.now()),
            )
    with api.app.state.store.read_transaction() as c:
        for ident in "XYZS":
            for follow in (lambda: R._current(c, [ident]), lambda: ES.follow_merges(c, [ident])):
                with pytest.raises(ValueError, match="contains a cycle"):
                    follow()
