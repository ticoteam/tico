"""When a person's comment on a task asks a bot for something the comment cannot lend (backend/comment_cards.py), the
server puts a card in the task's own thread instead of a refusal: an OK card for one person who could do it, or a
Confirm card for the commenter. The card names the commenter, quotes the comment and says the exact action; tapping it
runs that action as the tapper, with their rights checked at the tap."""

import json

import pytest

from backend import comment_cards, stage_effects
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, headers, post, ready
from backend.tests.helpers.counsel import store_file
from backend.tests.helpers.comment_cards import TURN, commented, demoted, roster, task as _task
from backend.tests.helpers.member_bots import agent_ops, finish  # noqa: F401  (fixture)


def _cards(api):
    """Every card, oldest first, with the message that shows it."""
    with api.app.state.store.read() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM assistant_actions ORDER BY created_at, rowid").fetchall()]
        for row in rows:
            row["body"] = json.loads(row["body"] or "{}")
            found = c.execute("SELECT * FROM messages WHERE json_extract(refs,'$.action')=?", (row["id"],)).fetchone()
            row["message"] = dict(found) if found else None
    return rows


def _file(api, file_id):
    """The file, or None once it is deleted."""
    with api.app.state.store.read() as c:
        return c.execute("SELECT id FROM bot_files WHERE id=? AND state!='deleted'", (file_id,)).fetchone()


def _close(api, attempt, task):
    return api.post(
        f"/api/v2/tasks/{task['id']}/move",
        json={"to": "closed", "why": "They asked", "version": _task(api, task["id"])["version"]},
        headers={**headers(attempt["token"]), **TURN},
    )


def _tap(api, card, token, yes=True):
    return api.post(f"/api/v2/assistant/actions/{card['id']}/{'confirm' if yes else 'cancel'}", headers=headers(token))


def _view(api, card, token):
    return api.get(f"/api/v2/assistant/actions/{card['id']}", headers=headers(token)).json()["action"]


def _listed(api, token):
    """The waiting cards as a teammate lists them, by id."""
    return {a["id"]: a for a in api.get("/api/v2/assistant/proposals", headers=headers(token)).json()["actions"]}


def test_a_commenter_who_cannot_close_gets_an_ok_card_for_the_requester_in_the_thread(api, agent_ops):
    """Criteria 5, 12 and 13: the task stays open, and the one person who could close it gets a card in the task's
    thread that names Ben, quotes him and says what closing does."""
    task, attempt = demoted(api, agent_ops)
    said = _close(api, attempt, task)
    assert said.status_code == 200, said.text
    assert said.json()["needs_confirm"] is True
    assert "Cara" in said.json()["detail"]
    assert _task(api, task["id"])["status"] == "open"
    [card] = _cards(api)
    assert card["owner"] == "human:cara"
    assert (card["method"], card["path"]) == ("POST", f"/api/v2/tasks/{task['id']}/move")
    assert card["body"]["to"] == "closed"
    assert card["conversation_id"] == _task(api, task["id"])["conversation_id"]
    text = card["message"]["body"]
    assert "Ben" in text and '"close this"' in text and 'Close "Tidy mail"?' in text and "Cara" in text
    assert "Ben" in card["description"] and '"close this"' in card["description"]


def test_tapping_the_ok_card_closes_the_task_as_the_tapper(api, agent_ops):
    """Criterion 13: the tap is the tapper's own click; nobody else can tap it."""
    task, attempt = demoted(api, agent_ops)
    _close(api, attempt, task)
    [card] = _cards(api)
    assert _tap(api, card, "ben-test").status_code == 404
    assert _task(api, task["id"])["status"] == "open"
    tapped = _tap(api, card, "cara-test")
    assert tapped.status_code == 200, tapped.text
    assert tapped.json()["action"]["status"] == "done", tapped.text
    assert _task(api, task["id"])["status"] == "closed"


def test_the_ok_card_skips_a_requester_who_left_for_the_team_owner(api, agent_ops):
    """Criterion 12: the requester only if they could do it; Ops owns the task (a bot), so the team's owner."""
    task, attempt = demoted(api, agent_ops)
    roster(api, hide=("cara",))
    said = _close(api, attempt, task)
    assert said.status_code == 200, said.text
    assert [c["owner"] for c in _cards(api)] == ["human:ana"]


