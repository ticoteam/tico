"""The task routes of the cut-over (docs/dev/pipelines-v3-cutover.md, "HTTP"): each calls one task call and answers
the task as JSON; a refusal is flat, with what is missing, the commands allowed next and the version. Tasks move to
another pipeline one at a time or many in one write, and a stage or pipeline that holds tasks goes once they have
somewhere to go. A move's receipt answers `moved` with its new version, and the Undo of a Done gives the same visit back
to the person who made it, at that version, within two minutes, and to nobody else. A database from before pipelines is
refused as it is, and the retired follower route changes nothing."""

import json
import sqlite3

import pytest

from backend import hubdb
from backend import store as store_module
from backend import task_asks, task_depends
from backend import task_engine as E
from backend import task_requirements as R
from backend.auth import Identity
from backend.migrations import MigrationError
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.openapi_v2 import conforms
from backend.tests.helpers.org_rule_check import color_rule, ruled, sql, task_for_ops  # noqa: F401 - fixtures


def as_bot(api, slug="ops"):
    """A token for a bot of the company, as its own command would carry: an agent's (backend/agents.py)."""
    token = slug + "-bot-test"
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO agents(bot,harness,token_hash,created_at,created_by) VALUES(?,?,?,?,?)",
            (slug, "hermes", "x-" + slug, H.now(), "human:ana"),
        )
    api.app.state.auth.settings.test_identities[token] = Identity("bot:" + slug, "bot", agent="hermes")
    return token


def task(api, title="Plan the offsite", owner="ben", token="ana-test"):
    return post(api, "tasks", {"title": title, "body": "Pick a date and a place.", "owner": owner}, token=token)


def show(api, tid, token="ana-test"):
    return get(api, "tasks/" + tid, token=token)["task"]


def refused(api, path, body, token="ana-test", status=409):
    r = api.post("/api/v2/" + path, json=body, headers=headers(token))
    assert r.status_code == status, r.text
    return r.json()


def test_a_new_task_is_in_general_and_reads_with_the_engines_fields(api):
    made = task(api)
    shown = show(api, made["id"])
    assert shown["status"] == "open" and shown["pipeline"]["id"] == "general"
    assert shown["stage"]["id"] == "general-todo" and shown["stage"]["kind"] == "work"
    assert shown["owner_id"] == "human:ben" and isinstance(shown["version"], int)
    assert [r["kind"] for r in shown["to_leave"]] == ["owner_done"]
    assert shown["turn"]["state"] == "person" and shown["waits"][0] == shown["turn"]
    for gone in ("type", "step", "waiting_on", "holds", "check_back", "next_run", "type_id", "step_id"):
        assert gone not in shown, gone
    row = next(t for t in get(api, "tasks")["tasks"] if t["id"] == made["id"])
    assert row["stage_id"] == "general-todo" and row["turn"]["state"] == "person"
    assert "late" not in row and row["snoozed"] is False and "to_leave" not in row


def test_done_finishes_a_general_task_and_reopen_needs_a_why(api):
    made = task(api, owner="ana")
    done = post(api, f"tasks/{made['id']}/done", {"note": "Booked the barn."})
    assert done["status"] == "done" and done["stage"]["kind"] == "done"
    body = refused(api, f"tasks/{made['id']}/move", {"to": "reopen"})
    assert body["error"] == "task_why" and body["detail"]
    back = post(api, f"tasks/{made['id']}/move", {"to": "reopen", "why": "The barn cancelled."})
    assert back["status"] == "open"


def test_done_preflight_checks_the_version_without_a_write_or_receipt(api):
    bot = as_bot(api)
    made = task(api, owner="ops")
    path = f"tasks/{made['id']}/done"
    version = made["version"]
    for note in (" x ", "y", "probe:"):
        assert (
            refused(api, path, {"note": note, "version": version}, token=bot, status=422)["error"]["code"]
            == "probe_text"
        )
    stale = refused(api, path, {"note": "The release is ready.", "version": version + 1, "dry_run": True}, token=bot)
    assert stale["error"] == "task_changed" and stale["version"] == version
    body = {"note": "The release is ready.", "version": version}
    assert post(api, path, {**body, "dry_run": True}, token=bot, key="same-write") == {"dry_run": True, "allowed": True}
    assert show(api, made["id"])["status"] == "open"
    assert post(api, path, body, token=bot, key="same-write")["status"] == "done"


def test_bot_cannot_complete_a_task_with_a_probe_through_move(api):
    bot = as_bot(api)
    made = task(api, owner="ops")
    task_id = made["id"]
    path = f"tasks/{task_id}/move"
    for destination in ("done", "Done", "general-done", "next"):
        error = refused(api, path, {"to": destination, "why": "x", "version": made["version"]}, token=bot, status=422)[
            "error"
        ]
        assert error["code"] == "probe_text"
    bulk = post(api, "tasks/move", {"ids": [task_id], "to": "Done", "why": "probe:"}, token=bot)
    assert bulk["moved"] == [] and [row["code"] for row in bulk["skipped"]] == ["probe_text"]
    refused(
        api,
        "task-bulk",
        {"action": "move", "to": "done", "why": "x", "filter": {"ids": [task_id]}},
        token=bot,
        status=403,
    )
    assert show(api, task_id)["status"] == "open"


def test_a_stale_version_is_refused_flat_with_the_version_now(api):
    made = task(api)
    version = show(api, made["id"])["version"]
    body = refused(api, f"tasks/{made['id']}/move", {"to": "closed", "why": "Not needed", "version": version + 5})
    assert body["error"] == "task_changed" and body["version"] == version and body["detail"]
    # The replay of the same request carries the same fields.
    key = "replayed-refusal"
    first = api.post(
        f"/api/v2/tasks/{made['id']}/move", json={"to": "closed", "version": 0, "why": "x"}, headers=headers(key=key)
    )
    again = api.post(
        f"/api/v2/tasks/{made['id']}/move", json={"to": "closed", "version": 0, "why": "x"}, headers=headers(key=key)
    )
    assert first.status_code == again.status_code == 409
    assert again.json()["error"] == "task_changed" and again.json()["version"] == version


def test_a_bots_field_edit_carries_its_version_and_a_persons_may_leave_it_out(api):
    bot = as_bot(api)
    made = task(api, owner="ops")
    version = show(api, made["id"])["version"]
    body = refused(api, f"tasks/{made['id']}", {"title": "Plan the spring offsite"}, token=bot)
    assert body["error"] == "task_changed" and body["version"] == version
    body = refused(api, f"tasks/{made['id']}", {"title": "Plan the spring offsite", "version": version - 1}, token=bot)
    assert body["error"] == "task_changed" and body["version"] == version
    edited = post(api, f"tasks/{made['id']}", {"title": "Plan the spring offsite", "version": version}, token=bot)
    assert edited["title"] == "Plan the spring offsite" and edited["version"] == version + 1
    by_person = post(api, f"tasks/{made['id']}", {"due": "2026-12-01T17:00:00Z"})
    assert by_person["version"] == version + 2
    for gone in ({"status": "done"}, {"owner": "cara"}, {"step": "x"}, {"waiting_on": "ana"}, {"close": True}):
        refused(api, f"tasks/{made['id']}", gone, status=422)


def test_reassign_snooze_and_unsnooze(api):
    made = task(api)
    moved = post(api, f"tasks/{made['id']}/owner", {"owner": "cara", "why": "Cara runs offsites"})
    assert moved["owner_id"] == "human:cara"
    snoozed = post(api, f"tasks/{made['id']}/snooze", {"until": "2099-01-05", "why": "After the holidays"})
    assert snoozed["snooze"]["until"].startswith("2099-01-05T08:00:00") and snoozed["turn"]["state"] == "snoozed"
    assert next(t for t in get(api, "tasks?snoozed=all")["tasks"] if t["id"] == made["id"])["snoozed"] is True
    back = post(api, f"tasks/{made['id']}/unsnooze", {"why": "Dates came early"})
    assert back["snooze"] is None
    timed = post(api, f"tasks/{made['id']}/snooze", {"until": "2099-01-05T15:30:00Z"})  # a time is kept to the minute
    assert timed["snooze"]["until"].startswith("2099-01-05T15:30:00")
    refused(api, f"tasks/{made['id']}/snooze", {"until": "not a date"}, status=422)


def test_status_all_lists_snoozed_tasks_with_the_rest(api):
    """Tico Team, Nov 11: GET /api/v2/tasks?status=all left out three snoozed tasks. All is every task; the default list
    still leaves a snoozed one out until its date."""
    snoozed, done, other = task(api, "Plan the offsite"), task(api, "Book the venue"), task(api, "Pick a menu")
    post(api, f"tasks/{snoozed['id']}/snooze", {"until": "2099-01-05", "why": "After the holidays"})
    post(api, f"tasks/{done['id']}/move", {"to": "closed", "why": "Booked elsewhere", "version": done["version"]})

    def ids(query):
        return {t["id"] for t in get(api, "tasks?" + query)["tasks"]} & {snoozed["id"], done["id"], other["id"]}

    assert ids("status=all") == {snoozed["id"], done["id"], other["id"]}
    assert ids("") == {done["id"], other["id"]}
    assert ids("status=all&snoozed=hide") == {done["id"], other["id"]}


