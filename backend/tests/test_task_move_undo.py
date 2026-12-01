"""A move's receipt and its Undo (backend/task_engine.py `_may_push_past`, `_undoes_done`; backend/task_moves_routes.py
`_move_call`): "Move anyway" is offered only when every unmet requirement may be pushed past, a saved move answers
`moved` with its new version while a rule's hold does not, and the Undo of a Done gives the same visit back to the
person who made it, at that version, within two minutes, and to nobody else.

Synthetic rows only (backend/tests/helpers/engine.py).
"""

import json

import pytest

from backend import store as store_module
from backend import task_depends
from backend import task_engine as E
from backend import task_requirements as R
from backend import task_trigger_rules
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.openapi_v2 import conforms
from backend.tests.helpers.org_rule_check import color_rule, ruled, sql, task_for_ops  # noqa: F401 - fixtures
from backend.tests.helpers.task_trigger_rules import rule_row as trigger_rule

ANA, BEN = X.ANA, "human:ben"
SIGN = (
    {
        "name": "Sign",
        "owner": "bot:builder",
        "requirements": [
            {"kind": "ok", "person": ANA, "line": "OK the lease"},
            {"kind": "owner_done", "can_push_past": 0},
        ],
    },
)
WRITE = ({"name": "Write", "owner": ANA, "requirements": [{"kind": "ok", "person": ANA, "line": "OK the note"}]},)
BY_HAND = ({"name": "Write", "owner": ANA, "by_hand": True},)


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("builder", "manager"):
            X.bot(conn, slug)
        X.pipeline(conn, manager="bot:manager")
        yield conn


def _refused(rule):
    return pytest.raises(H.Refused, match=rule)


def _undo(c, task_id, by=ANA, version=None):
    return E.move(c, task_id, E.REOPEN, by, seen_version=version, undo_close=True)


def _done(c, stages=BY_HAND, by=ANA, why=None, pid="notes"):
    """A task Ben asked for in a one-stage pipeline, made Done by `by`: (the task before, the task after)."""
    X.pipeline(c, pid, pid.title(), stages, manager="bot:manager")
    row = X.new_task(c, BEN, "Write the launch note", pid, assignee=ANA)
    return row, E.move(c, row["id"], E.DONE, by, why, seen_version=row["version"])


# ----------------------------------------------------------------------------- Move anyway
def test_a_move_offers_push_only_when_every_unmet_requirement_may_be_pushed_past(c):
    X.pipeline(c, "legal", "Legal", SIGN, manager="bot:manager")
    row = X.new_task(c, ANA, "Sign the lease", "legal")
    (ok, owner_done) = R.unmet(c, row)
    assert R.can_push_past(ok.requirement) and not R.can_push_past(owner_done.requirement), "pushable comes first"
    for by in (ANA, "bot:builder"):
        with _refused("task_no_push_past") as refused:
            E.move(c, row["id"], E.NEXT, by, seen_version=row["version"])
        offered = " ".join(refused.value.extra.get("next") or ())
        assert " next -m " not in offered, "no Move anyway is offered that would fail"
    assert c.execute("SELECT count(*) FROM answers").fetchone()[0] == 0, "a refused move writes nothing"
    assert E.task(c, row["id"])["version"] == row["version"]


def test_a_bot_is_not_offered_a_push_past_a_people_only_ok(c):
    people_only = (
        {
            "name": "Sign",
            "owner": "bot:builder",
            "requirements": [{"kind": "ok", "person": ANA, "who_oks": "people_only"}],
        },
    )
    X.pipeline(c, "legal", "Legal", people_only, manager="bot:manager")
    row = X.new_task(c, ANA, "Sign the lease", "legal")
    with _refused("task_not_met") as refused:
        E.move(c, row["id"], E.NEXT, "bot:builder", seen_version=row["version"])
    assert refused.value.extra["next"] and not any(" next -m " in line for line in refused.value.extra["next"])
    assert E.move(c, row["id"], E.NEXT, ANA, "Signed on paper")["status"] == "done", "a person still may, with a reason"


