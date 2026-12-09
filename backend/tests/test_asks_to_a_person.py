"""A bot's ask of a person: an OK is an ask on the task that shows what it approves, and a question is a comment that
@mentions them (backend/person_asks.py), never an ask. Plain code refuses only what the person cannot read in either (hubdb_text.plain_ask_refusal: paths, ids,
hashes). The built-in rule "Asks to a person" warns on Markdown and paths using local checks, only for a bot's ask
of a person (org_rules.ensure_builtin)."""

import pytest

from backend import org_rule_format as F
from backend import org_rules as OR
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.counsel import store_file
from backend.tests.helpers.org_rule_check import (  # noqa: F401 - fixtures
    COLOR,
    color_rule,
    not_a_friday,
    ruled,
    sql,
    task_for_ops,
)

LINE = "Which tone should the launch note take?"
OK = {"line": "OK the launch note?", "kind": "ok"}


def ask(api, task, body, to="ana", token="ops-test"):
    """An ask on the task (POST /asks): an OK. One that names nothing shows a page of ops' (a bot's OK approves what
    it shows)."""
    if body.get("kind") == "ok" and "show" not in body:
        file_id, _ = store_file(api, "The launch note, both tones.", title="Launch note")
        body = {**body, "show": [f"page:{file_id}"]}
    return api.post(
        f"/api/v2/tasks/{task['id']}/asks",
        json={"to": to, "version": task["version"], **body},
        headers=headers(token),
    )


def builtin(api):
    return sql(api, "SELECT * FROM org_rules WHERE text=?", (OR.ASKS_TO_A_PERSON,))


def version(api, task):
    return sql(api, "SELECT version FROM tasks WHERE id=?", (task["id"],))[0]["version"]


def refusals(api):
    """The refusals of an ask's words (`lint`) at the asks route."""
    return sql(api, "SELECT actor, rule, detail FROM refusals WHERE rule='lint' ORDER BY rowid")


def refusal_of(r):
    """(code, detail) of a refusal, flat (the engine's) or in the error envelope."""
    said = r.json()
    if isinstance(said.get("error"), dict):
        return said["error"]["code"], said["error"]["detail"]
    return said["error"], said["detail"]


# ---- what an OK shows ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "ok"),
    [
        ("page:{file}", True),
        ("page:{file}@1", True),
        ("file:{file}@1", True),
        ("task:{task}", False),
        ("https://example.com/a", False),
        ("page:{file}@9", False),
    ],
)
def test_a_bots_ok_shows_a_page_or_a_file_version_not_a_task_or_a_web_address(ruled, ref, ok):
    api, _ = ruled
    task = task_for_ops(api)
    file_id, _ = store_file(api, "The launch note, both tones.", title="Launch note drafts")
    r = ask(api, task, {**OK, "show": [ref.format(file=file_id, task=task["id"])]})
    assert r.status_code == (200 if ok else 409), r.text
    assert ok or r.json()["error"] == "task_requirement"


def test_the_shape_is_a_bots_ask_of_a_person_only(ruled):
    """A person asking anyone keeps asking as before: words a bot's ask could not use are a person's to choose."""
    api, _ = ruled
    other = post(api, "tasks", {"owner": "ana", "title": "Pick the launch tone", "body": "Two drafts."})
    r = ask(api, other, {"line": "See above: OK to send?", "kind": "ok"}, to="ben", token="ana-test")
    assert r.status_code == 200, r.text
    assert refusals(api) == []


# ---- what plain code refuses in every ask a bot puts to a person, and what it leaves to the rule check -------------


def test_an_ok_a_person_cannot_read_is_refused_with_the_fix_before_any_call(ruled):
    api, judge = ruled
    color_rule(api)  # a rule in force, so a call would be made if the ask got that far
    task = task_for_ops(api)
    r = ask(api, task, {"line": "OK to send commit a7cf7af?", "kind": "ok"})
    assert 400 <= r.status_code < 500, r.text
    code, detail = refusal_of(r)
    assert code == "lint" and '"a7cf7af"' in detail, r.text
    assert judge.calls == [], "refused in plain code: no model call"
    assert version(api, task) == task["version"], "nothing written"