def test_request_changes_files_follow_the_answer_once_and_refusals_leave_none(api):
    tid = task(api, owner="ana")["id"]
    ask = api.post(
        f"/api/v2/tasks/{tid}/asks",
        json={"to": "ben", "line": "Ready to ship?", "kind": "ok"},
        headers=headers(),
    ).json()["requirement_id"]
    path = f"/api/v2/uploads/tasks/{tid}/asks/{ask}/answer"
    files = [("files", ("shot.png", b"first", "image/png")), ("files", ("shot.png", b"second", "image/png"))]
    data = {"value": "no", "note": "The title overlaps."}
    wrong = api.post(path, data=data, files=files, headers=headers("cara-test"))
    assert wrong.status_code >= 400, wrong.text
    assert not get(api, f"tasks/{tid}/files")["files"]
    h = headers("ben-test")
    sent = api.post(path, data=data, files=files, headers=h)
    assert sent.status_code == 200, sent.text
    again = api.post(path, data=data, files=files, headers=h)
    assert again.json()["answer_id"] == sent.json()["answer_id"]
    changed = api.post(path, data=data, files=files[:1], headers=h)
    assert changed.status_code == 409
    note = next(r["answer"]["note"] for r in show(api, tid)["to_leave"] if r["requirement_id"] == ask)
    assert note.startswith(data["note"])
    stored = get(api, f"tasks/{tid}/files")["files"]
    assert len(stored) == 2
    for item in stored:
        link = f"/api/v2/files/{item['id']}?v=1"
        assert link in note
        response = api.get(link, headers=headers())
        assert response.status_code == 200, response.text
        assert response.content in (b"first", b"second")


def test_an_ask_is_answered_given_and_withdrawn_on_the_task(api):
    made = task(api, owner="ana")
    asked = api.post(
        f"/api/v2/tasks/{made['id']}/asks",
        json={"to": "ben", "line": "OK June for the offsite?", "kind": "ok"},
        headers=headers(),
    )
    assert asked.status_code == 200, asked.text
    rid = asked.json()["requirement_id"]
    ask = next(r for r in asked.json()["task"]["to_leave"] if r["requirement_id"] == rid)
    assert ask["kind"] == "ok" and ask["who"] == "human:ben"
    items = get(api, "needs-you", token="ben-test")["items"]
    item = next(i for i in items if i["kind"] == "ask")
    assert item["line"] == "OK June for the offsite?" and item["task"]["id"] == made["id"]
    assert item["requirement_id"] == rid
    given = post(api, f"tasks/{made['id']}/asks/{rid}/give", {"to": "cara"}, token="ben-test")
    assert next(r for r in given["to_leave"] if r["requirement_id"] == rid)["who"] == "human:cara"
    answered = api.post(
        f"/api/v2/tasks/{made['id']}/asks/{rid}/answer", json={"value": "ok"}, headers=headers("cara-test")
    )
    assert answered.status_code == 200, answered.text
    aid = answered.json()["answer_id"]
    assert next(r for r in answered.json()["task"]["to_leave"] if r["requirement_id"] == rid)["met"] is True
    undone = post(api, f"answers/{aid}/undo", {}, token="cara-test")
    assert next(r for r in undone["to_leave"] if r["requirement_id"] == rid)["met"] is False
    gone = api.request("DELETE", f"/api/v2/tasks/{made['id']}/asks/{rid}", json={"why": "Decided"}, headers=headers())
    assert gone.status_code == 200, gone.text
    assert rid not in [r["requirement_id"] for r in gone.json()["task"]["to_leave"]]
    assert not [i for i in get(api, "needs-you", token="cara-test")["items"] if i["kind"] == "ask"]
    refused(api, f"tasks/{made['id']}/asks/nope/answer", {"value": "ok"}, status=404)


def test_needs_you_leaves_out_a_persons_own_task_lists_its_ask_and_counts_the_list(api):
    from backend import task_engine as E

    made = task(api, owner="ben")
    needs = get(api, "needs-you", token="ben-test")
    assert not [i for i in needs["items"] if i.get("task_id") == made["id"]]  # his, with nothing asked: in Tasks
    with api.app.state.store.transaction() as c:
        E.add_requirement(c, made["id"], "human:ana", "ok", "human:ben", "OK the barn", seen_version=made["version"])
    needs = get(api, "needs-you", token="ben-test")
    mine = [i for i in needs["items"] if i["kind"] == "ask" and i["task"]["id"] == made["id"]]
    assert len(mine) == 1 and mine[0]["task"]["stage_id"] == "general-todo"
    assert needs["count"] == len(needs["items"]) == get(api, "needs-you?count=1", token="ben-test")["count"]


def test_a_persons_mention_alone_adds_nothing_to_needs_you(api):
    """An @ is not a wait (#4762): it is on the threads sidebar's Needs attention, never on Needs you or its count."""
    before = get(api, "needs-you?count=true", token="cara-test")["count"]
    made = task(api, owner="ana")
    post(api, f"tasks/{made['id']}/comments", {"text": "@cara can you check the barn's dates?"})
    needs = get(api, "needs-you", token="cara-test")
    assert needs["count"] == before and not [i for i in needs["items"] if (i.get("task") or {}).get("id") == made["id"]]
    assert get(api, "needs-you?count=true", token="cara-test")["count"] == before
    # Threads lists the task's thread from the sidebar's `attention`, marked as holding an open @ of her.
    tid = made["conversation_id"]

    def listed():
        sidebar = get(api, "threads", token="cara-test")
        attention = [row.get("mentioned") for row in sidebar["attention"] if row["id"] == tid]
        return attention, [row["id"] for row in sidebar["threads"] if row["id"] == tid]

    assert listed() == ([True], [tid])
    # Opening it reads it: the @ is still open (no reply yet), so the thread stays listed and marked.
    seq = get(api, f"threads/{tid}", token="cara-test")["last_seq"]
    post(api, f"threads/{tid}/read", {"seq": seq}, token="cara-test")
    assert listed() == ([True], [tid])
    post(api, f"tasks/{made['id']}/comments", {"text": "Checked: both weekends are free."}, token="cara-test")
    assert listed() == ([], [])


def test_the_pipelines_read_and_save_their_settings_record(api):
    pipelines = get(api, "pipelines")["pipelines"]
    general = next(p for p in pipelines if p["id"] == "general")
    assert general["stages"][0]["id"] == "general-todo" and general["may_change"] is True
    record = get(api, "pipelines/general")["pipeline"]
    saved = post(api, "pipelines/general", {**record, "goal": "Everything else."})
    assert saved["pipeline"]["goal"] == "Everything else."
    assert saved["pipeline"]["settings_version"] == record["settings_version"] + 1
    assert get(api, "pipelines/general", token="cara-test")["pipeline"]["may_change"] is False
    refused(api, "pipelines/general", {**saved["pipeline"], "goal": "x"}, token="cara-test")


def test_a_replayed_write_answers_as_the_first_did_and_acts_once(api):
    """The same Idempotency-Key answers the stored response, checked again against what the caller may read now
    (backend/task_privacy.py `require_payload`), on a shared task and on a private one."""
    shared = task(api, owner="ana")
    private = post(
        api, "tasks", {"title": "Salary review", "body": "Next year's bands.", "owner": "ana", "private": True}
    )
    for made in (shared, private):
        key = "done-" + made["id"]
        first = api.post(f"/api/v2/tasks/{made['id']}/done", json={"note": "Booked."}, headers=headers(key=key))
        again = api.post(f"/api/v2/tasks/{made['id']}/done", json={"note": "Booked."}, headers=headers(key=key))
        assert first.status_code == again.status_code == 200, again.text
        assert again.json() == first.json() and first.json()["task"]["status"] == "done"
        assert show(api, made["id"])["version"] == first.json()["task"]["version"]


# ---------------------------------------------------------------------- OKs bound to what was shown
# A reply to a Tico HQ ticket: a kind the generic routes take (task_asks.GENERIC), OK'd by the person asked while they
# are the asking bot's manager or an Admin. Ben manages the bot here.
FORUM = "hq_reply:note-1"


def ask_ok(api, bot, tid, content, to="ben"):
    from backend.store import H

    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot=?", (H.actor_id(H.bot_actor("ops")),))
    version = show(api, tid)["version"]
    r = api.post(
        f"/api/v2/tasks/{tid}/oks",
        json={
            "to": to,
            "line": "OK to post this to the forum?",
            "subject": FORUM,
            "content": content,
            "version": version,
        },
        headers=headers(bot),
    )
    assert r.status_code == 200, r.text
    return r.json()["requirement_id"]


def no(api, path, body, token, status):
    """The refusal's code and words: flat for the engine's task_* rules, under `error` for the rest."""
    r = api.post("/api/v2/" + path, json=body, headers=headers(token))
    assert r.status_code == status, r.text
    out = r.json()
    return out["error"] if isinstance(out["error"], dict) else {"code": out["error"], "detail": out["detail"]}


def test_a_bot_asks_for_an_ok_only_with_a_version_and_only_for_a_generic_subject(api):
    bot = as_bot(api)
    made = task(api, owner="ops")
    version = show(api, made["id"])["version"]
    ask = {"to": "ben", "line": "OK to post this?", "subject": FORUM, "content": {"text": "Hi"}}
    assert no(api, f"tasks/{made['id']}/oks", ask, bot, 409)["code"] == "task_changed"
    owned = {**ask, "subject": "email_send:1", "version": version}
    assert no(api, f"tasks/{made['id']}/oks", owned, bot, 422)["code"] == "validation"
    rid = ask_ok(api, bot, made["id"], {"text": "Hi"})
    assert rid == ask_ok(api, bot, made["id"], {"text": "Hi"})  # the same ask, asked again
    item = next(i for i in get(api, "needs-you", token="ben-test")["items"] if i["kind"] == "ask")
    assert item["requirement_id"] == rid and item["task_id"] == made["id"]


