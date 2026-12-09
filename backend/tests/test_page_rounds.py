"""A page that comes back (backend/page_rounds.py, spec #263): what a bot says with a new version (`changed`,
`answered`, its note) and the rounds the decision view draws its right side and review history
from. Synthetic rows only (backend/tests/helpers/engine.py); Jev is recorded directly, never a model."""

import json

import pytest

from backend import answers as A
from backend import file_library
from backend import page_rounds as PR
from backend import pipeline_judges as J
from backend import task_pages as P
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import headers
from backend.tests.helpers.page_requirement import _page, _pipeline, _say, _task, _v

ANA, WRITER = X.ANA, "bot:writer"
NOTE = (
    "The table of evidence is missing its sources, and the second section repeats the first one almost word for word, "
    "so cut it. Also the phone picture is cropped."
)

# Longer than the 2,000 characters a page note was once held to: a note has no cap of its own now.
LONG = " ".join(["The importer reads each row, keeps its source and skips the duplicates."] * 40)


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    return company


@pytest.fixture
def c(store):
    with store.transaction() as conn:
        for slug in ("writer", "reviewer", "manager"):
            X.bot(conn, slug)
        yield conn


def _attach(c, row, ref, **said):
    return P.attach(c, row["id"], "Spec page", ref, WRITER, seen_version=_v(c, row), **said)


def _refused(text):
    return pytest.raises(H.Refused, match=text)


def test_parse_answered_takes_the_point_before_the_last_done_and_the_why_after():
    assert PR.parse_answered("Sources on the evidence table: done, each row links its query") == {
        "point": "Sources on the evidence table",
        "done": True,
        "why": "each row links its query",
    }
    assert PR.parse_answered("Phone picture: cropped: Not done, the shot needs a person's phone") == {
        "point": "Phone picture: cropped",
        "done": False,
        "why": "the shot needs a person's phone",
    }
    for bad in ("done", "Sources: finished, yes", "Sources: done", ": done, why", "Sources done, why"):
        assert PR.parse_answered(bad) is None, bad


@pytest.mark.parametrize(
    ("entry", "point", "why"),
    [
        ("Sources: not done, follow-up - done - see logs", "Sources", "follow-up - done - see logs"),
        ("Docs: not done, needs a well-done, polished page", "Docs", "needs a well-done, polished page"),
    ],
)
def test_an_answer_in_the_colon_form_keeps_its_status_when_its_why_has_a_separator_and_done(entry, point, why):
    assert PR.parse_answered(entry) == {"point": point, "done": False, "why": why}
    saying, refused = PR.said(None, None, [entry])
    assert refused is None
    assert saying["answered"] == [{"point": point, "done": False, "why": why}]


def test_a_flexible_answer_takes_the_first_status_so_its_why_cannot_flip_it():
    assert PR.parse_answered("Sources - not done - follow-up; done; later") == {
        "point": "Sources",
        "done": False,
        "why": "follow-up; done; later",
    }


@pytest.mark.parametrize(
    ("entry", "point", "done", "why"),
    [
        (
            "Docs — not done — earlier answer was: done, but reverted",
            "Docs",
            False,
            "earlier answer was: done, but reverted",
        ),
        (
            "Docs - done - the old check said: not done, and is now fixed",
            "Docs",
            True,
            "the old check said: not done, and is now fixed",
        ),
        ("Docs; done; reviewer wrote: not done, so rechecked", "Docs", True, "reviewer wrote: not done, so rechecked"),
        ("Docs; not done; fix: done, later", "Docs", False, "fix: done, later"),
    ],
)
def test_a_flexible_answer_whose_why_has_a_colon_status_keeps_its_own_point_status_and_why(entry, point, done, why):
    assert PR.parse_answered(entry) == {"point": point, "done": done, "why": why}
    saying, refused = PR.said(None, None, [entry])
    assert refused is None
    assert saying["answered"] == [{"point": point, "done": done, "why": why}]


def test_an_answer_whose_first_status_is_in_the_colon_form_still_reads_to_the_last_colon_status():
    assert PR.parse_answered("Docs: done, then Phone: not done, needs a phone") == {
        "point": "Docs: done, then Phone",
        "done": False,
        "why": "needs a phone",
    }


@pytest.mark.parametrize("separator", ["-", "—", ";", ","])
def test_parse_answered_accepts_flexible_separators(separator):
    assert PR.parse_answered(f"Sources {separator} done {separator} links added") == {
        "point": "Sources",
        "done": True,
        "why": "links added",
    }


