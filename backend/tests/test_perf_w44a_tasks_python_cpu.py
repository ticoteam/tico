"""Wave 44A: checking a page of tasks for denied pages and naming its actors copies only the rows that change, and every
reader is shown exactly what they were."""

import copy
import json
import re
from types import SimpleNamespace

import pytest

from backend import files, names, task_reads
from backend.auth import Identity
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.page_audience import edit, promoted

CARA = Identity("human:cara", "human", "cara@acme.example")
HIDDEN = {"removed": True, "label": "A page you can't open"}
DELETED = {"removed": True, "label": "A deleted page"}
TITLE = "Audience secret"  # what `promoted` names its page


def _rows(n=12):
    return [
        {
            "id": f"{i:032x}",
            "title": f"Task {i}",
            "owner_id": "human:ana",
            "goal_id": None,
            "turn": {"state": "person", "who": "human:ben", "reason": f"Reason {i}"},
            "links": [{"id": f"l{i}", "url": f"https://acme.example/pull/{i}"}],
        }
        for i in range(n)
    ]


def _shown(api, refs, task_id=None):
    before = copy.deepcopy(refs)
    with api.app.state.store.read_transaction() as c:
        shown = files.readable_page_refs(c, api.app.state.auth, CARA, refs, task_id=task_id)
    assert refs == before  # what the caller handed in is never written to
    return shown


@pytest.fixture
def denied(api):
    """A page Cara may not open, whose title is one of a task's pages: (its id, the task's id)."""
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["ben"]})
    task = post(api, "tasks", {"title": "Close May", "body": "x", "owner": "ana"})["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_files SET task_id=? WHERE id=?", (task, fid))
    return fid, task


@pytest.mark.parametrize("deleted", [False, True])
def test_only_the_row_that_names_a_denied_page_is_rebuilt(api, monkeypatch, denied, deleted):
    fid, _ = denied
    if deleted:
        assert api.delete("/api/v2/files/" + fid, headers=headers("ana-test")).status_code == 200
    rows = _rows()
    assert _shown(api, rows) is rows

    rows[3]["links"][0]["url"] = "page:" + fid
    walked, real = [], files._names
    monkeypatch.setattr(files, "_names", lambda value, *a: walked.append(value) or real(value, *a))
    shown = _shown(api, rows)
    assert shown == [{**r, "links": [DELETED if deleted else HIDDEN]} if i == 3 else r for i, r in enumerate(rows)]
    assert [i for i, (new, old) in enumerate(zip(shown, rows, strict=True)) if new is not old] == [3]
    assert sum(value is rows for value in walked) == 1  # the whole list is walked for its names once


def test_each_row_reads_as_it_did_when_every_row_was_cleaned(api, monkeypatch, denied):
    """What `clean` hides by more than a page's name in the row: a hidden page's title under an option, a
    recommendation or an answer, a placeholder, and stored JSON, spaces before it included."""
    fid, task = denied
    option = {"label": TITLE}
    traps = [
        {"options": [option, {"label": "Yes"}]},
        {"options": option},
        {"options": [[option]]},
        {"recommend": {"do": TITLE}},
        {"answers": {"q": [TITLE, "Yes"]}, "not": {"q": ["No"]}},
        {"answers": {}, "not": {"q": [TITLE]}},
        {"turn": {"text": "Which?", "source": HIDDEN}},
        {"refs": json.dumps({"options": [option]})},
        {"body": "Secret numbers", "refs": " \n" + json.dumps({"body_sources": [HIDDEN]})},
        {"body": "Secret numbers", "refs": " " + json.dumps({"body_sources": ["page:" + fid]})},
    ]
    plain = [{"title": "[urgent] Call"}, {"refs": ("page", 1)}, "Open", None, 3]
    rows = [*_rows(2), *traps, *plain, {"url": "page:" + fid}]
    shown = _shown(api, rows, task)
    with monkeypatch.context() as m:
        m.setattr(files, "_may_change", lambda *a: True)
        assert json.dumps(shown) == json.dumps(_shown(api, rows, task))
    assert shown[-1] == HIDDEN
    for new, old in zip(shown[2 : 2 + len(traps)], traps, strict=True):
        assert new != old and TITLE not in json.dumps(new) and "Secret numbers" not in json.dumps(new), old
    assert shown[:2] == rows[:2] and shown[2 + len(traps) : -1] == plain