def test_an_ok_checks_the_approver_and_any_supplied_preview_hash(api):
    bot = as_bot(api)
    api.app.state.auth.settings.test_identities["ben-token"] = Identity(
        "human:ben", "human", "ben@acme.example", via_token=True
    )
    made = task(api, owner="ops")
    content = {"text": "We ship on Friday."}
    rid = ask_ok(api, bot, made["id"], content)
    give = f"tasks/{made['id']}/asks/{rid}/ok"
    answer = f"tasks/{made['id']}/asks/{rid}/answer"
    use = {"subject": FORUM, "content": content, "note": "Posted."}

    shown = get(api, f"oks/{rid}", token="ben-test")
    assert shown["content"] == content and shown["standing"] == "waiting" and shown["task_id"] == made["id"]
    right = shown["shown_hash"]
    # Nothing is used before an OK.
    assert no(api, f"oks/{rid}/use", use, bot, 409)["code"] == "task_ok_missing"
    # A bot never gives an OK, not even its own ask's with the right hash.
    assert no(api, give, {"shown_hash": right}, bot, 403)["code"] == "identity"
    changed = api.put("/api/v2/access/rules", json={"personal_token_approvals": False}, headers=headers())
    assert changed.status_code == 200, changed.text
    assert no(api, give, {"shown_hash": right}, "ben-token", 403)["code"] == "identity"
    # A person who is not one of its parties may not open it, and her click with the right hash is refused.
    assert api.get(f"/api/v2/oks/{rid}", headers=headers("cara-test")).status_code == 404
    assert "Ben" in no(api, give, {"shown_hash": right}, "cara-test", 409)["detail"]
    # A hash that is not what was asked about is refused.
    wrong = no(api, answer, {"value": "ok", "shown_hash": "0" * 64}, "ben-test", 409)
    assert wrong["code"] == "task_changed"
    stale = no(api, answer, {"value": "ok", "version": made["version"] + 1}, "ben-test", 409)
    assert stale["code"] == "task_changed"
    assert get(api, f"oks/{rid}", token="ben-test")["standing"] == "waiting"

    key = "ok-" + rid
    body = {"value": "ok", "shown_hash": right}
    first = api.post("/api/v2/" + answer, json=body, headers=headers("ben-test", key))
    again = api.post("/api/v2/" + answer, json=body, headers=headers("ben-test", key))
    assert first.status_code == again.status_code == 200, again.text
    assert again.json() == first.json()
    assert get(api, f"oks/{rid}", token="ben-test")["standing"] == "ok"

    # Only whoever asked uses it, for exactly that content, once.
    assert no(api, f"oks/{rid}/use", use, "ana-test", 403)["code"] == "identity"
    changed = {**use, "content": {"text": "We ship on Monday."}}
    assert no(api, f"oks/{rid}/use", changed, bot, 409)["code"] == "task_ok_changed"
    used = api.post(f"/api/v2/oks/{rid}/use", json=use, headers=headers(bot))
    assert used.status_code == 200, used.text
    assert no(api, f"oks/{rid}/use", use, bot, 422)["code"] == "consumed"
    assert get(api, f"oks/{rid}", token="ben-test")["standing"] == "used"
    assert api.get("/api/v2/oks/nope", headers=headers("ben-test")).status_code == 404


def test_retrying_a_bound_ok_after_it_is_used_returns_the_original_answer(api):
    bot = as_bot(api)
    made = task(api, owner="ops")
    content = {"text": "Release notes."}
    rid = ask_ok(api, bot, made["id"], content)
    shown = get(api, f"oks/{rid}", token="ben-test")
    url = f"/api/v2/tasks/{made['id']}/asks/{rid}/ok"
    body = {"shown_hash": shown["shown_hash"]}
    signed = headers("ben-test", key="give-bound-ok")
    first = api.post(url, json=body, headers=signed)
    assert first.status_code == 200, first.text

    post(api, f"oks/{rid}/use", {"subject": FORUM, "content": content}, token=bot)
    assert get(api, f"oks/{rid}", token="ben-test")["standing"] == "used"
    replay = api.post(url, json=body, headers=signed)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert get(api, f"oks/{rid}", token="ben-test")["standing"] == "used"


def test_send_anyway_cannot_replay_a_bound_approval(ruled):
    api, _ = ruled
    bot = as_bot(api)
    made = task(api, owner="ops")
    rid = ask_ok(api, bot, made["id"], {"text": "Release notes."})
    color_rule(api, who={"everyone": True})
    path = f"tasks/{made['id']}/asks/{rid}/answer"
    held = post(api, path, {"value": "ok", "note": "The favorite color is gold."}, token="ben-test")["held"]
    hold = get(api, f"rule-holds/{held['id']}")
    refused = post(api, f"rule-holds/{held['id']}/send", {"nonce": hold["nonce"]}, expected=403)
    assert refused["error"]["code"] == "ok_not_yours"
    with api.app.state.store.read() as c:
        assert task_asks.standing(c, rid) == task_asks.WAITING
    post(api, path, {"value": "ok"}, token="ben-test")


def test_an_unrelated_reader_cannot_finish_or_hand_over_through_the_owners_done(api):
    """The owner's own "done" is the owner's: answering it or giving it away is /done or /owner by another road, and
    is refused to a reader who may not work the task, as those two are."""
    made = task(api)
    tid = made["id"]
    [own] = show(api, tid, token="cara-test")["to_leave"]
    assert own["kind"] == "owner_done"
    rid = own["requirement_id"]
    control = refused(api, f"tasks/{tid}/done", {}, token="cara-test", status=403)
    assert refused(api, f"tasks/{tid}/owner", {"owner": "cara", "why": "Mine now"}, token="cara-test", status=403)
    assert refused(api, f"tasks/{tid}/asks/{rid}/answer", {"value": "done"}, token="cara-test", status=403) == control
    given = refused(api, f"tasks/{tid}/asks/{rid}/give", {"to": "cara"}, token="cara-test", status=403)
    assert given["error"] == control["error"]
    shown = show(api, tid)
    assert shown["status"] == "open" and shown["owner_id"] == "human:ben"