def test_an_attach_keeps_what_the_bot_said_and_rounds_show_each_version_with_its_answers_and_jev(c, store):
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    fid, _ = _page(c, store)
    _say(c, _attach(c, row, "page:" + fid, note="First draft"), "unsure", "Can't tell who uses it")
    A.answer(c, row["id"], rid, ANA, "no", NOTE)
    _page(c, store, "<h1>Spec</h1><p>Build the importer, with sources.</p>", fid=fid)
    made = _attach(
        c,
        row,
        "page:" + fid,
        changed=["Sources on every evidence row", "  Cut the repeated second section  "],
        answered=[
            "Sources on the evidence table: done, each row links its query",
            "Repeated section: done, cut",
            "Phone picture: not done, needs a person's phone",
        ],
    )
    _say(c, made, "met", "Clear and complete")
    event = c.execute(
        "SELECT data FROM history_events WHERE subject_id=? AND kind='page_attached' ORDER BY created_at DESC, id DESC",
        (row["id"],),
    ).fetchone()
    data = json.loads(event[0])
    assert data["changed"] == ["Sources on every evidence row", "Cut the repeated second section"]
    assert data["answered"][2] == {"point": "Phone picture", "done": False, "why": "needs a person's phone"}

    one, two = PR.rounds(c, row["id"], rid)
    assert (one["version"], one["replaced"], one["note"], one["changed"]) == (1, True, "First draft", [])
    assert one["jev"] == {"verdict": "unsure", "reason": "Can't tell who uses it"}
    assert [(a["by"], a["answer"], a["note"]) for a in one["answers"]] == [(ANA, "no", NOTE)]
    assert (two["version"], two["replaced"], two["answers"]) == (2, False, [])
    assert two["jev"] == {"verdict": "met", "reason": "Clear and complete"}, "no p-value, only the verdict and reason"
    assert [p["done"] for p in two["answered"]] == [True, True, False]
    A.answer(c, row["id"], rid, ANA, "ok")
    assert [a["answer"] for a in PR.rounds(c, row["id"], rid)[1]["answers"]] == ["ok"]


def test_a_version_jev_has_not_judged_has_no_verdict_and_another_requirement_has_no_rounds(c, store):
    rid = _pipeline(c)
    row = _task(c)
    fid, _ = _page(c, store)
    _attach(c, row, "page:" + fid)
    (only,) = PR.rounds(c, row["id"], rid)
    assert only["jev"] == {"verdict": None, "reason": ""} and only["note"] == "" and only["answered"] == []
    assert PR.rounds(c, row["id"], "no-such-requirement") == []


_OLD_REASON = {
    "met": "Jev found it meets the check (p {p:.2f}): {check}",
    "not_met": "Jev found it does not meet the check (p {p:.2f}): {check}",
    "unsure": "Jev could not tell whether it meets the check (p {p:.2f}, between 0.2 and 0.75): {check}",
}


@pytest.mark.parametrize(
    ("verdict", "p", "shown"),
    [
        ("met", 0.81, "Jev found it meets the check: States the goal and who it is for"),
        ("not_met", 0.12, "Jev found it does not meet the check: States the goal and who it is for"),
        ("unsure", 0.73, "Jev could not tell whether it meets the check: States the goal and who it is for"),
    ],
)
def test_jev_reason_on_the_chip_drops_the_p_value_jev_writes(verdict, p, shown):
    """Validate on rc.27: the chip showed 'Jev found it meets the check (p 0.81): ...'. Verdicts stored before Jev
    named parts still carry that sentence; the chip shows it without the '(p ...)' part. A reason Jev writes now has
    no p-value and reaches the chip as it is."""
    stored = _OLD_REASON[verdict].format(p=p, check="States the goal and who it is for")
    assert PR._jev({"verdict": verdict, "reasons": stored}) == {"verdict": verdict, "reason": shown}
    assert PR._jev({"verdict": verdict, "reasons": "Clear (and complete)"})["reason"] == "Clear (and complete)"
    own = _OLD_REASON[verdict].format(p=p, check="Cites the rate (p 0.05) for each claim")
    assert PR._jev({"verdict": verdict, "reasons": own})["reason"].endswith(": Cites the rate (p 0.05) for each claim")
    now = J.reason_for(verdict, "Spec page")
    assert "(p " not in now and PR._jev({"verdict": verdict, "reasons": now})["reason"] == now