def test_a_marked_value_is_cleaned_though_it_names_no_denied_page(api, denied):
    _, task = denied
    clean = _rows(2)
    for marked, expected in (
        ({"options": [{"label": TITLE}, {"label": "Yes"}]}, {"options": [HIDDEN, {"label": "Yes"}]}),
        ({"answers": {"q": [TITLE, "Yes"]}}, {"answers": {"q": ["Yes"]}}),
        ({"text": "Which?", "source": HIDDEN}, HIDDEN),
        (
            {"recommend": {"do": TITLE}, "options": [{"label": "Yes"}]},
            {"recommend": None, "options": [{"label": "Yes"}]},
        ),
    ):
        assert _shown(api, marked, task) == expected
        assert json.loads(_shown(api, json.dumps(marked), task)) == expected
        shown = _shown(api, [*clean, marked], task)
        assert shown == [*clean, expected]
        assert shown[0] is clean[0] and shown[1] is clean[1]
    # A recommendation alone marks nothing: the value is answered as it is.
    alone = {"recommend": {"do": TITLE}}
    assert _shown(api, alone, task) is alone


IDS = ["human:ana", "bot:ops", "bot:a-b_c.d", "keeper", "bot:keeper"]
NOT_IDS = ["", "human:", "bot:", "Keeper", "keeper ", " human:ana", "human:ana ", "human:ana\n", "human:a.", "xbot:a"]


def test_an_actor_id_is_recognised_as_before():
    for value in [*IDS, *NOT_IDS, "team:ops", "human:é", None, 3, True, ["human:ana"], {"id": "bot:ops"}, ("keeper",)]:
        old = isinstance(value, str) and (value in ("keeper", "bot:keeper") or names.ID.fullmatch(value) is not None)
        assert names._is_id(value) is old is (value in IDS), repr(value)


def test_an_answer_names_the_same_actors_wherever_they_are(api, monkeypatch):
    monkeypatch.setattr(names, "_takes_names", lambda request: True)
    request = SimpleNamespace(method="GET", state=SimpleNamespace(identity=CARA))
    encode = names.encoder(api.app.state.store, request)
    with api.app.state.store.read() as c:
        known = names.lookup(c, ["human:ana", "human:ben", "keeper", "bot:keeper"])
    assert known["keeper"] == known["bot:keeper"] == "Tico" and len(known) == 4
    payload = {
        "owner_id": "human:ana",
        "actor": "keeper",
        "status_by": "bot:keeper",
        "requester": "Ana",
        "title": "human:cara",
        "waits": [{"who": "human:ben", "by": None}, {"rows": [{"owner": "human:ana", "author": ["human:ana"]}]}],
        "owners": ["human:ana", "human:ben"],
    }
    before = copy.deepcopy(payload)
    ana, ben = known["human:ana"], known["human:ben"]
    assert json.loads(encode(payload, 200, {})) == {
        **before,
        "owner_name": ana,
        "actor_name": "Tico",
        "status_by_name": "Tico",
        "waits": [
            {"who": "human:ben", "by": None},
            {"rows": [{"owner": "human:ana", "author": ["human:ana"], "owner_name": ana}]},
        ],
        "owner_names": [ana, ben],
        "actors": known,
    }
    assert payload == before


def test_an_etag_is_weak_24_hex_and_of_the_content_alone():
    rows = _rows(3)
    tag = task_reads.etag("tasks", rows, None)
    assert re.fullmatch(r'W/"[0-9a-f]{24}"', tag)
    assert tag == task_reads.etag("tasks", [dict(reversed(row.items())) for row in rows], None)
    rows[1]["turn"]["reason"] = "Changed"
    assert tag != task_reads.etag("tasks", rows, None)