def ask(api, tid, to="ben", line="OK to book the barn?", kind="ok", token="ana-test", shows=None):
    """An ask on the task. A bot's OK shows what it approves (`shows`)."""
    body = {
        "to": to,
        "line": line,
        "kind": kind,
        "version": show(api, tid)["version"],
        **({"show": shows} if shows else {}),
    }
    r = api.post(f"/api/v2/tasks/{tid}/asks", json=body, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()["requirement_id"]


def leave(shown, rid):
    return next(r for r in shown["to_leave"] if r["requirement_id"] == rid)


def test_a_reader_who_cannot_work_the_task_cannot_give_someone_elses_ask_away(api):
    """Codex review 2, 1: Cara reads the task but cannot work it. She cannot give Ben's ordinary OK to herself (and
    then say OK and finish the task); Ben, whom it waits on, and Ana, who works the task, can."""
    made = task(api, owner="ana")
    tid = made["id"]
    rid = ask(api, tid)
    before = show(api, tid)
    body = refused(api, f"tasks/{tid}/asks/{rid}/give", {"to": "cara"}, token="cara-test", status=403)
    assert body["error"]["code"] == "identity"
    assert show(api, tid) == before
    refused(api, f"tasks/{tid}/asks/{rid}/answer", {"value": "ok"}, token="cara-test")
    assert (
        leave(post(api, f"tasks/{tid}/asks/{rid}/give", {"to": "cara"}, token="ben-test"), rid)["who"] == "human:cara"
    )
    assert leave(post(api, f"tasks/{tid}/asks/{rid}/give", {"to": "ben"}), rid)["who"] == "human:ben"


def test_a_reader_who_was_not_asked_cannot_send_a_bots_ask_back(api):
    """Codex review 2, 2: the bot said its own work is done and waits only on Ben's OK. Cara, who was not asked, may not
    send it back: refused, and the task is as it was. Ben, who was asked, may."""
    bot = as_bot(api)
    made = task(api, owner="ops")
    tid = made["id"]
    rid = ask(api, tid, line="OK the offsite plan?", token=bot, shows=X.shown_on(api))
    own = next(r for r in show(api, tid)["to_leave"] if r["kind"] == "owner_done")["requirement_id"]
    version = show(api, tid)["version"]
    done = api.post(
        f"/api/v2/tasks/{tid}/asks/{own}/answer", json={"value": "done", "version": version}, headers=headers(bot)
    )
    assert done.status_code == 200, done.text
    before = show(api, tid)
    assert before["status"] == "open"
    answer = f"tasks/{tid}/asks/{rid}/answer"
    body = refused(api, answer, {"value": "no", "note": "Nobody needs this"}, token="cara-test")
    assert body["error"] == "task_requirement" and body["detail"] == "This is asked of Ben"
    assert show(api, tid) == before
    said = post(api, answer, {"value": "no", "note": "We already picked June"}, token="ben-test")
    with api.app.state.store.read() as c:
        found = c.execute("SELECT by_id, answer, notes FROM answers WHERE id=?", (said["answer_id"],)).fetchone()
    assert tuple(found) == ("human:ben", "no", "We already picked June")


def test_only_who_gave_an_answer_takes_it_back(api):
    """Codex review 2, 3: Cara cannot take back Ben's "done" (and so reopen his finished task), nor can Ana, who works
    the task but did not say it. Ben can."""
    made = task(api, owner="ben")
    tid = made["id"]
    [own] = show(api, tid, token="ben-test")["to_leave"]
    said = api.post(
        f"/api/v2/tasks/{tid}/asks/{own['requirement_id']}/answer", json={"value": "done"}, headers=headers("ben-test")
    )
    assert said.status_code == 200, said.text
    aid = said.json()["answer_id"]
    before = show(api, tid)
    assert before["status"] == "done"
    for token in ("cara-test", "ana-test"):
        assert refused(api, f"answers/{aid}/undo", {}, token=token, status=403)["error"]["code"] == "identity"
        assert show(api, tid) == before
    assert post(api, f"answers/{aid}/undo", {}, token="ben-test")["status"] == "open"


def test_the_buttons_a_reader_is_offered_are_the_ones_the_calls_allow(api):
    """Codex review 2, 12: done and give on the owner's own work, give on someone else's ask and undo on someone else's
    answer are offered only to whom the calls allow them."""
    made = task(api, owner="ana")
    tid = made["id"]
    rid = ask(api, tid)
    cara = show(api, tid, token="cara-test")
    assert [r["may"] for r in cara["to_leave"]] == [[], []]
    ana = show(api, tid)
    assert next(r for r in ana["to_leave"] if r["kind"] == "owner_done")["may"] == ["done", "give"]
    assert "give" in leave(ana, rid)["may"]
    ben = show(api, tid, token="ben-test")
    # Wave 3a: MOVER_TEAMS retired; Admins (Ben) can move/complete tasks, while plain Members (Cara) cannot.
    assert next(r for r in ben["to_leave"] if r["kind"] == "owner_done")["may"] == ["done", "give"]
    assert leave(ben, rid)["may"] == ["ok", "no", "give", "withdraw"]
    post(api, f"tasks/{tid}/asks/{rid}/answer", {"value": "ok"}, token="ben-test")
    assert "undo" in leave(show(api, tid, token="ben-test"), rid)["may"]
    assert "undo" not in leave(show(api, tid), rid)["may"]
    cara_rid = ask(api, tid, to="cara")
    cara_after = show(api, tid, token="cara-test")
    assert next(r for r in cara_after["to_leave"] if r["kind"] == "owner_done")["may"] == []
    assert leave(cara_after, cara_rid)["may"] == ["ok", "no", "give"]


def test_an_old_install_sending_an_ask_thumb_is_told_plainly_it_was_removed(api):
    """A CLI or MCP install from before asks lost their thumbs still posts here: a 410 that says what to do instead,
    not a bare 404, and nothing is written."""
    made = task(api)
    for up in (True, False):
        body = refused(api, f"tasks/{made['id']}/asks/req-1/thumbs", {"up": up, "note": "x"}, status=410)
        said = body["error"]
        assert said["code"] == "removed" and "removed" in said["detail"] and "tico task answer" in said["detail"]
    assert show(api, made["id"])["version"] == made["version"]


def test_task_followers_stores_notify_done_without_following_comments(api):
    """Task comments have no followers (`thread_followers.following` stays 0), while GET/PUT /tasks/{id}/followers
    toggles the per-person 'Notify me when done' opt-in and enforces private-task visibility."""
    made = post(api, "tasks", {"owner": "ops", "follow": True, "title": "Ops sweep", "body": "Check the queue."})

    def following():
        with api.app.state.store.read() as c:
            room = H.task(c, made["id"])["conversation_id"]
            return c.execute("SELECT actor FROM thread_followers WHERE thread_id=? AND following=1", (room,)).fetchall()

    assert following() == [], "task comments stay a log: thread_followers.following never turns on"
    assert get(api, f"tasks/{made['id']}/followers")["followers"] == []

    # Opt Ben in (Ana may work the task), then opt Ben out; Ana's own toggle reflects on GET /tasks/{id}.
    r = api.put(
        f"/api/v2/tasks/{made['id']}/followers",
        json={"following": True, "actor": "ben", "notify": "live"},
        headers=headers(),
    )
    assert r.status_code == 200 and r.json()["followers"] == [
        {"actor": "human:ben", "notify": "done", "actor_name": "Ben"}
    ], r.text
    assert following() == []

    r = api.put(f"/api/v2/tasks/{made['id']}/followers", json={"following": True}, headers=headers())
    assert r.status_code == 200 and r.json()["following"] is True and r.json()["notify"] == "done"
    assert show(api, made["id"])["notify_done"] is True

    r = api.put(f"/api/v2/tasks/{made['id']}/followers", json={"following": False}, headers=headers())
    assert r.status_code == 200 and r.json()["following"] is False and r.json()["notify"] is None
    assert show(api, made["id"])["notify_done"] is False

    # Private task: cannot opt in a person who may not read it, and legacy notify="muted" turns it off.
    priv = post(api, "tasks", {"owner": "ops", "private": True, "title": "Private audit", "body": "Sensitive."})
    r = api.put(
        f"/api/v2/tasks/{priv['id']}/followers",
        json={"following": True, "actor": "ben"},
        headers=headers(),
    )
    assert r.status_code == 403, r.text
    r = api.put(
        f"/api/v2/tasks/{made['id']}/followers",
        json={"following": True, "notify": "muted"},
        headers=headers(),
    )
    assert r.status_code == 200 and r.json()["following"] is False
    assert show(api, made["id"])["notify_done"] is False

    with api.app.state.store.transaction() as c:
        H.task_reassign(c, "human:ana", made["id"], "human:ben", "Ben takes it", mover=True)
    assert following() == []


def boards(api):
    """Dev (prefix D): Ideas, left by hand, then Build. Backlog (prefix B): On ice, then Next up."""
    done = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    post(
        api,
        "pipelines/dev",
        {
            "name": "Dev",
            "prefix": "D",
            "stages": [{"id": "ideas", "name": "Ideas", "by_hand": True}, {"id": "build", "name": "Build", **done}],
        },
    )
    post(
        api,
        "pipelines/backlog",
        {
            "name": "Backlog",
            "prefix": "B",
            "stages": [
                {"id": "on-ice", "name": "On ice", "by_hand": True},
                {"id": "next-up", "name": "Next up", **done},
            ],
        },
    )


def idea(api, title, owner="ben", token="ana-test", private=False):
    body = {"title": title, "body": "From the old board.", "owner": owner, "pipeline": "dev", "private": private}
    return post(api, "tasks", body, token=token)


def error_code(r):
    """A refusal's code: a route's own Problem answers {"error": {"code": ...}}, a rule's refusal the code itself."""
    error = r.json()["error"]
    return error["code"] if isinstance(error, dict) else error


def running(api, task_id, bot="ops"):
    """A bot's turn on the task, running now."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO attempts (id, bot_id, state, lease_until, created_at, started_at, task_id) "
            "VALUES (?,?,'running','2999-01-01T00:00:00.000000Z',?,?,?)",
            (H.new_id(), bot, H.now(), H.now(), task_id),
        )


def test_one_task_moves_to_another_pipeline_keeps_its_label_and_is_found_by_it(api):
    boards(api)
    made = idea(api, "Old Trello idea")
    moved = post(api, f"tasks/{made['id']}/move", {"to_pipeline": "Backlog", "to": "On ice", "why": "Parked"})
    assert (moved["pipeline"]["id"], moved["stage"]["id"], moved["number"]) == ("backlog", "on-ice", made["number"])
    for label in (f"D{made['number']}", f"d-{made['number']}"):
        assert get(api, "tasks/" + label)["task"]["id"] == made["id"], label
    r = api.get(f"/api/v2/tasks/B{made['number']}", headers=headers())
    assert r.status_code == 404, "the label stays the one it was made with"
    # Naming its own pipeline is the move inside it that it always was: forward, here.
    on = post(api, f"tasks/{made['id']}/move", {"to_pipeline": "backlog", "to": "Next up"})
    assert on["stage"]["id"] == "next-up" and get(api, f"tasks/D{made['number']}")["task"]["id"] == made["id"]


def test_a_reader_moves_a_task_and_a_bot_says_why(api):
    boards(api)
    made = idea(api, "Ben's idea")
    # Cara is on no side of it, and reads it: that is enough to re-file it.
    moved = post(api, f"tasks/{made['id']}/move", {"to_pipeline": "backlog"}, token="cara-test")
    assert moved["stage"]["id"] == "on-ice", "the first stage when none is named"
    bot = as_bot(api)
    version = moved["version"]
    r = api.post(
        f"/api/v2/tasks/{made['id']}/move", json={"to_pipeline": "dev", "version": version}, headers=headers(bot)
    )
    assert r.status_code == 409 and r.json()["error"] == "task_why", r.text
    r = api.post("/api/v2/tasks/move", json={"ids": [made["id"]], "to_pipeline": "dev"}, headers=headers(bot))
    assert r.status_code == 422 and r.json()["error"] == "task_why", r.text
    back = post(
        api, f"tasks/{made['id']}/move", {"to_pipeline": "dev", "why": "Picked up again", "version": version}, token=bot
    )
    assert back["pipeline"]["id"] == "dev"


def test_many_move_in_one_write_and_what_cannot_move_is_listed_with_why(api):
    boards(api)
    mine = [idea(api, f"Idea {n}") for n in range(3)]
    hidden = idea(api, "Ana's own idea", owner="ana", private=True)
    busy = idea(api, "Being worked on")
    running(api, busy["id"])
    with api.app.state.store.read() as c:
        seq = c.execute("SELECT MAX(seq) FROM changes").fetchone()[0]
    ids = [t["id"] for t in (*mine, hidden, busy)]
    out = post(api, "tasks/move", {"ids": ids, "to_pipeline": "Backlog", "to": "On ice"}, token="ben-test")
    assert out["moved"] == [t["id"] for t in (*mine, busy)] and out["batch_id"]
    # One the mover may not read is counted, never named.
    assert [(s.get("id"), s["code"]) for s in out["skipped"]] == [
        (None, "not_found"),
    ]
    for t in mine:
        assert get(api, "tasks/" + t["id"])["task"]["stage"]["id"] == "on-ice"
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT kind FROM changes WHERE topic='tasks' AND seq>?", (seq,)).fetchall()
        events = c.execute(
            "SELECT json_extract(data,'$.batch') FROM history_events WHERE subject_id=? AND kind='move' "
            "ORDER BY rowid DESC LIMIT 1",
            (mine[0]["id"],),
        ).fetchone()
    assert [r[0] for r in rows if r[0] is not None][-1:] == ["bulk"] and len(rows) == 1, (
        "one live change, not one a task"
    )
    assert events[0] == out["batch_id"]


def test_every_open_task_of_a_stage_moves_by_naming_the_stage(api):
    boards(api)
    made = [idea(api, f"Idea {n}") for n in range(2)]
    out = post(api, "tasks/move", {"from": {"pipeline": "Dev", "stage": "Ideas"}, "to_pipeline": "backlog"})
    assert sorted(out["moved"]) == sorted(t["id"] for t in made) and out["skipped"] == []
    r = api.post(
        "/api/v2/tasks/move",
        json={"from": {"pipeline": "dev", "stage": "ideas"}, "ids": [made[0]["id"]], "to_pipeline": "backlog"},
        headers=headers(),
    )
    assert r.status_code == 422, "ids or from, not both"


def test_a_stage_that_holds_tasks_is_removed_once_they_have_somewhere_to_go(api):
    boards(api)
    made = [idea(api, f"Idea {n}") for n in range(2)]
    record = get(api, "pipelines/dev")["pipeline"]
    kept = {**record, "stages": [s for s in record["stages"] if s["id"] != "ideas"]}
    r = api.post("/api/v2/pipelines/dev", json=kept, headers=headers())
    body = r.json()
    assert r.status_code == 409 and body["error"]["code"] == "stage_has_tasks", r.text
    assert body["error"]["stages"] == [{"id": "ideas", "name": "Ideas", "tasks": 2}]
    assert body["error"]["move_to"] == {"pipeline": "dev", "stage": "build"}
    r = api.post(
        "/api/v2/pipelines/dev",
        json={**kept, "move_tasks_to": {"pipeline": "dev", "stage": "ideas"}},
        headers=headers(),
    )
    assert r.status_code == 409, "not to a stage that goes"
    r = api.post("/api/v2/pipelines/dev", json={**kept, "move_tasks_to": {"stage": "build"}}, headers=headers())
    assert r.status_code == 422, "move_tasks_to names a pipeline"
    saved = post(api, "pipelines/dev", {**kept, "move_tasks_to": {"pipeline": "Backlog", "stage": "On ice"}})
    assert [s["id"] for s in saved["pipeline"]["stages"]] == ["build"]
    for t in made:
        task = get(api, "tasks/" + t["id"])["task"]
        assert (task["pipeline"]["id"], task["stage"]["id"]) == ("backlog", "on-ice")


def test_a_pipeline_that_holds_tasks_retires_once_they_move_to_another(api):
    boards(api)
    made = [
        idea(api, "Idea"),
        post(api, "tasks", {"title": "Build it", "body": "x", "owner": "ben", "pipeline": "dev"}),
    ]
    version = get(api, "pipelines/dev")["pipeline"]["settings_version"]
    r = api.post("/api/v2/pipelines/dev/retire", json={"settings_version": version}, headers=headers())
    assert r.status_code == 409, "it holds open tasks"
    r = api.post(
        "/api/v2/pipelines/dev/retire",
        json={"settings_version": version, "move_tasks_to": {"pipeline": "dev", "stage": "build"}},
        headers=headers(),
    )
    assert r.status_code == 409, "not into itself"
    out = post(
        api,
        "pipelines/dev/retire",
        {"settings_version": version, "move_tasks_to": {"pipeline": "Backlog", "stage": "On ice"}},
    )
    assert out["pipeline"]["retired_at"]
    for t in made:
        assert get(api, "tasks/" + t["id"])["task"]["stage"]["id"] == "on-ice"


def test_a_bot_moves_a_stage_of_tasks_without_versions_and_never_into_a_private_pipeline(api):
    boards(api)
    bot = as_bot(api)
    made = [idea(api, f"Idea {n}", owner="ops", token=bot) for n in range(2)]
    out = post(
        api,
        "tasks/move",
        {"from": {"pipeline": "Dev", "stage": "Ideas"}, "to_pipeline": "Backlog", "why": "Old ideas"},
        token=bot,
    )
    assert sorted(out["moved"]) == sorted(t["id"] for t in made) and out["skipped"] == []
    post(
        api,
        "pipelines/vault",
        {"name": "Vault", "private": True, "manager_id": "human:ana", "stages": [{"id": "kept", "name": "Kept"}]},
    )
    out = post(api, "tasks/move", {"ids": [made[0]["id"]], "to_pipeline": "vault", "why": "Secret"}, token=bot)
    assert out["moved"] == [] and out["skipped"][0]["code"] == "task_needs_person"


def test_a_move_to_a_place_that_is_missing_or_unnamed_is_refused_and_the_task_stays(api):
    boards(api)
    made = idea(api, "Stays put")
    for body, status, error in (
        ({}, 422, "bad_request"),  # neither to nor to_pipeline
        ({"to_pipeline": "backlog", "let_see": ["human:cara"]}, 422, "bad_request"),  # letting see is a next move only
        ({"to_pipeline": "nope"}, 409, "task_no_such_stage"),
        ({"to_pipeline": "backlog", "to": "Nope"}, 409, "task_no_such_stage"),
        ({"to_pipeline": "dev"}, 200, None),  # its own pipeline and first stage: nothing moves
    ):
        r = api.post(f"/api/v2/tasks/{made['id']}/move", json={"version": made["version"], **body}, headers=headers())
        assert r.status_code == status, (body, r.text)
        assert error is None or error_code(r) == error, r.text
        task = get(api, "tasks/" + made["id"])["task"]
        assert (task["pipeline"]["id"], task["stage"]["id"]) == ("dev", "ideas"), body


def test_a_bulk_move_skips_what_it_cannot_name_refuses_a_stage_it_cannot_find_and_takes_at_most_the_cap(
    api, monkeypatch
):
    boards(api)
    made = [idea(api, f"Bulk {n}") for n in range(2)]
    for body, status, error in (
        ({"ids": ["nope"], "to_pipeline": "backlog"}, 200, None),  # named by nothing it can read: counted, not named
        ({"from": {"pipeline": "Dev", "stage": "Nope"}, "to_pipeline": "backlog"}, 409, "task_no_such_stage"),
        ({"from": {"pipeline": "Nope", "stage": "Ideas"}, "to_pipeline": "backlog"}, 409, "task_no_such_stage"),
    ):
        r = api.post("/api/v2/tasks/move", json=body, headers=headers())
        assert r.status_code == status, (body, r.text)
        assert error is None or error_code(r) == error, r.text
        if status == 200:
            assert r.json()["moved"] == [] and [s["code"] for s in r.json()["skipped"]] == ["not_found"]
    monkeypatch.setattr("backend.task_moves_routes.MOVE_CAP", 1)
    for named in ({"ids": [t["id"] for t in made]}, {"from": {"pipeline": "Dev", "stage": "Ideas"}}):
        r = api.post("/api/v2/tasks/move", json={**named, "to_pipeline": "backlog"}, headers=headers())
        assert r.status_code == 422 and error_code(r) == "too_many", (named, r.text)
    assert {get(api, "tasks/" + t["id"])["task"]["pipeline"]["id"] for t in made} == {"dev"}


def test_a_person_moves_a_task_into_a_private_pipeline_and_its_manager_reads_it(api):
    boards(api)
    post(
        api,
        "pipelines/vault",
        {"name": "Vault", "private": True, "manager_id": "human:ana", "stages": [{"id": "kept", "name": "Kept"}]},
    )
    made = idea(api, "Into the vault", owner="ben")
    moved = post(api, f"tasks/{made['id']}/move", {"to_pipeline": "vault"}, token="ana-test")
    assert (moved["pipeline"]["id"], moved["stage"]["id"]) == ("vault", "kept")


# ---------------------------------------------------------------- a stage's column, all at once (the board's ⋯)
def changes_since(api, seq):
    with api.app.state.store.read() as c:
        return [r[0] for r in c.execute("SELECT kind FROM changes WHERE topic='tasks' AND seq>?", (seq,)).fetchall()]


def last_seq(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]


def test_close_all_in_a_column_closes_each_in_its_own_pipeline_and_undo_reopens_them(api):
    boards(api)
    # Wave 3a: MOVER_TEAMS retired; Owner/Admin (Ben) can move/close any task, while plain Member (Cara)
    # only closes tasks she works/requested and skips Ana's.
    mine = [idea(api, f"Cara's {n}", owner="cara", token="cara-test") for n in range(3)]
    anas = idea(api, "Ana's", owner="ana")

    def visits():
        with api.app.state.store.read() as c:
            rows = c.execute("SELECT id, task_id, stage_id FROM visits WHERE left_at IS NULL ORDER BY id")
            return [tuple(row) for row in rows]

    before = visits()
    seq = last_seq(api)
    ids = [t["id"] for t in (*mine, anas)]
    out = post(api, "tasks/move", {"ids": ids, "to": "closed"}, token="cara-test")
    assert sorted(out["moved"]) == sorted(t["id"] for t in mine)
    # Cara reads Ana's task but does not work it: it stays, and the answer says why.
    assert [(s["id"], s["code"]) for s in out["skipped"]] == [(anas["id"], "identity")]
    assert changes_since(api, seq) == ["bulk"], "one live change for the lot"
    for t in mine:
        task = get(api, "tasks/" + t["id"])["task"]
        assert (task["status"], task["pipeline"]["id"]) == ("closed", "dev")
    assert get(api, "tasks/" + anas["id"])["task"]["status"] == "open"
    # A plain reopen is a new decision, so it says why; the Undo of her own close needs nothing but the tasks.
    asked = post(api, "tasks/move", {"ids": out["moved"], "to": "reopen"}, token="cara-test")
    assert asked["moved"] == [] and {s["code"] for s in asked["skipped"]} == {"task_why"}
    back = post(api, "tasks/move", {"ids": out["moved"], "to": "reopen", "undo": True}, token="cara-test")
    assert sorted(back["moved"]) == sorted(out["moved"]) and back["skipped"] == []
    assert {get(api, "tasks/" + t["id"])["task"]["status"] for t in mine} == {"open"}
    assert visits() == before, "each is back in the visit it left"


@pytest.mark.parametrize("where", [{"to": "closed"}, {"to": "reopen", "to_pipeline": "dev"}])
def test_the_undo_of_a_bulk_close_only_reopens(api, where):
    boards(api)
    made = idea(api, "Idea")
    r = api.post("/api/v2/tasks/move", json={"ids": [made["id"]], "undo": True, **where}, headers=headers())
    assert r.status_code == 422 and r.json()["error"]["code"] == "bad_request"
    assert get(api, "tasks/" + made["id"])["task"]["status"] == "open"


def test_move_all_inside_the_pipeline_keeps_back_what_its_stage_still_needs(api):
    boards(api)
    made = [idea(api, f"Idea {n}") for n in range(2)]
    out = post(api, "tasks/move", {"ids": [t["id"] for t in made], "to": "build"})
    assert sorted(out["moved"]) == sorted(t["id"] for t in made)
    # Build asks its owner to say done: Done is refused for each, and the result says why.
    out = post(api, "tasks/move", {"from": {"pipeline": "Dev", "stage": "Build"}, "to": "done"})
    assert out["moved"] == [] and {s["code"] for s in out["skipped"]} == {"task_not_met"}
    assert {get(api, "tasks/" + t["id"])["task"]["stage"]["id"] for t in made} == {"build"}
    r = api.post("/api/v2/tasks/move", json={"ids": [made[0]["id"]]}, headers=headers())
    assert r.status_code == 422, "somewhere to go: to, or to_pipeline"


def test_assign_all_gives_each_to_the_new_owner_and_skips_what_the_caller_cannot_work(api):
    boards(api)
    mine = [idea(api, f"Ben's {n}", token="ben-test") for n in range(2)]
    hidden = idea(api, "Ana's own idea", owner="ana", private=True)
    seq = last_seq(api)
    ids = [t["id"] for t in (*mine, hidden)]
    out = post(api, "tasks/owner", {"ids": ids, "owner": "human:cara"}, token="ben-test")
    assert sorted(out["changed"]) == sorted(t["id"] for t in mine) and out["unchanged"] == 0
    assert [(s.get("id"), s["code"]) for s in out["skipped"]] == [(None, "not_found")], "counted, never named"
    assert changes_since(api, seq) == ["bulk"]
    assert {get(api, "tasks/" + t["id"])["task"]["owner_id"] for t in mine} == {"human:cara"}
    again = post(api, "tasks/owner", {"ids": [mine[0]["id"]], "owner": "human:cara"}, token="ben-test")
    assert again["changed"] == [] and again["unchanged"] == 1


def test_snooze_all_sets_each_aside_and_a_bad_date_changes_none(api):
    boards(api)
    made = [idea(api, f"Idea {n}") for n in range(2)]
    ids = [t["id"] for t in made]
    r = api.post("/api/v2/tasks/snooze", json={"ids": ids, "until": "2001-01-01"}, headers=headers())
    assert r.status_code == 422, r.text
    out = post(api, "tasks/snooze", {"ids": ids, "until": "2999-01-01"})
    assert sorted(out["changed"]) == sorted(ids)
    assert {(get(api, "tasks/" + i)["task"].get("snooze") or {}).get("until", "")[:4] for i in ids} == {"2999"}


def test_a_personal_api_token_can_try_again(api):
    from backend.tests.helpers.people_access import person_headers

    made = task(api, owner="ops")
    r = api.post(
        f"/api/v2/tasks/{made['id']}/try-again",
        json={"why": "The input is ready."},
        headers=person_headers(api, "ana"),
    )
    assert r.status_code == 200, r.text
    with api.app.state.store.read() as c:
        retry = c.execute(
            "SELECT actor_id FROM history_events WHERE subject_id=? AND kind='try_again'", (made["id"],)
        ).fetchone()
    assert retry[0] == "human:ana"


def test_a_bot_bulk_snoozes_and_reassigns_its_tasks(api):
    boards(api)
    bot = as_bot(api)
    ids = [idea(api, f"Ops idea {n}", owner="ops", token=bot)["id"] for n in range(2)]
    post(api, f"tasks/{ids[0]}/move", {"to": "closed"})
    snoozed = post(api, "tasks/snooze", {"ids": ids, "why": "Waiting for feedback"}, token=bot)
    assert snoozed["changed"] == ids and snoozed["skipped"] == []
    for tid in ids:
        row = show(api, tid)
        assert row["status"] == "open" and row["snooze"]["until"]
    reassigned = post(api, "tasks/owner", {"ids": ids, "owner": "ana", "why": "Ana has the context"}, token=bot)
    assert reassigned["changed"] == ids and reassigned["skipped"] == []
    assert {show(api, tid)["owner_id"] for tid in ids} == {"human:ana"}


ANA, BEN = X.ANA, "human:ben"
SIGN = (
    {
        "name": "Sign",
        "owner": "bot:builder",
        "requirements": [
            {"kind": "ok", "person": ANA, "line": "OK the lease"},
            {"kind": "owner_done", "can_push_past": 0},
        ],
    },
)
WRITE = ({"name": "Write", "owner": ANA, "requirements": [{"kind": "ok", "person": ANA, "line": "OK the note"}]},)
BY_HAND = ({"name": "Write", "owner": ANA, "by_hand": True},)


@pytest.fixture
def c(company):
    """A company with builder and manager bots and the General pipeline, for the engine's own calls."""
    with company.transaction() as conn:
        for slug in ("builder", "manager"):
            X.bot(conn, slug)
        X.pipeline(conn, manager="bot:manager")
        yield conn


def _refused(rule):
    return pytest.raises(H.Refused, match=rule)


def _undo(c, task_id, by=ANA, version=None):
    return E.move(c, task_id, E.REOPEN, by, seen_version=version, undo_close=True)


def _done(c, stages=BY_HAND, by=ANA, why=None, pid="notes"):
    """A task Ben asked for in a one-stage pipeline, made Done by `by`: (the task before, the task after)."""
    X.pipeline(c, pid, pid.title(), stages, manager="bot:manager")
    row = X.new_task(c, BEN, "Write the launch note", pid, assignee=ANA)
    return row, E.move(c, row["id"], E.DONE, by, why, seen_version=row["version"])


# ----------------------------------------------------------------------------- Move anyway
def test_a_move_offers_push_only_when_every_unmet_requirement_may_be_pushed_past(c):
    X.pipeline(c, "legal", "Legal", SIGN, manager="bot:manager")
    row = X.new_task(c, ANA, "Sign the lease", "legal")
    (ok, owner_done) = R.unmet(c, row)
    assert R.can_push_past(ok.requirement) and not R.can_push_past(owner_done.requirement), "pushable comes first"
    for by in ("human:cara", "bot:builder"):
        with _refused("task_no_push_past") as refused:
            E.move(c, row["id"], E.NEXT, by, seen_version=row["version"])
        offered = " ".join(refused.value.extra.get("next") or ())
        assert " next -m " not in offered, "no Move anyway is offered that would fail"
    assert c.execute("SELECT count(*) FROM answers").fetchone()[0] == 0, "a refused move writes nothing"
    assert E.task(c, row["id"])["version"] == row["version"]


def test_a_bot_is_not_offered_a_push_past_a_people_only_ok(c):
    people_only = (
        {
            "name": "Sign",
            "owner": "bot:builder",
            "requirements": [{"kind": "ok", "person": ANA, "who_oks": "people_only"}],
        },
    )
    X.pipeline(c, "legal", "Legal", people_only, manager="bot:manager")
    row = X.new_task(c, ANA, "Sign the lease", "legal")
    with _refused("task_not_met") as refused:
        E.move(c, row["id"], E.NEXT, "bot:builder", seen_version=row["version"])
    assert refused.value.extra["next"] and not any(" next -m " in line for line in refused.value.extra["next"])
    assert E.move(c, row["id"], E.NEXT, ANA, "Signed on paper")["status"] == "done", "a person still may, with a reason"


# ----------------------------------------------------------------------------- Undo of a Done
def test_undoing_a_done_gives_back_the_same_visit_without_a_reason_and_wakes_nobody(c):
    row, done = _done(c)
    told = c.execute("SELECT id, body FROM messages WHERE wake_key=?", (f"{row['id']}:{done['visit']['id']}:told",))
    told = told.fetchall()
    woken = X.wakes(c, row["id"])
    back = _undo(c, row["id"], version=done["version"])
    assert (back["status"], back["stage"]["name"], back["visit"]["id"]) == ("open", "Write", row["visit"]["id"])
    assert back["version"] == done["version"] + 1
    assert X.wakes(c, row["id"]) == woken, "nobody is told the task is open again"
    again = c.execute("SELECT id, body FROM messages WHERE wake_key=?", (f"{row['id']}:{done['visit']['id']}:told",))
    assert told and again.fetchall() == told, "the Done: line Ben was told stays"
    moved = E._last_move(c, row["id"])
    assert moved["move"] == "reopen" and moved["undone_done"] == row["visit"]["id"]


def test_undoing_a_pushed_past_done_asks_what_it_pushed_past_again(c):
    row, done = _done(c, WRITE, why="Ana said yes in the hallway")
    assert done["visit"]["entered_how"] == "pushed_past"
    _undo(c, row["id"], version=done["version"])
    (standing,) = R.standings(c, E.task(c, row["id"]))
    assert not standing.met, "the push was the Done's: its Undo takes it back"


def test_an_undo_of_a_done_at_an_old_version_without_one_or_by_someone_else_is_refused(c):
    row, done = _done(c)
    with _refused("task_changed"):
        _undo(c, row["id"], version=done["version"] - 1)
    with _refused("task_no_undo"):
        _undo(c, row["id"])
    with _refused("task_no_undo"):
        _undo(c, row["id"], by=BEN, version=done["version"])
    assert E.task(c, row["id"])["status"] == "done", "a refused Undo changes nothing"


def test_an_undo_of_a_done_past_its_window_is_refused_not_a_plain_reopen(c):
    row, done = _done(c)
    earlier = H.shift(done["visit"]["entered_at"], seconds=-E.UNDO_CLOSE_S - 1)
    c.execute("UPDATE visits SET entered_at=? WHERE id=?", (earlier, done["visit"]["id"]))
    c.execute("UPDATE visits SET left_at=? WHERE id=?", (earlier, row["visit"]["id"]))
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])
    assert E.task(c, row["id"])["status"] == "done"