def test_the_ok_card_goes_to_one_person_in_order_never_the_commenter_or_a_bot():
    """Criterion 12, the order itself: requester, else the person owner, else the team owner, each only if they could."""
    row = {"requester_id": "human:cara", "owner_id": "human:fay"}

    def pick(commenter, can):
        return comment_cards.pick(row, commenter, "human:ana", lambda actor: actor in can)

    assert pick("human:ben", {"human:cara", "human:fay", "human:ana"}) == "human:cara"
    assert pick("human:ben", {"human:fay", "human:ana"}) == "human:fay"
    assert pick("human:ben", {"human:ana"}) == "human:ana"
    assert pick("human:cara", {"human:cara", "human:ana"}) == "human:ana"  # never the commenter
    assert pick("human:ana", {"human:ana"}) is None
    bots = {"requester_id": "bot:ops", "owner_id": "bot:ops"}
    assert comment_cards.pick(bots, "human:ben", "human:ana", lambda actor: True) == "human:ana"  # never a bot


def test_open_sub_tasks_give_the_commenter_a_close_all_card(api, agent_ops):
    """Criterion 14: nothing closes; Cara's card lists the open sub-task with Close all and Keep open, and Close all
    closes both as her."""
    task, attempt = commented(api, agent_ops)
    child = post(
        api, "tasks", {"owner": "ana", "title": "Check the copy", "body": "x", "parent": task["id"]}, "cara-test"
    )
    said = _close(api, attempt, task)
    assert said.status_code == 200, said.text
    assert _task(api, task["id"])["status"] == "open" and _task(api, child["id"])["status"] == "open"
    [card] = _cards(api)
    assert card["owner"] == "human:cara"
    assert card["summary"] == "Close all"
    assert "1 open sub-task" in card["message"]["body"] and '"close this"' in card["message"]["body"]
    view = _view(api, card, "cara-test")
    assert view["decline"] == "Keep open" and view["listed"] == ["Closes too: Check the copy"]
    tapped = _tap(api, card, "cara-test")
    assert tapped.status_code == 200, tapped.text
    assert _task(api, task["id"])["status"] == "closed" and _task(api, child["id"])["status"] == "closed"


def test_open_sub_tasks_the_commenter_cannot_close_go_to_an_ok_card(api, agent_ops):
    """Criterion 14: Cara could close her task but not Ana's private sub-task under it, so the OK card goes to the
    person criterion 12 picks (Cara is the commenter, Ops a bot: the team's owner)."""
    task, attempt = commented(api, agent_ops)
    child = post(
        api,
        "tasks",
        {"owner": "ana", "title": "Ana's part", "body": "x", "parent": task["id"], "private": True},
        "ana-test",
    )
    said = _close(api, attempt, task)
    assert said.status_code == 200, said.text
    [card] = _cards(api)
    assert card["owner"] == "human:ana"
    assert "Cara" in card["message"]["body"] and '"close this"' in card["message"]["body"]
    assert _task(api, child["id"])["status"] == "open"
    # Its title is on the card Ana alone opens: never in the thread Cara and Ops read, Ops' answer or the team's list.
    assert "Ana's part" not in card["message"]["body"] and "Ana's part" not in said.text
    assert _view(api, card, "ana-test")["listed"] == ["Closes too: Ana's part"]
    assert "Ana's part" not in json.dumps(_listed(api, "cara-test"))


def test_a_close_all_tap_closes_nothing_once_another_sub_task_is_filed(api, agent_ops):
    """Criterion 14: Close all closes exactly what the card listed; a sub-task filed after it was made is never closed
    unseen, so the tap changes nothing at all."""
    task, attempt = commented(api, agent_ops)
    listed = post(
        api, "tasks", {"owner": "ana", "title": "Check the copy", "body": "x", "parent": task["id"]}, "cara-test"
    )
    _close(api, attempt, task)
    [card] = _cards(api)
    later = post(api, "tasks", {"owner": "ana", "title": "Late part", "body": "x", "parent": task["id"]}, "cara-test")
    tapped = _tap(api, card, "cara-test")
    assert tapped.json()["action"]["status"] == "failed", tapped.text
    assert "did not list" in tapped.text
    assert {_task(api, t["id"])["status"] for t in (task, listed, later)} == {"open"}