# ----------------------------------------------------------------------------- Undo of a Done
def test_undoing_a_done_gives_back_the_same_visit_without_a_reason_and_wakes_nobody(c):
    row, done = _done(c)
    told = c.execute("SELECT id, body FROM messages WHERE wake_key=?", (f"{row['id']}:{done['visit']['id']}:told",))
    told = told.fetchall()
    woken = X.wakes(c, row["id"])
    back = _undo(c, row["id"], version=done["version"])
    assert (back["status"], back["stage"]["name"], back["visit"]["id"]) == ("open", "Write", row["visit"]["id"])
    assert back["version"] == done["version"] + 1
    assert X.wakes(c, row["id"]) == woken, "nobody is told the task is open again"
    again = c.execute("SELECT id, body FROM messages WHERE wake_key=?", (f"{row['id']}:{done['visit']['id']}:told",))
    assert told and again.fetchall() == told, "the Done: line Ben was told stays"
    moved = E._last_move(c, row["id"])
    assert moved["move"] == "reopen" and moved["undone_done"] == row["visit"]["id"]


def test_undoing_a_pushed_past_done_asks_what_it_pushed_past_again(c):
    row, done = _done(c, WRITE, why="Ana said yes in the hallway")
    assert done["visit"]["entered_how"] == "pushed_past"
    _undo(c, row["id"], version=done["version"])
    (standing,) = R.standings(c, E.task(c, row["id"]))
    assert not standing.met, "the push was the Done's: its Undo takes it back"


def test_an_undo_of_a_done_at_an_old_version_without_one_or_by_someone_else_is_refused(c):
    row, done = _done(c)
    with _refused("task_changed"):
        _undo(c, row["id"], version=done["version"] - 1)
    with _refused("task_no_undo"):
        _undo(c, row["id"])
    with _refused("task_no_undo"):
        _undo(c, row["id"], by=BEN, version=done["version"])
    assert E.task(c, row["id"])["status"] == "done", "a refused Undo changes nothing"


def test_an_undo_of_a_done_past_its_window_is_refused_not_a_plain_reopen(c):
    row, done = _done(c)
    earlier = H.shift(done["visit"]["entered_at"], seconds=-E.UNDO_CLOSE_S - 1)
    c.execute("UPDATE visits SET entered_at=? WHERE id=?", (earlier, done["visit"]["id"]))
    c.execute("UPDATE visits SET left_at=? WHERE id=?", (earlier, row["visit"]["id"]))
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])
    assert E.task(c, row["id"])["status"] == "done"


def test_an_undo_of_a_done_that_woke_the_task_that_filed_it_is_refused(c):
    X.pipeline(c, "notes", "Notes", WRITE, manager="bot:manager")
    parent = X.new_task(c, ANA, "Launch", assignee="bot:builder")
    sub = X.new_task(c, ANA, "Write the launch note", "notes", assignee=ANA, parent=parent["id"])
    done = E.move(c, sub["id"], E.DONE, ANA, "Ana said yes", seen_version=sub["version"])
    assert any(":filed:" in key for key, _ in X.wakes(c, parent["id"])), "the filing task's owner was told"
    with _refused("task_no_undo"):
        _undo(c, sub["id"], version=done["version"])


# ----------------------------------------------------------------------------- what a Done reached
def test_an_undo_of_a_done_a_webhook_or_a_trigger_rule_heard_is_refused(c):
    now = H.now()
    c.execute(
        "INSERT INTO webhooks(id,name,url,host,events,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        ("wh1", "Done feed", "https://hooks.acme.example/done", "hooks.acme.example", '["task.done"]', ANA, now, now),
    )
    row, done = _done(c)
    assert c.execute("SELECT count(*) FROM webhook_sends WHERE subject=?", (row["id"],)).fetchone()[0]
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])
    c.execute("DELETE FROM webhooks")
    trigger_rule(c, "task.done", "create_task", {"owner": "builder", "title": "Review {{task.title}}"})
    with task_trigger_rules.pending(c):  # as a write runs them: once the move is done
        row, done = _done(c, pid="essays")
    assert c.execute("SELECT count(*) FROM rule_task_runs WHERE task_id=? AND fired=1", (row["id"],)).fetchone()[0]
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])


