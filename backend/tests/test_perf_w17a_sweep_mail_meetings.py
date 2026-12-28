"""Work every open page paid for is done once a snapshot:

- the sends tasks show are read once a round, whoever's stream asks;
- the meetings that keep tasks out of chain reads are read once a round, and block what the SQL rule blocks.
"""

import json
from contextlib import contextmanager

import pytest

from backend import auth as A
from backend import events as E
from backend.modules.channels.mail import email_sending as S
from backend.store import H
from backend.tests.helpers.email_sending import inbox, mime, policy, queue  # noqa: F401 - fixture
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401 - fixture
from backend.visibility import readable
from backend.visibility.viewer import Viewer


@contextmanager
def _statements(c):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


# ----------------------------------------------------------------------------- the sends tasks show
def _email_reads(seen):
    return [s for s in seen if "FROM outbound_actions" in s or "FROM outbound_email" in s]


def test_a_rounds_streams_read_the_sends_once_and_each_gets_its_own_tasks(inbox):  # noqa: F811
    policy(inbox, undo_seconds=600, pacing_seconds=0)
    store = inbox.app.state.store
    with store.transaction() as c:
        case, quiet, ended, aged = (
            H.task_create(c, "bot:ops", title, "Answer.", "bot:ops", lint=False)["id"]
            for title in ("Case", "Quiet", "Ended", "Aged")
        )
    first = queue(inbox, raw=mime(body="One."), actor="bot:ops", task_id=case)
    newest = queue(inbox, raw=mime(body="Two."), actor="bot:ops", task_id=case)
    apart = queue(inbox, raw=mime(body="Three."), actor="bot:ops")  # its OK sits on a task of its own
    sent = queue(inbox, raw=mime(body="Four."), actor="bot:ops", task_id=ended)
    gone = queue(inbox, raw=mime(body="Five."), actor="bot:ops", task_id=aged)
    now = H.now()
    with store.transaction() as c:
        for send, hours in ((sent, 1), (gone, S.SHOWN_ENDED_HOURS + 1)):
            at = H.shift(now, hours=-hours)
            c.execute(
                "UPDATE outbound_actions SET state='done',send_after=?,metadata=json_set(metadata,'$.finished_at',?) "
                "WHERE id=?",
                (at, at, send["id"]),
            )
        day = H.shift(now, days=3)[:10]
        c.execute(
            "INSERT INTO matter_dates(id,task_id,label,starts_at,created_by_id,created_at,updated_by_id,updated_at) "
            "VALUES(?,?,'Hearing',?,'human:ana',?,'human:ana',?)",
            (H.new_id(), case, day, now, now),
        )
    asked = apart["approval_task_id"]
    everything = [quiet, asked, case, ended, aged]
    with store.read() as c:  # no snapshot: read as it stands, each time
        outside = S.for_tasks(c, everything)
        with _statements(c) as seen:
            assert S.for_tasks(c, [case]) == {case: outside[case]}
            assert S.for_tasks(c, [case]) == {case: outside[case]}
        assert len(_email_reads(seen)) == 2
    assert set(outside) == {asked, case, ended}
    assert first["id"] != newest["id"] == outside[case]["id"]
    assert outside[case]["state"] == "waiting_approval" and outside[case]["not_before"][:10] == day
    assert (outside[ended]["id"], outside[ended]["state"], outside[ended]["not_before"]) == (sent["id"], "sent", None)
    # A row that only holds the send's OK has no matter, so it says nothing of a day.
    assert set(outside[asked]) == set(S.TASK_FIELDS) and outside[asked]["id"] == apart["id"]

    with store.read_transaction() as c:
        with _statements(c) as seen:
            for ids in ([case], [asked, ended], everything):
                E._between_viewers(c)
                assert S.for_tasks(c, ids) == {task: outside[task] for task in ids if task in outside}
            assert len(_email_reads(seen)) == 1
            seen.clear()  # the same trace: setting one starts the read cache again
            assert S.for_tasks(c, [quiet, aged, None]) == {}
            assert seen == []
    with store.transaction() as c:  # a write in the same transaction is seen at once
        assert case in S.for_tasks(c, [case])
        c.execute("DELETE FROM outbound_actions WHERE task_id=?", (case,))
        assert S.for_tasks(c, [case]) == {}