def test_a_merged_sub_task_left_open_still_makes_the_close_a_tap(api, agent_ops, monkeypatch):
    """A sub-task whose work merged stays open when its task closes, and a comment never closes past its own task: the
    commenter gets a Close card, and her tap closes the task and leaves the merged one open."""
    task, attempt = commented(api, agent_ops)
    merged = post(
        api, "tasks", {"owner": "ana", "title": "Merged part", "body": "x", "parent": task["id"]}, "cara-test"
    )
    monkeypatch.setattr(stage_effects, "merged_work", lambda conn, task_id: task_id == merged["id"])
    said = _close(api, attempt, task)
    assert said.status_code == 200 and said.json()["needs_confirm"] is True, said.text
    [card] = _cards(api)
    assert (card["owner"], card["summary"]) == ("human:cara", "Close")
    assert _tap(api, card, "cara-test").json()["action"]["status"] == "done"
    assert (_task(api, task["id"])["status"], _task(api, merged["id"])["status"]) == ("closed", "open")


def test_each_comment_gets_its_own_card_in_its_own_tasks_thread(api, agent_ops):
    """The same delete asked for in comments on two tasks is two cards, each in its own task's thread; the same call
    again from one comment is that comment's card again."""
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    first, attempt = commented(api, agent_ops, text="delete the old draft", requester="ana-test")
    call = {"headers": {**headers(attempt["token"]), **TURN}}
    made = api.delete(f"/api/v2/files/{file_id}", **call).json()
    assert api.delete(f"/api/v2/files/{file_id}", **call).json()["action"]["id"] == made["action"]["id"]
    finish(api, agent_ops, attempt)
    second = post(api, "tasks", {"owner": "ops", "title": "Other job", "body": "Docs only."}, "ana-test")
    finish(api, agent_ops, claim(api, agent_ops, "ops"))
    post(api, f"tasks/{second['id']}/comments", {"text": "delete it please", "to": "bot:ops"}, token="ana-test")
    attempt = claim(api, agent_ops, "ops")
    again = api.delete(f"/api/v2/files/{file_id}", headers={**headers(attempt["token"]), **TURN}).json()
    assert again["action"]["id"] != made["action"]["id"] and again["message_id"]
    rooms = [card["conversation_id"] for card in _cards(api)]
    assert rooms == [_task(api, first["id"])["conversation_id"], _task(api, second["id"])["conversation_id"]]


