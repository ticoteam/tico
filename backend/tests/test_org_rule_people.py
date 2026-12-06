"""Org rules check people's writes (docs/dev/rules-plan.md): a person's message, and what their Assistant or Agent Ops writes
for them, is checked as that person and held as theirs. Acme is test_org_rules' fictional company: Ana owns it, Ben is
above Ops, Cara is on Support, and Eve is on no team."""

import json
import pathlib
import subprocess
import sys
import textwrap
import threading

import pytest

from backend import org_rule_check as K
from backend import org_rules as R
from backend import threads as T
from backend import views
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.org_rule_check import COLOR, bodies, chat, color_rule, events, hold_row, ruled  # noqa: F401
from backend.tests.helpers.org_rules import as_bot, org, rule  # noqa: F401
from backend.tests.helpers.thread_api import new_thread, say  # noqa: F401
from backend.tests.helpers.bot_home_merge import merge_api as merge_homes, room as chat_room_with

EVERYONE = {"everyone": True}


def block_everyone(api, **more):
    return rule(api, {"kind": "internal", "text": COLOR, "who": EVERYONE, **more})


def write(api, token, text, to="ben", **more):
    r = api.post("/api/v2/messages", json={"to": to, "text": text, **more}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def status(api, path, token):
    return api.get("/api/v2/" + path, headers=headers(token)).status_code


def sql(api, query, args=()):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(query, args)]


def add_fay(api):
    """Fay is on the roster and on no team: she is neither the author, an editor nor an admin of the rule."""
    with api.app.state.store.transaction() as c:
        c.execute("INSERT OR IGNORE INTO humans(id, name, email) VALUES('fay', 'Fay', 'fay@acme.example')")
        raw = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        raw["people"].append({"id": "fay", "email": "fay@acme.example", "name": "Fay"})
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(raw),))


def test_a_persons_message_is_held_by_a_block_rule_and_its_author_reads_it_with_the_reason(ruled):
    api, _ = ruled
    block_everyone(api)
    got = write(api, "cara-test", "Our favorite color is gold.")
    assert got["held"]["outcome"] == "blocked"
    hold = hold_row(api, got["held"]["id"])
    assert hold["author"] == "human:cara" and hold["state"] == "held"
    assert not bodies(api, "favorite color is gold")  # nothing is delivered
    mine = get(api, f"rule-holds/{hold['id']}", token="cara-test")
    assert mine["text"] == "Our favorite color is gold." and mine["can_withdraw"] and not mine["can_send"]
    assert [r["text"] for r in mine["rules"]] == [COLOR]  # the reason it was held
    assert "nonce" not in mine  # only a reviewer can send it
    # An admin reads it and may send it; a teammate with no part in the rule reads nothing.
    assert get(api, f"rule-holds/{hold['id']}", token="ben-test")["can_send"]
    add_fay(api)
    assert status(api, f"rule-holds/{hold['id']}", "fay-test") == 404


def test_a_persons_chat_message_held_in_their_direct_chat_is_listed_by_that_thread(ruled):
    api, _ = ruled
    chat(api, "Hello there.", to="finance", token="cara-test")  # the direct chat exists before the rule does
    block_everyone(api)
    hold_id = chat(api, "Our favorite color is gold.", to="finance", token="cara-test")["held"]["id"]
    with api.app.state.store.read() as c:
        thread = views.direct_chat(c, "human:cara", "finance")["id"]
    place = json.loads(hold_row(api, hold_id)["payload"])["provenance"]["place"]
    assert place["thread"] == thread  # the place names the chat
    listed = get(api, f"rule-holds?thread={thread}", token="cara-test")
    assert [h["id"] for h in listed["holds"]] == [hold_id]
    assert get(api, "rule-holds?thread=some-other-chat", token="cara-test")["holds"] == []


def test_a_where_thread_rule_holds_a_task_comment_in_that_task_and_not_in_another(ruled):
    api, _ = ruled
    task = post(api, "tasks", {"owner": "ops", "title": "Write the launch note", "body": "Draft it."})
    other = post(api, "tasks", {"owner": "ops", "title": "Write the other note", "body": "Draft it."})
    thread = sql(api, "SELECT conversation_id FROM tasks WHERE id=?", (task["id"],))[0]["conversation_id"]
    rule(api, {"kind": "internal", "text": COLOR, "who": EVERYONE, "where": [f"thread:{thread}"]})
    held = post(api, f"tasks/{task['id']}/comments", {"text": "Our favorite color is red."}, token="ops-test")
    assert held["held"], held
    assert bodies(api, "favorite color is red") == []
    post(api, f"tasks/{other['id']}/comments", {"text": "Our favorite color is red."}, token="ops-test")
    assert len(bodies(api, "favorite color is red")) == 1  # the other task's thread is not the rule's


def test_send_anyway_is_for_the_rule_author_and_refused_to_the_author_and_to_others(ruled):
    api, _ = ruled
    block_everyone(api)  # Ana wrote the rule
    add_fay(api)
    hold_id = write(api, "cara-test", "Our favorite color is gold.")["held"]["id"]
    post(api, f"rule-holds/{hold_id}/send", {"nonce": "guess"}, token="cara-test", expected=404)
    post(api, f"rule-holds/{hold_id}/send", {"nonce": "guess"}, token="fay-test", expected=404)
    view = get(api, f"rule-holds/{hold_id}", token="ana-test")
    assert view["can_send"]
    sent = post(api, f"rule-holds/{hold_id}/send", {"nonce": view["nonce"]}, token="ana-test")
    assert sent["hold"]["state"] == "sent"
    assert len(bodies(api, "favorite color is gold")) == 1