def test_an_undo_of_a_done_a_later_write_consumed_is_refused(c):
    """The task that filed two waits for both: the second one's Done wakes it, and the first one's Undo is too late.
    A task that waited on a Done until its release goes on later, from the release (task_depends._ship)."""
    X.pipeline(c, "notes", "Notes", BY_HAND, manager="bot:manager")
    parent = X.new_task(c, ANA, "Launch", assignee="bot:builder")
    first, second = (X.new_task(c, ANA, t, "notes", assignee=ANA, parent=parent["id"]) for t in ("Note", "Post"))
    done = E.move(c, first["id"], E.DONE, ANA, seen_version=first["version"])
    E.move(c, second["id"], E.DONE, ANA, seen_version=second["version"])
    with _refused("task_no_undo"):
        _undo(c, first["id"], version=done["version"])
    blocker = X.new_task(c, ANA, "Ship the importer", "notes", assignee=ANA)
    waiting = X.new_task(c, ANA, "Announce the importer", "notes", assignee=ANA)
    done = E.move(c, blocker["id"], E.DONE, ANA, seen_version=blocker["version"])
    task_depends._off(c, [waiting["id"]], blocker["id"], E.SYSTEM, "its release runs in production")
    with _refused("task_no_undo"):
        _undo(c, blocker["id"], version=done["version"])


def test_an_undo_of_a_done_at_the_version_of_a_later_edit_or_with_no_receipt_is_refused(c):
    row, done = _done(c)
    H.task_update(c, ANA, row["id"], note="Sent to the printer")
    edited = E.task(c, row["id"])["version"]
    assert edited > done["version"]
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=edited)
    row, done = _done(c, pid="essays")
    c.execute(
        "UPDATE history_events SET data=json_remove(data,'$.receipt') WHERE id=?",
        (E._last_move(c, row["id"])["event"],),
    )
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])


def test_an_undo_wakes_nobody_through_a_trigger_rule_and_restores_its_holder_and_snooze(c):
    reopened = trigger_rule(c, "task.reopened", "create_task", {"owner": "builder", "title": "Look at it again"})
    X.pipeline(c, "notes", "Notes", BY_HAND, manager="bot:manager")
    row = X.new_task(c, BEN, "Write the launch note", "notes", assignee=ANA)
    row = E.reassign(c, row["id"], "bot:builder", ANA, "Builder drafts it", seen_version=row["version"])
    until = H.shift(H.now(), days=2)
    row = E.snooze(c, row["id"], ANA, "After the launch", until, seen_version=row["version"])
    done = E.move(c, row["id"], E.DONE, ANA, seen_version=row["version"])
    assert not done.get("snooze")
    jobs = c.execute("SELECT count(*) FROM jobs").fetchone()[0]
    back = _undo(c, row["id"], version=done["version"])
    assert (back["owner_id"], back["assignee_id"]) == (row["owner_id"], row["assignee_id"]), "the same holder"
    assert back["snooze"] and back["snooze"]["id"] == row["snooze"]["id"], "still set aside"
    runs = c.execute("SELECT count(*) FROM rule_task_runs WHERE rule_id=?", (reopened["id"],)).fetchone()[0]
    assert runs == 0 and c.execute("SELECT count(*) FROM jobs").fetchone()[0] == jobs, "nobody is woken"