def test_only_a_comments_close_card_says_keep_open(api, agent_ops):
    """The existing Agent Ops Confirm card for a close (the team's delegated_bots_direct off) keeps its own Not now."""
    api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers("ana-test"))
    task = post(api, "tasks", {"owner": "botops", "title": "Tidy bot notes", "body": "Docs only."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(api, f"tasks/{task['id']}/comments", {"text": "close this", "to": "bot:botops"}, token="cara-test")
    attempt = claim(api, agent_ops, "botops")
    assert _close(api, attempt, task).json()["needs_confirm"] is True
    [card] = _cards(api)
    assert "decline" not in _view(api, card, "cara-test")


def test_an_unsnooze_a_commenter_cannot_make_is_an_ok_card(api, agent_ops):
    """An unsnooze takes no version, so its card carries none and is made."""
    task, attempt = demoted(api, agent_ops)
    post(api, f"tasks/{task['id']}/snooze", {"until": "2030-01-01", "why": "later"}, "cara-test")
    said = api.post(
        f"/api/v2/tasks/{task['id']}/unsnooze", json={"why": "Ben asked"}, headers={**headers(attempt["token"]), **TURN}
    )
    assert said.status_code == 200 and said.json()["needs_confirm"] is True, said.text
    [card] = _cards(api)
    assert card["owner"] == "human:cara" and "version" not in card["body"]


def test_a_comment_asking_to_delete_gives_the_commenter_a_confirm_card(api, agent_ops):
    """Criterion 7: a delete is always the person's own click. The bot citing their comment deletes nothing; a Confirm
    card in the task's thread names the comment and deletes the file on their tap, as them."""
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    task, attempt = commented(api, agent_ops, text="delete the old draft", requester="ana-test")
    said = api.delete(f"/api/v2/files/{file_id}", headers={**headers(attempt["token"]), **TURN})
    assert said.status_code == 200, said.text
    assert said.json()["needs_confirm"] is True
    assert _file(api, file_id) is not None
    [card] = _cards(api)
    assert (card["owner"], card["method"], card["path"]) == ("human:ana", "DELETE", f"/api/v2/files/{file_id}")
    assert card["conversation_id"] == _task(api, task["id"])["conversation_id"]
    assert '"delete the old draft"' in card["message"]["body"] and "Ana" in card["message"]["body"]
    assert "Delete a file for good?" in card["message"]["body"]
    assert _view(api, card, "ana-test")["listed"] == ["File: Old draft"]  # by name on her card alone
    tapped = _tap(api, card, "ana-test")
    assert tapped.status_code == 200 and tapped.json()["action"]["status"] == "done", tapped.text
    assert _file(api, file_id) is None


def _ok_ask(api, task):
    post(api, f"tasks/{task['id']}/asks", {"to": "cara", "line": "Approve the amount?", "kind": "ok"})
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT id FROM requirements WHERE kind='ok' AND person_id='human:cara' ORDER BY rowid DESC"
        ).fetchone()["id"]


def _answers(api, rid):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute("SELECT * FROM answers WHERE requirement_id=?", (rid,)).fetchall()]


def test_a_comment_asking_for_an_ok_gives_a_card_whose_tap_is_her_own_ok(api, agent_ops):
    """Criterion 7: the bot citing Cara's comment gives no OK (task_asks.NOT_YOURS); a card in the thread for her does,
    on her tap, as her own click: the answer route's own checks run as for her own OK."""
    task, attempt = commented(api, agent_ops, text="yes, approved")
    rid = _ok_ask(api, task)
    said = api.post(
        f"/api/v2/tasks/{task['id']}/asks/{rid}/answer",
        json={"value": "ok", "version": _task(api, task["id"])["version"]},
        headers={**headers(attempt["token"]), **TURN},
    )
    assert said.status_code == 200 and said.json()["needs_confirm"] is True, said.text
    assert _answers(api, rid) == []
    [card] = _cards(api)
    assert (card["owner"], card["summary"]) == ("human:cara", "OK")
    assert '"yes, approved"' in card["message"]["body"] and "Answer OK?" in card["message"]["body"]
    assert _tap(api, card, "ben-test").status_code == 404
    tapped = _tap(api, card, "cara-test")
    assert tapped.json()["action"]["status"] == "done", tapped.text
    [answer] = _answers(api, rid)
    assert (answer["by_id"], answer["answer"]) == ("human:cara", "ok")


def _ok_notes(api, task):
    """The thread's lines that carry a comment's bound OK card (refs.comment_ok), oldest first."""
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT m.* FROM messages m JOIN tasks t ON t.conversation_id = m.conversation_id "
            "WHERE t.id=? AND json_extract(m.refs,'$.comment_ok') IS NOT NULL ORDER BY m.rowid",
            (task["id"],),
        ).fetchall()
        return [{**dict(r), "refs": json.loads(r["refs"])} for r in rows]


def _bound_ask(api, task, to="human:cara"):
    """A real OK bound to exact content, asked of `to` on the task (task_asks.ask_ok): its id."""
    from backend import task_asks

    with api.app.state.store.transaction() as c:
        asked = task_asks.ask_ok(
            c,
            "bot:ops",
            to,
            "Post this reply?",
            shows=[],
            subject="hq_reply:note-1",
            content={"text": "Friday"},
            task_id=task["id"],
        )
    return asked["requirement_id"]


def _ok(api, attempt, task, rid):
    return api.post(
        f"/api/v2/tasks/{task['id']}/asks/{rid}/ok",
        json={"shown_hash": "x"},
        headers={**headers(attempt["token"]), **TURN},
    )