def test_an_undo_of_a_done_that_woke_the_task_that_filed_it_is_refused(c):
    X.pipeline(c, "notes", "Notes", WRITE, manager="bot:manager")
    parent = X.new_task(c, ANA, "Launch", assignee="bot:builder")
    sub = X.new_task(c, ANA, "Write the launch note", "notes", assignee=ANA, parent=parent["id"])
    done = E.move(c, sub["id"], E.DONE, ANA, "Ana said yes", seen_version=sub["version"])
    assert any(":filed:" in key for key, _ in X.wakes(c, parent["id"])), "the filing task's owner was told"
    with _refused("task_no_undo"):
        _undo(c, sub["id"], version=done["version"])


# ----------------------------------------------------------------------------- what a Done reached
def test_an_undo_of_a_done_a_webhook_heard_is_refused(c):
    now = H.now()
    c.execute(
        "INSERT INTO webhooks(id,name,url,host,events,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        ("wh1", "Done feed", "https://hooks.acme.example/done", "hooks.acme.example", '["task.done"]', ANA, now, now),
    )
    row, done = _done(c)
    assert c.execute("SELECT count(*) FROM webhook_sends WHERE subject=?", (row["id"],)).fetchone()[0]
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])


def test_an_undo_of_a_done_a_retired_task_trigger_rule_acted_on_before_the_upgrade_is_refused(c):
    """Task trigger rules no longer run, but a Done one fired on just before the upgrade keeps its receipt."""

    def receipt(row, fired):
        c.execute(
            "INSERT INTO rule_task_runs(rule_id,task_id,event,revision,ran_at,fired) VALUES(?,?,?,?,?,?)",
            ("rule_legacy", row["id"], "task.done", E._last_move(c, row["id"])["event"], H.now(), int(fired)),
        )

    row, done = _done(c)
    receipt(row, fired=True)
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])
    row, done = _done(c, pid="essays")
    receipt(row, fired=False)  # judged, but its action never ran: nothing reached past the task
    assert _undo(c, row["id"], version=done["version"])["status"] == "open"