def test_a_reasonless_undo_of_a_close_reopens_a_sub_task_that_cannot_get_its_visit_back(c):
    made = X.pipeline(c, "eng", "Engineering", BY_HAND, manager="bot:manager")
    c.execute("UPDATE stages SET on_enter=? WHERE id=?", (json.dumps({"act": "github.queue"}), made["stages"]["Write"]))
    parent = X.new_task(c, ANA, "Launch", assignee=ANA)
    sub = X.new_task(c, ANA, "Merge the importer", "eng", assignee=ANA, parent=parent["id"])
    sub_visit = sub["visit"]["id"]
    E.move(c, parent["id"], E.CLOSED, ANA, "Not this quarter")
    back = _undo(c, parent["id"])
    assert back["visit"]["id"] == parent["visit"]["id"]
    again = E.task(c, sub["id"])
    assert again["status"] == "open" and again["visit"]["id"] != sub_visit, "a plain reopen, with a reason given"


def test_a_replayed_refusal_never_offers_a_bot_a_push_past_a_people_only_ok(c):
    people_only = (
        {
            "name": "Sign",
            "owner": "bot:builder",
            "requirements": [{"kind": "ok", "person": ANA, "who_oks": "people_only"}],
        },
    )
    X.pipeline(c, "legal", "Legal", people_only, manager="bot:manager")
    row = X.new_task(c, ANA, "Sign the lease", "legal")
    pushed = f'tico task move {row["id"]} next -m "why" --version {row["version"]}'
    again = {"task": row["id"], "then": ["push", "ask", "close"], "missing": True, "to": None}
    kept = {"_refusal": {"again": again, "extra": {"next": [pushed]}}}
    replayed = store_module.replayed_refusal(c, "bot:builder", kept)
    offered = replayed["_refusal"]["extra"]["next"]
    assert offered and not any(" next -m " in line for line in offered)
    person = store_module.replayed_refusal(c, ANA, kept)["_refusal"]["extra"]
    assert "next" not in person, "a person is told no commands, and none kept from before"


# ----------------------------------------------------------------------------- the receipt
def test_a_saved_move_answers_moved_and_its_version_and_a_held_one_does_not(ruled):  # noqa: F811 - fixture
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    document = get(api, "openapi.json")
    schema = document["paths"]["/api/v2/tasks/{tid}/move"]["post"]["responses"]["200"]["content"]["application/json"]
    schema = schema["schema"]
    shapes = [document["components"]["schemas"][o["$ref"].rsplit("/", 1)[1]] for o in _options(schema, document)]
    assert len(shapes) == 3, "saved, unchanged or held"
    undo = document["components"]["schemas"]["TaskMove"]["properties"]["undo"]
    assert "task_no_undo" in undo["description"], "the Undo's rules are in the document"

    def move(body, token="ops-test"):
        r = api.post(f"/api/v2/tasks/{task['id']}/move", json=body, headers=headers(token))
        assert r.status_code == 200, r.text
        got = r.json()
        matching = [shape for shape in shapes if conforms(got, shape, document) is None]
        assert len(matching) == 1, (got.keys(), len(matching))
        assert set(got) <= set(matching[0]["properties"]), "the answer's own fields are declared"
        return got

    held = move({"to": "done", "why": "Our favorite color is red, so done.", "version": task["version"]})
    assert held["held"] and "moved" not in held and "version" not in held
    assert sql(api, "SELECT version FROM tasks WHERE id=?", (task["id"],))[0]["version"] == task["version"]
    saved = move({"to": "done", "why": "Shipped.", "version": task["version"]})
    (now,) = sql(api, "SELECT version, status FROM tasks WHERE id=?", (task["id"],))
    assert (saved["moved"], saved["version"], saved["task"]["status"]) == (True, now["version"], "done")
    assert now["version"] == task["version"] + 1
    assert move({"to": "done", "version": now["version"]})["moved"] is False, "already there: nothing to undo"
    undone = post(
        api, f"tasks/{task['id']}/move", {"to": "reopen", "undo": True, "version": now["version"]}, "ops-test"
    )
    assert undone["status"] == "open", "the Done's own bot takes it back with the version its move answered"


def _options(schema, document):
    """The oneOf options of an answer, through the alias the route names."""
    while "$ref" in schema:
        schema = document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    return schema["oneOf"]