@pytest.fixture
def first_built(monkeypatch):
    """The registries as the first app of a server process finds them: nothing its own parts register is there yet."""
    for table in (K.REPLAY, K.PREPARE, K.AUDIENCE):
        for operation in list(table):
            monkeypatch.delitem(table, operation)


def test_send_anyway_makes_a_held_edit_on_the_first_app_a_server_builds(first_built, ruled):
    api, _ = ruled
    thread = new_thread(api)
    message = say(api, thread["id"], "Hello there.", token="ben-test")
    block_everyone(api)
    r = api.patch(
        f"/api/v2/messages/{message['id']}", json={"text": "Our favorite color is gold."}, headers=headers("ben-test")
    )
    assert r.status_code == 200, r.text
    hold_id = r.json()["held"]["id"]
    assert not bodies(api, "favorite color is gold")
    view = get(api, f"rule-holds/{hold_id}", token="ana-test")
    assert view["can_send"]
    sent = post(api, f"rule-holds/{hold_id}/send", {"nonce": view["nonce"]}, token="ana-test")
    assert sent["hold"]["state"] == "sent"
    assert len(bodies(api, "favorite color is gold")) == 1
    assert set(K.REPLAY) <= set(api.app.state.rule_tables[0])


def test_a_new_server_process_can_send_every_write_it_registered(tmp_path):
    """The real first build, in its own process: the writes that install after the rule checks are in its tables too."""
    code = textwrap.dedent(f"""
        import pathlib, yaml
        from backend import org_rule_check as K
        from backend.app import create_app
        from backend.config import Settings
        root = pathlib.Path({str(tmp_path)!r}); registry = root / "registry"; registry.mkdir()
        (registry / "hub-access.yaml").write_text(yaml.safe_dump({{"owner": "ana@acme.example", "bot_admins": []}}))
        table, prepare, audience = create_app(Settings(db_path=root / "hub.db", registry_dir=registry)).state.rule_tables
        assert set(K.REPLAY) == set(table), set(K.REPLAY) ^ set(table)
        assert set(K.PREPARE) == set(prepare) and set(K.AUDIENCE) == set(audience)
        assert {{"threads_edit", "assistant_message", "slack_message"}} <= set(table), set(table)
    """)
    root = pathlib.Path(__file__).resolve().parents[2]
    done = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]


def test_send_anyway_writes_the_message_as_its_person_not_as_a_bot(ruled):
    api, _ = ruled
    block_everyone(api)
    hold_id = write(api, "cara-test", "Our favorite color is gold.")["held"]["id"]
    view = get(api, f"rule-holds/{hold_id}", token="ana-test")
    post(api, f"rule-holds/{hold_id}/send", {"nonce": view["nonce"]}, token="ana-test")
    [row] = sql(api, "SELECT sender_id FROM messages WHERE body LIKE ?", ("%favorite color is gold%",))
    assert row["sender_id"] == "human:cara"


def test_edit_and_resend_takes_the_hold_back_and_the_resend_is_checked_again(ruled):
    api, judge = ruled
    block_everyone(api)
    hold_id = write(api, "cara-test", "Our favorite color is gold.")["held"]["id"]
    add_fay(api)
    post(api, f"rule-holds/{hold_id}/withdraw", {}, token="fay-test", expected=404)  # not the author
    assert post(api, f"rule-holds/{hold_id}/withdraw", {}, token="cara-test")["state"] == "kept"
    post(api, f"rule-holds/{hold_id}/withdraw", {}, token="cara-test", expected=409)  # already decided
    # Resent unchanged, it is checked and held again as a new hold; the same text and rules answer from the cache, so
    # the model is not asked a second time.
    again = write(api, "cara-test", "Our favorite color is gold.")["held"]["id"]
    assert again != hold_id and hold_row(api, again)["state"] == "held"
    # Edited, the new text passes and is delivered once; the first text is not.
    assert "held" not in write(api, "cara-test", "Our favorite shade is gold.")
    assert len(bodies(api, "favorite shade is gold")) == 1 and not bodies(api, "favorite color is gold")
    assert len(judge.calls) == 2 and hold_row(api, hold_id)["state"] == "kept"


def test_an_assistant_message_is_checked_and_held_as_the_person_it_is_written_for(ruled):
    api, judge = ruled
    block_everyone(api)
    settings = api.app.state.auth.settings
    bot = settings.assistant_bot
    as_bot(api, bot, "coo-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug=?", (bot,))
    # As `auth.chat_person` builds it: Ana, acting through her Assistant bot's credential.
    settings.test_identities["ana-assistant"] = Identity(
        "human:ana", "owner", "ana@acme.example", via="assistant", task_actor="bot:" + bot, agent="test", confirmed=True
    )
    got = write(api, "ana-assistant", "Our favorite color is gold.")
    assert got["held"]["outcome"] == "blocked" and len(judge.calls) == 1
    hold = hold_row(api, got["held"]["id"])
    assert hold["author"] == "human:ana"
    provenance = json.loads(hold["payload"])["provenance"]
    assert provenance["via"] == "assistant" and provenance["authenticated"] == "bot:" + bot
    assert get(api, f"rule-holds/{hold['id']}", token="ana-test")["text"] == "Our favorite color is gold."
    add_fay(api)
    assert status(api, f"rule-holds/{hold['id']}", "fay-test") == 404


