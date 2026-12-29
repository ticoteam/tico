"""The busiest list reads cost what changed: GET /api/v2/tasks answers an unchanged list's 304 before it reads a row,
GET /api/v2/pipelines reads every pipeline's rows, stages and requirements together and GET /api/v2/notes each page's
sources together (the same statements for 3 rows as for 9), and the pipelines and tags lists answer 304 when nothing
changed. Live on TIDY (Dec 2026): /tasks 45.8k s a day, /pipelines 377 statements and /notes 749 a request.

Fictional company only (backend/tests/helpers)."""

import json
import re
from collections import Counter
from datetime import timedelta

from backend import hubdb as H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.task_privacy_reads import traced

STAGES = (
    {"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "person": X.ANA, "line": "OK the build"}]},
)


def _read(api, path, tag=None, token="ana-test"):
    return api.get("/api/v2/" + path, headers={**headers(token), **({"If-None-Match": tag} if tag else {})})


def _shapes(statements):
    """Each statement with its values taken out, counted."""
    return Counter(re.sub(r"'(?:[^']|'')*'|\b\d+\b|\?", "?", " ".join(s.split())) for s in statements)


def _row_reads(api, monkeypatch, path, tag):
    """The response to a read of `path` with If-None-Match `tag`, and how many times it read task rows (H.tasks)."""
    calls = []
    real = H.tasks
    monkeypatch.setattr(H, "tasks", lambda *a, **kw: calls.append(1) or real(*a, **kw))
    try:
        return _read(api, path, tag), len(calls)
    finally:
        monkeypatch.setattr(H, "tasks", real)


def test_an_unchanged_task_list_is_a_304_before_any_row_is_read(api, monkeypatch, time_machine):
    """The ETag's first part is the change marks a row can move with: while they hold, the 304 reads no row. A change
    to a task listed answers in full; a change elsewhere, or the next minute, reads the rows and is still a 304 when
    they are the same."""
    time_machine.move_to(H.parse_ts(H.now()), tick=False)
    mine = post(api, "tasks", {"owner": "ops", "title": "Check the backups", "body": "Please."})
    other = post(api, "tasks", {"owner": "assistant", "title": "Plan the offsite", "body": "Soon."})
    path = "tasks?owner=ops&status=open&counts=stage"
    first, reads = _row_reads(api, monkeypatch, path, None)
    assert first.status_code == 200 and reads > 0
    tag = first.headers["etag"]
    again, reads = _row_reads(api, monkeypatch, path, tag)
    assert (again.status_code, again.content, again.headers["etag"], reads) == (304, b"", tag, 0)
    # Another query of the same rows is another tag.
    assert _read(api, path + "&brief=true", tag).status_code == 200
    # A change to another task: the rows are read again, and are the same.
    post(api, "tasks/" + other["id"], {"version": other["version"], "title": "Plan the offsite in May"})
    elsewhere, reads = _row_reads(api, monkeypatch, path, tag)
    assert elsewhere.status_code == 304 and reads > 0 and elsewhere.headers["etag"] != tag
    tag = elsewhere.headers["etag"]
    assert _row_reads(api, monkeypatch, path, tag)[1] == 0
    # The next minute: read again (a due date may have passed), the same rows.
    time_machine.shift(timedelta(seconds=61))
    later, reads = _row_reads(api, monkeypatch, path, tag)
    assert later.status_code == 304 and reads > 0
    # A change to a task listed answers in full.
    post(api, "tasks/" + mine["id"], {"version": mine["version"], "title": "Check the backups twice"})
    changed = _read(api, path, later.headers["etag"])
    assert changed.status_code == 200 and "Check the backups twice" in changed.text


def test_a_task_list_304_ends_when_the_readers_access_or_a_teammates_does(api):
    """Neither a grant taken away nor a teammate hidden leaves a reader on a list kept from before."""
    from backend.tests.helpers.api import restrict

    task = post(api, "tasks", {"owner": "ops", "title": "Check the backups", "body": "Please."})
    tag = _read(api, "tasks?status=open", token="cara-test").headers["etag"]
    assert _read(api, "tasks?status=open", tag, token="cara-test").status_code == 304
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    hidden = _read(api, "tasks?status=open", tag, token="cara-test")
    assert hidden.status_code == 200 and task["id"] not in hidden.text
    tag = hidden.headers["etag"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO teammate_accesses (id,target_type,target_id,access,revision,updated_by,created_at,updated_at) "
            "VALUES ('ta1','human','ben',?,1,'human:ana',?,?)",
            (json.dumps({"see": {"everyone": True}}), H.now(), H.now()),
        )
    assert _read(api, "tasks?status=open", tag, token="cara-test").headers["etag"] != tag


def test_the_pipelines_list_reads_the_same_statements_however_many_pipelines(api):
    """Each pipeline's row, stages and stage requirements are read with every other pipeline's, and who may change
    them once (live: 377 statements a list, about ten a pipeline)."""
    store = api.app.state.store
    with store.transaction() as c:
        for k in range(3):
            X.pipeline(c, f"few-{k}", f"Few {k}", STAGES)
    get(api, "pipelines")  # the shared roster rows, read once for every snapshot after
    few, statements = traced(api, lambda: get(api, "pipelines"))
    with store.transaction() as c:
        for k in range(6):
            X.pipeline(c, f"many-{k}", f"Many {k}", STAGES)
    many, more = traced(api, lambda: get(api, "pipelines"))
    assert len(many["pipelines"]) == len(few["pipelines"]) + 6
    assert len(more) == len(statements), _shapes(more) - _shapes(statements)
    record = next(p for p in many["pipelines"] if p["id"] == "many-0")
    assert [s["name"] for s in record["stages"]] == ["Build", "Review"]
    assert [r["kind"] for r in record["stages"][1]["requirements"]] == ["ok"]
    assert record["may_change"] is True and record["may_choose_manager"] is True
    member = get(api, "pipelines", "cara-test")
    assert {p["may_change"] for p in member["pipelines"]} == {False}


def test_the_pipelines_and_tags_lists_are_a_304_while_they_hold(api):
    for path in ("pipelines", "tags"):
        first = _read(api, path)
        tag = first.headers["etag"]
        again = _read(api, path, tag)
        assert (again.status_code, again.content, again.headers["etag"]) == (304, b"", tag), path
        # Another person's answer is another tag, even when its words are the same.
        assert _read(api, path, tag, token="ben-test").status_code == 200, path
    tag = _read(api, "pipelines").headers["etag"]
    with api.app.state.store.transaction() as c:
        X.pipeline(c, "launch", "Launch", STAGES)
    assert _read(api, "pipelines", tag).status_code == 200
    tag = _read(api, "tags").headers["etag"]
    post(api, "tags", {"key": "launch", "label": "Launch"})
    changed = _read(api, "tags", tag)
    assert changed.status_code == 200 and "launch" in changed.text


def test_the_notes_list_reads_its_sources_together_however_many_notes(api, monkeypatch):
    """Each copied note is read only while its bot and the asker read its source: every source message, its thread and
    root and both memberships are read for the page together (live: 749 statements a page), and the asker still sees
    only what they read."""
    from backend import wake_rules
    from backend.tests.helpers.threads_note_boundaries import bot_says, new_thread

    real = wake_rules.always_wakes
    # A bot's @mention of another bot waits as a note (test_threads_note_boundaries does the same).
    monkeypatch.setattr(
        wake_rules, "always_wakes", lambda *a, **kw: None if real(*a, **kw) == "mention" else real(*a, **kw)
    )

    def private_notes(n):
        for k in range(n):
            thread = new_thread(api, members=("human:ben", "bot:cpo", "bot:ops"), token="ben-test")
            bot_says(api, thread, f"@cpo Zebrawire {k}")

    # Warm the shared roster before adding notes. Each batch of new notes invalidates source provenance.
    get(api, "notes?to=cpo", "ben-test")
    private_notes(3)
    few_cold, cold_few = traced(api, lambda: get(api, "notes?to=cpo", "ben-test"))
    few, warm_few = traced(api, lambda: get(api, "notes?to=cpo", "ben-test"))
    private_notes(6)
    many_cold, cold_many = traced(api, lambda: get(api, "notes?to=cpo", "ben-test"))
    many, warm_many = traced(api, lambda: get(api, "notes?to=cpo", "ben-test"))
    assert (
        sum("Zebrawire" in n["text"] for n in many_cold["notes"])
        == sum("Zebrawire" in n["text"] for n in many["notes"])
        == sum("Zebrawire" in n["text"] for n in few_cold["notes"]) + 6
        == sum("Zebrawire" in n["text"] for n in few["notes"]) + 6
    )
    assert len(cold_many) == len(cold_few), _shapes(cold_many) - _shapes(cold_few)
    assert len(warm_many) == len(warm_few), _shapes(warm_many) - _shapes(warm_few)
    # Cold source provenance adds at most one batched meeting-provenance read.
    assert len(cold_many) <= len(warm_many) + 1, _shapes(cold_many) - _shapes(warm_many)
    assert not [n for n in get(api, "notes?to=cpo", "cara-test")["notes"] if "Zebrawire" in n["text"]]
