"""Wave 41D: a finished run's step counts and a task's history are read from their rows once and shared between requests,
and no reader is given what they may not read, or what was rewritten since."""

from contextlib import contextmanager

import pytest

from backend import counsel, credential_cards, hubdb_history, turns
from backend import task_privacy as privacy
from backend.auth import Identity
from backend.entities import erase, store as entities
from backend.store import H, encode
from backend.tests.helpers.api import get, restrict
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
AT = "2026-01-05T10:00:00.000Z"
PAGE = "file-" + "a" * 24
END = "2026-01-05T10:05:00.000Z"


def _run(c, aid, mid, steps, state="completed", ended=END):
    """Ops's run `aid` for the message `mid`, which called one tool per item of `steps`."""
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
        ("job-" + aid, mid, AT, aid),
    )
    c.execute(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
        "started_at,finished_at) VALUES(?,?,'ops','rn',0,?,?,?,?,?,?)",
        (aid, "job-" + aid, aid, state, AT, AT, AT, ended),
    )
    for item in steps:
        _step(c, aid, item)


def _step(c, aid, item, **extra):
    seq = c.execute("SELECT count(*)+1 FROM attempt_events WHERE attempt_id=?", (aid,)).fetchone()[0]
    c.execute(
        "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,'tool',?,?)",
        (aid, seq, encode({"tool": "Bash", "item_id": item, "status": "started", **extra}), AT),
    )


@pytest.fixture
def scene(api):
    """Ana's task for ops, a private task of Ben's, a public one, and `add`, which files a run and ops's reply to it."""
    store = api.app.state.store
    with store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"everyone": True}, write={"people": ["ana"]})
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (H.now(),)
        )
        tid = H.task_create(c, ANA.actor, "Release", "Checklist", "bot:ops", lint=False)["id"]
        private = H.task_create(c, BEN.actor, "Hiring", "Private.", BEN.actor, private=True, lint=False)["id"]
        public = H.task_create(c, BEN.actor, "Launch", "Public.", BEN.actor, lint=False)["id"]

    def add(aid, steps, **kwargs):
        with store.transaction() as c:
            asked = H.task_comment(c, ANA.actor, tid, "Please ship " + aid, wake=False)["id"]
            _run(c, aid, asked, steps, **kwargs)
            H.task_comment(c, "bot:ops", tid, "Shipped " + aid, wake=False, extra_refs={"turn_id": aid})

    return {"api": api, "store": store, "tid": tid, "private": private, "public": public, "add": add}


@contextmanager
def _statements(c):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _shown(comments):
    """{run: (steps, tool calls)} of ops's replies; the message a run answered has a `run` too, without its counts."""
    return {
        m["refs"]["turn_id"]: (m["run"]["steps"], m["run"]["tool_calls"])
        for m in comments
        if (m.get("refs") or {}).get("turn_id")
    }


def _counts(scene, who=ANA):
    """({run: (steps, tool calls)} on the task as `who` reads it, how many reads of the steps it took)."""
    auth = scene["api"].app.state.auth
    with scene["store"].read_transaction() as c:
        comments = H.task_comments(c, scene["tid"], actor=privacy.actor(who))
        with _statements(c) as seen:
            turns.annotate(c, auth, who, comments, filtered=True)
    return _shown(comments), sum("FROM attempt_events" in statement for statement in seen)


def test_finished_runs_are_counted_once_even_with_no_step(scene):
    scene["add"]("two", ["call-1", "call-2"])
    scene["add"]("none", [])
    assert _counts(scene) == ({"two": (2, 2), "none": (0, 0)}, 1)
    assert _counts(scene) == ({"two": (2, 2), "none": (0, 0)}, 0)
    assert _counts(scene, BEN) == ({"two": (2, 2), "none": (0, 0)}, 0)


@pytest.mark.parametrize("state, ended", [("running", None), ("expired", END)])
def test_a_run_that_may_still_get_output_is_read_every_time(scene, state, ended):
    scene["add"]("open", ["call-1"], state=state, ended=ended)
    assert _counts(scene) == ({"open": (1, 1)}, 1)
    with scene["store"].transaction() as c:
        _step(c, "open", "call-2")
    assert _counts(scene) == ({"open": (2, 2)}, 1)


