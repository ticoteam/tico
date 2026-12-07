"""A person's own comment on a task lends their rights, on that task only, to the bot it woke (backend/comment_lend.py):
"close this" closes it as them, a snooze has no bot limit, and nothing else borrows anything."""

import json

from backend.tests.helpers.api import assign, claim, headers, post, ready  # noqa: F401  (fixture)
from backend.tests.helpers.member_bots import agent_ops, finish  # noqa: F401  (fixture)
from backend.store import H

TURN = {"X-Tico-On-Behalf-Of": "turn"}


def _commented(api, machine, text="close this", requester="cara-test", commenter=None, first=True, title="Tidy mail"):
    """`requester` files a task for Ops; Ops' first run ends; `commenter` comments on the task to Ops, which starts
    Ops' next run: that attempt is returned with the task."""
    if first:
        assign(api, machine, "ops")
        ready(api, machine, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": title, "body": "Docs only: " + title}, requester)
    finish(api, machine, claim(api, machine, "ops"))
    post(api, f"tasks/{task['id']}/comments", {"text": text, "to": "bot:ops"}, token=commenter or requester)
    attempt = claim(api, machine, "ops")
    return task, attempt


def _as_ops(api, attempt, path, body, cite=True):
    return api.post("/api/v2/" + path, json=body, headers={**headers(attempt["token"]), **(TURN if cite else {})})


def _task(api, task_id):
    with api.app.state.store.read() as c:
        return H.task(c, task_id)


def _close_event(api, task_id):
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT actor, detail FROM events WHERE target=? AND action LIKE 'task.%' AND detail LIKE '%comment%' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return (row["actor"], json.loads(row["detail"])) if row else (None, {})


def test_the_requesters_close_this_closes_the_task_as_them(api, agent_ops):
    task, attempt = _commented(api, agent_ops)
    closed = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "Cara asked to close it"})
    assert closed.status_code == 200, closed.text
    assert _task(api, task["id"])["status"] == "closed"
    actor, detail = _close_event(api, task["id"])
    assert actor == "human:cara"
    assert detail["via"] == "comment"
    assert detail["delegation"]["for"] == "human:cara" and detail["delegation"]["by"] == "bot:ops"
    with api.app.state.store.read() as c:
        comment = H.message(c, detail["delegation"]["cited"])
        assert comment["body"] == "close this" and comment["sender_id"] == "human:cara"


def test_an_admin_who_is_not_the_requester_closes_it_with_their_own_rights(api, agent_ops):
    task, attempt = _commented(api, agent_ops, commenter="ben-test")
    closed = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "Ben asked to close it"})
    assert closed.status_code == 200, closed.text
    assert _task(api, task["id"])["status"] == "closed"
    assert _close_event(api, task["id"])[0] == "human:ben"


def test_a_snooze_from_a_comment_has_no_bot_snooze_limit(api, agent_ops):
    """A bot alone must give a date; as the person, On ice (no date) is theirs to choose."""
    task, attempt = _commented(api, agent_ops, text="put this on ice")
    alone = _as_ops(api, attempt, f"tasks/{task['id']}/snooze", {"why": "Cara said so"}, cite=False)
    assert alone.status_code >= 400, alone.text
    lent = _as_ops(api, attempt, f"tasks/{task['id']}/snooze", {"why": "Cara said so"})
    assert lent.status_code == 200, lent.text
    with api.app.state.store.read() as c:
        snooze = c.execute("SELECT by_id, until_at FROM snoozes WHERE task_id=?", (task["id"],)).fetchone()
    assert dict(snooze) == {"by_id": "human:cara", "until_at": None}


def test_the_comment_lends_nothing_on_any_other_task(api, agent_ops):
    task, attempt = _commented(api, agent_ops)
    other = post(api, "tasks", {"owner": "ops", "title": "Another job", "body": "x"}, "cara-test")
    tried = _as_ops(api, attempt, f"tasks/{other['id']}/move", {"to": "closed", "why": "x"})
    assert tried.status_code == 403, tried.text
    assert tried.json()["error"]["code"] == "on_behalf_of"
    assert _task(api, other["id"])["status"] not in ("closed", "done")


def test_a_relayed_or_bot_written_comment_lends_nothing(api, agent_ops):
    for n, refs in enumerate(({"routing": 1}, {"via": "assistant"}, {"slack": {"kind": "channel"}})):
        task, attempt = _commented(api, agent_ops, first=not n, title=f"Tidy mail {n}")
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE messages SET refs=json_patch(coalesce(refs,'{}'),?) WHERE id=("
                "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?)",
                (json.dumps(refs), attempt.get("attempt_id") or attempt["id"]),
            )
        tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "x"})
        assert tried.status_code == 403, (refs, tried.text)
        assert _task(api, task["id"])["status"] not in ("closed", "done"), refs
        finish(api, agent_ops, attempt)


def test_a_person_who_left_since_commenting_lends_nothing(api, agent_ops):
    """Rights are read at the moment of the action: someone marked as left is refused."""
    task, attempt = _commented(api, agent_ops)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('people',?)",
            (json.dumps({"people": [{"id": "cara", "hidden": True}]}),),
        )
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "x"})
    assert tried.status_code == 403, tried.text
    assert _task(api, task["id"])["status"] not in ("closed", "done")


def test_a_bot_whose_run_no_comment_started_still_cannot_borrow(api, agent_ops):
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Tidy", "body": "x"}, "cara-test")
    attempt = claim(api, agent_ops, "ops")  # started by the task notice, not a comment
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "x"})
    assert tried.status_code == 403, tried.text
    assert tried.json()["error"]["code"] == "on_behalf_of"