@pytest.mark.parametrize("how", ["timeout", "budget", "error"])
def test_a_persons_message_goes_through_unchecked_when_the_check_fails(ruled, monkeypatch, how):
    api, judge = ruled
    block_everyone(api)
    existing_threads = set(threading.enumerate()) if how == "timeout" else set()
    if how == "timeout":
        monkeypatch.setitem(K.DEADLINES, "low", 0.2)
        judge.hold = threading.Event()
    elif how == "budget":
        api.app.state.store.settings.decisions_monthly_usd = 1.0
        with api.app.state.store.transaction() as c:
            H.event(c, H.TICO_ACTOR, "judge.spend", "task-creation-rule@2", {"cost_usd": 5.0})
    else:
        judge.fail = RuntimeError("provider down")
    try:
        got = write(api, "cara-test", "Our favorite color is gold.")
    finally:
        if judge.hold:
            judge.hold.set()
            # The timed-out worker still records model spend using this test's store.
            for worker in threading.enumerate():
                if worker.name == "org-rule-check" and worker not in existing_threads:
                    worker.join(5)
                    assert not worker.is_alive(), "rule-check worker did not finish after the model was released"
    assert "held" not in got and len(bodies(api, "favorite color is gold")) == 1
    [event] = events(api, "rules.unchecked")
    assert event["actor"] == "human:cara" and json.loads(event["detail"])["reason"] == how


def test_a_persons_message_with_no_rule_for_it_makes_no_call(ruled):
    api, judge = ruled
    color_rule(api)  # a rule for Ops' writes only
    assert "held" not in write(api, "cara-test", "Our favorite color is gold.")
    assert judge.calls == [] and len(bodies(api, "favorite color is gold")) == 1


def test_where_kind_dm_holds_direct_chats_and_group_dms_and_not_a_thread(ruled):
    api, judge = ruled
    block_everyone(api, where=["kind:dm"])
    assert write(api, "cara-test", "Our favorite color is gold.")["held"]["outcome"] == "blocked"
    # A group conversation from the old route is a personal DM, as `threads.dm` makes one.
    group = post(api, "conversations", {"participants": ["ben", "ana"], "subject": "Palette"}, token="cara-test")
    assert write(api, "cara-test", "Our favorite color is teal.", conversation_id=group["id"])["held"]
    assert len(judge.calls) == 2
    # A thread with members is no DM, whoever is in it: no call.
    thread = post(
        api, "threads", {"title": "Palette", "audience": "members", "members": ["human:ben"]}, token="cara-test"
    )
    assert "held" not in post(
        api, f"threads/{thread['id']}/messages", {"text": "Our favorite color is red."}, token="cara-test"
    )
    assert len(judge.calls) == 2


def test_where_team_holds_the_writes_of_that_group_and_not_anyone_else(ruled):
    api, _ = ruled
    block_everyone(api, where=["team:support"])  # Cara is on Support; Ana is on no team
    assert write(api, "cara-test", "Our favorite color is gold.")["held"]["outcome"] == "blocked"
    assert "held" not in write(api, "ana-test", "Our favorite color is gold.")


def test_where_thread_holds_writes_in_that_conversation_only(ruled):
    api, _ = ruled
    group = post(api, "conversations", {"participants": ["ben", "ana"], "subject": "Palette"}, token="cara-test")
    block_everyone(api, where=[f"thread:{group['id']}"])
    assert write(api, "cara-test", "Our favorite color is gold.", conversation_id=group["id"])["held"]
    assert "held" not in write(api, "cara-test", "Our favorite shade is gold.")


def test_where_has_outside_members_matches_only_a_place_with_an_outside_member(ruled):
    api, _ = ruled
    made = block_everyone(api, where=["has_outside_members"])
    rule_id = (made.get("rule") or made)["id"]
    outside = {"thread": "t", "kind": "thread", "teams": [], "outside": True}
    inside = {"thread": "t", "kind": "thread", "teams": [], "outside": False}
    with api.app.state.store.read() as c:
        assert [r["id"] for r in R.matching(c, "human:cara", (), outside)] == [rule_id]
        assert R.matching(c, "human:cara", (), inside) == []
        assert R.matching(c, "human:cara", (), None) == []  # no place to read: the where rule does not match


def test_where_takes_the_four_targets_and_names_a_real_team_or_thread(ruled):
    api, _ = ruled
    base = {"kind": "internal", "text": COLOR, "who": EVERYONE}
    rule(api, {**base, "where": ["color:red"]}, expected=422)
    rule(api, {**base, "where": ["team:nobody"]}, expected=404)
    made = rule(api, {**base, "where": ["has_outside_members", "kind:dm", "team:support"]})
    assert set((made.get("rule") or made)["where"]) == {"has_outside_members", "kind:dm", "team:support"}


def test_people_have_their_own_daily_call_cap(ruled, monkeypatch):
    from backend import limits

    api, judge = ruled
    block_everyone(api)
    monkeypatch.setitem(limits.CEILINGS, K.RULES_CALL, {"day": 1})
    with api.app.state.store.transaction() as c:
        limits.record(c, "people-spent", {"rules:people": K.RULES_CALL})
    got = write(api, "cara-test", "Our favorite color is gold.")
    assert "held" not in got and judge.calls == []  # over the people's cap: delivered unchecked
    assert get(api, "rules/stats")["unchecked_today"] == 1
    # The bots' cap is their own: Ops' write is still checked.
    assert write(api, "ops-test", "Our favorite color is gold.", to="ana")["held"]["outcome"] == "blocked"
    assert len(judge.calls) == 1