def test_an_undo_of_a_done_a_later_write_consumed_is_refused(c):
    """The task that filed two waits for both: the second one's Done wakes it, and the first one's Undo is too late.
    A task that waited on a Done until its release goes on later, from the release (task_depends._ship)."""
    X.pipeline(c, "notes", "Notes", BY_HAND, manager="bot:manager")
    parent = X.new_task(c, ANA, "Launch", assignee="bot:builder")
    first, second = (X.new_task(c, ANA, t, "notes", assignee=ANA, parent=parent["id"]) for t in ("Note", "Post"))
    done = E.move(c, first["id"], E.DONE, ANA, seen_version=first["version"])
    E.move(c, second["id"], E.DONE, ANA, seen_version=second["version"])
    with _refused("task_no_undo"):
        _undo(c, first["id"], version=done["version"])
    blocker = X.new_task(c, ANA, "Ship the importer", "notes", assignee=ANA)
    waiting = X.new_task(c, ANA, "Announce the importer", "notes", assignee=ANA)
    done = E.move(c, blocker["id"], E.DONE, ANA, seen_version=blocker["version"])
    task_depends._off(c, [waiting["id"]], blocker["id"], E.SYSTEM, "its release runs in production")
    with _refused("task_no_undo"):
        _undo(c, blocker["id"], version=done["version"])


