"""A bot's ask of a person: an OK is an ask on the task that shows what it approves, and a question is a comment that
@mentions them (backend/person_asks.py), never an ask. The ask validator checks size and leaks, and the built-in "Asks to a person" rule
guides readability (org_rules.ensure_builtin, AC-7 to AC-9)."""

import pytest

from backend import org_rules as OR
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import headers, post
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


@pytest.mark.parametrize("show", [None, ["https://example.com/launch-note"]])
def test_a_bot_can_ask_for_an_ok_without_a_page_or_file(ruled, show):
    api, _ = ruled
    task = task_for_ops(api)
    r = ask(api, task, {**OK, **({"show": show} if show else {})})
    assert r.status_code == 200, r.text


def test_a_new_ok_ask_reopens_a_closed_task(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    closed = post(api, f"tasks/{task['id']}/move", {"to": "closed"})
    r = ask(api, closed, OK)
    assert r.status_code == 200 and r.json()["requirement_id"], r.text
    assert r.json()["task"]["status"] == "open"


def test_the_shape_is_a_bots_ask_of_a_person_only(ruled):
    """A person asking anyone keeps asking as before: words a bot's ask could not use are a person's to choose."""
    api, _ = ruled
    other = post(api, "tasks", {"owner": "ana", "title": "Pick the launch tone", "body": "Two drafts."})
    r = ask(api, other, {"line": "See above: OK to send?", "kind": "ok"}, to="ben", token="ana-test")
    assert r.status_code == 200, r.text
    assert refusals(api) == []


# ---- what plain code refuses in every ask a bot puts to a person, and what it leaves to the rule check -------------


def test_an_ok_with_an_internal_link_is_refused_before_any_rule_call(ruled):
    api, judge = ruled
    color_rule(api)  # a rule in force, so a call would be made if the ask got that far
    task = task_for_ops(api)
    r = ask(api, task, {"line": "OK to send s3://acme-bucket/launch?", "kind": "ok"})
    assert 400 <= r.status_code < 500, r.text
    code, detail = refusal_of(r)
    assert code == "lint" and "s3:// link" in detail and "acme-bucket" not in detail, r.text
    assert judge.calls == [], "refused in plain code: no model call"
    assert version(api, task) == task["version"], "nothing written"


def test_an_ok_the_rule_check_passes_is_asked_whatever_its_shape(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    line = (
        "Can we sign off on the wording in this thread so the editing team can finish the launch note "
        "and the support team can use the same wording when they follow up on this task?"
    )
    assert len(line) > 140
    r = ask(api, task, {"line": line, "kind": "ok"})
    assert r.status_code == 200, r.text
    assert refusals(api) == []


def test_a_bot_can_ask_a_second_question_before_the_first_is_answered(ruled):
    api, _ = ruled
    task = task_for_ops(api)
    with api.app.state.store.transaction() as c:
        from backend import person_asks

        first = person_asks.mention(c, "bot:ops", task["id"], "human:ana", "Which date works?")
        second = person_asks.mention(c, "bot:ops", task["id"], "human:ana", "Which room should I book?")
        assert first["id"] != second["id"]
        assert person_asks.open_mention(c, first["id"])
        assert person_asks.open_mention(c, second["id"])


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


def test_the_shared_ask_writer_refuses_internal_links(ruled):

    api, _ = ruled
    task = task_for_ops(api)
    with api.app.state.store.transaction() as c:
        shown = X.shown(c, bot="ops")
        with pytest.raises(H.Refused) as refused:
            H.task_ask(
                c,
                "bot:ops",
                task["id"],
                "human:ana",
                "Read s3://acme-bucket/draft and approve it?",
                shows=shown,
                seen_version=task["version"],
            )
        assert refused.value.rule == "lint"


# ---- the built-in rule (AC-7, AC-8, AC-9) ---------------------------------------------------------------------------


def test_asks_to_a_person_is_on_once_and_a_team_that_turns_it_off_keeps_it_off(api):
    [found] = builtin(api)
    assert found["status"] == "active" and found["kind"] == "internal" and found["if_broken"] == "warn"
    assert found["where_terms"] == OR.ASKS_ONLY
    with api.app.state.store.transaction() as c:
        assert OR.ensure_builtin(c) is None, "added once"
        c.execute("UPDATE org_rules SET status='retired', text='Edited by the team' WHERE id=?", (found["id"],))
    # A restart runs every ensure again.
    with api.app.state.store.transaction() as c:
        assert OR.ensure_builtin(c) is None
    assert builtin(api) == []
    [kept] = sql(api, "SELECT status, text FROM org_rules WHERE id=?", (found["id"],))
    assert kept == {"status": "retired", "text": "Edited by the team"}


def test_the_rule_judges_a_bots_ok_and_a_style_rule_never_stops_it(ruled):
    api, judge = ruled
    judge.needles = {OR.ASKS_TO_A_PERSON: "`"}  # it reads Markdown as breaking the rule
    task = task_for_ops(api)
    r = ask(
        api,
        task,
        {
            **OK,
            "line": "OK the launch note for Issue #123? It goes out Friday with the `sync_invoice` change in README.md.",
        },
    )
    # A style rule never stops an ask: it is asked, and the bot is told the rule it may break.
    assert r.status_code == 200 and "held" not in r.json(), r.text
    [call] = judge.calls  # AC-9: one ask is 1 rule-check call
    assert [rule_row["text"] for rule_row in call["state"]["rules"]] == [OR.ASKS_TO_A_PERSON]
    assert r.json()["rule_warning"]["rules"][0]["text"] == OR.ASKS_TO_A_PERSON
    req_id = r.json().get("requirement_id")
    assert req_id and sql(api, "SELECT id FROM requirements WHERE id=?", (req_id,)), "asked"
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


def test_a_team_rule_and_the_built_in_one_are_judged_in_the_same_call(ruled):
    api, judge = ruled
    color_rule(api)
    task = task_for_ops(api)
    assert ask(api, task, OK).status_code == 200
    [call] = judge.calls
    assert sorted(r["text"] for r in call["state"]["rules"]) == sorted([COLOR, OR.ASKS_TO_A_PERSON])


# A synthetic key: the OpenAI shape the key detector knows (backend/secret_rules.json), never a real one.
SYNTHETIC_KEY = "sk-" + "proj-" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7dE9fG1hJ"


def test_an_ask_holding_a_key_is_refused_without_repeating_it(ruled):
    """Given a bot's OK line to a person holding a key, then plain code refuses it (hubdb_text.
    plain_ask_refusal, the key detector's check) before it is posted, and neither the refusal nor anything stored
    repeats the key."""
    from backend import task_text_keys

    text = f"Can you confirm the vendor key {SYNTHETIC_KEY} is the live one?"
    refused = H.plain_ask_refusal(text)
    assert refused == task_text_keys.REFUSED and SYNTHETIC_KEY not in refused
    api, _ = ruled
    task = task_for_ops(api)
    r = ask(api, task, {"line": text, "kind": "ok"})
    assert 400 <= r.status_code < 500, r.text
    assert SYNTHETIC_KEY not in r.text
    stored = sql(api, "SELECT body FROM messages WHERE body LIKE ?", (f"%{SYNTHETIC_KEY[:12]}%",))
    assert stored == []
    assert all(SYNTHETIC_KEY not in str(row["detail"]) for row in sql(api, "SELECT detail FROM refusals"))