def test_a_persons_own_write_is_checked_and_passes_when_the_bots_enforcing_room_is_spent(ruled, monkeypatch):
    from backend import limits

    api, judge = ruled
    made = block_everyone(api)
    monkeypatch.setitem(limits.CEILINGS, K.GATE_CALL, {"day": 1})
    monkeypatch.setitem(limits.CEILINGS, K.GATE_HOLD, {"day": 1})
    with api.app.state.store.transaction() as c:
        limits.record(c, "flood", {K.GATE_COMPANY: K.GATE_CALL, f"rule:{made['id']}": K.GATE_HOLD})
    assert "held" not in write(api, "cara-test", "The deploy is green.") and len(judge.calls) == 1
    # Put on the hold path because the day's calls were spent, with no hold room left: unchecked, never held or refused.
    spent = {
        "author": "human:cara",
        "operation": "message",
        "outcome": "too_large",
        "local": "day_cap",
        "broken": [made["id"]],
        "rules": [{"id": made["id"], "version": made["version"], "if_broken": "block", "text": COLOR}],
    }
    with api.app.state.store.transaction() as c:
        got = K._fail_closed(c, spent)
    assert (got["outcome"], got["broken"]) == ("unchecked", [])
    assert [json.loads(e["detail"])["reason"] for e in events(api, "rules.unchecked")] == ["day_cap"]


def test_people_calls_and_spend_are_counted_apart_from_the_bots(ruled):
    from backend import limits

    api, _ = ruled
    store = api.app.state.store
    assert isinstance(K.reserve_rules(store, True, 1), list)
    assert isinstance(K.reserve_rules(store, False, 1), list)
    with store.transaction() as c:
        H.event(c, H.TICO_ACTOR, "judge.call", "rule-check@1", {"people": True, "cost_usd": 2.5})
        H.event(c, H.TICO_ACTOR, "judge.call", "rule-check@1", {"cost_usd": 1.0})
        H.event(c, H.TICO_ACTOR, "judge.call", "task-creation-rule@2", {"people": True, "cost_usd": 4.0})
    with store.read() as c:
        assert limits.count(c, "rules:people", K.RULES_CALL, 0) == 1
        assert limits.count(c, "rules:bots", K.RULES_CALL, 0) == 1
    assert get(api, "rules/stats")["people_usd"] == 2.5


def test_an_inbound_message_is_held_with_its_source_and_origin(ruled):
    api, judge = ruled
    block_everyone(api)
    store, text = api.app.state.store, "Our favorite color is gold."
    verdict = K.inbound(
        store,
        judge,
        "human:cara",
        "message",
        text,
        ["human:ben"],
        source="slack",
        authenticated="bot:slack",
        origin="C024BE91",
    )
    assert verdict["outcome"] == "broken" and K.holds(verdict)
    assert verdict["author"] == "human:cara" and verdict["sender"] == "bot:slack" and verdict["via"] == "slack"
    assert verdict["origin"] == {"source": "slack", "origin": "C024BE91"}
    with store.transaction() as c:
        gate = K.apply(c, verdict, text, {"body": {}})
    provenance = json.loads(hold_row(api, gate["held"]["id"])["payload"])["provenance"]
    assert provenance["origin"] == {"source": "slack", "origin": "C024BE91"} and provenance["via"] == "slack"


def test_an_inbound_message_with_no_principal_is_held_as_its_source(ruled):
    api, judge = ruled
    block_everyone(api)
    verdict = K.inbound(
        api.app.state.store,
        judge,
        None,
        "message",
        "Our favorite color is gold.",
        ["human:ben"],
        source="slack",
        origin="C024BE91",
    )
    assert verdict["author"] == "slack:C024BE91" and K.holds(verdict)


def test_send_anyway_posts_a_held_thread_message_once_as_the_person(ruled):
    api, judge = ruled
    block_everyone(api)
    store, text = api.app.state.store, "Our favorite color is gold."
    with store.transaction() as c:
        thread = T.create(c, Identity("human:cara", "human"), title="Colors", audience="members", members=["human:ben"])

    def place(c, author, recipients):
        return K.place_for(c, author, recipients, thread["id"])

    verdict = K.preflight(store, judge, Identity("human:cara", "human"), "threads", text, ["human:ben"], place=place)
    assert verdict["outcome"] == "broken" and K.holds(verdict)
    replay = {
        "thread_id": thread["id"],
        "body": text,
        "kind": "say",
        "refs": None,
        "parent_message_id": None,
        "recipient_id": None,
        "via": None,
        "origin": None,
        "attachments": None,
    }
    with store.transaction() as c:
        held = K.apply(c, verdict, text, replay)["held"]
    assert bodies(api, "favorite color is gold") == []  # held: nothing is written yet
    calls = len(judge.calls)
    view = get(api, f"rule-holds/{held['id']}")
    assert view["can_send"] and view["text"] == text
    sent = post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]})
    assert sent["hold"]["state"] == "sent"
    assert len(bodies(api, "favorite color is gold")) == 1 and len(judge.calls) == calls  # no second check
    with store.read() as c:
        row = c.execute("SELECT sender_id, conversation_id FROM messages WHERE body=?", (text,)).fetchone()
    assert (row[0], row[1]) == ("human:cara", thread["id"])  # as the person, into the thread
    post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, expected=409)


