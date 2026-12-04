"""Rule review shows what was held, one review per rule and reviewer (Product #563).

A held output's reviewer reads the held text and each rule it broke on the hold; holds of one rule for one reviewer
share one open review task, from any bot on any day. A hold written while a second call still pointed at the part that
broke each rule keeps showing that part, only with the text that holds it."""

import json

from backend import org_rule_check as K
from backend import task_rule_gate
from backend.store import H
from backend.tests.helpers.api import get, post
from backend.tests.helpers.org_rule_check import (  # noqa: F401 - fixtures
    COLOR,
    color_rule,
    hold_row,
    not_a_friday,
    ruled,
    say,
    sql,
)

SPLIT = "Thanks for asking about the launch.\nOur favorite color is gold.\nSee you on Monday."


def escalating(api, bots=("ops", "finance")):
    return color_rule(api, if_broken="escalate", reviewer="ben", who={"bots": list(bots)})


def view(api, hold_id, token="ben-test"):
    return get(api, f"rule-holds/{hold_id}", token=token)


def task(api, task_id):
    return sql(api, "SELECT id, title, status, note FROM tasks WHERE id=?", (task_id,))[0]


# ---- the part that broke the rule, on holds written with one -------------------------------------------------------


def test_a_new_hold_names_no_part_and_asks_one_call(ruled):
    api, judge = ruled
    escalating(api)
    held = say(api, SPLIT)["held"]
    card = view(api, held["id"])
    assert card["text"] == SPLIT and [r["part"] for r in card["rules"]] == [None]
    assert len(judge.calls) == 1 and not any(judge.locked)
    assert "part_pending" not in card


def test_an_older_holds_part_shows_only_when_its_text_holds_it(ruled):
    api, _ = ruled
    escalating(api)
    held = say(api, SPLIT)["held"]
    rid = hold_row(api, held["id"])["rule_ids"]
    [rule_id] = json.loads(rid)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE org_rule_holds SET verdict=json_set(verdict, '$.parts', json(?)) WHERE id=?",
            (json.dumps({rule_id: "Our favorite color is gold."}), held["id"]),
        )
    assert view(api, held["id"])["rules"][0]["part"] == "Our favorite color is gold."
    with api.app.state.store.transaction() as c:  # a part from words the reviewer's copy leaves out is never shown
        c.execute(
            "UPDATE org_rule_holds SET verdict=json_set(verdict, '$.parts', json(?)) WHERE id=?",
            (json.dumps({rule_id: "the private words"}), held["id"]),
        )
    assert view(api, held["id"])["rules"][0]["part"] is None


def test_a_part_never_shows_to_someone_who_may_not_read_the_hold(ruled):
    api, _ = ruled
    escalating(api)
    held = say(api, SPLIT)["held"]
    get(api, f"rule-holds/{held['id']}", token="cara-test", expected=404)
    listed = get(api, f"rule-holds?task={hold_row(api, held['id'])['task_id']}", token="ben-test")["holds"]
    assert listed and all("part" not in r for h in listed for r in h["rules"])  # a summary leaves the text out


def test_a_held_asks_copy_reads_without_its_labels():
    said = [("Ask", "May I send the refund note?"), ("Shows", "page:abc@1")]
    assert task_rule_gate.said_text(None, said, plain=True) == "May I send the refund note?\n\npage:abc@1"
    assert task_rule_gate.said_text(None, said) == "Ask: May I send the refund note?\n\nShows: page:abc@1"


# ---- one review per rule and reviewer -----------------------------------------------------------------------------


def test_holds_of_one_rule_from_two_bots_on_two_days_share_one_review(ruled):
    api, _ = ruled
    escalating(api)
    first = hold_row(api, say(api, SPLIT)["held"]["id"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE org_rule_holds SET created_at=? WHERE id=?", ("2026-01-02T10:00:00Z", first["id"]))
    second = hold_row(api, say(api, "Our favorite color is gold, says finance", token="finance-test")["held"]["id"])
    assert second["author"] == "bot:finance" and second["task_id"] == first["task_id"]
    made = task(api, first["task_id"])
    assert made["title"] == f"Held by: {COLOR}"
    assert len(get(api, f"rule-holds?task={first['task_id']}", token="ben-test")["holds"]) == 2


def test_a_decided_review_is_not_joined(ruled):
    api, _ = ruled
    escalating(api)
    first = hold_row(api, say(api, SPLIT)["held"]["id"])
    post(api, f"rule-holds/{first['id']}/keep", {}, token="ben-test")
    assert task(api, first["task_id"])["status"] in ("done", "closed")
    second = hold_row(api, say(api, "Our favorite color is gold")["held"]["id"])
    assert second["task_id"] and second["task_id"] != first["task_id"]


def test_the_review_closes_only_once_every_hold_on_it_is_decided(ruled):
    api, _ = ruled
    escalating(api)
    holds = [say(api, f"Try {n}.\nOur favorite color is gold.")["held"]["id"] for n in range(3)]
    task_id = hold_row(api, holds[0])["task_id"]
    post(api, f"rule-holds/{holds[0]}/keep", {}, token="ben-test")
    nonce = view(api, holds[1])["nonce"]
    post(api, f"rule-holds/{holds[1]}/send", {"nonce": nonce}, token="ben-test")
    assert task(api, task_id)["status"] == "open"
    post(api, f"rule-holds/{holds[2]}/keep", {}, token="ben-test")
    assert task(api, task_id)["status"] in ("done", "closed")


def test_a_review_title_is_one_line_and_cut():
    long = {"text": "Never   share\n" + "x" * 400}
    title = K.review_title(long)
    assert "\n" not in title and len(title) == K.REVIEW_TITLE_MAX and title.endswith("…")
    assert K.review_title({"text": ""}) == K.REVIEW_TITLE
    assert K.review_title("No Markdown") == "Held by: No Markdown"  # an appeal names its rule as text


# ---- after Review 1 -----------------------------------------------------------------------------------------------


def test_an_appealed_hold_joins_the_rules_open_review(ruled):
    api, _ = ruled
    color_rule(api, reviewer="ben", who={"bots": ["ops", "finance"]})
    tasks = []
    for token in ("ops-test", "finance-test"):
        held = say(api, "Our favorite color is gold", token=token)["held"]
        tasks.append(post(api, f"rule-holds/{held['id']}/appeal", {"why": "It is public."}, token=token)["task_id"])
    assert tasks[0] and tasks[0] == tasks[1]
    assert len(sql(api, "SELECT id FROM tasks WHERE status='open' AND title LIKE 'Held by: %'")) == 1


def test_a_hold_names_the_rule_it_is_on_first_never_a_warn(ruled):
    from backend.tests.helpers.org_rule_check import rule

    api, judge = ruled
    judge.needles["Never mention gold."] = "gold"
    rule(api, {"kind": "internal", "text": "Never mention gold.", "who": {"bots": ["ops"]}, "if_broken": "warn"})
    escalating(api)
    with api.app.state.store.transaction() as c:  # the Warn rule first in the verdict's order
        c.execute("UPDATE org_rules SET created_at='2000-01-01T00:00:00Z' WHERE text='Never mention gold.'")
    held = say(api, SPLIT)["held"]
    card = view(api, held["id"])
    assert len(card["rules"]) == 2
    assert card["rules"][0]["text"] == COLOR and card["rules"][0]["if_broken"] == "escalate"