def test_each_reader_gets_the_count_of_the_steps_they_may_read(scene):
    scene["add"]("mixed", ["call-1", scene["private"]])
    # Ana may not read the task the second step names: what she is given is not kept for anyone.
    assert _counts(scene, ANA) == ({"mixed": (1, 1)}, 1)
    assert _counts(scene, BEN) == ({"mixed": (2, 2)}, 1)
    assert _counts(scene, BEN) == ({"mixed": (2, 2)}, 0)
    # The whole count is kept now, and she still gets hers.
    assert _counts(scene, ANA) == ({"mixed": (1, 1)}, 1)
    assert _counts(scene, BEN) == ({"mixed": (2, 2)}, 0)


def test_a_task_made_private_leaves_a_kept_count_at_once(scene):
    scene["add"]("named", ["call-1", scene["public"]])
    assert _counts(scene, ANA) == ({"named": (2, 2)}, 1)
    assert _counts(scene, ANA) == ({"named": (2, 2)}, 0)
    with scene["store"].transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (scene["public"],))
    assert _counts(scene, ANA) == ({"named": (1, 1)}, 1)
    assert _counts(scene, BEN)[0] == {"named": (2, 2)}


def test_a_run_naming_a_page_or_a_meeting_is_read_every_time(scene):
    scene["add"]("page", ["call-1"])
    scene["add"]("meeting", ["call-1"])
    with scene["store"].transaction() as c:
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
            "VALUES(?,'ops','bot','page:p','P','page','text/html','p.html',?,?)",
            (PAGE, AT, AT),
        )
        c.execute("INSERT INTO pages(file_id,created_at,updated_at) VALUES(?,?,?)", (PAGE, AT, AT))
        _step(c, "page", "call-2", file_id=PAGE)
        _step(c, "meeting", "call-2", live_meeting={"meeting_id": "m-1"})
    first, reads = _counts(scene)
    assert first["meeting"] == (2, 2) and reads == 1
    assert _counts(scene) == (first, 1)
    with scene["store"].read() as c:
        assert not c.row_cache.values["step_counts"]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE row_clock SET value=value+1 WHERE name='page_identities'",
        "UPDATE row_clock SET value=value+1 WHERE name='refs'",
        "UPDATE attempts SET finished_at='2026-01-05T10:09:00.000Z' WHERE id='two'",
        "UPDATE attempts SET state='interrupted' WHERE id='two'",
    ],
)
def test_a_moved_clock_or_another_end_drops_the_kept_counts(scene, change):
    scene["add"]("two", ["call-1", "call-2"])
    _counts(scene)
    assert _counts(scene)[1] == 0
    with scene["store"].transaction() as c:
        c.execute(change)
    assert _counts(scene) == ({"two": (2, 2)}, 1)


def test_a_new_message_or_another_run_keeps_the_kept_counts(scene):
    def provenance():
        with scene["store"].read() as c:
            return c.execute("SELECT value FROM provenance_clock").fetchone()[0]

    scene["add"]("two", ["call-1", "call-2"])
    _counts(scene)
    before = provenance()
    with scene["store"].transaction() as c:
        asked = H.task_comment(c, ANA.actor, scene["tid"], "Any news?", wake=False)["id"]
        _run(c, "other", asked, ["call-1"], state="running", ended=None)
    assert provenance() > before
    assert _counts(scene) == ({"two": (2, 2)}, 0)


def test_a_task_that_comes_to_exist_under_a_named_id_leaves_a_kept_count(scene):
    scene["add"]("named", ["call-1", "task-later"])
    assert _counts(scene, ANA) == ({"named": (2, 2)}, 1)
    assert _counts(scene, ANA) == ({"named": (2, 2)}, 0)
    with scene["store"].transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,title,private,requester_id,owner_id,created_at,updated_at) VALUES(?,?,1,?,?,?,?)",
            ("task-later", "Hiring", BEN.actor, BEN.actor, AT, AT),
        )
    assert _counts(scene, ANA) == ({"named": (1, 1)}, 1)
    assert _counts(scene, BEN)[0] == {"named": (2, 2)}