def test_a_held_first_message_makes_no_dm_until_its_send_anyway_posts_it(ruled):
    api, judge = ruled
    block_everyone(api)
    store, text = api.app.state.store, "Kickoff: our favorite color is gold."
    cara = Identity("human:cara", "human")
    verdict = K.preflight(store, judge, cara, "threads", text, ["human:ben"])
    with store.read() as c:
        conversations = c.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    with store.transaction() as c:
        held = T.post(c, cara, None, text, checked=verdict, start={"dm": ["human:ben"], "title": "Kickoff"})
    assert held["held"]["id"] and K.holds(verdict)
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == conversations  # no DM yet
    assert bodies(api, "Kickoff:") == []
    view = get(api, f"rule-holds/{held['held']['id']}")
    assert view["can_send"]
    sent = post(api, f"rule-holds/{held['held']['id']}/send", {"nonce": view["nonce"]})
    assert sent["hold"]["state"] == "sent"
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == conversations + 1
        row = c.execute("SELECT sender_id, conversation_id FROM messages WHERE body=?", (text,)).fetchone()
    assert (row[0], row[1] is not None) == ("human:cara", True)  # one message, as the person, in the new DM
    assert len(bodies(api, "Kickoff:")) == 1


def test_a_non_member_gets_404_for_a_held_message_and_no_hold_names_the_participants(ruled):
    api, judge = ruled
    block_everyone(api)
    add_fay(api)
    store = api.app.state.store
    with store.transaction() as c:
        conv = H.open_conversation(c, "human:cara", ["human:cara", "human:ben"], kind="chat", subject="Pay talk")
    text = "Pay talk: our favorite color is gold."
    r = api.post(
        "/api/v2/messages", json={"to": "ben", "text": text, "conversation_id": conv["id"]}, headers=headers("fay-test")
    )
    assert r.status_code == 404, r.text
    assert sql(api, "SELECT COUNT(*) AS n FROM org_rule_holds")[0]["n"] == 0
    assert judge.calls == [] and bodies(api, "Pay talk") == []


def test_a_hold_is_made_only_for_the_audience_the_check_named(ruled):
    api, judge = ruled
    block_everyone(api)
    store, text = api.app.state.store, "Our favorite color is gold."
    cara = Identity("human:cara", "human")
    verdict = K.preflight(store, judge, cara, "threads", text, ["human:ben"])
    with store.transaction() as c:
        assert K.apply(c, verdict, text, {}, audience_now=["human:ben", "human:fay"]) == {"moved": True}
        assert c.execute("SELECT COUNT(*) FROM org_rule_holds").fetchone()[0] == 0
        held = K.apply(c, verdict, text, {}, audience_now=["human:ben", "human:cara"])
    assert held["held"]["id"]


def test_a_held_chat_upload_keeps_its_file_and_is_written_with_it_once_when_sent_anyway(ruled):
    api, judge = ruled
    block_everyone(api)  # Ana wrote the rule
    text = "Our favorite color is gold."
    response = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": text},
        files={"files": ("notes.txt", b"gold notes", "text/plain")},
        headers=headers("cara-test"),
    )
    assert response.status_code == 200, response.text
    held = response.json()["held"]
    assert held["outcome"] == "blocked" and held["can_withdraw"] and "nonce" not in held
    assert bodies(api, "favorite color is gold") == [] and len(judge.calls) == 1
    assert hold_row(api, held["id"])["operation"] == "chat_upload"
    view = get(api, f"rule-holds/{held['id']}", token="ana-test")
    assert (
        post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ana-test")["hold"]["state"]
        == "sent"
    )
    rows = sql(api, "SELECT sender_id, refs FROM messages WHERE body=?", (text,))
    assert len(rows) == 1 and rows[0]["sender_id"] == "human:cara"
    assert [a["name"] for a in json.loads(rows[0]["refs"])["attachments"]] == ["notes.txt"]
    assert len(judge.calls) == 1  # no second check


def test_a_message_to_the_assistant_is_held_as_its_person_and_posted_only_when_sent_anyway(ruled):
    api, judge = ruled
    block_everyone(api)
    settings = api.app.state.auth.settings
    as_bot(api, settings.assistant_bot, "coo-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug=?", (settings.assistant_bot,))
    text = "Our favorite color is gold."
    held = post(api, "assistant/messages", {"text": text}, token="cara-test")["held"]
    assert held["outcome"] == "blocked" and len(judge.calls) == 1
    assert bodies(api, "favorite color is gold") == []
    hold = hold_row(api, held["id"])
    assert hold["author"] == "human:cara" and hold["operation"] == "assistant_message"
    view = get(api, f"rule-holds/{held['id']}", token="ana-test")
    assert (
        post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ana-test")["hold"]["state"]
        == "sent"
    )
    [row] = sql(api, "SELECT sender_id, recipient_id FROM messages WHERE body=?", (text,))
    assert (row["sender_id"], row["recipient_id"]) == ("human:cara", "bot:" + settings.assistant_bot)