def test_an_undo_of_a_done_at_the_version_of_a_later_edit_or_with_no_receipt_is_refused(c):
    row, done = _done(c)
    H.task_update(c, ANA, row["id"], title="Sent to the printer")
    edited = E.task(c, row["id"])["version"]
    assert edited > done["version"]
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=edited)
    row, done = _done(c, pid="essays")
    c.execute(
        "UPDATE history_events SET data=json_remove(data,'$.receipt') WHERE id=?",
        (E._last_move(c, row["id"])["event"],),
    )
    with _refused("task_no_undo"):
        _undo(c, row["id"], version=done["version"])


def test_an_undo_wakes_nobody_and_restores_its_holder_and_snooze(c):
    X.pipeline(c, "notes", "Notes", BY_HAND, manager="bot:manager")
    row = X.new_task(c, BEN, "Write the launch note", "notes", assignee=ANA)
    row = E.reassign(c, row["id"], "bot:builder", ANA, "Builder drafts it", seen_version=row["version"])
    until = H.shift(H.now(), days=2)
    row = E.snooze(c, row["id"], ANA, "After the launch", until, seen_version=row["version"])
    done = E.move(c, row["id"], E.DONE, ANA, seen_version=row["version"])
    assert not done.get("snooze")
    jobs = c.execute("SELECT count(*) FROM jobs").fetchone()[0]
    back = _undo(c, row["id"], version=done["version"])
    assert (back["owner_id"], back["assignee_id"]) == (row["owner_id"], row["assignee_id"]), "the same holder"
    assert back["snooze"] and back["snooze"]["id"] == row["snooze"]["id"], "still set aside"
    assert c.execute("SELECT count(*) FROM jobs").fetchone()[0] == jobs, "nobody is woken"


def test_a_reasonless_undo_of_a_close_reopens_a_sub_task_that_cannot_get_its_visit_back(c):
    made = X.pipeline(c, "eng", "Engineering", BY_HAND, manager="bot:manager")
    c.execute("UPDATE stages SET on_enter=? WHERE id=?", (json.dumps({"act": "github.queue"}), made["stages"]["Write"]))
    parent = X.new_task(c, ANA, "Launch", assignee=ANA)
    sub = X.new_task(c, ANA, "Merge the importer", "eng", assignee=ANA, parent=parent["id"])
    sub_visit = sub["visit"]["id"]
    E.move(c, parent["id"], E.CLOSED, ANA, "Not this quarter")
    back = _undo(c, parent["id"])
    assert back["visit"]["id"] == parent["visit"]["id"]
    again = E.task(c, sub["id"])
    assert again["status"] == "open" and again["visit"]["id"] != sub_visit, "a plain reopen, with a reason given"


def test_a_replayed_refusal_never_offers_a_bot_a_push_past_a_people_only_ok(c):
    people_only = (
        {
            "name": "Sign",
            "owner": "bot:builder",
            "requirements": [{"kind": "ok", "person": ANA, "who_oks": "people_only"}],
        },
    )
    X.pipeline(c, "legal", "Legal", people_only, manager="bot:manager")
    row = X.new_task(c, ANA, "Sign the lease", "legal")
    pushed = f'tico task move {row["id"]} next -m "why" --version {row["version"]}'
    again = {"task": row["id"], "then": ["push", "ask", "close"], "missing": True, "to": None}
    kept = {"_refusal": {"again": again, "extra": {"next": [pushed]}}}
    replayed = store_module.replayed_refusal(c, "bot:builder", kept)
    offered = replayed["_refusal"]["extra"]["next"]
    assert offered and not any(" next -m " in line for line in offered)
    person = store_module.replayed_refusal(c, ANA, kept)["_refusal"]["extra"]
    assert "next" not in person, "a person is told no commands, and none kept from before"


# ----------------------------------------------------------------------------- the receipt
def test_a_saved_move_answers_moved_and_its_version_and_a_held_one_does_not(ruled):  # noqa: F811 - fixture
    api, _ = ruled
    color_rule(api)
    task = task_for_ops(api)
    document = get(api, "openapi.json")
    schema = document["paths"]["/api/v2/tasks/{tid}/move"]["post"]["responses"]["200"]["content"]["application/json"]
    schema = schema["schema"]
    shapes = [document["components"]["schemas"][o["$ref"].rsplit("/", 1)[1]] for o in _options(schema, document)]
    assert len(shapes) == 3, "saved, unchanged or held"
    undo = document["components"]["schemas"]["TaskMove"]["properties"]["undo"]
    assert "task_no_undo" in undo["description"], "the Undo's rules are in the document"

    def move(body, token="ops-test"):
        r = api.post(f"/api/v2/tasks/{task['id']}/move", json=body, headers=headers(token))
        assert r.status_code == 200, r.text
        got = r.json()
        matching = [shape for shape in shapes if conforms(got, shape, document) is None]
        assert len(matching) == 1, (got.keys(), len(matching))
        assert set(got) <= set(matching[0]["properties"]), "the answer's own fields are declared"
        return got

    held = move({"to": "done", "why": "Our favorite color is red, so done.", "version": task["version"]})
    assert held["held"] and "moved" not in held and "version" not in held
    assert sql(api, "SELECT version FROM tasks WHERE id=?", (task["id"],))[0]["version"] == task["version"]
    saved = move({"to": "done", "why": "Shipped.", "version": task["version"]})
    (now,) = sql(api, "SELECT version, status FROM tasks WHERE id=?", (task["id"],))
    assert (saved["moved"], saved["version"], saved["task"]["status"]) == (True, now["version"], "done")
    assert now["version"] == task["version"] + 1
    assert move({"to": "done", "version": now["version"]})["moved"] is False, "already there: nothing to undo"
    undone = post(
        api, f"tasks/{task['id']}/move", {"to": "reopen", "undo": True, "version": now["version"]}, "ops-test"
    )
    assert undone["status"] == "open", "the Done's own bot takes it back with the version its move answered"


def _options(schema, document):
    """The oneOf options of an answer, through the alias the route names."""
    while "$ref" in schema:
        schema = document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    return schema["oneOf"]


STATUSES = ("open", "doing", "review", "waiting", "closed", "declined")  # the statuses of the old engine


def test_a_database_from_before_pipelines_with_tasks_in_every_status_is_refused_and_keeps_them(tmp_path):
    path = tmp_path / "legacy.db"
    c = sqlite3.connect(path, isolation_level=None)
    c.row_factory = sqlite3.Row
    # The old engine's task table, as a Tico 0.5 file has it: no schema_migrations record of the floor.
    c.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, title TEXT, status TEXT, body TEXT, note TEXT)")
    c.execute("PRAGMA user_version=13")
    for status in STATUSES:
        c.execute(
            "INSERT INTO tasks(id,title,status,body,note) VALUES(?,?,?,?,?)",
            (status, "Keep this task", status, "Keep these details", "Keep this note"),
        )
    before = [dict(row) for row in c.execute("SELECT * FROM tasks ORDER BY id")]
    schema = c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    with pytest.raises(MigrationError, match="does not carry tasks over"):
        hubdb.migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 13
    assert [dict(row) for row in c.execute("SELECT * FROM tasks ORDER BY id")] == before
    assert c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == schema
    c.close()


