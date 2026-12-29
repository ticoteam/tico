"""A deleted group or a removed person leaves no grant behind for a later one made with the same id (FV-16).

Group ids are slugs of their names and person ids the local part of their address, so a group made again with the
same name, or a person added again at the same address, gets the old id back. Acme's Sales group holds Eve; once it
is deleted and made again holding Dee, Dee reads nothing the old Sales was let into. A person added at
`temp@acme.example` (id `temp`) and removed comes back at the same address with nothing the first one held.
"""

import json

from backend import people_remove
from backend import teammate_access as TA
from backend import threads
from backend.store import H, encode
from backend.tests.helpers.api import get, headers, post  # noqa: F401  (fixture)
from backend.tests.helpers.teammate_access import acme, set_access, who  # noqa: F401
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)


def sales_made_again(api):
    """Sales deleted, then a new Sales (the same id) holding Dee."""
    assert api.delete("/api/v2/groups/sales", headers=headers("ana-test")).status_code == 200
    assert post(api, "groups", {"name": "Sales", "add": {"people": ["dee"]}})["id"] == "sales"


def test_a_private_task_read_by_a_deleted_group_is_not_read_by_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,title,requester_id,owner_id,readers,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("t-sales", "Pricing", "human:ana", "human:ana", json.dumps(["group:sales"]), H.now(), H.now()),
        )
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not H.task_reader(c, "human:dee", H.task(c, "t-sales"))
        assert "group:sales" not in H.task_readers(H.task(c, "t-sales"))


def thread(c, tid, audience, group=None):
    c.execute(
        "INSERT INTO conversations(id,kind,subject,participants,created_at,scope,owner_id,audience,audience_group_id,"
        "root_id) VALUES(?,'thread','Deals','[]',?,'thread','human:ana',?,?,?)",
        (tid, H.now(), audience, group, tid),
    )


def test_a_thread_a_deleted_group_was_a_member_of_admits_none_of_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        thread(c, "th-members", "members")
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES('tm1','th-members','group:sales','member','human:ana',?,?)",
            (H.now(), H.now()),
        )
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not threads.audience_has(c, "th-members", "human:dee")
        assert not c.execute("SELECT 1 FROM thread_members WHERE actor='group:sales'").fetchone()


def test_a_team_thread_of_a_deleted_group_is_not_read_by_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        thread(c, "th-team", "team", "sales")
    with api.app.state.store.read() as c:
        assert threads.audience_has(c, "th-team", "human:eve")  # the old Sales reads it
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not threads.audience_has(c, "th-team", "human:dee")
        # It stays a team thread nobody but the company owner reads, as it was once the group went: nothing widens.
        assert threads.audience_has(c, "th-team", "human:ana")
        assert not threads.audience_has(c, "th-team", "human:eve")


def bot_access(c, slug, doc):
    c.execute("UPDATE bot_config SET access=? WHERE bot=?", (json.dumps(doc), slug))


NOBODY_BUT = {"everyone": False, "people": [], "teams": [], "bots": []}


def test_a_bot_open_to_a_deleted_group_is_not_open_to_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        level = dict(NOBODY_BUT, teams=["sales"])
        bot_access(c, "analyst", {"see": level, "read": level, "write": level})
    with api.app.state.store.read() as c:
        assert TA.levels_for(c, who(api, "eve"), "bot:analyst")["read"]
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not TA.levels_for(c, who(api, "dee"), "bot:analyst")["read"]
        doc = json.loads(c.execute("SELECT access FROM bot_config WHERE bot='analyst'").fetchone()[0])
    assert all(doc[level]["teams"] == [] and not doc[level]["everyone"] for level in ("see", "read", "write"))


# ----------------------------------------------------------------------------- a person removed, added again
def add_temp(api):
    r = api.post(
        "/api/v2/access/humans", json={"name": "Temp", "email": "temp@acme.example"}, headers=headers("ana-test")
    )
    assert r.status_code == 200, r.text
    return r.json()["person"]


def added_and_left(api):
    pid = add_temp(api)
    r = api.post(f"/api/v2/humans/{pid}", json={"left": True}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    return pid


def remove(api, pid, expected=200):
    r = api.delete(f"/api/v2/humans/{pid}", headers=headers("ana-test"))
    assert r.status_code == expected, r.text
    return r.json()


def viewer(api, pid):
    with api.app.state.store.read() as c:
        return TA._viewer_for(c, "human:" + pid)


def test_a_bot_open_to_a_removed_person_is_not_open_to_the_next_one_at_that_address(acme):
    api, _ = acme
    pid = added_and_left(api)
    with api.app.state.store.transaction() as c:
        level = dict(NOBODY_BUT, people=[pid])
        bot_access(c, "analyst", {"see": level, "read": level, "write": level})
    remove(api, pid)
    assert add_temp(api) == pid
    with api.app.state.store.read() as c:
        assert not TA.levels_for(c, viewer(api, pid), "bot:analyst")["read"]


def test_a_person_open_to_a_removed_person_is_not_open_to_the_next_one_at_that_address(acme):
    api, _ = acme
    pid = added_and_left(api)
    set_access(api, "humans/cara", token="cara-test", read={"people": [pid]})
    remove(api, pid)
    assert add_temp(api) == pid
    with api.app.state.store.read() as c:
        assert not TA.levels_for(c, viewer(api, pid), "human:cara")["read"]
    assert get(api, "humans/cara/access", "cara-test")["read"] == {
        "everyone": False,
        "people": [],
        "teams": [],
        "bots": [],
    }


def test_a_bot_owner_stays_as_left(acme):
    api, _ = acme
    for column in ("bot_owners", "owner_ids"):
        pid = added_and_left(api)
        with api.app.state.store.transaction() as c:
            c.execute(f"UPDATE bot_config SET {column}=? WHERE bot='analyst'", (encode(["ana", pid]),))
        with api.app.state.store.read() as c:
            assert people_remove.history(c, pid) == "bot_config." + column
        assert remove(api, pid, expected=409)["error"]["detail"] == people_remove.KEEPS
        with api.app.state.store.transaction() as c:
            c.execute(f"UPDATE bot_config SET {column}=NULL WHERE bot='analyst'")
        remove(api, pid)


def test_an_owner_named_after_the_history_read_is_not_inherited(acme):
    """`remove` rechecks only the indexed history: a bot owner named between the read and the write is dropped with
    the person, so the next one at that address owns nothing."""
    api, _ = acme
    pid = added_and_left(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE bot_config SET bot_owners=?,owner_ids=? WHERE bot='analyst'",
            (encode(["ana", pid]), encode(["ana", pid])),
        )
        from backend import views

        person = next(p for p in views.roster(c)["people"] if p["id"] == pid)
        people_remove.remove(c, "human:ana", views.roster(c), person)
    assert add_temp(api) == pid
    with api.app.state.store.read() as c:
        row = c.execute("SELECT bot_owners,owner_ids FROM bot_config WHERE bot='analyst'").fetchone()
        assert json.loads(row["bot_owners"]) == ["ana"] and json.loads(row["owner_ids"]) == ["ana"]
        assert not api.app.state.auth.bot_manager(c, viewer(api, pid), "analyst")
