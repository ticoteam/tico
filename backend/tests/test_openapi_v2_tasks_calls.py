"""The answers the web app's task and calls queries read declare (backend/api_schemas/meetings.py, rules.py,
needs_you.py, api_answers/tasks.py), checked against what the routes return: each route the typed web client calls
(web/src/features/task, calls) answers its declared shape, a write a company rule holds included."""

from datetime import datetime, timedelta, timezone

import pytest

from backend import inbox_marks
from backend.store import H
from backend.tests.helpers.api import headers
from backend.tests.helpers.email_sending import inbox, queue  # noqa: F401 - fixture
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401 - fixture
from backend.tests.helpers.inbox_snooze import version_of
from backend.tests.helpers.media import import_meeting
from backend.tests.helpers.meeting_items import add, record
from backend.tests.helpers.openapi_v2 import conforms, undeclared
from backend.tests.helpers.org_rule_check import COLOR, NEEDLE, ruled  # noqa: F401 - fixture
from backend.tests.helpers.org_rules import rule


@pytest.fixture
def call(api):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, who="ana-test", **kw):
        response = getattr(api, method)(path, headers=headers(who), **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        return response.json()

    return check


def test_the_meeting_item_and_import_answers_match_the_live_ones(api, call):
    rid = record(api, {"title": "Weekly sync"})
    task = {"section": "task", "text": "Send Dana the pricing sheet", "detail": {"owner": "human:ben"}}
    iid = add(api, rid, task)["item"]["id"]
    doc = add(api, rid, {"section": "doc", "text": "Write down the band"})["item"]["id"]
    listed = call("listMeetingItems", "get", f"/api/v2/meetings/{rid}/items")
    assert [i["id"] for i in listed["sections"]["task"]] == [iid] and listed["audience"] is None
    edited = call(
        "editMeetingItem", "post", f"/api/v2/meetings/{rid}/items/{iid}", json={"text": "Send it", "version": 1}
    )
    assert edited["item"]["version"] == 2 and edited["item"]["result_ref"] is None
    call("editMeetingItem", "post", f"/api/v2/meetings/{rid}/items/{doc}", json={"status": "dismissed", "version": 1})
    sent = call("sendMeetingItem", "post", f"/api/v2/meetings/{rid}/items/{iid}/push", json={"version": 2})
    assert sent["pushed"] and sent["item"]["status"] == "pushed" and sent["item"]["result_ref"]
    again = call("sendMeetingItem", "post", f"/api/v2/meetings/{rid}/items/{iid}/push", json={})
    assert again["pushed"] is False
    # A legacy question row is never listed, but an edit by id still answers it (migrations/baseline.sql).
    old = add(api, rid, {"section": "doc", "text": "Who owns pricing?"})["item"]["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE meeting_items SET section='question' WHERE id=?", (old,))
    legacy = call("editMeetingItem", "post", f"/api/v2/meetings/{rid}/items/{old}", json={"text": "Kept", "version": 1})
    assert legacy["item"]["section"] == "question"
    made = call(
        "importMeeting",
        "post",
        "/api/v2/meetings/import",
        json={"title": "Standup", "notes": "Fine", "source": "manual", "review": "live"},
    )
    assert made["existing"] is False and made["status"] == "done"


def test_a_meeting_answers_its_declared_shape_in_the_list_the_detail_and_a_review(api, call):
    """The web reads a meeting's notes, turns, participants, outcome and can_edit from these answers (calls/queries.ts
    Meeting, now the generated type)."""
    made = import_meeting(
        api,
        transcript="[00:05] Ana: Let's raise the annual plan.\n[01:10] Ben: Ten percent, then.",
        participants=["Ana", {"name": "Dana Reyes", "email": "dana@example.com"}],
        notes="Raise it ten percent",
        review="pending",
    )
    pending = call("listMeetings", "get", "/api/v2/meetings", params={"review": "pending"})
    assert [m["id"] for m in pending["meetings"]] == [made["id"]] and pending["pending_count"] == 1
    shown = call("getMeeting", "get", f"/api/v2/meetings/{made['id']}")
    assert [t["text"] for t in shown["turns"]] == ["Let's raise the annual plan.", "Ten percent, then."]
    assert shown["participants"] and shown["can_edit"] is True and shown["outcome"]["status"] == "not_sent"
    shared = call("reviewMeeting", "post", f"/api/v2/meetings/{made['id']}/review", json={"action": "approve"})
    assert shared["review_state"] == "live" and "transcript_sources" not in shared
    assert [m["id"] for m in call("listMeetings", "get", "/api/v2/meetings")["meetings"]] == [made["id"]]


def test_a_sent_meeting_answers_its_transcript_sources_and_follow_up_counts(api, call):
    """The detail's transcript sources and a sent meeting's outcome counts, against the schema (media.view,
    note_outcomes.outcome)."""
    made = import_meeting(api, transcript="[00:05] Ana: Ship the pricing page.")
    with api.app.state.store.transaction() as c:
        sent = H.task_create(c, "human:ana", "Follow up the pricing call", "", "ops", lint=False)
        H.task_create(c, "human:ana", "Draft the pricing page", "", "ops", parent_id=sent["id"], lint=False)
        c.execute(
            "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,status,"
            "task_id,requested_at) VALUES(?,?,?,?,?,?,?,?)",
            (made["id"], "ana@example.com", "Ana", "ops", "", "delivered", sent["id"], H.now()),
        )
        turns = '[{"text": "Ship it.", "start_ms": 0, "end_ms": 900, "speaker": "Ana", "side": ""}]'
        c.execute(
            "INSERT INTO recording_transcripts(meeting_id,source,resource_type,external_id,transcript_index,"
            "content_hash,source_updated_at,turns,transcript_text,summary_text,imported_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (made["id"], "granola", "meeting", "g-7", 0, "h", H.now(), turns, "Ana: Ship it.", "Ship", H.now()),
        )
    shown = call("getMeeting", "get", f"/api/v2/meetings/{made['id']}")
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    schema = document["paths"]["/api/v2/meetings/{id}"]["get"]["responses"]["200"]["content"]["application/json"]
    # The record's own stored fields pass through an open object; these two parts are computed, and declared in full.
    named = undeclared(shown, schema["schema"], document)
    assert [f for f in named if f.startswith(("$.transcript_sources", "$.outcome"))] == []
    assert [t["turns"][0]["text"] for t in shown["transcript_sources"]] == ["Ship it."]
    outcome = shown["outcome"]
    assert outcome["task_id"] == sent["id"] and (outcome["followups"], outcome["open_followups"]) == (1, 1)


def test_the_calendar_range_reads_its_declared_query(api, call):
    """from, to and kinds are declared now, so the typed client may send them: the same range as before."""
    found = call(
        "listCalendarEvents",
        "get",
        "/api/v2/calendar/events",
        params={"from": "2026-11-01T00:00:00.000Z", "to": "2026-12-01T00:00:00.000Z", "kinds": "event,run,due,away"},
    )
    assert found["occurrences"] == []
    refused = api.get("/api/v2/calendar/events", params={"kinds": "lunch"}, headers=headers())
    assert refused.status_code == 422, refused.text


def test_the_snooze_and_delete_answers_match_the_live_ones(api, call):
    with api.app.state.store.transaction() as c:
        mine = H.task_create(c, "human:ana", "Draft by mistake", "", "human:ana", lint=False)
        theirs = H.task_create(c, "human:ana", "Write the launch note", "Due Friday.", "human:ana", lint=False)
        asked = H.task_ask(c, "human:ana", theirs["id"], "human:ben", "OK the note?", kind="ok", seen_version=1)
    items = api.get("/api/v2/needs-you", headers=headers("ben-test")).json()["items"]
    item = next(i["id"] for i in items if i.get("requirement_id") == asked["requirement_id"])
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    ref = inbox_marks.ref_of(item)
    body = {"item_ref": ref, "state": "snoozed", "until": until, "expected_version": version_of(api, ref, "ben-test")}
    snoozed = call("markInboxItem", "put", "/api/v2/inbox/marks", who="ben-test", json=body)
    assert snoozed["item_ref"] == ref and snoozed["state"] == "snoozed"
    assert call("deleteTask", "post", f"/api/v2/tasks/{mine['id']}/delete", json={}) == {"deleted": mine["id"]}


def test_a_comment_or_message_a_rule_holds_answers_its_declared_hold(ruled, call):
    """A held write posts nothing: the task comment and the thread message answer `held`, the hold, which the web's
    replies read (task/queries.ts answerInChat)."""
    api, _ = ruled
    rule(
        api, {"kind": "internal", "text": COLOR, "who": {"people": ["ana"]}, "if_broken": "escalate", "reviewer": "ben"}
    )
    task = api.post("/api/v2/tasks", json={"owner": "ops", "title": "Write the launch note"}, headers=headers()).json()
    tid = task["task"]["id"]
    held = call("commentOnTask", "post", f"/api/v2/tasks/{tid}/comments", json={"text": f"Our {NEEDLE} teal, @ops"})
    assert "comment" not in held and held["held"]["id"] and held["held"]["can_withdraw"] is True
    posted = call("commentOnTask", "post", f"/api/v2/tasks/{tid}/comments", json={"text": "Draft it by Friday"})
    assert posted["comment"]["id"]
    chat = task["task"]["conversation_id"]
    in_chat = call("postThreadMessage", "post", f"/api/v2/threads/{chat}/messages", json={"text": f"And {NEEDLE} teal"})
    assert "id" not in in_chat and in_chat["held"]["reason"]


def test_an_email_preview_answers_its_declared_shape(inbox, call):
    """The task page reads the frozen email by the typed client with no cast (task/queries.ts emailSendQuery): its
    To, Cc and Bcc apart, the hash its OK sends back, and the send with its thread and reply ids."""
    queued = queue(inbox)
    shown = call("getEmailSend", "get", f"/api/v2/email/sends/{queued['id']}")
    assert shown["preview_complete"] is True and shown["to"] and shown["shown_hash"]
    assert shown["send"]["id"] == queued["id"] and "reply_to_id" in shown["send"]