def test_direct_teammate_edits_labels_and_moves_a_readable_company_task(api):
    boards(api)
    made = idea(api, "Plan the team offsite", owner="ops")
    task_id = made["id"]
    path = f"tasks/{task_id}"
    with api.app.state.store.transaction() as c:
        H.tag_create(c, X.ANA, "risk:schedule", owner=X.ANA, kind="risk")
    protected = ["goal:on", "risk:schedule"]
    post(api, path, {"labels": protected})
    edited = post(
        api, path, {"title": "Plan the spring offsite", "labels": [*protected, "planning"]}, token="cara-test"
    )
    assert edited["title"] == "Plan the spring offsite"
    assert edited["labels"] == [*protected, "planning"]

    for labels in (["goal:on", "planning"], ["risk:schedule", "planning"], [*protected, "risk:unregistered"]):
        error = refused(api, path, {"labels": labels}, token="cara-test", status=403)
        assert error["error"]["code"] == "label"
    assert show(api, task_id)["labels"] == edited["labels"]

    moved = post(api, path + "/move", {"to": "next"}, token="cara-test")
    assert moved["stage"]["id"] == "build"
    for to in ("next", "done", moved["pipeline"]["id"] + "-done"):
        error = refused(api, path + "/move", {"to": to, "why": "The venue is booked."}, token="cara-test", status=403)
        assert error["error"]["code"] == "identity"
    assert show(api, task_id)["stage"]["id"] == "build"

    hidden = post(
        api, "tasks", {"title": "Plan the surprise", "body": "Book the room.", "owner": "ops", "private": True}
    )
    refused(api, f"tasks/{hidden['id']}", {"labels": ["planning"]}, token="cara-test", status=404)


def test_company_task_collaboration_does_not_grant_people_only_push_past(api):
    stages = (
        {
            "name": "Sign",
            "owner": "bot:ops",
            "requirements": [{"kind": "ok", "person": X.ANA, "who_oks": "people_only"}],
        },
        {"name": "Ship", "by_hand": True},
    )
    with api.app.state.store.transaction() as c:
        X.pipeline(c, "signoff", "Sign-off", stages)
        made = H.task_create(
            c, X.ANA, "Send the quote", "Review the quote.", "bot:ops", pipeline="signoff", private=False
        )
    path = f"tasks/{made['id']}/move"
    body = {"to": "next", "why": "Send the quote today."}
    assert refused(api, path, body, token="cara-test")["error"] == "task_needs_person"
    assert show(api, made["id"])["stage"]["name"] == "Sign"
    assert post(api, path, body)["stage"]["name"] == "Ship"


def test_company_task_collaborator_cannot_close_a_private_subtask_by_moving_its_parent(api):
    boards(api)
    parent = idea(api, "Build the importer", owner="ops")
    path = f"tasks/{parent['id']}/move"
    assert post(api, path, {"to": "Build"})["stage"]["name"] == "Build"
    with api.app.state.store.transaction() as c:
        child = H.task_create(
            c, X.ANA, "Review private data", "Check the import fields.", "bot:ops", parent_id=parent["id"], private=True
        )
    hidden = api.get(f"/api/v2/tasks/{child['id']}", headers=headers("cara-test"))
    assert hidden.status_code == 404

    body = {"to": "Ideas", "why": "The design is changing."}
    error = refused(api, path, body, token="cara-test")
    assert error["error"] == "task_needs_person"
    assert child["id"] not in json.dumps(error) and child["title"] not in json.dumps(error)
    assert show(api, parent["id"])["stage"]["name"] == "Build"
    assert show(api, child["id"])["status"] == "open"

    assert post(api, path, body)["stage"]["name"] == "Ideas"
    assert show(api, child["id"])["status"] == "closed"


def test_exiting_a_side_stage_enforces_fixed_requirements_and_audits_an_owner_override(api):
    stages = (
        {"name": "Merge", "owner": "bot:ops", "requirements": [X.github("pr_merged")]},
        {"name": "Hold", "owner": "bot:ops", "by_hand": True},
        {"name": "Ship", "by_hand": True},
    )
    with api.app.state.store.transaction() as c:
        pipeline = X.pipeline(c, "release", "Release", stages)
        c.execute("UPDATE stages SET side=1 WHERE id=?", (pipeline["stages"]["Hold"],))
        made = H.task_create(
            c, X.ANA, "Ship the importer", "Release the importer.", "bot:ops", pipeline="release", private=False
        )
    path = f"tasks/{made['id']}/move"
    held = post(api, path, {"to": "Hold"}, token="cara-test")
    assert held["stage"]["name"] == "Hold"

    why = "The change shipped in a different pull request."
    body = {"to": "next", "why": why, "version": held["version"]}
    assert refused(api, path, body, token="cara-test")["error"] == "task_no_push_past"
    assert refused(api, path, body, token=as_bot(api))["error"] == "task_no_push_past"
    for _ in range(2):
        response = api.post(f"/api/v2/{path}", json={"to": "next"}, headers=headers(key="hold-exit"))
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "task_not_met" and "PR merged" in response.json()["missing"][0]
    assert show(api, made["id"])["stage"]["name"] == "Hold"

    assert post(api, path, body)["stage"]["name"] == "Ship"
    with api.app.state.store.transaction() as c:
        event = [e for e in H.task_history(c, made["id"], provenance=True) if e["field"] == "move"][-1]
    assert event["actor"] == X.ANA and event["note"] == why
    assert json.loads(event["data"])["pushed_past"] == [
        {"id": pipeline["requirements"]["Merge"][0], "name": "PR merged"}
    ]


def test_an_external_agent_token_does_not_get_direct_teammate_rights(api):
    api.app.state.auth.settings.test_identities["cara-agent"] = Identity(
        "human:cara", "human", email="cara@acme.example", via_token=True, agent_token=True
    )
    made = post(
        api, "tasks", {"title": "Plan the team offsite", "body": "Pick a date.", "owner": "ops", "private": False}
    )
    path = f"tasks/{made['id']}"
    for route, fields in ((path, {"labels": ["planning"]}), (path + "/move", {"to": "next", "why": "Booked."})):
        error = refused(api, route, fields, token="cara-agent", status=403)
        assert error["error"]["code"] == "identity"


def test_ok_synonyms_cannot_bypass_token_authz_and_work_on_bound_ok_own_click(api):
    from backend import task_asks as K
    from backend import team_rules

    api.app.state.auth.settings.test_identities["ana-pat"] = Identity(
        "human:ana", "human", email="ana@acme.example", via_token=True, agent_token=False
    )
    made = post(api, "tasks", {"title": "Check OK route authz", "body": "Verify.", "owner": "ops", "private": False})
    with api.app.state.store.transaction() as c:
        team_rules.save(c, X.ANA, {team_rules.PERSONAL_TOKEN_APPROVALS: False})
        plain = E.add_requirement(c, made["id"], "bot:ops", "ok", X.ANA, "OK the copy", seen_version=made["version"])
        email = {"to": ["pat@example.com"], "subject": "Receipt", "body_sha256": "c" * 64}
        bound = K.ask_ok(
            c, "bot:ops", X.ANA, "Send receipt?", shows=["email:e3"], subject="hq_reply:TK-3", content=email
        )
        shown_hash = K.content_hash(email)

    # Non-own_click token cannot bypass OWN_IN_TICO with an approval synonym
    err = refused(
        api, f"tasks/{made['id']}/asks/{plain['requirement_id']}/answer", {"value": "yes"}, token="ana-pat", status=403
    )
    assert err["error"]["code"] == "ok_not_yours"

    # Direct own_click answering a bound OK with a normalized synonym ("OK" / "yes") routes cleanly to give_ok
    ok_res = post(
        api,
        f"tasks/{bound['task_id']}/asks/{bound['requirement_id']}/answer",
        {"value": "OK", "shown_hash": shown_hash},
        token="ana-test",
    )
    assert ok_res.get("answer_id")


TWO_STEPS = ({"name": "Build", "owner": "assignee"}, {"name": "Check", "owner": "assignee"})


def test_a_bot_a_person_put_on_a_company_task_in_a_role_moves_it_between_stages_only(c):
    from backend import task_roles

    X.pipeline(c, "dev", "Dev", TWO_STEPS, manager="bot:manager")
    row = X.new_task(c, BEN, "Fix the header", "dev", assignee=BEN)
    c.execute("UPDATE tasks SET lane='company', private=0 WHERE id=?", (row["id"],))
    with _refused("identity"):
        H.task_move(c, "bot:builder", row["id"], "Check")

    c.execute(
        "INSERT INTO task_roles(task_id,role,actor,added_by,created_at) VALUES(?,?,?,?,?)",
        (row["id"], "developer", "bot:builder", "bot:manager", H.now()),
    )
    with _refused("identity"):
        H.task_move(c, "bot:builder", row["id"], "Check")

    task_roles.set_roles(c, BEN, row["id"], {"developer": []})
    task_roles.set_roles(c, BEN, row["id"], {"developer": ["bot:builder"]})
    moved = H.task_move(c, "bot:builder", row["id"], "Check", seen_version=E.task(c, row["id"])["version"])
    assert moved["stage"]["name"] == "Check"
    back = H.task_move(c, "bot:builder", row["id"], "Build", "Needs another pass", seen_version=moved["version"])
    assert back["stage"]["name"] == "Build"
    for to in (E.DONE, E.CLOSED):
        with _refused("identity"):
            H.task_move(c, "bot:builder", row["id"], to, seen_version=back["version"])
    assert E.task(c, row["id"])["status"] == "open"