def test_a_message_to_an_assistant_thread_is_checked_in_that_thread_not_in_main(ruled):
    """A `where: thread:<X>` rule holds a message to the Assistant thread X and not one to Main; a rule on Main holds
    Main's and not X's. The thread checked is the thread written to."""
    api, _ = ruled
    settings = api.app.state.auth.settings
    as_bot(api, settings.assistant_bot, "coo-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug=?", (settings.assistant_bot,))
    main = get(api, "assistant", "cara-test")["room_id"]
    side = post(api, "assistant/threads", {}, token="cara-test")["id"]
    block_everyone(api, where=[f"thread:{side}"])

    def send(text, thread=None):
        return post(
            api, "assistant/messages", {"text": text, **({"thread": thread} if thread else {})}, token="cara-test"
        )

    held = send("Our favorite color is gold.", side)["held"]
    assert json.loads(hold_row(api, held["id"])["payload"])["provenance"]["place"]["thread"] == side
    assert "held" not in send("Our favorite color is teal.")
    other = post(api, "assistant/threads", {}, token="cara-test")["id"]
    block_everyone(api, where=[f"thread:{main}"])
    assert "held" in send("Our favorite color is red.")
    assert "held" not in send("Our favorite color is green.", other)
    placed = sql(api, "SELECT body, conversation_id FROM messages WHERE body LIKE 'Our favorite color is%'")
    assert {r["body"]: r["conversation_id"] for r in placed} == {
        "Our favorite color is teal.": main,
        "Our favorite color is green.": other,
    }


def test_a_held_answer_is_the_hold_its_sender_can_act_on_and_the_rule_author_can_send_her_own(ruled):
    api, _ = ruled
    block_everyone(api)  # Ana wrote the rule
    held = write(api, "cara-test", "Our favorite color is gold.")["held"]
    assert held["can_withdraw"] and not held["can_send"] and "nonce" not in held
    assert held["text"] == "Our favorite color is gold." and held["reason"]
    own = write(api, "ana-test", "Our favorite color is gold.")["held"]
    assert own["can_send"] and own["can_withdraw"] and own["nonce"]
    assert (
        post(api, f"rule-holds/{own['id']}/send", {"nonce": own["nonce"]}, token="ana-test")["hold"]["state"] == "sent"
    )


def test_a_where_thread_rule_holds_a_post_to_that_thread_and_a_root_rule_holds_its_sub_threads(ruled):
    api, _ = ruled
    root = new_thread(api, title="Colors", members=("human:ben",))
    rule(api, {"kind": "internal", "text": COLOR, "who": EVERYONE, "where": [f"thread:{root['id']}"]})
    posted = api.post(
        f"/api/v2/threads/{root['id']}/messages",
        json={"text": "Our favorite color is gold."},
        headers=headers("ben-test"),
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["held"]["outcome"] == "blocked"
    assert bodies(api, "favorite color is gold") == []
    parent = say(api, root["id"], "Hello team.", token="ben-test")
    sub = new_thread(api, title="Sub", members=("human:ben",), parent_message_id=parent["id"])
    under = api.post(
        f"/api/v2/threads/{sub['id']}/messages",
        json={"text": "Our favorite color is gold."},
        headers=headers("ben-test"),
    )
    assert under.status_code == 200 and "held" in under.json(), under.text
    assert bodies(api, "favorite color is gold") == []


def test_a_thread_post_rechecks_its_audience_inside_the_write(ruled):
    """A rule With Ben holds a post while Ben reads the thread. Ben taken out between the check and the write: the check
    no longer describes the post, so nothing is held or written and the sender checks again."""
    api, judge = ruled
    rule(api, {"kind": "internal", "text": COLOR, "who": EVERYONE, "with": {"people": ["ben"]}})
    store, text = api.app.state.store, "Our favorite color is gold."
    cara = Identity("human:cara", "human")
    with store.transaction() as c:
        thread = T.create(c, cara, title="Colors", audience="members", members=["human:ben", "human:ana"])
        people = K.thread_people(c, {"thread_id": thread["id"]})
    verdict = K.preflight(store, judge, cara, "threads", text, people)
    assert K.holds(verdict) and verdict["recipients"] == ["human:ana", "human:ben"]
    with store.transaction() as c:
        gone = dict(
            c.execute(
                "SELECT * FROM thread_members WHERE thread_id=? AND actor='human:ben'", (thread["id"],)
            ).fetchone()
        )
        c.execute("DELETE FROM thread_members WHERE id=?", (gone["id"],))
    before = len(bodies(api, "favorite color is gold"))
    with store.transaction() as c, pytest.raises(Problem) as moved:
        T.post(c, cara, thread["id"], text, checked=verdict)
    assert moved.value.status == 409 and moved.value.code == "moved"
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM org_rule_holds").fetchone()[0] == 0
    assert len(bodies(api, "favorite color is gold")) == before
    # The audience the check named still holds it, and the answer is the hold as its sender reads it.
    with store.transaction() as c:
        c.execute(
            f"INSERT INTO thread_members({','.join(gone)}) VALUES({','.join('?' * len(gone))})", tuple(gone.values())
        )
    with store.transaction() as c:
        held = T.post(c, cara, thread["id"], text, checked=verdict)
    assert held["held"]["can_withdraw"] and held["held"]["text"] == text and held["held"]["reason"]


def moved_chat(api, bot="ops"):
    """ana's personal chat with `bot` moved into the bot's Home: (the Home's id, the room the chat was in)."""
    store = api.app.state.store
    with store.transaction() as c:
        cid = chat_room_with(c, "human:ana", bot)
        H.say(c, "human:ana", "bot:" + bot, "An earlier chat", conversation_id=cid)
    merge_homes(api)
    with store.read() as c:
        return T.home(c, "bot:" + bot, create=False)["id"], cid


def test_a_persons_message_to_a_moved_bot_with_no_room_named_is_checked_in_its_home(ruled):
    """A person's message to a bot that names no room lands in the bot's Home once its chats have moved, so the rule check
    names that Home: a `where: thread:<home>` rule holds it."""
    api, _ = ruled
    home, _ = moved_chat(api)
    block_everyone(api, where=[f"thread:{home}"])
    got = api.post(
        "/api/v2/messages", json={"to": "bot:ops", "text": "Our favorite color is gold."}, headers=headers("ana-test")
    )
    assert got.status_code == 200, got.text
    hold = hold_row(api, got.json()["held"]["id"])
    assert json.loads(hold["payload"])["provenance"]["place"]["thread"] == home
    assert not bodies(api, "favorite color is gold")


def test_a_moved_bots_archived_home_is_made_again_before_a_persons_message_is_checked(ruled):
    """Once the Home a moved chat went into is archived, the next message is checked in the Home it makes again (the write
    would make the same one), not in the direct chat's place."""
    api, _ = ruled
    home, _ = moved_chat(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), home))
    block_everyone(api)
    got = api.post(
        "/api/v2/messages",
        json={"to": "bot:ops", "text": "Our favorite color is gold again."},
        headers=headers("ana-test"),
    )
    assert got.status_code == 200, got.text
    fresh = json.loads(hold_row(api, got.json()["held"]["id"])["payload"])["provenance"]["place"]["thread"]
    with api.app.state.store.read() as c:
        assert fresh and fresh != home
        assert T.home(c, "bot:ops", create=False)["id"] == fresh
        assert T.thread_row(c, fresh)["audience"] == "home"