def test_a_redacted_run_and_a_scrubbed_task_are_read_again(scene):
    store, tid = scene["store"], scene["tid"]
    scene["add"]("two", ["call-1", "secret-value-77"])
    _counts(scene)
    assert _counts(scene)[1] == 0
    with store.transaction() as c:
        credential_cards.redact_value(c, ANA, "secret-value-77", "PIN", attempt_id="two")
    assert _counts(scene) == ({"two": (2, 2)}, 1)
    with store.transaction() as c:
        H._task_event(c, tid, ANA.actor, "note", None, "Copied page text", "From the page")
    assert "Copied page text" in [e["new"] for e in _history(scene)[0]]
    with store.transaction() as c:
        counsel.scrub_page_task(c, tid)
    rows, reads = _history(scene)
    assert "Copied page text" not in str(rows) and "From the page" not in str(rows) and reads == 1
    assert _counts(scene)[1] == 1


def test_a_reader_still_on_the_old_rows_cannot_share_them_after_a_rewrite(scene):
    """The rewrite commits while an older snapshot is still being read; what that reader keeps is not given out."""
    store, tid = scene["store"], scene["tid"]
    scene["add"]("two", ["call-1", "call-2"])
    with store.transaction() as c:
        H._task_event(c, tid, ANA.actor, "note", None, "Copied page text")
    auth = scene["api"].app.state.auth
    with store.read_transaction() as old:
        comments = H.task_comments(old, tid, actor=privacy.actor(ANA))
        with store.transaction() as c:
            c.execute("DELETE FROM attempt_events WHERE attempt_id='two' AND seq=2")
            c.execute("UPDATE history_events SET new='Removed' WHERE subject_id=? AND kind='note'", (tid,))
            turns.forget_step_counts(c)
            hubdb_history.forget_task_history(c)
        turns.annotate(old, auth, ANA, comments, filtered=True)
        assert "Copied page text" in [e["new"] for e in H.task_history(old, tid)]
    assert _counts(scene) == ({"two": (1, 1)}, 1)
    assert "Copied page text" not in [e["new"] for e in _history(scene)[0]]


def test_the_kept_entries_are_bounded(scene, monkeypatch):
    monkeypatch.setattr(turns, "STEP_COUNTS_KEPT", 1)
    monkeypatch.setattr(hubdb_history, "HISTORIES_KEPT", 1)
    scene["add"]("one", ["call-1"])
    scene["add"]("two", ["call-1", "call-2"])
    assert _counts(scene)[0] == {"one": (1, 1), "two": (2, 2)}
    _history(scene)
    _history(scene, provenance=True)
    with scene["store"].read() as c:
        assert len(c.row_cache.values["step_counts"]) == 1
        assert list(c.row_cache.values["task_history"]) == [(scene["tid"], True)]


def _history(scene, tid=None, **kwargs):
    """(the task's history, how many reads of its whole rows it took)."""
    with scene["store"].read_transaction() as c, _statements(c) as seen:
        rows = H.task_history(c, tid or scene["tid"], **kwargs)
    return rows, sum("SELECT id, subject_id" in statement for statement in seen)


def _kept_histories(scene):
    """{task: the bytes its kept history is counted as}, oldest first."""
    with scene["store"].read() as c:
        return {tid: entry[2] for (tid, _), entry in c.row_cache.values["task_history"].items()}


def test_the_kept_histories_stay_within_their_bytes(scene, monkeypatch):
    tasks = [scene["tid"], scene["private"], scene["public"]]
    with scene["store"].transaction() as c:
        for tid in tasks:
            H._task_event(c, tid, ANA.actor, "note", None, "\u6f22" * 10_000)  # two bytes a character in memory
    for tid in tasks:
        _history(scene, tid)
    sizes = _kept_histories(scene)
    assert list(sizes) == tasks and min(sizes.values()) > 20_000
    monkeypatch.setattr(hubdb_history, "HISTORIES_BYTES", sum(sizes.values()) - 1)
    _history(scene, tasks[0], provenance=True)  # one more than fits: the oldest go until the rest do
    assert sum(_kept_histories(scene).values()) < sum(sizes.values())
    assert _history(scene, tasks[2])[1] == 0 and _history(scene, tasks[0])[1] == 1