# ----------------------------------------------------------------------------- the meetings that keep tasks in
CARA = "cara@acme.example"
MEETINGS = {
    "participants": {"audience": "participants", "audience_emails": [" Cara@Acme.example "]},
    "participants_guest": {"audience": "Participants", "audience_emails": ["Guest:Cara@acme.example", None, 7]},
    "participants_only_named": {"audience": "participants", "participants": [CARA], "calendar": {"attendees": [CARA]}},
    "participants_no_kind": {"kind": None, "audience": "participants", "audience_emails": [CARA]},
    "participants_a_call": {"kind": "call", "audience": "participants", "audience_emails": [CARA]},
    "spaced_guest": {"private": True, "audience_emails": ["guest: " + CARA]},
    "tabbed": {"private": True, "audience_emails": ["\t" + CARA]},
    "private_audience": {"audience": "private", "audience_emails": [CARA]},
    "private_company": {"private": True, "audience": "company"},
    "private_nobody": {"private": 1},
    "private_text": {"private": "0", "participants": [{"email": "guest:" + CARA}, {"name": "Eve"}, ["x"], "\ud83d"]},
    "private_attendee": {"private": True, "calendar": {"attendees": [CARA, "guest:pat@vendor.example"]}},
    "private_no_kind": {"kind": None, "private": True, "participants": [CARA]},
    "private_a_call": {"kind": "call", "private": True, "participants": [CARA]},
    "emails_by_key": {"private": True, "audience_emails": {"one": CARA}},
    "emails_a_number": {"private": True, "audience_emails": 3, "calendar": "none", "participants": True},
    "emails_as_json_text": {"private": True, "audience_emails": json.dumps([CARA])},
    "guest_named": {"audience": "participants", "audience_emails": ["pat@vendor.example"]},
    "accented": {"private": True, "audience_emails": ["ÉVE@acme.example"]},
    "company": {"audience": "company"},
    "team": {"audience": "team", "private": False},
    "unset": {"private": None},
    "audience_a_list": {"audience": ["private"]},
}


def _meeting(c, name, metadata, owner="Filer@acme.example"):
    c.execute(
        "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at) VALUES(?,'Sync',?,?,?,?)",
        (name, owner, metadata, H.now(), H.now()),
    )


def _task(c, name):
    return H.task_create(c, "human:ana", name, "Details.", "human:ana", private=True, lint=False)["id"]


def _link(c, meeting, task, kind="sent"):
    c.execute(
        "INSERT INTO meeting_task_links(id,meeting_id,task_id,kind,created_by,created_at) VALUES(?,?,?,?,'human:ana',?)",
        (H.new_id(), meeting, task, kind, H.now()),
    )


def _item(c, meeting, task, status="pushed"):
    c.execute(
        "INSERT INTO meeting_items(id,meeting_id,section,text,status,created_by,created_at,updated_at,result_ref) "
        "VALUES(?,?,'task','x',?,'human:ana',?,?,?)",
        (H.new_id(), meeting, status, H.now(), H.now(), task),
    )


def _viewers(auth):
    def person(name, role="human", email=None, **more):
        email = f"{name}@acme.example" if email is None else email
        return Viewer(auth, A.Identity("human:" + name, role, email, direct_human=True, **more))

    return {
        "owner": person("ana", "owner"),
        "admin": person("ben"),
        "in the audience": person("cara"),
        "outside it": person("eve"),
        "accented": person("éve"),
        "the filer": person("filer"),
        "no email": person("dana", email=""),
        "bot": Viewer(auth, A.Identity("bot:ops", "bot", CARA)),
        "guest": Viewer(auth, "guest:pat@vendor.example"),
        "listed guest": Viewer(auth, "guest:Cara@acme.example"),
        "guest with no address": Viewer(auth, A.Identity("human:x", "guest", CARA)),
    }