def test_agent_ops_closes_for_a_commenter_who_is_not_the_requester(api, agent_ops):
    """Agent Ops' own rules lend only the requester's comment; another person's own comment on this task still lends
    their rights for the task's state."""
    task = post(api, "tasks", {"owner": "botops", "title": "Tidy bots", "body": "Docs only."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(api, f"tasks/{task['id']}/comments", {"text": "close this", "to": "bot:botops"}, token="ben-test")
    attempt = claim(api, agent_ops, "botops")
    closed = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "Ben asked to close it"})
    assert closed.status_code == 200, closed.text
    assert _task(api, task["id"])["status"] == "closed"
    actor, detail = _close_event(api, task["id"])
    assert (actor, detail["via"], detail["delegation"]["by"]) == ("human:ben", "comment", "bot:botops")


def test_a_comment_lends_no_sharing_of_the_task(api, agent_ops):
    """Who may see a task changes only on the person's own tap, never through a bot their comment lent rights to."""
    task, attempt = _commented(api, agent_ops, text="let Ben see this")
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "next", "let_see": ["ben"], "why": "Cara asked"})
    assert tried.status_code == 403, tried.text
    assert tried.json()["error"]["code"] == "confirm_required"


def test_a_comment_deleted_before_the_write_lends_nothing(api, agent_ops, monkeypatch):
    """The lend is checked again inside the write: a comment taken back after the request was lent stops it."""
    from backend import comment_lend

    task, attempt = _commented(api, agent_ops)
    lend = comment_lend.lend

    def lend_then_delete(c, auth, who, task_id, ref):
        acting = lend(c, auth, who, task_id, ref)
        with api.app.state.store.transaction() as w:
            w.execute(
                "UPDATE messages SET deleted_at=? WHERE id=(SELECT j.message_id FROM attempts a JOIN jobs j "
                "ON j.id=a.job_id WHERE a.id=?)",
                (H.now(), who.attempt_id),
            )
        return acting

    monkeypatch.setattr(comment_lend, "lend", lend_then_delete)
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "x"})
    assert tried.status_code == 403, tried.text
    assert _task(api, task["id"])["status"] == "open"


def test_a_comment_never_closes_the_tasks_under_its_task(api, agent_ops):
    """Closing a task closes what is open under it: a comment lends rights on its own task only, so that close is refused."""
    task, attempt = _commented(api, agent_ops)
    child = post(
        api, "tasks", {"owner": "ana", "title": "Check the copy", "body": "x", "parent": task["id"]}, "cara-test"
    )
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "x"})
    assert tried.status_code == 403, tried.text
    assert "sub-task" in tried.json()["error"]["detail"]
    assert _task(api, task["id"])["status"] == "open" and _task(api, child["id"])["status"] == "open"


def test_agent_ops_cites_the_requesters_comment_it_acted_on(api, agent_ops):
    """The requester's own comment on their Agent Ops task goes through the same scoped lend: the write cites the comment."""
    task = post(api, "tasks", {"owner": "botops", "title": "Tidy bot notes", "body": "Docs only."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(api, f"tasks/{task['id']}/comments", {"text": "close this", "to": "bot:botops"}, token="cara-test")
    attempt = claim(api, agent_ops, "botops")
    closed = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "Cara asked to close it"})
    assert closed.status_code == 200, closed.text
    actor, detail = _close_event(api, task["id"])
    assert (actor, detail["via"]) == ("human:cara", "comment")
    with api.app.state.store.read() as c:
        assert H.message(c, detail["delegation"]["cited"])["body"] == "close this"


def _closed_stage(api, task_id):
    with api.app.state.store.read() as c:
        row = H.task(c, task_id)
        return c.execute(
            "SELECT id FROM stages WHERE pipeline_id=? AND kind='closed'", (row["pipeline_id"],)
        ).fetchone()["id"]


def test_a_comment_never_closes_open_work_under_a_finished_sub_task_or_by_the_stage_name(api, agent_ops):
    """The close itself refuses to carry a comment's rights below its task: through a sub-task that already ended, and
    whatever the closed stage is called in the request."""
    task, attempt = _commented(api, agent_ops)
    ended = post(
        api, "tasks", {"owner": "ops", "title": "Draft the copy", "body": "x", "parent": task["id"]}, "ana-test"
    )
    post(api, f"tasks/{ended['id']}/move", {"to": "done", "why": "drafted"}, "ana-test")
    below = post(
        api, "tasks", {"owner": "ana", "title": "Check the copy", "body": "x", "parent": ended["id"]}, "ana-test"
    )
    assert _task(api, ended["id"])["status"] == "done"
    for to in ("closed", _closed_stage(api, task["id"])):
        tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": to, "why": "x"})
        assert tried.status_code >= 400 and tried.json()["error"]["code"] == "on_behalf_of", (to, tried.text)
        assert _task(api, task["id"])["status"] == "open" and _task(api, below["id"])["status"] == "open", to


def test_agent_ops_keeps_the_teams_confirm_rule_for_a_comment(api, agent_ops):
    """With direct delegated writes off, Agent Ops' close from the requester's comment is the person's Confirm card."""
    assert (
        api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers("ana-test")).status_code
        == 200
    )
    task = post(api, "tasks", {"owner": "botops", "title": "Tidy bot notes", "body": "Docs only."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(api, f"tasks/{task['id']}/comments", {"text": "close this", "to": "bot:botops"}, token="cara-test")
    attempt = claim(api, agent_ops, "botops")
    version = _task(api, task["id"])["version"]
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "Cara asked", "version": version})
    assert tried.status_code in (200, 403), tried.text
    assert _task(api, task["id"])["status"] == "open"
    if tried.status_code == 200:
        assert tried.json().get("needs_confirm") is True