def test_a_history_over_its_own_limit_is_read_each_time_and_pushes_none_out(scene, monkeypatch):
    tid, other = scene["tid"], scene["public"]
    _history(scene, other)
    _history(scene)
    monkeypatch.setattr(hubdb_history, "HISTORY_BYTES", _kept_histories(scene)[tid] + 10_000)
    with scene["store"].transaction() as c:
        H._task_event(c, tid, ANA.actor, "note", None, "x" * 20_000)
    first, reads = _history(scene)
    assert first[-1]["new"] == "x" * 20_000 and reads == 1
    assert _history(scene) == (first, 1)
    assert list(_kept_histories(scene)) == [other] and _history(scene, other)[1] == 0


def test_a_history_is_read_once_and_each_caller_gets_its_own_rows(scene):
    with scene["store"].read() as c:  # outside a snapshot nothing is shared
        plain = H.task_history(c, scene["tid"], provenance=True)
    first, reads = _history(scene, provenance=True)
    assert first == plain and reads == 1
    first[0].pop("data")
    first[0]["field"] = "changed-by-a-caller"
    assert _history(scene, provenance=True) == (plain, 0)
    bare, reads = _history(scene)
    assert reads == 1 and "data" not in bare[0]


def test_a_new_row_or_a_rewritten_one_is_read_again(scene):
    store, tid = scene["store"], scene["tid"]
    _history(scene)
    with store.transaction() as c:
        H._task_event(c, tid, ANA.actor, "note", None, "Added")
    rows, reads = _history(scene)
    assert rows[-1]["new"] == "Added" and reads == 1
    with store.transaction() as c:
        c.execute("UPDATE history_events SET new='Rewritten' WHERE id=?", (rows[-1]["id"],))
        hubdb_history.forget_task_history(c)
    rows, reads = _history(scene)
    assert rows[-1]["new"] == "Rewritten" and reads == 1
    assert _history(scene) == (rows, 0)


def test_a_write_reads_its_own_rows_and_keeps_none_of_them(scene):
    store, tid = scene["store"], scene["tid"]
    scene["add"]("two", ["call-1", "call-2"])
    before = _history(scene)[0]
    with pytest.raises(RuntimeError), store.transaction() as c:
        H._task_event(c, tid, ANA.actor, "note", None, "Never saved")
        c.execute("DELETE FROM attempt_events WHERE attempt_id='two' AND seq=2")
        comments = H.task_comments(c, tid, actor=privacy.actor(ANA))
        turns.annotate(c, scene["api"].app.state.auth, ANA, comments, filtered=True)
        assert _shown(comments) == {"two": (1, 1)}
        assert H.task_history(c, tid)[-1]["new"] == "Never saved"
        assert "step_counts" not in c.row_cache.values
        raise RuntimeError("rolled back")
    assert _history(scene) == (before, 0)
    assert _counts(scene)[0] == {"two": (2, 2)}


def test_an_erased_entity_leaves_a_kept_history(scene):
    store, tid = scene["store"], scene["tid"]
    with store.transaction() as c:
        acme = entities.upsert(c, ANA.actor, "organization", match={"domain": "acme-lights.example"}, name="Acme")["id"]
        H._task_event(c, tid, ANA.actor, "entity_id", None, acme)
    assert acme in str(_history(scene)[0])
    with store.transaction() as c:
        erase.erase(c, ANA.actor, acme, "request")
    assert acme not in str(_history(scene)[0])


def test_a_second_read_of_the_task_page_reads_neither_table_again(scene):
    scene["add"]("two", ["call-1", "call-2"])
    path = f"tasks/{scene['tid']}"
    first = get(scene["api"], path)
    again, seen = traced(scene["api"], lambda: get(scene["api"], path))
    assert (again["events"], again["comments"]) == (first["events"], first["comments"])
    assert not [s for s in seen if "SELECT attempt_id,kind,payload,created_at FROM attempt_events" in s]
    assert not [s for s in seen if "SELECT id, subject_id" in s and "FROM history_events" in s]
