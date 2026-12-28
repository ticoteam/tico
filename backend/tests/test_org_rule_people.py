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


def test_where_thread_holds_writes_in_that_conversation_only(ruled):
    api, _ = ruled
    group = post(api, "conversations", {"participants": ["ben", "ana"], "subject": "Palette"}, token="cara-test")
    block_everyone(api, where=[f"thread:{group['id']}"])
    assert write(api, "cara-test", "Our favorite color is gold.", conversation_id=group["id"])["held"]
    assert "held" not in write(api, "cara-test", "Our favorite shade is gold.")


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
    # A bot's is refused, and told to try soon: the check may answer again long before there is room to hold more.
    with api.app.state.store.transaction() as c, pytest.raises(Problem, match="Try again in a few minutes.$"):
        K._fail_closed(c, {**spent, "author": "bot:ops"})
    assert [json.loads(e["detail"])["reason"] for e in events(api, "rules.unchecked")] == ["day_cap"]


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


def test_an_attached_assistant_transcript_is_held_before_a_message_or_turn_and_replays_its_file(ruled):
    api, judge = ruled
    block_everyone(api)
    bot = api.app.state.store.settings.assistant_bot
    as_bot(api, bot, "coo-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug=?", (bot,))
    transcript = ("Meeting notes\n" * 2500 + "Our favorite color is gold.").encode()
    before = sql(api, "SELECT COUNT(*) AS n FROM jobs")
    response = api.post(
        "/api/v2/uploads/assistant/messages",
        data={"text": ""},
        files={"files": ("pasted-text.txt", transcript, "text/plain")},
        headers=headers("cara-test"),
    )
    assert response.status_code == 200, response.text
    held = response.json()["held"]
    assert held["outcome"] == "blocked" and len(judge.calls) == 1
    assert sql(api, "SELECT COUNT(*) AS n FROM jobs") == before
    assert not sql(api, "SELECT id FROM messages WHERE sender_id=? AND recipient_id=?", ("human:cara", "bot:" + bot))
    payload = json.loads(hold_row(api, held["id"])["payload"])
    assert payload["input"]["text"].endswith(transcript.decode())
    view = get(api, f"rule-holds/{held['id']}", token="ana-test")
    post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ana-test")
    [message] = sql(
        api, "SELECT body, refs FROM messages WHERE sender_id=? AND recipient_id=?", ("human:cara", "bot:" + bot)
    )
    assert message["body"] == ""
    [file] = json.loads(message["refs"])["attachments"]
    assert api.get(file["url"], headers=headers("cara-test")).content == transcript


def test_a_thread_upload_checks_attachment_text_even_with_a_caption(ruled):
    api, judge = ruled
    thread = new_thread(api)["id"]
    block_everyone(api)
    response = api.post(
        f"/api/v2/uploads/threads/{thread}/messages",
        data={"text": "Meeting notes"},
        files={"files": ("pasted-text.txt", b"Our favorite color is gold.", "text/plain")},
        headers=headers("ana-test"),
    )
    assert response.status_code == 200, response.text
    held = response.json()["held"]
    assert held["outcome"] == "blocked"
    assert len(judge.calls) == 1
    assert not bodies(api, "Meeting notes")


def test_a_text_upload_too_large_for_the_judge_is_held_without_approving_an_excerpt(ruled):
    api, judge = ruled
    thread = new_thread(api)["id"]
    block_everyone(api)
    response = api.post(
        f"/api/v2/uploads/threads/{thread}/messages",
        files={"files": ("pasted-text.txt", b"a" * 150_000 + b"Our favorite color is gold.", "text/plain")},
        headers=headers("ana-test"),
    )
    assert response.status_code == 200, response.text
    held = response.json()["held"]
    assert held["outcome"] == "blocked" and held["too_large"]
    assert not judge.calls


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
    # Two agents' comments ask Ana: her Reply to one reaches that agent, so the rules read it; a plain comment answers
    # neither, so it reaches neither.
    from backend import person_asks

    with api.app.state.store.transaction() as c:
        asked = [
            person_asks.mention(c, bot, task["id"], "human:ana", "Which bank feed should I use?", let_in=True)
            for bot in ("bot:cpo", "bot:finance")
        ]
    seen.clear()
    post(api, f"tasks/{task['id']}/comments", {"text": "The Chase feed, both of you."})
    post(api, f"tasks/{task['id']}/comments", {"text": "The Chase feed.", "in_reply_to": asked[0]["id"]})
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
    """A bot's comment that asks a person is checked for the person and the agents its text @mentions, the same list
    its write counts: so it is not refused as moved between the check and the write."""
    api, _ = ruled
    block_everyone(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Write the launch note", "body": "Draft it."})
    asked = post(
        api,
        f"tasks/{task['id']}/comments",
        {"text": "@ana Should @finance check the numbers first?"},
        token="ops-test",
    )
    assert asked["comment"]["body"].startswith("@ana"), asked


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