def test_an_attach_accepts_quotes_and_longer_bullets_but_enforces_the_new_limits(c, store):
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    fid, _ = _page(c, store)
    _say(c, _attach(c, row, "page:" + fid), "unsure", "Can't tell")
    A.answer(c, row["id"], rid, ANA, "no", NOTE)
    _page(c, store, "<p>v2</p>", fid=fid)
    quoted = "You wrote: the table of evidence is missing its sources, and the second section repeats the first one"
    for said, why in (
        ({"changed": [f"Change {i}" for i in range(16)]}, "at most 15 lines"),
        ({"changed": ["x" * 501]}, "at most 500 characters"),
        ({"answered": [f"Point {i}: done, ok" for i in range(13)]}, "at most 12 points"),
        ({"answered": ["Sources: done, " + "x" * 986]}, "at most 1000 characters"),
    ):
        with _refused(why):
            _attach(c, row, "page:" + fid, **said)
    assert [r["version"] for r in PR.rounds(c, row["id"], rid)] == [1]

    note = quoted + " " + "x" * (2499 - len(quoted))  # over the old 2,000-character cap
    changed = ["x" * 250 + "\n" + "y" * 249, *[f"Change {i}: {quoted}" for i in range(14)]]
    why = quoted + " " + "x" * (983 - len(quoted))
    assert (
        _attach(
            c,
            row,
            "page:" + fid,
            note=note,
            changed=changed,
            answered=[f"Sources — done; {why}", "Sources added, see the table", "   "],
        )["version"]
        == 2
    )
    latest = PR.rounds(c, row["id"], rid)[-1]
    assert latest["note"] == note and len(note) == 2500
    assert latest["changed"] == [changed[0].replace("\n", " "), *changed[1:]]
    assert latest["answered"] == [
        {"point": "Sources", "done": True, "why": why},
        {"point": "Sources added, see the table", "done": None, "why": ""},
    ]


def test_the_rounds_route_reads_for_a_task_reader_and_the_attach_route_takes_the_new_fields(api, monkeypatch):
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as conn:
        for slug in ("writer", "manager"):
            X.bot(conn, slug)
        rid = _pipeline(conn, person=ANA)
        row = _task(conn)
        fid, _ = _page(conn, store)
    r = api.post(
        f"/api/v2/tasks/{row['id']}/pages",
        json={
            "requirement": "Spec page",
            "page": "page:" + fid,
            "note": "First draft for the importer. " + LONG,
            "changed": ["Wrote the importer spec"],
            "answered": [],
        },
        headers=headers("ana-test"),
    )
    assert r.status_code == 200, r.text
    got = api.get(f"/api/v2/tasks/{row['id']}/asks/{rid}/rounds", headers=headers("ana-test"))
    assert got.status_code == 200, got.text
    assert got.json()["notices"] == [], "nothing besides Jev while no commits or conflict came"
    (only,) = got.json()["rounds"]
    assert (only["version"], only["note"], only["changed"]) == (
        1,
        "First draft for the importer. " + LONG,
        ["Wrote the importer spec"],
    )
    # The notices the standing keeps (new commits, a merge conflict) reach the decision view through this route.
    monkeypatch.setattr(PR, "notices", lambda conn, task_id, requirement_id: ["New commits since Ana's OK."])
    again = api.get(f"/api/v2/tasks/{row['id']}/asks/{rid}/rounds", headers=headers("ana-test"))
    assert again.json()["notices"] == ["New commits since Ana's OK."]
    with store.transaction() as conn:
        conn.execute("UPDATE tasks SET private=1 WHERE id=?", (row["id"],))
    hidden = api.get(f"/api/v2/tasks/{row['id']}/asks/{rid}/rounds", headers=headers("cara-test"))
    assert hidden.status_code in (403, 404), hidden.text


def test_tico_task_attach_sends_changed_and_answered_with_a_page(monkeypatch):
    from clients import hubcli, remotecli

    sent = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, path, **query):
            return {"actor": "bot:writer", "kind": "bot"}

        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            sent.append((method, path, body))
            return {"task": {}}

        def post(self, path, body=None, key=None):
            return self.call("POST", path, body)

    monkeypatch.setattr(remotecli, "Client", Client)
    monkeypatch.setenv("HUB_API_URL", "https://hub.example.test")
    argv = ["task", "attach", "T-1", "page:file-abc@3", "--req", "Spec page", "--version", "4"]
    argv += ["--changed", "Sources on every row", "--changed", "Cut the repeated section"]
    argv += ["--answered", "Sources: done, each row links its query", "--note", "Version 3"]
    remotecli.run(hubcli.parser().parse_args(argv))
    assert sent[-1] == (
        "POST",
        "tasks/T-1/pages",
        {
            "requirement": "Spec page",
            "page": "page:file-abc@3",
            "version": 4,
            "note": "Version 3",
            "changed": ["Sources on every row", "Cut the repeated section"],
            "answered": ["Sources: done, each row links its query"],
        },
    )