def test_a_persons_message_naming_a_moved_bot_by_slug_or_id_is_checked_in_its_home(ruled):
    """A person's message names a bot by its bare slug or its id as well as by `bot:<slug>`. Each spelling is the same bot,
    so each lands in its Home and a `where: thread:<home>` rule holds it there."""
    api, _ = ruled
    home, _ = moved_chat(api)
    block_everyone(api, where=[f"thread:{home}"])
    with api.app.state.store.read() as c:
        bot_id = H.resolve_bot(c, "ops")["id"]
    for to in ("ops", bot_id):
        got = api.post(
            "/api/v2/messages",
            json={"to": to, "text": f"Our favorite color is gold, sent to {to}."},
            headers=headers("ana-test"),
        )
        assert got.status_code == 200, got.text
        hold = hold_row(api, got.json()["held"]["id"])
        assert json.loads(hold["payload"])["provenance"]["place"]["thread"] == home, to
    assert not bodies(api, "favorite color is gold")


def test_a_native_post_to_a_moved_room_is_checked_in_its_home(ruled):
    """A native thread post that names a moved room is checked as the Home it is written to (where `thread:<home>` reads
    it), not as the old room."""
    api, _ = ruled
    home, old_room = moved_chat(api)
    block_everyone(api, where=[f"thread:{home}"])
    got = api.post(
        f"/api/v2/threads/{old_room}/messages",
        json={"text": "Our favorite color is gold."},
        headers=headers("ana-test"),
    )
    assert got.status_code == 200, got.text
    assert "held" in got.json(), got.json()
    hold = hold_row(api, got.json()["held"]["id"])
    assert json.loads(hold["payload"])["provenance"]["place"]["thread"] == home
    assert not bodies(api, "favorite color is gold")


def test_a_task_comments_rule_audience_is_every_one_it_reaches_after_its_to_and_reply_are_checked(ruled, monkeypatch):
    """The audience the org rules read for a task comment is the one list the write delivers to: the agent it is sent
    `to`, the author a Reply answers and whom it @mentions, agents too. A `to` or a Reply the writer may not use is
    refused before any rule reads who it names."""
    api, _ = ruled
    block_everyone(api)
    seen = []
    real = K.preflight

    def spy(store, judge, who, operation, output, recipients, *rest, **more):
        seen.append(sorted(recipients))
        return real(store, judge, who, operation, output, recipients, *rest, **more)

    monkeypatch.setattr(K, "preflight", spy)
    task = post(api, "tasks", {"owner": "ops", "title": "Write the launch note", "body": "Draft it."})
    path = f"/api/v2/tasks/{task['id']}/comments"
    seen.clear()
    for body in ({"text": "Hello.", "to": "bot:nosuch"}, {"text": "Hello.", "in_reply_to": "no-such-message"}):
        r = api.post(path, json=body, headers=headers("ana-test"))
        assert r.status_code == 422, r.text
    assert seen == [], "refused before any rule read its audience"
    bens = post(api, f"tasks/{task['id']}/comments", {"text": "Ben here."}, token="ben-test")["comment"]
    seen.clear()
    post(api, f"tasks/{task['id']}/comments", {"text": "@finance please check this.", "to": "ops"})
    post(api, f"tasks/{task['id']}/comments", {"text": "Agreed.", "in_reply_to": bens["id"]})
    assert "bot:finance" in seen[0] and "bot:ops" in seen[0]
    assert "human:ben" in seen[1]
    # Two agents' ❓ wait on Ana: her answer to one by name reaches that agent, so the rules read it; a plain comment
    # answers neither, so it reaches neither.
    from backend import question_marks

    with api.app.state.store.transaction() as c:
        marks = [
            question_marks.ask(c, bot, task["id"], "human:ana", "Which bank feed should I use?", checked=False)
            for bot in ("bot:cpo", "bot:finance")
        ]
    seen.clear()
    post(api, f"tasks/{task['id']}/comments", {"text": "The Chase feed, both of you."})
    post(api, f"tasks/{task['id']}/comments", {"text": "The Chase feed.", "ask": question_marks.wait_id(marks[0])})
    assert not {"bot:cpo", "bot:finance"} & set(seen[0])
    assert "bot:cpo" in seen[1] and "bot:finance" not in seen[1]


