"""A task write reads the tags of a task only for the answer that shows them: the check of who may write it, the company
rule check, a write to many tasks and the line a stage's bot adds to the history read none. Who is refused, what is
skipped and what is answered stay as they are."""

import sys
from pathlib import Path

import pytest

from backend import org_rule_check
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401 - fixture
from backend.tests.helpers.org_rule_check import color_rule, ruled, sql, task_for_ops  # noqa: F401 - fixtures

OWNED = {
    "task_moves_routes.py",
    "task_rule_gate.py",
    "task_links_routes.py",
    "task_followers_routes.py",
    "task_engine.py",
}
ANSWER = ("task_moves_routes.py", "_answer")
LABEL = "area-launch"


@pytest.fixture
def asked(monkeypatch):
    """Each read of a task's tags the files under test ask for, as (file, function). Asking counts even when the
    snapshot's cache holds the answer: which reads it holds depends on what was written before them."""
    seen, original = [], H.hydrate_task_tags

    def hydrate(conn, rows):
        frame = sys._getframe(1)
        while frame and (Path(frame.f_code.co_filename).name, frame.f_code.co_name) in (
            ("hubdb_reads.py", "task"),
            ("auth.py", "task"),
        ):
            frame = frame.f_back
        caller = (Path(frame.f_code.co_filename).name, frame.f_code.co_name)
        if caller[0] in OWNED:
            seen.append(caller)
        return original(conn, rows)

    monkeypatch.setattr(H, "hydrate_task_tags", hydrate)
    return seen


def _task(api, title="Plan the launch", owner="ana", token="ana-test", **more):
    return post(api, "tasks", {"title": title, "body": "Pick a date.", "owner": owner, **more}, token=token)


def _send(api, method, path, body=None, token="ana-test", status=200):
    r = api.request(method, "/api/v2/" + path, json=body, headers=headers(token))
    assert r.status_code == status, (path, r.text)
    return r.json()


def _keys(task):
    return [tag["key"] for tag in task["tags"]]


def test_one_task_write_reads_tags_once_for_its_answer(api, asked):
    tid = _task(api, owner="cara", labels=[LABEL])["id"]
    for call, body, status, snoozed in (
        ("snooze", {"why": "After the holidays"}, "open", True),
        ("unsnooze", {"why": "Back now"}, "open", False),
        ("owner", {"owner": "ben", "why": "Ben runs launches"}, "open", False),
        ("move", {"to": "closed", "why": "Not needed"}, "closed", False),
        ("move", {"to": "reopen", "why": "Needed after all"}, "open", False),
    ):
        asked.clear()
        task = _send(api, "POST", f"tasks/{tid}/{call}", body)["task"]
        assert asked == [ANSWER], call
        assert (task["status"], bool(task["snooze"]), _keys(task)) == (status, snoozed, [LABEL]), call


def test_a_private_task_refuses_each_write_of_someone_who_may_not_read_it(api):
    hidden = _task(api, "Salary review", private=True)["id"]
    mine = _task(api, owner="cara", token="cara-test")["id"]
    with api.app.state.store.transaction() as c:
        said = H.task_comment(c, "human:ana", hidden, "For Ana alone", wake=False)["id"]
    for method, path, body in (
        ("POST", f"tasks/{hidden}/move", {"to": "closed", "why": "Not needed"}),
        ("POST", f"tasks/{hidden}/snooze", {"why": "Later"}),
        ("POST", f"tasks/{hidden}/links", {"url": "https://docs.acme.example/plan"}),
        ("DELETE", f"tasks/{hidden}/links/{H.new_id()}", None),
        ("POST", f"tasks/{mine}/relations", {"task": hidden, "kind": "related"}),
        ("GET", f"tasks/{hidden}/followers", None),
        ("PUT", f"tasks/{hidden}/followers", {"following": True}),
        ("POST", f"tasks/{hidden}/comments/{said}", {"text": "Changed"}),
    ):
        refused = _send(api, method, path, body, token="cara-test", status=404)
        assert refused["error"]["code"] == "not_found", (method, path)
        assert "Salary review" not in str(refused)


