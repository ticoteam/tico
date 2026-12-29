"""The live stream re-checks its viewer in the same snapshot as the changes it sends (backend/events.py Standing), and
sends a `calendar` change only to a viewer who may see what it is about (backend/events.py _calendar)."""

import json

import pytest

from backend import events as E
from backend.store import H, encode
from backend.tests.helpers.api import as_member, headers, post
from backend.tests.helpers.teammate_access import acme, set_access, who  # noqa: F401  (fixture)


@pytest.fixture
def window(monkeypatch):
    """A stream whose sign-in counts as checked when it opened and stays good for the whole test: what the old
    SIGN_IN_RECHECK_SECONDS window allowed. Anything the stream refuses is refused by the read's own re-check."""

    class Fresh(E.SignIn):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.checked_at = self.clock()

    monkeypatch.setattr(E, "SignIn", Fresh)
    monkeypatch.setattr(E, "SIGN_IN_RECHECK_SECONDS", 1e9)
    monkeypatch.setattr(E, "LIFETIME_SECONDS", 30)  # a bound on a broken test, never reached by a passing one


def latest(api):
    with api.app.state.store.read() as c:
        return E.latest(c)


def follow(api, token, after, act):
    """Open `token`'s tasks stream from `after`, run `act()` once it is ready (it returns the task id to watch for), and
    read on until the stream ends with `expired` or sends that task. The events read, as (event, data)."""
    seen, wanted = [], None
    with api.stream("GET", f"/api/v2/events?topics=tasks&after={after}", headers=headers(token)) as r:
        assert r.status_code == 200, r.read()[:300]
        name = None
        for line in r.iter_lines():
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and name:
                data = json.loads(line.split(":", 1)[1])
                seen.append((name, data))
                if name == "ready":
                    wanted = act()
                if name == "expired" or (name == "tasks" and data.get("id") == wanted):
                    break
                name = None
    return seen, wanted


def made(api, title):
    """A task for Ben, made by Ana: its id."""
    found = post(api, "tasks", {"owner": "ben", "title": title, "body": "Please."})
    return found.get("task", found)["id"]


def sent(seen, task_id):
    return [d for n, d in seen if n == "tasks" and d.get("id") == task_id]


def test_a_revoked_token_gets_no_change_committed_after_it_even_inside_the_old_window(api, window):
    token = post(api, "me/tokens", {"label": "laptop script"}, token="ben-test")

    def revoke_then_change():
        post(api, "me/tokens/" + token["id"] + "/revoke", {}, token="ben-test")
        return made(api, "After the revocation")

    seen, task_id = follow(api, token["token"], latest(api), revoke_then_change)
    assert not sent(seen, task_id), seen
    assert seen[-1][0] == "expired", seen


def test_a_person_who_leaves_between_the_check_and_the_read_gets_nothing_read_after(api, window, monkeypatch):
    """The old stream checked the sign-in, then opened the read's snapshot: a leave committed between the two was not
    seen by the check and the read sent what came after it. The re-check is now in the read's own snapshot."""
    store, armed = api.app.state.store, []
    checked = E.SignIn.__call__

    def check_then_leave(self):
        checked(self)
        if armed and armed.pop():
            with store.transaction() as c:
                roster = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
                for person in roster["people"]:
                    if person["id"] == "ben":
                        person["hidden"] = True
                c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))

    monkeypatch.setattr(E.SignIn, "__call__", check_then_leave)

    def change():
        armed.append(True)
        return made(api, "After the leave")

    seen, task_id = follow(api, "ben-test", latest(api), change)
    assert not sent(seen, task_id), seen
    assert seen[-1][0] == "expired", seen


def test_a_changed_email_ends_the_stream_before_its_next_change(api, window):
    def change_email_then_task():
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE humans SET email='benjamin@acme.example' WHERE id='ben'")
        return made(api, "After the new address")

    seen, task_id = follow(api, "ben-test", latest(api), change_email_then_task)
    assert not sent(seen, task_id), seen
    assert seen[-1][0] == "expired", seen


def test_an_admin_made_a_member_ends_the_stream_before_its_next_change(api, window):
    def demote_then_task():
        as_member(api, "ben@acme.example")
        return made(api, "After the demotion")

    seen, task_id = follow(api, "ben-test", latest(api), demote_then_task)
    assert not sent(seen, task_id), seen
    assert seen[-1][0] == "expired", seen


def test_a_stream_whose_viewer_still_stands_gets_its_change(api, window):
    seen, task_id = follow(api, "ben-test", latest(api), lambda: made(api, "Review the launch notes"))
    assert sent(seen, task_id), seen


def test_calendar_changes_reach_only_viewers_who_may_see_the_person_the_task_and_the_calendar(acme):
    from backend.modules.channels.calendar import calendar_store

    api, _tokens = acme
    store, auth = api.app.state.store, api.app.state.auth
    # Wave 1a-3: active coworker Cara stays visible to everyone (`see=True`); hidden/Private bot `analyst` is
    # visible only to Legal (Fay, Ana) and hidden from Eve.
    legal = {"teams": ["legal"]}
    set_access(api, "humans/cara", token="cara-test", see=legal, read=legal, write=legal)
    set_access(api, "bots/analyst", see=legal, read=legal, write=legal)
    secret = post(api, "tasks", {"owner": "ben", "title": "Salary bands", "body": "Please.", "private": True})
    open_task = post(api, "tasks", {"owner": "ben", "title": "Launch copy", "body": "Please."})
    with store.transaction() as c:
        caras = calendar_store.calendar_for(c, "human", "cara")["id"]
        bens = calendar_store.calendar_for(c, "human", "ben")["id"]
        analysts = calendar_store.calendar_for(c, "bot", "analyst")["id"]
        cursor = E.latest(c)
        now = H.now()
        c.executemany(
            "INSERT INTO changes(topic,kind,subject_id,ref,created_at) VALUES('calendar',?,?,?,?)",
            [
                ("away", "away-cara", "human:cara", now),  # active coworker's time away (visible)
                ("event", "event-cara", caras, now),  # active coworker's calendar event (visible)
                ("event", "event-analyst", analysts, now),  # hidden/Private bot's calendar event
                ("due", "matter:" + secret["id"], "human:ben", now),  # a private task's dates
                ("google", "google-legal", "google:legal@acme.example", now),  # a mailbox Eve has no way to read
                ("away", "away-ben", "human:ben", now),
                ("event", "event-ben", bens, now),
                ("due", "matter:" + open_task["id"], "human:ben", now),
                ("google", "google-fay", "google:fay@acme.example", now),  # a person's: read as their busy times
            ],
        )
        # A shared Google calendar Eve wrote to: only she is known to reach it, however connected anyone else is.
        c.execute(
            "INSERT INTO changes(topic,kind,subject_id,ref,actor,created_at) VALUES('calendar','google',?,?,?,?)",
            ("google-shared", "google:planning@group.calendar.google.com", "human:eve", now),
        )

    def delivered(name):
        with store.read() as c:
            events, _, _, _ = E.read(c, auth, who(api, name), cursor, topics=("calendar",))
        return {data["id"] for _, topic, data in events if topic == "calendar"}

    visible = {"away-ben", "event-ben", "away-cara", "event-cara", "matter:" + open_task["id"], "google-fay"}
    assert delivered("eve") == visible | {"google-shared"}
    # Fay sees hidden bot `analyst` and reads neither the private task nor the mailbox; Ana reads the private task too.
    assert delivered("fay") == visible | {"event-analyst"}
    assert "google-shared" not in delivered("ana")
    assert "matter:" + secret["id"] in delivered("ana")