@pytest.fixture
def meetings(api):
    """{meeting: the task its item made}; one meeting also made a task by each other way in."""
    with api.app.state.store.transaction() as c:
        tasks = {}
        for name, meta in MEETINGS.items():
            _meeting(c, name, json.dumps({"kind": "meeting", **meta}))
            tasks[name] = _task(c, name)
            _item(c, name, tasks[name])
        for name in ("sent", "linked", "delivered", "dismissed", "two_meetings"):
            tasks[name] = _task(c, name)
        _link(c, "private_nobody", tasks["sent"])
        _link(c, "private_nobody", tasks["linked"], kind="linked")
        _item(c, "private_nobody", tasks["dismissed"], status="dismissed")
        _item(c, "participants", tasks["two_meetings"])
        _link(c, "guest_named", tasks["two_meetings"])
        c.execute(
            "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,task_id,"
            "requested_at) VALUES('private_nobody','human:ana','Ana','bot:ops','',?,?)",
            (tasks["delivered"], H.now()),
        )
    return tasks


def _blocked(c, viewer):
    rule = readable._task_meeting_contained_sql(c, viewer)
    return {row[0] for row in c.execute(f"SELECT id FROM tasks WHERE NOT ({rule})")}


@pytest.mark.parametrize("limit", [500, 0])
def test_each_viewer_is_kept_from_the_tasks_the_sql_rule_names(api, meetings, monkeypatch, limit):
    monkeypatch.setattr(readable, "_ID_LIST_MAX", limit)
    label = {task: name for name, task in meetings.items()}
    kept = {}
    with api.app.state.store.read_transaction() as c:
        for name, viewer in _viewers(api.app.state.auth).items():
            E._between_viewers(c)
            wanted = {row[0] for row in c.execute(readable._blocked_linked_tasks_sql(c, viewer))}
            assert _blocked(c, viewer) == wanted, name
            kept[name] = {label[task] for task in wanted}
    public = {"company", "team", "unset", "audience_a_list", "linked", "dismissed"}
    private = set(meetings) - public
    assert kept["owner"] == kept["admin"] == kept["outside it"] == kept["bot"] == kept["no email"] == private
    assert kept["the filer"] == set()
    assert kept["guest with no address"] == private
    assert private - kept["guest"] == {"guest_named", "private_attendee"}
    assert private - kept["in the audience"] == {
        "participants",
        "participants_guest",
        "participants_no_kind",
        "participants_a_call",
        "private_audience",
        "private_text",
        "private_attendee",
        "private_no_kind",
        "emails_by_key",
        "emails_as_json_text",
    }
    assert kept["listed guest"] - kept["in the audience"] == {"participants_a_call"}


def test_metadata_that_cannot_be_read_keeps_the_task_with_the_filer(api, meetings):
    """The SQL rule raises on these, which failed the whole list for everyone."""
    with api.app.state.store.transaction() as c:
        c.execute("DROP INDEX meetings_recorded_day")  # it reads the metadata too, so it refuses such a row
        _meeting(c, "torn", '{"private":')
        _meeting(c, "bare", json.dumps({"kind": "meeting", "private": True, "audience_emails": CARA}))
        torn, bare = _task(c, "torn"), _task(c, "bare")
        _link(c, "torn", torn)
        _link(c, "bare", bare)
        viewers = _viewers(api.app.state.auth)
        for name in ("owner", "in the audience", "bot", "guest"):
            assert {torn, bare} <= _blocked(c, viewers[name]), name
        assert not {torn, bare} & _blocked(c, viewers["the filer"])


def test_a_rounds_streams_read_the_meetings_once(api, meetings):
    viewers = _viewers(api.app.state.auth)
    with api.app.state.store.read_transaction() as c:
        with _statements(c) as seen:
            answers = {}
            for name, viewer in viewers.items():
                E._between_viewers(c)
                answers[name] = readable._task_meeting_contained_sql(c, viewer)
        linked = [s for s in seen if "FROM live_meetings" not in s]  # a live meeting's own rule is each viewer's
        for table in ("meeting_items", "meeting_task_links", "meeting_deliveries", "meetings"):
            assert len([s for s in linked if f"FROM {table} " in s]) == 1, table
        assert not [s for s in seen if "UNION SELECT" in s]
        assert answers["the filer"] == "1" != answers["owner"] != answers["in the audience"]
    with api.app.state.store.transaction() as c:  # a link made in the same transaction counts at once
        owner = viewers["owner"]
        assert meetings["linked"] not in _blocked(c, owner)
        c.execute("UPDATE meeting_task_links SET kind='sent' WHERE kind='linked'")
        assert meetings["linked"] in _blocked(c, owner)