def test_a_bulk_move_reads_no_tags_and_each_task_as_the_ones_before_it_left_it(api, asked):
    stages = [
        {"id": "ideas", "name": "Ideas", "by_hand": True},
        {"id": "build", "name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    ]
    post(api, "pipelines/dev", {"name": "Dev", "prefix": "D", "stages": stages})
    first, second = (
        _task(api, title, "cara", "cara-test", pipeline="dev", labels=[LABEL]) for title in ("Draft", "Print")
    )
    hidden = _task(api, "Salary review", private=True)["id"]
    asked.clear()
    # The first task is named again by its number: its second move starts from the version its first one wrote, so it
    # goes on to Done (its owner's next says Build is done) instead of being skipped as a task that changed.
    ids = [first["id"], second["id"], f"#{first['number']}", hidden]
    out = _send(api, "POST", "tasks/move", {"ids": ids, "to": "next"}, token="cara-test")
    assert out["moved"] == [first["id"], second["id"], first["id"]]
    assert [(s.get("id"), s["code"]) for s in out["skipped"]] == [(None, "not_found")]
    snoozed = {"ids": [second["id"], hidden], "why": "After the holidays"}
    out = _send(api, "POST", "tasks/snooze", snoozed, token="cara-test")
    assert out["changed"] == [second["id"]]
    assert [(s.get("id"), s["code"]) for s in out["skipped"]] == [(None, "not_found")]
    assert asked == []
    places = sql(api, "SELECT status, stage_id FROM tasks WHERE pipeline_id='dev' ORDER BY number")
    assert [p["status"] for p in places] == ["done", "open"] and places[1]["stage_id"] == "build"


def test_a_warned_ask_goes_through_the_rule_check_without_reading_tags(ruled, asked, monkeypatch):  # noqa: F811
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    monkeypatch.setattr(org_rule_check, "_ask", lambda *a, **k: (None, "busy"))
    body = {
        "to": "ana",
        "line": "OK the launch day plan?",
        "kind": "ok",
        "show": X.shown_on(api),
        "version": task["version"],
    }
    asked.clear()
    got = _send(api, "POST", f"tasks/{task['id']}/asks", body, token="ops-test")
    assert got["requirement_id"] and got["rule_warning"]
    # The warning goes before the task's note, so the check, the gate and the note's own reads all ran.
    [row] = sql(api, "SELECT note, version FROM tasks WHERE id=?", (task["id"],))
    assert row["note"].startswith("Warning: ") and got["task"]["version"] == row["version"]
    assert asked == [ANSWER]


def test_links_and_relations_read_tags_only_for_the_task_they_answer(api, asked):
    tid, other = _task(api, labels=[LABEL])["id"], _task(api, "Book the room")["id"]
    asked.clear()
    added = _send(api, "POST", f"tasks/{tid}/links", {"url": "https://docs.acme.example/plan", "title": "Plan"})
    assert [link["title"] for link in added["links"]] == ["Plan"]
    assert (added["task"]["id"], _keys(added["task"])) == (tid, [LABEL])
    assert asked == [("task_links_routes.py", "work")]
    asked.clear()
    assert _send(api, "DELETE", f"tasks/{tid}/links/{added['links'][0]['id']}") == {"links": []}
    assert asked == []
    related = _send(api, "POST", f"tasks/{tid}/relations", {"task": other, "kind": "related"})
    assert related["readback"] and _keys(related["task"]) == [LABEL]
    assert asked == [("task_links_routes.py", "work")]


def test_agent_ops_link_card_names_the_task(api, agent_ops):  # noqa: F811
    tid = _task(api)["id"]
    ana = turn(api, agent_ops, person="ana-test", text="Tidy the links of my launch task")
    link = _send(api, "POST", f"tasks/{tid}/links", {"url": "https://docs.acme.example/plan"})["links"][0]
    for method, path, body, said in (
        ("POST", f"tasks/{tid}/links", {"url": "https://docs.acme.example/map"}, "Add a link to “Plan the launch”"),
        ("DELETE", f"tasks/{tid}/links/{link['id']}", None, "Remove a link from “Plan the launch”"),
    ):
        card = act(api, ana, method, path, body)
        assert card.status_code == 200 and card.json()["needs_confirm"], card.text
        assert said in str(card.json()["action"])


def test_followers_and_comment_edits_read_no_tags(api, asked):
    tid = _task(api, labels=[LABEL])["id"]
    with api.app.state.store.transaction() as c:
        said = H.task_comment(c, "human:ana", tid, "Ship it Monday", wake=False)["id"]
    asked.clear()
    on = _send(api, "PUT", f"tasks/{tid}/followers", {"following": True})
    assert (on["task_id"], on["following"], on["notify"]) == (tid, True, "done")
    assert [f["actor"] for f in on["followers"]] == ["human:ana"]
    shown = _send(api, "GET", f"tasks/{tid}/followers")
    assert (shown["following"], [f["actor"] for f in shown["followers"]]) == (True, ["human:ana"])
    off = _send(api, "PUT", f"tasks/{tid}/followers", {"following": False})
    assert (off["following"], off["notify"], off["followers"]) == (False, None, [])
    edited = _send(api, "POST", f"tasks/{tid}/comments/{said}", {"text": "Ship it Tuesday"})
    assert (edited["comment"]["id"], edited["comment"]["body"]) == (said, "Ship it Tuesday")
    assert asked == []


def test_the_stage_read_line_is_written_without_reading_tags(company, asked):
    with company.transaction() as c:
        for slug in ("builder", "filer"):
            X.bot(c, slug)
        build = {"name": "Build", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]}
        X.pipeline(c, "eng", "Engineering", (build,))
        filed = {"lint": False, "pipeline": "eng", "private": True, "readers": ["human:ben"]}
        tid = H.task_create(c, "bot:filer", "Rotate the keys", "This week.", "bot:filer", **filed)["id"]
        stage = E.task(c, tid)["stage"]

        def lines():
            kept = "SELECT note FROM history_events WHERE subject_id=? AND kind='stage_read' ORDER BY rowid"
            return [r[0] for r in c.execute(kept, (tid,))]

        entered = lines()
        assert entered == ["builder can read this while it holds Build"]
        asked.clear()
        statements = []
        c.set_trace_callback(statements.append)
        try:
            E.stage_read(c, tid, stage)
            E.stage_read(c, tid, {**stage, "owner": "human:cara"})  # a person's stage names no bot: no line
        finally:
            c.set_trace_callback(None)
        assert lines() == entered * 2
        assert asked == [] and not [s for s in statements if "task_tags" in s]