def test_a_check_that_failed_says_the_decision_model_could_not_check_it():
    assert PR._jev({"verdict": "failed", "last_error": "no model"})["reason"] == (
        "Decision model couldn't check this: no model"
    )
    assert PR._jev({"verdict": "failed", "last_error": ""})["reason"] == "Decision model couldn't check this"


# FV-17 bug 9: the search backfill indexes the title a file has when it writes, not the one it read before reading the
# bytes (backend/file_library.py backfill), and a page's rounds keep a version attached again after another version as
# a round of its own (backend/page_rounds.py rounds). Synthetic rows only; Jev is recorded directly, never a model.
WRITER = "bot:writer"


def _indexed_title(store, fid):
    with store.read() as c:
        found = c.execute(
            "SELECT t.title FROM file_text t JOIN file_text_state s ON s.doc=t.rowid WHERE s.file_id=?", (fid,)
        ).fetchone()
    return found[0] if found else None


def test_a_file_renamed_while_the_backfill_reads_its_bytes_is_indexed_by_its_new_title(store):
    with store.transaction() as c:
        X.bot(c, "writer")
        fid, _ = _page(c, store)
    real_get = store.blobs.get

    def renamed_meanwhile(digest):
        # A person renames the file after the backfill read its row and before it writes the index: retitle finds no
        # indexed text yet, so only the backfill's own write can carry the new name.
        with store.transaction() as c:
            c.execute("UPDATE bot_files SET title='Importer plan' WHERE id=?", (fid,))
            file_library.retitle(c, fid, "Importer plan")
        return real_get(digest)

    store.blobs.get = renamed_meanwhile
    try:
        assert file_library.backfill(store, store.blobs) >= 1
    finally:
        store.blobs.get = real_get
    assert _indexed_title(store, fid) == "Importer plan"


def _attach_fv17(c, row, ref):
    return P.attach(c, row["id"], "Spec page", ref, WRITER, seen_version=_v(c, row))


def test_a_version_attached_again_after_another_is_a_round_of_its_own(c, store):
    """v1, then v2, then v1 again (rolled back): three rounds in that order, each with its own verdict, not v1's first
    round taking the third attach and v2 shown as the newest."""
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    fid, _ = _page(c, store)
    _say(c, _attach_fv17(c, row, "page:" + fid), "not_met", "Sources missing")
    _page(c, store, "<h1>Spec</h1><p>Build the importer, with sources.</p>", fid=fid)
    _say(c, _attach_fv17(c, row, f"page:{fid}@2"), "met", "Clear")
    _attach_fv17(c, row, f"page:{fid}@1")
    rounds = PR.rounds(c, row["id"], rid)
    assert [(r["version"], r["replaced"]) for r in rounds] == [(1, True), (2, True), (1, False)]
    assert [r["jev"]["verdict"] for r in rounds] == ["not_met", "met", "not_met"]


def test_a_version_attached_again_after_another_keeps_each_rounds_own_note(c, store):
    """v1 with its note, v2, then v1 again with a new note: each v1 round shows what was said when it was attached."""
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    fid, _ = _page(c, store)
    P.attach(c, row["id"], "Spec page", "page:" + fid, WRITER, seen_version=_v(c, row), note="First draft")
    _page(c, store, "<h1>Spec</h1><p>Build the importer, with sources.</p>", fid=fid)
    _attach_fv17(c, row, f"page:{fid}@2")
    P.attach(c, row["id"], "Spec page", f"page:{fid}@1", WRITER, seen_version=_v(c, row), note="Back to the first")
    rounds = PR.rounds(c, row["id"], rid)
    assert [(r["version"], r["note"]) for r in rounds] == [(1, "First draft"), (2, ""), (1, "Back to the first")]


def test_a_page_attached_again_after_another_page_is_a_round_of_its_own(c, store):
    """A, then page B beside it, then A's same version again (a new commit to judge it against): the second A attach
    comes after another attach, so it is a round of its own, not folded into A's first one."""
    rid = _pipeline(c, who_oks="people_only")
    row = _task(c)
    a, _ = _page(c, store)
    b, _ = _page(c, store, "<h1>Spec</h1><p>Build the exporter.</p>")
    _attach_fv17(c, row, "page:" + a)
    P.attach(c, row["id"], "Spec page", "page:" + b, WRITER, seen_version=_v(c, row), add=True)
    P.attach(c, row["id"], "Spec page", f"page:{a}@1", WRITER, seen_version=_v(c, row), add=True)
    assert [(r["file_id"], r["version"]) for r in PR.rounds(c, row["id"], rid)] == [(a, 1), (b, 1), (a, 1)]