def test_send_anyway_of_a_held_task_comment_is_refused_once_who_it_reaches_changed(ruled):
    """Send anyway reads a held comment's audience again (its replay's audience, the same list the check read): unchanged
    it is written once; once it would reach someone else, it stays held with a 409."""
    api, _ = ruled
    block_everyone(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Write the launch note", "body": "Draft it."})
    path = f"tasks/{task['id']}/comments"
    kept = post(api, path, {"text": "@finance our favorite color is gold."}, token="cara-test")["held"]["id"]
    moved = post(api, path, {"text": "@finance our favorite color is red."}, token="cara-test")["held"]["id"]
    view = get(api, f"rule-holds/{kept}", token="ana-test")
    assert post(api, f"rule-holds/{kept}/send", {"nonce": view["nonce"]}, token="ana-test")["hold"]["state"] == "sent"
    with api.app.state.store.transaction() as c:
        H.task_reassign(c, "human:ana", task["id"], "bot:cpo", "Cpo takes it", mover=True)
    view = get(api, f"rule-holds/{moved}", token="ana-test")
    refused = post(api, f"rule-holds/{moved}/send", {"nonce": view["nonce"]}, token="ana-test", expected=409)
    assert "changed" in str(refused)
    assert len(bodies(api, "favorite color is red")) == 0


def test_a_question_that_mentions_another_agent_is_checked_for_whom_it_reaches_and_goes(ruled):
    """A ❓ is checked for the person it asks and whom its text @mentions, agents too, the same list its write counts:
    so it is not refused as moved between the check and the write."""
    api, _ = ruled
    block_everyone(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Write the launch note", "body": "Draft it."})
    asked = post(
        api,
        f"tasks/{task['id']}/questions",
        {"to": "ana", "text": "Should @finance check the numbers first?", "not_known": True},
        token="ops-test",
    )
    assert asked["question"]["person_id"] == "human:ana", asked


def test_a_message_to_an_agent_in_a_tasks_thread_is_its_session_message(ruled):
    """/messages to an agent in a task's own thread writes what the task's route would: that agent's session message,
    stamped, and only from someone who may direct the task (403 otherwise), Send anyway's replay included."""
    api, _ = ruled
    task = post(api, "tasks", {"owner": "ops", "title": "Write the launch note", "body": "Draft it."})
    body = {"to": "ops", "text": "Ship it now.", "conversation_id": task["conversation_id"]}
    r = api.post("/api/v2/messages", json=body, headers=headers("cara-test"))
    assert r.status_code == 403, r.text
    assert bodies(api, "Ship it now.") == []
    sent = post(api, "messages", body)
    assert sql(api, "SELECT session_agent_id FROM messages WHERE id=?", (sent["id"],)) == [
        {"session_agent_id": "bot:ops"}
    ]


def test_a_sub_threads_first_message_to_an_agent_without_write_is_refused_before_any_hold(ruled):
    """A rule would hold Cara's post; it is `to` Finance, which she may not send requests to: the 403 comes first, so
    no hold is made for a post that could never be sent."""
    from backend.tests.helpers.api import restrict

    api, judge = ruled
    block_everyone(api)
    judge.needles[COLOR] = "gold"
    thread = new_thread(api, "Totals", members=("human:cara", "bot:finance"))["id"]
    first = say(api, thread, "The totals are in.")
    with api.app.state.store.transaction() as c:
        restrict(
            c, "finance", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": ["ana"]}
        )
    r = api.post(
        f"/api/v2/threads/{thread}/messages",
        json={"text": "Our favorite color is gold.", "to": "bot:finance", "parent_message_id": first["id"]},
        headers=headers("cara-test"),
    )
    assert r.status_code == 403 and "Write access" in r.text, r.text
    with api.app.state.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM org_rule_holds").fetchone()[0] == 0


def test_a_held_reply_is_sent_anyway_as_the_reply_it_was(ruled):
    """Cara replies to Finance's own message, `to` Finance, without Write on it (a Reply needs none); a rule holds it.
    Send anyway posts it as written: it still answers Finance's message, so it still needs no Write, and reaches
    Finance."""
    from backend.tests.helpers.api import restrict

    api, judge = ruled
    block_everyone(api)
    judge.needles[COLOR] = "gold"
    thread = new_thread(api, "Totals", members=("human:cara", "bot:finance"))["id"]
    with api.app.state.store.transaction() as c:
        restrict(
            c, "finance", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": ["ana"]}
        )
        asked = H.say(c, "bot:finance", "human:cara", "Which color is ours?", conversation_id=thread)
    r = api.post(
        f"/api/v2/threads/{thread}/messages",
        json={
            "text": "Our favorite color is gold.",
            "to": "bot:finance",
            "in_reply_to": asked["id"],
        },
        headers=headers("cara-test"),
    )
    assert r.status_code == 200 and r.json()["held"], r.text
    hold = r.json()["held"]["id"]
    view = get(api, f"rule-holds/{hold}", token="ana-test")
    assert post(api, f"rule-holds/{hold}/send", {"nonce": view["nonce"]}, token="ana-test")["hold"]["state"] == "sent"
    [sent] = sql(
        api, "SELECT id, in_reply_to, recipient_id FROM messages WHERE body=?", ("Our favorite color is gold.",)
    )
    assert (sent["in_reply_to"], sent["recipient_id"]) == (asked["id"], "bot:finance")
