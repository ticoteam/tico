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
    """A bot cannot snooze past 30 days, but a person can authorize an indefinite snooze."""
    task, attempt = _commented(api, agent_ops, text="put this on ice")
    alone = _as_ops(
        api,
        attempt,
        f"tasks/{task['id']}/snooze",
        {"why": "Cara said so", "until": H.shift(H.now(), days=31)},
        cite=False,
    )
    assert alone.status_code == 409, alone.text
    assert alone.json()["error"] == "task_snooze_limit"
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
    """Closing a task closes what is open under it: a comment lends rights on its own task only, so that close waits for
    the person's own tap on a card."""
    task, attempt = _commented(api, agent_ops)
    child = post(
        api, "tasks", {"owner": "ana", "title": "Check the copy", "body": "x", "parent": task["id"]}, "cara-test"
    )
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "x"})
    assert tried.status_code == 200, tried.text
    assert tried.json()["needs_confirm"] is True  # Cara's Close all card (backend/tests/test_comment_cards.py)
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
    """A comment's close never carries its rights below its task: through a sub-task that already ended, and whatever
    the closed stage is called in the request, the open work below makes it the person's Confirm card
    (backend/comment_cards.py), and nothing closes."""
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
        assert tried.status_code == 200 and tried.json()["needs_confirm"] is True, (to, tried.text)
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
    assert tried.status_code == 200, tried.text
    assert tried.json().get("needs_confirm") is True
    assert _task(api, task["id"])["status"] == "open"


def test_agent_ops_keeps_the_confirm_rule_when_it_cites_the_comment_by_id(api, agent_ops):
    """The comment named by its id takes the same path as `turn`: with direct delegated writes off, a Confirm card."""
    assert (
        api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers("ana-test")).status_code
        == 200
    )
    task = post(api, "tasks", {"owner": "botops", "title": "Tidy bot notes", "body": "Docs only."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(api, f"tasks/{task['id']}/comments", {"text": "close this", "to": "bot:botops"}, token="cara-test")
    attempt = claim(api, agent_ops, "botops")
    with api.app.state.store.read() as c:
        cited = c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (attempt["id"],)
        ).fetchone()[0]
    version = _task(api, task["id"])["version"]
    tried = api.post(
        f"/api/v2/tasks/{task['id']}/move",
        json={"to": "closed", "why": "Cara asked", "version": version},
        headers={**headers(attempt["token"]), "X-Tico-On-Behalf-Of": cited},
    )
    assert tried.status_code == 200, tried.text
    assert tried.json().get("needs_confirm") is True
    assert _task(api, task["id"])["status"] == "open"


def test_a_comment_never_closes_what_its_task_filed_by_the_closed_stage(api, agent_ops):
    """A sub-task filed in the task's current stage closes with it before anything under it is looked at: named by the
    Closed stage's id, that close is the person's Confirm card too, and both stay open."""
    task, attempt = _commented(api, agent_ops)
    child = post(
        api, "tasks", {"owner": "ana", "title": "Check the copy", "body": "x", "parent": task["id"]}, "cara-test"
    )
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": _closed_stage(api, task["id"]), "why": "x"})
    assert tried.status_code == 200 and tried.json()["needs_confirm"] is True, tried.text
    assert _task(api, task["id"])["status"] == "open" and _task(api, child["id"])["status"] == "open"


def test_a_comment_never_undoes_a_close_that_closed_other_tasks(api, agent_ops):
    """The person closed the task and its sub-task themselves; a bot's Undo from their comment would reopen the
    sub-task too, so it is refused, and both stay closed."""
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Tidy mail", "body": "Docs only."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "ops"))
    child = post(
        api, "tasks", {"owner": "ana", "title": "Check the copy", "body": "x", "parent": task["id"]}, "cara-test"
    )
    post(api, f"tasks/{task['id']}/move", {"to": "closed", "why": "done with it"}, "cara-test")
    assert _task(api, child["id"])["status"] == "closed"
    post(api, f"tasks/{task['id']}/comments", {"text": "undo that", "to": "bot:ops"}, token="cara-test")
    attempt = claim(api, agent_ops, "ops")
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "reopen", "undo": True, "why": "Cara asked"})
    assert tried.status_code >= 400 and tried.json()["error"]["code"] == "on_behalf_of", tried.text
    assert _task(api, task["id"])["status"] == "closed" and _task(api, child["id"])["status"] == "closed"


def test_a_comment_never_moves_its_task_to_another_pipeline(api, agent_ops):
    """Another pipeline brings its own readers: that is sharing, which a comment never lends."""
    task, attempt = _commented(api, agent_ops)
    with api.app.state.store.read() as c:
        other = c.execute(
            "SELECT id FROM pipelines WHERE id<>? ORDER BY id LIMIT 1", (_task(api, task["id"])["pipeline_id"],)
        ).fetchone()[0]
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to_pipeline": other, "why": "x"})
    assert tried.status_code == 403, tried.text
    assert tried.json()["error"]["code"] == "on_behalf_of", tried.text
    assert _task(api, task["id"])["pipeline_id"] != other


def test_a_comment_edited_since_it_asked_lends_nothing(api, agent_ops):
    """A person who edits their comment may have taken the request back: the run it started no longer acts for them."""
    task, attempt = _commented(api, agent_ops)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET body='never mind', edited_at=?, revision=revision+1 WHERE id=("
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?)",
            (H.now(), attempt["id"]),
        )
    tried = _as_ops(api, attempt, f"tasks/{task['id']}/move", {"to": "closed", "why": "Cara asked"})
    assert tried.status_code == 403 and tried.json()["error"]["code"] == "on_behalf_of", tried.text
    assert _task(api, task["id"])["status"] == "open"