def test_an_ok_on_exactly_what_was_asked_gets_its_card_beside_the_comment(api, agent_ops):
    """Criterion 7, an OK bound to what was asked: nothing is given, and the thread gets a card under the comment for
    the person it is asked of, pointing at that ask, where its preview and Approve are. The bot is told so."""
    task, attempt = commented(api, agent_ops, text="yes, approved")
    rid = _bound_ask(api, task)
    said = _ok(api, attempt, task, rid)
    assert said.status_code == 200 and said.json()["needs_confirm"] is True, said.text
    assert "Cara" in said.json()["detail"] and _answers(api, rid) == [] and _cards(api) == []
    [note] = _ok_notes(api, task)
    assert note["refs"]["comment_ok"] == {"task": task["id"], "requirement": rid, "to": "human:cara"}
    assert note["in_reply_to"] and '"yes, approved"' in note["body"] and note["sender_id"] == H.TICO_ACTOR
    assert _ok(api, attempt, task, rid).json()["message_id"] == note["id"] and len(_ok_notes(api, task)) == 1


def test_an_ordinary_ok_on_the_bound_route_gets_no_card(api, agent_ops):
    """The bound route names an OK with no exact content: no card claims a preview it does not have (the route itself
    would answer "No such OK")."""
    task, attempt = commented(api, agent_ops, text="yes, approved")
    rid = _ok_ask(api, task)
    said = _ok(api, attempt, task, rid)
    assert said.status_code == 403 and said.json()["error"]["code"] == "person_only", said.text
    assert _ok_notes(api, task) == [] and _cards(api) == [] and _answers(api, rid) == []


def test_no_card_for_a_bound_ok_whose_person_has_left(api, agent_ops):
    """The card goes to whom the OK waits on now, as the OK itself resolves them (task_requirements.person_of): a
    person who left is skipped, and with nobody left no card claims one is waiting."""
    from backend.tests.helpers import engine as X

    task, attempt = commented(api, agent_ops, text="yes, approved")
    rid = _bound_ask(api, task, to="human:ana")
    with api.app.state.store.transaction() as c:
        X.left(c, "human:ana")
    said = _ok(api, attempt, task, rid)
    assert said.status_code == 403 and said.json()["error"]["code"] == "person_only", said.text
    assert _ok_notes(api, task) == []


def test_a_bound_ok_card_is_built_by_the_server_alone():
    """No message a bot or a person writes may carry the card's reference: only the server makes one, from a verified
    comment (comment_cards.ok_note)."""
    with pytest.raises(Problem) as refused:
        H.check_message_refs({"comment_ok": {"task": "t", "requirement": "r", "to": "human:cara"}})
    assert refused.value.status == 403


def test_a_batch_citing_a_comment_is_never_a_card(api, agent_ops):
    """One card, one call: an OK hidden in a batch's steps raises no card."""
    task, attempt = commented(api, agent_ops, text="yes, approved")
    rid = _ok_ask(api, task)
    step = {"path": f"/api/v2/tasks/{task['id']}/asks/{rid}/answer", "body": {"value": "ok"}}
    said = api.post("/api/v2/assistant/batch", json={"actions": [step]}, headers={**headers(attempt["token"]), **TURN})
    assert said.status_code >= 400, said.text
    assert _cards(api) == [] and _answers(api, rid) == []


