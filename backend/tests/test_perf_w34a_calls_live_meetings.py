"""Wave 34A: a thread's calls, the bots a live meeting can take and the live meetings are read together, with the same
answer as reading each row alone."""

import re

import pytest

from backend.modules.channels.calls import calls as C
from backend.store import H
from backend.tests.helpers.api import get, post, restrict
from backend.tests.helpers.calls import meet, start_call, thread  # noqa: F401
from backend.tests.helpers.live_meetings import attach, live  # noqa: F401
from backend.tests.helpers.new_bot_flows import create_bot
from backend.tests.helpers.task_privacy_reads import traced

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
# Newest first: (id, columns that differ from a live Tico Meet call that rings Ben, {participant: in the call now}).
CALLS = (
    ("ringing", {}, {ANA: 1, CARA: 1}),
    ("joined", {}, {ANA: 1, BEN: 1, CARA: 0}),
    ("left", {}, {ANA: 1, BEN: 0}),
    ("rings-cara", {"ring": '["human:cara"]'}, {}),
    ("google", {"provider": "google_meet", "meet_uri": "https://meet.google.com/acme", "live_count": 3}, {ANA: 1}),
    ("over", {"state": "ended", "ended_at": "2026-11-02T09:00:00.000Z"}, {ANA: 0}),
    ("google-over", {"provider": "google_meet", "state": "ended", "live_count": 2}, {}),
    ("booked", {"state": "scheduled", "ring": "[]", "scheduled_start": "2026-11-05T09:00:00.000Z"}, {}),
)
# What Ben sees of each: (how many are in it, whether it rings him).
SEEN = {
    "ringing": (2, True),
    "joined": (2, False),
    "left": (1, False),
    "rings-cara": (0, False),
    "google": (3, True),
    "over": (0, False),
    "google-over": (0, False),
    "booked": (0, False),
}


def insert(c, table, row):
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


@pytest.fixture
def called(meet):  # noqa: F811 - pytest passes the imported fixture by this name
    """(api, thread) with CALLS in the thread, each a copy of one call that was really started."""
    cid = thread(meet)
    first = start_call(meet, cid, speak_replies=False)["id"]
    with meet.app.state.store.transaction() as c:
        call = dict(c.execute("SELECT * FROM calls WHERE id=?", (first,)).fetchone())
        meeting = dict(c.execute("SELECT * FROM live_meetings WHERE id=?", (call["live_meeting_id"],)).fetchone())
        c.execute("DELETE FROM calls WHERE id=?", (first,))
        for n, (name, fields, people) in enumerate(CALLS):
            insert(c, "live_meetings", {**meeting, "id": "m-" + name, "client_id": None})
            own = {"id": name, "live_meeting_id": "m-" + name, "room_name": "room-" + name}
            at = f"2026-11-02T08:{50 - n}:00.000Z"
            insert(c, "calls", {**call, **own, "started_at": at, "ring": '["human:ben"]', **fields})
            c.executemany(
                "INSERT INTO call_participants(call_id,actor,joined_at,in_call) VALUES(?,?,?,?)",
                [(name, actor, at, present) for actor, present in people.items()],
            )
    return meet, cid


def participant_reads(statements):
    return [sql for sql in statements if "call_participants" in sql]


def test_a_page_of_calls_reads_its_participants_once_and_shows_each_call_as_alone(called):
    api, cid = called
    ben = api.app.state.store.settings.test_identities["ben-test"]
    page, whole = traced(api, lambda: get(api, f"threads/{cid}/calls", token="ben-test"))
    assert {call["id"]: (call["live_count"], call["ring"]) for call in page["calls"]} == SEEN
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT * FROM calls ORDER BY started_at DESC").fetchall()
        alone = [{**C._summary(row), **api.app.state.calls.provider_fields(c, row, ben)} for row in rows]
    assert page["calls"] == alone and [call["id"] for call in alone] == list(SEEN)
    assert page["next_before"] is None
    assert page["available"] is True and page["providers"] == ["tico"]
    assert {k: v for k, v in page["next_scheduled"].items() if k != "can_edit"} == alone[-1]
    assert get(api, f"threads/{cid}/calls")["next_scheduled"]["can_edit"] is True  # Ana, who booked it

    first, two = traced(api, lambda: get(api, f"threads/{cid}/calls?limit=2", token="ben-test"))
    _, six = traced(api, lambda: get(api, f"threads/{cid}/calls?limit=6", token="ben-test"))
    assert [len(participant_reads(found)) for found in (whole, two, six)] == [1, 1, 1]
    assert len(two) == len(six)

    assert first["calls"] == alone[:2] and first["next_scheduled"] == page["next_scheduled"]
    rest = get(api, f"threads/{cid}/calls?before={first['next_before']}", token="ben-test")
    assert rest["calls"] == alone[2:] and rest["next_before"] is None


def test_a_thread_with_no_calls_reads_no_participants(meet):  # noqa: F811 - as above
    cid = thread(meet)
    page, statements = traced(meet, lambda: get(meet, f"threads/{cid}/calls"))
    assert (page["calls"], page["next_before"], page["next_scheduled"]) == ([], None, None)
    assert participant_reads(statements) == []