def test_an_ok_the_rule_check_passes_is_asked_whatever_its_shape(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    r = ask(api, task, {"line": "See above: OK to send?", "kind": "ok"})
    assert r.status_code == 200, r.text
    assert refusals(api) == []


def test_an_older_clients_question_on_the_asks_route_is_refused_with_how_to_ask_it(ruled):
    """A computer's `tico` from before questions were comments sends one to the asks route with its why and choices:
    it is refused with the comment that asks it, and nothing is written. An OK takes no choices."""
    api, judge = ruled
    task = task_for_ops(api)
    parts = {"line": LINE, "why": "It goes out on Friday.", "choices": ["Plain", "Playful"], "recommend": "Plain"}
    r = ask(api, task, parts)
    assert r.status_code == 422, r.text
    assert "tico task comment" in refusal_of(r)[1]
    assert ask(api, task, {**OK, "choices": ["Yes", "No"]}).status_code == 422
    assert judge.calls == [] and version(api, task) == task["version"], "nothing written"


def test_every_path_that_asks_a_person_refuses_what_they_cannot_read_whatever_the_bot_was_told(ruled):
    """H.task_ask is where every ask on a task is made (the asks routes, OKs, browser help, built-in bots), so a path
    that skips the route's early check is refused there too."""
    api, _ = ruled
    task = task_for_ops(api)
    with api.app.state.store.transaction() as c:
        shown = X.shown(c, bot="ops")
        for line, why in (
            ("Ship the fix in commit a7cf7af today?", None),
            ("Which onboarding flow first?", "Background: knowledge/onboarding-in-flow.md"),
        ):
            words = " ".join(filter(None, (line, why)))
            with pytest.raises(H.Refused) as refused:
                H.task_ask(c, "bot:ops", task["id"], "human:ana", words, shows=shown, seen_version=task["version"])
            assert refused.value.rule == "lint"


# ---- the built-in rule (AC-7, AC-8, AC-9) ---------------------------------------------------------------------------


def test_asks_to_a_person_is_on_once_and_a_team_that_turns_it_off_keeps_it_off(api):
    [found] = builtin(api)
    assert found["status"] == "active" and found["kind"] == "internal" and found["if_broken"] == "warn"
    assert found["where_terms"] == OR.ASKS_ONLY
    inventory = {rule["id"]: rule for rule in get(api, "monitors?scope=internal")["items"]}
    assert inventory[found["id"]]["cost"] == "free"
    [task_rule] = [rule for rule in inventory.values() if rule["only_if"] == OR.TASK_FOR_PERSON_TEXT]
    assert task_rule["cost"] == "decision_model"
    with api.app.state.store.transaction() as c:
        assert OR.ensure_builtin(c) is None, "added once"
        c.execute("UPDATE org_rules SET status='retired', text='Edited by the team' WHERE id=?", (found["id"],))
    # A restart runs every ensure again.
    with api.app.state.store.transaction() as c:
        assert OR.ensure_builtin(c) is None
    assert builtin(api) == []
    [kept] = sql(api, "SELECT status, text FROM org_rules WHERE id=?", (found["id"],))
    assert kept == {"status": "retired", "text": "Edited by the team"}


def test_the_rule_checks_a_bots_ok_for_markdown_without_a_model_or_a_hold(ruled):
    api, judge = ruled
    task = task_for_ops(api)
    r = ask(api, task, {**OK, "line": "OK the launch note? It goes out **Friday** under our name."})
    # A style rule never stops an ask: it is asked, and the bot is told the rule it may break.
    assert r.status_code == 200 and "held" not in r.json(), r.text
    assert judge.calls == []
    assert r.json()["rule_warning"]["rules"][0]["text"] == OR.ASKS_TO_A_PERSON
    requirement = r.json()["requirement_id"]
    assert sql(api, "SELECT id FROM requirements WHERE id=?", (requirement,))
    detail = get(api, f"tasks/{task['id']}", token="ana-test")
    [check] = detail["rule_breaks"]
    assert check["rule_text"] == OR.ASKS_TO_A_PERSON and check["may_answer"]
    assert "Warning:" not in detail["task"]["note"]
    assert sql(api, "SELECT count(*) AS n FROM org_rule_holds")[0]["n"] == 0


def test_the_rule_is_not_read_for_any_other_write(ruled):
    """Met only by a bot's ask of a person: its comments and done notes make no call, and no bot's live reply is
    hidden for it."""
    api, judge = ruled
    task = task_for_ops(api)
    r = api.post(
        f"/api/v2/tasks/{task['id']}/comments", json={"text": "**Draft one** is up."}, headers=headers("ops-test")
    )
    assert r.status_code in (200, 201), r.text
    assert judge.calls == []
    from backend import org_rule_check

    with api.app.state.store.read() as c:
        assert not org_rule_check.in_force(c) and org_rule_check.in_force(c, True)
        assert not org_rule_check.watched(c, "bot:ops")


def test_only_semantic_clauses_and_the_team_rule_are_sent_to_the_model(ruled):
    api, judge = ruled
    color_rule(api)
    task = task_for_ops(api)
    assert ask(api, task, OK).status_code == 200
    [call] = judge.calls
    assert {r["text"] for r in call["state"]["rules"]} == {F.ASK_JUDGMENT, COLOR}


# A synthetic key: the OpenAI shape the key detector knows (backend/secret_rules.json), never a real one.
SYNTHETIC_KEY = "sk-" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7dE9fG1hJ"


def test_an_ask_holding_a_key_is_refused_without_repeating_it(ruled):
    """Given a bot's OK line to a person holding a key, then plain code refuses it (hubdb_text.
    plain_ask_refusal, the key detector's check) before it is posted, and neither the refusal nor anything stored
    repeats the key."""
    from backend import task_text_keys

    text = f"Can you confirm the vendor key {SYNTHETIC_KEY} is the live one?"
    refused = H.plain_ask_refusal(text)
    assert refused == task_text_keys.REFUSED and SYNTHETIC_KEY not in refused
    assert SYNTHETIC_KEY not in H.plain_ask_refusal(text, plan=True)
    api, _ = ruled
    task = task_for_ops(api)
    r = ask(api, task, {"line": text, "kind": "ok"})
    assert 400 <= r.status_code < 500, r.text
    assert SYNTHETIC_KEY not in r.text
    stored = sql(api, "SELECT body FROM messages WHERE body LIKE ?", (f"%{SYNTHETIC_KEY[:12]}%",))
    assert stored == []
    assert all(SYNTHETIC_KEY not in str(row["detail"]) for row in sql(api, "SELECT detail FROM refusals"))