def test_agent_ops_citing_a_comment_gets_the_same_delete_card(api, agent_ops):
    """Criterion 15 for Agent Ops too: Ben's comment on Cara's Agent Ops task asks for a delete it cannot lend, so Ben
    gets the Confirm card instead of a refusal."""
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    task = post(api, "tasks", {"owner": "botops", "title": "Tidy bot notes", "body": "Docs only."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(api, f"tasks/{task['id']}/comments", {"text": "delete the old draft", "to": "bot:botops"}, token="ben-test")
    attempt = claim(api, agent_ops, "botops")
    said = api.delete(f"/api/v2/files/{file_id}", headers={**headers(attempt["token"]), **TURN})
    assert said.status_code == 200 and said.json()["needs_confirm"] is True, said.text
    [card] = _cards(api)
    assert card["owner"] == "human:ben" and _file(api, file_id) is not None


def test_no_card_from_a_run_no_persons_comment_started(api, agent_ops):
    """Criterion 15: the card comes from the server, from a verified comment; a bot's own run raises none."""
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Tidy", "body": "x"}, "cara-test")
    attempt = claim(api, agent_ops, "ops")
    said = _close(api, attempt, task)
    assert said.status_code == 403, said.text
    assert _cards(api) == []
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["status"] == "open"


def test_no_confirm_card_for_a_delete_no_comment_asked_for(api, agent_ops):
    """Criterion 15: citing a run no person's comment started raises no card for a delete either."""
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    post(api, "tasks", {"owner": "ops", "title": "Tidy", "body": "x"}, "ana-test")
    attempt = claim(api, agent_ops, "ops")
    said = api.delete(f"/api/v2/files/{file_id}", headers={**headers(attempt["token"]), **TURN})
    assert said.status_code == 403, said.text
    assert _cards(api) == [] and _file(api, file_id) is not None


def test_words_written_for_a_person_raise_no_card(api, agent_ops):
    """Criterion 15: a comment the Assistant wrote in a person's name started the run, so it lends nothing and raises no
    card: only a person's own comment does."""
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    task, attempt = commented(api, agent_ops, text="delete the old draft", requester="ana-test")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET refs=json_patch(coalesce(refs,'{}'),?) WHERE id=("
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?)",
            (json.dumps({"via": "assistant"}), attempt.get("attempt_id") or attempt["id"]),
        )
    said = api.delete(f"/api/v2/files/{file_id}", headers={**headers(attempt["token"]), **TURN})
    assert said.status_code == 403, said.text
    assert _cards(api) == [] and _file(api, file_id) is not None


def test_a_comment_raises_no_card_for_another_task(api, agent_ops):
    """Criterion 6: a comment lends nothing on any other task, so it raises no card there either."""
    task, attempt = commented(api, agent_ops, text="drop the link on the other one", requester="ana-test")
    other = post(api, "tasks", {"owner": "ops", "title": "Another job", "body": "x"}, "ana-test")
    said = api.delete(f"/api/v2/tasks/{other['id']}/links/{task['id']}", headers={**headers(attempt["token"]), **TURN})
    assert said.status_code == 403, said.text
    assert _cards(api) == []


def test_each_card_says_the_exact_change(api):
    """Criterion 13: the card states the exact action for each change a comment can ask for on its task."""
    row = {"title": "Launch note", "pipeline_id": "none"}
    with api.app.state.store.read() as c:
        said = {
            verb: comment_cards.task_action(c, row, f"/api/v2/tasks/t1/{verb.replace('refile', 'move')}", body, [])
            for verb, body in (
                ("move", {"to": "Review"}),
                ("refile", {"to_pipeline": "Support", "to": "Triage"}),
                ("done", {}),
                ("snooze", {"until": "2026-12-14"}),
                ("unsnooze", {}),
                ("owner", {"owner": "human:ana"}),
            )
        }
        said["no date"] = comment_cards.task_action(c, row, "/api/v2/tasks/t1/snooze", {}, [])
    assert said == {
        "move": ('move "Launch note" to Review', "Move"),
        "refile": ('move "Launch note" to the pipeline Support (Triage)', "Move"),
        "done": ('mark "Launch note" done', "Mark done"),
        "snooze": ('snooze "Launch note" until 2026-12-14', "Snooze"),
        "unsnooze": ('bring "Launch note" back from its snooze', "Bring back"),
        "owner": ('give "Launch note" to Ana', "Reassign"),
        "no date": ('snooze "Launch note" with no date', "Snooze"),
    }


def test_a_plain_ok_answer_on_exactly_what_was_asked_gets_the_same_card(api, agent_ops):
    """The plain answer route's OK on a bound ask is that same bound OK: its card points at the ask, never a Confirm
    card whose tap the engine would refuse."""
    task, attempt = commented(api, agent_ops, text="yes, approved")
    rid = _bound_ask(api, task)
    said = api.post(
        f"/api/v2/tasks/{task['id']}/asks/{rid}/answer",
        json={"value": "ok", "version": _task(api, task["id"])["version"]},
        headers={**headers(attempt["token"]), **TURN},
    )
    assert said.status_code == 200 and said.json()["needs_confirm"] is True, said.text
    assert _cards(api) == [] and _answers(api, rid) == []
    assert [n["refs"]["comment_ok"]["requirement"] for n in _ok_notes(api, task)] == [rid]


def test_an_edited_comment_lends_nothing_to_agent_ops_either(api, agent_ops):
    """Agent Ops' older rule (the requester's own comment acts as them) stops at an edit, as a comment's lend does."""
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    task = post(api, "tasks", {"owner": "botops", "title": "Tidy bot notes", "body": "Docs only."}, "ana-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(api, f"tasks/{task['id']}/comments", {"text": "delete the old draft", "to": "bot:botops"}, token="ana-test")
    attempt = claim(api, agent_ops, "botops")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET body='never mind', edited_at=?, revision=revision+1 WHERE id=("
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?)",
            (H.now(), attempt["id"]),
        )
    said = api.delete(f"/api/v2/files/{file_id}", headers={**headers(attempt["token"]), **TURN})
    assert said.status_code == 403 and "edited" in said.text, said.text
    assert _file(api, file_id) is not None and _cards(api) == []


def test_a_withdrawn_cards_list_stays_its_owners(api, agent_ops):
    """A teammate who withdraws a comment card is answered without the titles it lists for its owner alone."""
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    _, attempt = commented(api, agent_ops, text="delete the old draft", requester="ana-test")
    api.delete(f"/api/v2/files/{file_id}", headers={**headers(attempt["token"]), **TURN})
    [card] = _cards(api)
    took = api.post(f"/api/v2/assistant/actions/{card['id']}/withdraw", json={}, headers=headers("ben-test"))
    assert took.status_code == 200, took.text
    assert "listed" not in took.json()["action"] and "Old draft" not in json.dumps(took.json()["action"])


def test_a_card_names_a_letter_file_or_research_only_to_an_owner_who_may_read_it(api, monkeypatch):
    """Criterion 13: a letter's card names its recipient, a delete's card its file and a research card its research, in
    the owner's list; the recipient and the file only when the owner may read that letter or file themselves."""
    from backend import channel_hooks, files
    from backend.store import Problem

    def letter(self, c, auth, who, ident, metadata=False):
        if who.actor != "human:ana":
            raise Problem("not_found", "Letter not found", 404)  # the letter's own read check (letters.get)
        return {"recipient": json.dumps({"name": "Dana Ruiz", "city": "Austin", "line1": "1 Main St"})}

    monkeypatch.setattr(type(channel_hooks.mail()), "letter", letter)
    monkeypatch.setattr(files, "file_visible", lambda c, auth, who, row, cache: who.actor == "human:ana")
    file_id, _ = store_file(api, "Old draft", title="Old draft")
    auth = api.app.state.auth
    with api.app.state.store.read() as c:

        def said(actor, path, body=None):
            who = auth.identity_for_actor(c, actor)
            return comment_cards.other_action(c, auth, who, "POST", path, body or {}, "Do it")[1]

        assert said("human:ana", "/api/v2/letters/l1/send") == [{"field": "To", "new": "Dana Ruiz, Austin"}]
        assert said("human:ben", "/api/v2/letters/l1/send") == []
        assert said("human:ana", f"/api/v2/files/{file_id}") == [{"field": "File", "new": "Old draft"}]
        assert said("human:ben", f"/api/v2/files/{file_id}") == []
        research = said("human:ben", "/api/v2/market/spend/research", {"description": "Prices of the three rivals"})
    assert research == [{"field": "Research", "new": "Prices of the three rivals"}]


def test_a_comment_raises_no_card_for_non_delete_admin_writes(api, agent_ops):
    """Outside a task's own state, a comment card carries only a delete on the card list or an OWN action (OK, letter
    send, research spend): never an Agent Ops admin/config write like registering a bot or changing repo access."""
    _, attempt = commented(api, agent_ops, text="give Ops write everywhere", requester="ana-test")
    tried = api.put(
        "/api/v2/bots/ops/repositories",
        json={"mode": "all", "all_access": "write"},
        headers={**headers(attempt["token"]), **TURN},
    )
    assert tried.status_code == 403, tried.text
    assert _cards(api) == []