def test_one_call_asks_who_joined_only_when_it_rings_the_viewer(called):
    api, _ = called
    ben = api.app.state.store.settings.test_identities["ben-test"]
    asked = {}
    with api.app.state.store.read() as c:
        for row in c.execute("SELECT * FROM calls").fetchall():
            statements = []
            c.set_trace_callback(statements.append)
            try:
                api.app.state.calls.provider_fields(c, row, ben)
            finally:
                c.set_trace_callback(None)
            asked[row["id"]] = sum("actor=" in sql for sql in participant_reads(statements))
    assert asked == {name: int(name in ("ringing", "joined", "left", "google")) for name in SEEN}


def test_bot_candidates_reads_every_bots_team_and_description_once(live):  # noqa: F811 - as above
    path = "live-meetings/bot-candidates"
    made = {slug: create_bot(live, slug, description=f"Does {slug}") for slug in ("alto", "bass", "hush", "gone")}
    with live.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET team='Music' WHERE bot=?", (made["alto"],))
        c.execute("UPDATE bots SET display_name=NULL WHERE id=?", (made["bass"],))
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (made["gone"],))
        restrict(c, "hush", people=["ana"])
        alone = []
        for bot in H.bots(c, state="active"):
            config = c.execute("SELECT team,description FROM bot_config WHERE bot=?", (bot["id"],)).fetchone()
            alone.append(
                {
                    "id": bot["id"],
                    "slug": bot["slug"],
                    "name": bot["display_name"] or bot["slug"],
                    "description": config["description"] if config else "",
                    "team": config["team"] if config else None,
                }
            )
    found, statements = traced(live, lambda: get(live, path, token="cara-test"))
    # The owner may write to every bot; Cara to all but the two kept from her (the fixture's Inbox is one).
    assert get(live, path)["bots"] == alone
    assert found["bots"] == [bot for bot in alone if bot["slug"] not in ("hush", "inbox")]
    shown = {bot["slug"]: bot for bot in found["bots"]}
    assert len(shown) >= 4 and "gone" not in shown
    assert shown["alto"] == {
        "id": made["alto"],
        "slug": "alto",
        "name": "Alto",
        "description": "Does alto",
        "team": "Music",
    }
    assert shown["bass"]["name"] == "bass"
    assert len([sql for sql in statements if re.search(r"FROM bot_config bc|team,description", sql)]) <= 1


def test_live_meetings_read_no_person_and_no_meeting_one_at_a_time(live):  # noqa: F811 - as above
    team, private = (
        post(live, "live-meetings", {"title": title, "visibility": visibility})["id"]
        for title, visibility in (("Acme launch", "team"), ("Acme budget", "private"))
    )
    attach(live, team, "ops")
    with live.app.state.store.transaction() as c:
        c.execute("INSERT INTO humans(id,name,email) VALUES('blank',NULL,NULL)")
        for mid in (team, private):
            c.executemany(
                "INSERT INTO live_meeting_humans VALUES(?,?,?)",
                [(mid, f"human:{pid}", f"2099-01-0{n}") for n, pid in enumerate(("gone", "cara", "blank", "ben"), 1)],
            )
            c.executemany(
                "INSERT INTO live_meeting_access VALUES(?,?,?,?)",
                [
                    (mid, actor, ANA, f"2099-01-0{n}")
                    for n, actor in enumerate(("guest:pat@client.example", CARA, "human:gone"), 1)
                ],
            )
        people = {pid: H.human(c, pid) for pid in ("ana", "cara", "ben")}
    assert all(person["name"] and person["email"] for person in people.values())
    nobody = {"name": None, "email": None}
    humans = [
        (f"human:{pid}", people.get(pid, nobody)["name"] or pid, people.get(pid, nobody)["email"] or "")
        for pid in ("ana", "gone", "cara", "blank", "ben")
    ]
    access = [
        {"actor": "guest:pat@client.example", "name": "pat@client.example"},
        {"actor": CARA, "name": people["cara"]["name"]},
        {"actor": "human:gone", "name": "gone"},
    ]

    listed, listing = traced(live, lambda: get(live, "live-meetings"))
    detail, one = traced(live, lambda: get(live, f"live-meetings/{team}"))
    assert listed["count"] == 2 and {meeting["id"] for meeting in listed["meetings"]} == {team, private}
    for meeting in (*listed["meetings"], detail):
        assert [(p["actor"], p["name"], p["email"]) for p in meeting["humans"]] == humans
        assert [p["joined_at"] for p in meeting["humans"]][1:] == [f"2099-01-0{n}" for n in range(1, 5)]
        assert meeting["access"] == access
    assert detail == next(meeting for meeting in listed["meetings"] if meeting["id"] == team)

    # Signing in may read Ana's own row; nobody else's is read by itself.
    alone = [sql for sql in listing + one if "FROM humans WHERE id=" in sql and "'ana'" not in sql]
    assert alone == []
    assert [sql for sql in listing if sql.startswith("SELECT * FROM live_meetings WHERE id=")] == []

    as_bot = get(live, f"live-meetings/{team}", token="ops-live")
    assert [(p["actor"], p["name"], p["email"]) for p in as_bot["humans"]] == [(a, name, "") for a, name, _ in humans]
    # Ben joined the private meeting but was never given it.
    assert [meeting["id"] for meeting in get(live, "live-meetings", token="ben-test")["meetings"]] == [team]
    get(live, f"live-meetings/{private}", token="ben-test", expected=404)
