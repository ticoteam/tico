"""A check subtask's reply lands in its own room (backend/check_models.py, execution.complete `own_check`).

The bot files the check for itself, so the reply's target is the bot: before Nov 18 nothing was posted, the check was
done, and the parent's turn found an empty room (a codex review on TIDY, run 8bb398b9)."""

from backend import execution
from backend.tests.helpers.api import claim, post  # noqa: F401  (api is a fixture)
from backend.tests.helpers.check_models import NEON, parent_turn, start


TOKENS = {"input_tokens": 30, "output_tokens": 30}


def filed_check(api):
    machine, parent, turn = parent_turn(api)
    sub = post(
        api,
        "tasks",
        {
            "owner": "ops",
            "title": "Review: second opinion",
            "body": "Review the draft email for anything wrong, risky or unclear.",
            "check_model": "antigravity",
            "check_role": "review",
            "parent": parent["id"],
        },
        turn["token"],
    )
    with api.app.state.store.transaction() as c:
        # As on TIDY: nobody but the bot is in the check's room (here the person of the parent's chat followed it in).
        c.execute("UPDATE conversations SET participants=? WHERE id=?", ('["bot:ops"]', sub["conversation_id"]))
    start_and_complete(api, machine, turn, "Filed the review.")
    check = claim(api, machine)
    assert check["task"]["id"] == sub["id"]
    return machine, sub, check


def start_and_complete(api, machine, turn, text, during=None):
    with api.app.state.store.read() as c:
        if c.execute("SELECT state FROM attempts WHERE id=?", (turn["id"],)).fetchone()[0] == "leased":
            start(api, machine, turn)
    if during:
        during()
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {
            "outcome": "completed",
            "last_seq": 0,
            "text": text,
            **({"usage": {**NEON, **TOKENS, "segments": [{**NEON, **TOKENS}]}} if text else {}),
        },
        machine["token"],
    )


def finish_check(api, check, sub, note="Findings are in the review reply."):
    body = {"version": check["task"]["version"]}
    if note is not None:
        body["note"] = note
    return lambda: post(
        api,
        "tasks/" + sub["id"] + "/done",
        body,
        check["token"],
    )


def room(api, sub):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT sender_id,recipient_id,kind,body,refs FROM messages WHERE conversation_id=? ORDER BY created_at",
                (sub["conversation_id"],),
            )
        ]


def test_a_check_that_finishes_its_task_posts_its_findings_in_its_room(api):
    machine, sub, check = filed_check(api)
    findings = "**Clarify the last sentence.** Deadline: the remaining records are due at 3:04 p.m."
    start_and_complete(api, machine, check, findings, during=finish_check(api, check, sub, note=None))
    said = [m for m in room(api, sub) if m["sender_id"] == "bot:ops" and m["body"] == findings]
    assert said, room(api, sub)
    assert said[0]["recipient_id"] is None, "open in the check's room, not a message to itself"


def test_a_check_with_findings_in_its_done_note_posts_no_second_reply(api):
    machine, sub, check = filed_check(api)
    before = len(room(api, sub))
    findings = "Clarify the last sentence."
    start_and_complete(
        api, machine, check, "The last sentence needs clarification.", during=finish_check(api, check, sub, findings)
    )
    said = [m["body"] for m in room(api, sub)[before:] if m["sender_id"] == "bot:ops"]
    assert said == [findings]
    assert not any("check_unanswered" in (m["refs"] or "") for m in room(api, sub))


def test_a_check_that_points_to_a_suppressed_reply_keeps_the_fallback(api):
    machine, sub, check = filed_check(api)
    findings = "Clarify the last sentence."
    start_and_complete(api, machine, check, findings, during=finish_check(api, check, sub))
    rows = room(api, sub)
    notes = [m for m in rows if m["kind"] == "notice" and "check_unanswered" in (m["refs"] or "")]
    assert len(notes) == 1
    assert "It is kept on run " + check["id"][:8] in notes[0]["body"]
    assert not any(m["body"] == findings for m in rows)


def test_a_check_that_ends_with_no_reply_says_why_in_its_room(api):
    machine, sub, check = filed_check(api)
    start_and_complete(api, machine, check, "", during=finish_check(api, check, sub))
    notes = [m for m in room(api, sub) if m["kind"] == "notice" and "check_unanswered" in (m["refs"] or "")]
    assert len(notes) == 1, room(api, sub)
    assert notes[0]["recipient_id"] == "bot:ops"
    assert "antigravity:gemini-4-neon" in notes[0]["body"] and "no final message" in notes[0]["body"]


def test_a_checks_done_note_counts_as_writing_only_where_its_reply_is_not_asked_for(api):
    # The done note is a task comment since #5060: it still counts for the end-of-turn text, not as the check's reply.
    machine, sub, check = filed_check(api)
    start(api, machine, check)
    finish_check(api, check, sub)()
    with api.app.state.store.read() as c:
        assert execution.turn_wrote(c, check["id"], sub["conversation_id"], "bot:ops")
        assert not execution.turn_wrote(c, check["id"], sub["conversation_id"], "bot:ops", done_note=False)
