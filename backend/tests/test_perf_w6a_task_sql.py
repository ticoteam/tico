"""Auth.task_sql reads small id sets worked out once a snapshot: who reads what stays the same as the point reads say.

- a meeting participant's tasks, and the meeting tasks kept out of chain reads, are ids in the rule, nothing when none;
- the rule never names a column outside the queue's covering index for an Owner or Admin;
- a deleted task and a past snapshot of one are judged by the meeting they came from;
- a cut-short task id seeks the primary key.
"""

import json
from dataclasses import replace

import pytest

from backend import auth as A
from backend import task_delete, task_reads, visibility
from backend.modules.channels.calls import meeting_audience
from backend.store import H, Problem, encode
from backend.tests.helpers.bot_headers import as_bot
from backend.visibility import readable

DIRECT = ("ana-browser", "ben-browser", "mgr-browser", "cara-browser", "eve-browser")
PAGE = "SELECT id FROM tasks WHERE {} ORDER BY (rank IS NULL), rank, created_at, id LIMIT 50"


def _setup_org(api):
    store = api.app.state.store
    with store.transaction() as c:
        people = [
            {"id": "ana", "name": "Ana", "email": "ana@acme.example", "reports_to": "", "hidden": False},
            {"id": "ben", "name": "Ben", "email": "ben@acme.example", "reports_to": "ana", "hidden": False},
            {
                "id": "mgr",
                "name": "Morgan",
                "email": "mgr@acme.example",
                "reports_to": "ana",
                "team": "eng",
                "hidden": False,
            },
            {
                "id": "cara",
                "name": "Cara",
                "email": "cara@acme.example",
                "reports_to": "mgr",
                "team": "eng",
                "hidden": False,
            },
            {"id": "eve", "name": "Eve", "email": "eve@acme.example", "reports_to": "ana", "hidden": False},
            {
                "id": "departed",
                "name": "Dana",
                "email": "departed@acme.example",
                "reports_to": "mgr",
                "hidden": True,
            },
        ]
        roster = {
            "people": people,
            "org_groups": {
                "eng": {"id": "eng", "name": "Engineering", "reports_to": "ana", "parent": "", "lead": "person:mgr"},
            },
        }
        c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('people',?)", (encode(roster),))
        H.sync_registry(c, {}, {"people": people})
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata VALUES('access',?)",
            (encode({"admins": ["ben@acme.example"], "allowed": [], "allowed_domains": []}),),
        )
        c.execute("UPDATE humans SET teams=? WHERE id IN ('mgr','cara')", (json.dumps(["eng"]),))
    ids = store.settings.test_identities
    ids["ana-browser"] = A.Identity("human:ana", "owner", "ana@acme.example", via_proxy=True, direct_human=True)
    ids["ben-browser"] = A.Identity("human:ben", "human", "ben@acme.example", via_proxy=True, direct_human=True)
    ids["mgr-browser"] = A.Identity("human:mgr", "human", "mgr@acme.example", via_proxy=True, direct_human=True)
    ids["cara-browser"] = A.Identity("human:cara", "human", "cara@acme.example", via_proxy=True, direct_human=True)
    ids["eve-browser"] = A.Identity("human:eve", "human", "eve@acme.example", via_proxy=True, direct_human=True)
    ids["ana-token"] = A.Identity("human:ana", "owner", "ana@acme.example", via_token=True, direct_human=True)
    ids["mgr-token"] = A.Identity("human:mgr", "human", "mgr@acme.example", via_token=True, direct_human=True)
    ids["ben-token"] = A.Identity("human:ben", "human", "ben@acme.example", via_token=True, direct_human=True)
    ids["mgr-assistant"] = A.Identity("human:mgr", "human", "mgr@acme.example", via="assistant", via_token=True)
    ids["support-app"] = A.Identity("human:tico-support", "human", "", support="app", direct_human=False)
    ids["support-full"] = A.Identity("human:tico-support", "owner", "", support="full", direct_human=False)


def _sql_ids(api, table, token):
    from backend.tests.helpers.sql import query as sql_query

    return {row[0] for row in sql_query(api, f"SELECT id FROM {table}", token=token)["rows"]}


def _task(c, title, requester="human:cara", owner="human:cara", private=True):
    return H.task_create(c, requester, title, "Details.", owner, private=private, lint=False)["id"]


def _live(c, rid, owner="human:cara", shown="private", saved=None):
    now = H.now()
    c.execute(
        "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,visibility,imported_meeting_id,created_at,"
        "updated_at,started_at) VALUES(?,?,'Sync','ended',30000,?,?,?,?,?)",
        (rid, owner, shown, saved, now, now, now),
    )
    return rid


def _saved(c, rid, private=True):
    meta = {
        "kind": "meeting",
        "private": private,
        "audience": "participants" if private else "",
        "audience_emails": ["cara@acme.example"],
    }
    c.execute(
        "INSERT INTO meetings(id,title,owner,review_state,metadata,notes,transcript_readable,created_at,updated_at) "
        "VALUES(?,'Sync','cara@acme.example','live',?,'','',?,?)",
        (rid, json.dumps(meta), H.now(), H.now()),
    )
    return rid


def _call(c, rid, task, live, owner="human:cara"):
    room = H.open_conversation(c, owner, [owner], kind="chat", subject="Call", scope="direct")["id"]
    now = H.now()
    c.execute(
        "INSERT INTO calls(id,thread_id,live_meeting_id,connector_actor,title,state,room_name,started_at,created_at,"
        "updated_at) VALUES(?,?,?,?,'Call','ended',?,?,?,?)",
        (rid, room, live, owner, "room-" + rid, now, now, now),
    )
    c.execute("INSERT INTO call_follow_ups(task_id,call_id,bot_id) VALUES(?,?,'ops')", (task, rid))


def _link(c, meeting, task):
    c.execute(
        "INSERT INTO meeting_task_links(id,meeting_id,task_id,kind,created_by,created_at) "
        "VALUES(?,?,?,'sent','human:cara',?)",
        (H.new_id(), meeting, task, H.now()),
    )


def _participant(c, task, actor="human:eve"):
    c.execute(
        "INSERT INTO task_roles(task_id,actor,role,created_at) VALUES(?,?,'participant',?)", (task, actor, H.now())
    )


def _ids(c, rule, table="tasks"):
    return {row[0] for row in c.execute(f"SELECT id FROM {table} WHERE {rule}")}


@pytest.fixture
def org(api):
    """(api, {label: task id}): Cara's private tasks, one for each way a meeting makes one, from a meeting she alone
    was in and from one the company reads. Ana owns the company, Ben is an Admin, Morgan manages Cara, Eve does not."""
    _setup_org(api)
    store = api.app.state.store
    as_bot(api, "ops")
    with store.transaction() as c:
        api.app.state.auth.sync_access(c)
        tasks = {
            label: _task(c, label)
            for label in (
                "plain",
                "live",
                "live_company",
                "live_imported",
                "item",
                "item_company",
                "item_dismissed",
                "link",
                "delivery",
                "call",
            )
        }
        tasks["public"] = _task(c, "public", private=False)
        tasks["ops"] = _task(c, "ops", owner="bot:ops")
        tasks["eve"] = _task(c, "eve", "human:eve", "human:eve")
        _saved(c, "m-secret")
        _saved(c, "m-company", private=False)
        for label, live in (
            ("live", _live(c, "l-secret")),
            ("live_company", _live(c, "l-company", shown="team")),
            ("live_imported", _live(c, "l-imported", shown="team", saved="m-secret")),
        ):
            c.execute("UPDATE tasks SET live_meeting_id=? WHERE id=?", (live, tasks[label]))
        for label, meeting, status in (
            ("item", "m-secret", "pushed"),
            ("item_company", "m-company", "pushed"),
            ("item_dismissed", "m-secret", "dismissed"),
        ):
            c.execute(
                "INSERT INTO meeting_items(id,meeting_id,section,text,detail,quote,at_ms,status,created_by,created_at,"
                "updated_at,result_ref) VALUES(?,?,'task','x','{}','',0,?,'human:cara',?,?,?)",
                (H.new_id(), meeting, status, H.now(), H.now(), tasks[label]),
            )
        _link(c, "m-secret", tasks["link"])
        c.execute(
            "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,task_id,"
            "requested_at) VALUES('m-secret','human:cara','Cara','bot:ops','',?,?)",
            (tasks["delivery"], H.now()),
        )
        _call(c, "call-secret", tasks["call"], "l-secret")
    return api, tasks


KEPT_IN = {"live", "live_imported", "item", "link", "delivery", "call"}


def _who(api, token):
    return api.app.state.store.settings.test_identities[token]


# ----------------------------------------------------------------------------- who reads what
def test_a_meetings_tasks_stay_out_of_every_chain_read(org):
    api, tasks = org
    auth, label = api.app.state.auth, {tid: name for name, tid in tasks.items()}
    with api.app.state.store.read_transaction() as c:
        read = {t: {label[i] for i in _ids(c, auth.task_sql(c, _who(api, t))) if i in label} for t in DIRECT}
    everything = set(tasks)
    assert read["cara-browser"] == everything - {"eve"}
    assert read["ana-browser"] == read["ben-browser"] == everything - KEPT_IN
    assert read["mgr-browser"] == everything - KEPT_IN - {"eve"}
    assert read["eve-browser"] == {"public", "eve"}


@pytest.mark.parametrize("limit", [500, 0])
def test_the_list_the_page_and_sql_agree_for_each_reader(org, monkeypatch, limit):
    """The list rule, the point read and the guarded SQL views, with the ids in the rule and past the limit."""
    api, tasks = org
    monkeypatch.setattr(readable, "_ID_LIST_MAX", limit)
    monkeypatch.setattr(meeting_audience, "TASK_LIST_MAX", limit)
    auth, mine = api.app.state.auth, set(tasks.values())
    with api.app.state.store.transaction() as c:
        for name in ("live_company", "item_company"):
            _participant(c, tasks[name])
    for token in (*DIRECT, "ana-token", "mgr-assistant", "ops-test"):
        who = _who(api, token)
        with api.app.state.store.read_transaction() as c:
            listed = _ids(c, auth.task_sql(c, who)) & mine
            pages = set()
            for tid in mine:
                try:
                    auth.task_row(c, who, H.task(c, tid))
                    pages.add(tid)
                except Problem:
                    pass
        assert listed == pages, token
        assert _sql_ids(api, "tasks", token) & mine == listed, token


def test_the_containment_rule_agrees_with_its_point_read(org):
    api, tasks = org
    auth = api.app.state.auth
    with api.app.state.store.read_transaction() as c:
        for token in DIRECT:
            v = visibility.viewer_for(c, auth, _who(api, token))
            allowed = _ids(c, readable._task_meeting_contained_sql(c, v))
            aliased = {
                row[0]
                for row in c.execute(
                    f"SELECT t.id FROM tasks t WHERE {readable._task_meeting_contained_sql(c, v, 't')}"
                )
            }
            assert aliased == allowed
            for name, tid in tasks.items():
                row = H.task(c, tid)
                assert (tid in allowed) == readable._task_meeting_contained(c, v, tid, row["live_meeting_id"]), (
                    token,
                    name,
                )


def test_a_deleted_meeting_task_is_judged_by_its_meeting(org):
    """The live row is gone with its meeting link: the trash page and a past snapshot still keep it in."""
    api, tasks = org
    auth, store = api.app.state.auth, api.app.state.store
    past = json.dumps(["human:cara", "human:cara", 1, None, None, "open", "human:cara"])

    def could(c, token, name):
        return task_reads._could_read(c, auth.task_sql(c, _who(api, token)), tasks[name], past)

    names = ("plain", "live", "live_company", "live_imported")
    with store.read_transaction() as c:
        before = {(t, n): could(c, t, n) for t in DIRECT for n in names}
    with store.transaction() as c:
        task_delete.delete_tasks(c, [tasks[n] for n in names], apply=True, actor="human:cara", keep_work=True)
    with store.read_transaction() as c:
        assert c.execute("SELECT count(*) FROM tasks WHERE id=?", (tasks["live"],)).fetchone()[0] == 0
        assert {(t, n): could(c, t, n) for t in DIRECT for n in names} == before
        for token in ("ana-browser", "ben-browser", "mgr-browser"):
            assert [before[token, n] for n in names] == [True, False, True, False], token
            gone = _ids(c, task_delete.audience_sql(c, auth, _who(api, token)), task_delete.READABLE)
            assert gone & set(tasks.values()) == {tasks["plain"], tasks["live_company"]}, token
        assert all(before["cara-browser", n] for n in names) and not any(before["eve-browser", n] for n in names)


def test_a_past_assignee_still_answers_for_the_rule(org):
    api, tasks = org
    auth = api.app.state.auth
    with api.app.state.store.read_transaction() as c:
        rule = auth.task_sql(c, _who(api, "eve-browser"))
        assert A.as_of_assignee(rule, "human:eve") != A.as_of_assignee(rule, "human:cara")
        for assignee, reads in (("human:eve", True), ("human:cara", False)):
            past = json.dumps(["human:cara", "human:cara", 1, None, None, "open", assignee])
            assert task_reads._could_read(c, rule, tasks["plain"], past) is reads


# ----------------------------------------------------------------------------- a meeting's participants
def test_a_participants_tasks_are_ids_in_the_rule(org, monkeypatch):
    api, tasks = org
    rule = meeting_audience.participant_access_sql
    with api.app.state.store.read_transaction() as c:
        assert rule(c, "'human:eve'") == rule(c, "'bot:ops'") == "0"
        assert rule(c, "'human:o''neil'") == "0"  # a quoted name is one actor
    with api.app.state.store.transaction() as c:
        # Eve may read the company's meeting, so she reads the private task it made.
        _participant(c, tasks["live_company"])
        # The private one's audience does not hold her: the role alone opens nothing.
        _participant(c, tasks["live"])
        found = meeting_audience.participant_tasks(c, "human:eve")
        small = rule(c, "'human:eve'")
        assert found == {tasks["live_company"]} and "SELECT" not in small
        monkeypatch.setattr(meeting_audience, "TASK_LIST_MAX", 0)
        long = rule(c, "'human:eve'")
        column = rule(c, "who.actor")
        assert column.startswith("EXISTS")
        by_column = {
            row[0] for row in c.execute(f"SELECT tasks.id FROM tasks, (SELECT 'human:eve' AS actor) who WHERE {column}")
        }
        assert _ids(c, small) == _ids(c, long) == by_column == set(found)


# ----------------------------------------------------------------------------- worked out once a snapshot
def test_the_rule_is_worked_out_once_a_snapshot_and_again_after_a_change(org, monkeypatch):
    api, tasks = org
    auth, store = api.app.state.auth, api.app.state.store
    built, build = [], A.Auth._task_sql
    monkeypatch.setattr(
        A.Auth, "_task_sql", lambda self, c, who, hidden: built.append(who) or build(self, c, who, hidden)
    )
    ana, ben = _who(api, "ana-browser"), _who(api, "ben-browser")
    with store.transaction() as c:
        first = auth.task_sql(c, ana)
        assert auth.task_sql(c, ana) == first and len(built) == 1
        # The same person without a browser sign-in reads no chain: never the cached rule.
        assert auth.task_sql(c, replace(ana, direct_human=False)) != first
        assert auth.task_sql(c, ana, unreadable=["bot:ops"]) != first
        assert len(built) == 3
        assert tasks["plain"] in _ids(c, first)
        # A meeting that links the task in this same transaction takes it out of the chain at once.
        _link(c, "m-secret", tasks["plain"])
        assert tasks["plain"] not in _ids(c, auth.task_sql(c, ana))
        # An Admin taken off by another request, which replaces the set on this Auth, writes nothing here.
        assert tasks["ops"] in _ids(c, auth.task_sql(c, ben))
        monkeypatch.setattr(auth, "bot_admins", set())
        assert tasks["ops"] not in _ids(c, auth.task_sql(c, ben))


# ----------------------------------------------------------------------------- the plans
def _plan(c, sql, args=()):
    return [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql, args)]


def test_the_owners_and_admins_queue_reads_the_covering_index_alone(org):
    """`live_meeting_id` is in no index: one mention of the row's own made each list read every task whole."""
    api, _ = org
    auth = api.app.state.auth
    with api.app.state.store.read_transaction() as c:
        for token in ("ana-browser", "ben-browser", "cara-browser"):
            rule = auth.task_sql(c, _who(api, token))
            plan = _plan(c, PAGE.format(rule))
            assert any(line.startswith("SCAN tasks USING COVERING INDEX tasks_queue_cover") for line in plan), plan
            assert "tasks.live_meeting_id" not in rule


def test_with_no_meetings_the_owners_rule_reads_no_other_table(api):
    _setup_org(api)
    auth = api.app.state.auth
    with api.app.state.store.read_transaction() as c:
        rule = auth.task_sql(c, _who(api, "ana-browser"))
        assert rule != "1"  # which callers read as "no reader"
        for table in ("meetings", "live_meetings", "call_follow_ups", "task_trash", "task_roles"):
            assert table not in rule


def test_a_cut_short_id_seeks_the_primary_key(org):
    api, tasks = org
    auth, tid, seen = api.app.state.auth, tasks["plain"], []
    with api.app.state.store.read_transaction() as c:
        who = _who(api, "ana-browser")
        c.set_trace_callback(seen.append)
        try:
            assert auth.resolve_task(c, who, tid[:13]) == tid
            assert auth.resolve_task(c, who, tid[:13].upper()) == tid
        finally:
            c.set_trace_callback(None)
        lookups = [sql for sql in seen if "ORDER BY +created_at" in sql]
        assert len(lookups) == 2
        for sql in lookups:
            plan = _plan(c, sql)
            assert any("sqlite_autoindex_tasks_1 (id>? AND id<?)" in line for line in plan), plan
            assert not any(line.startswith("SCAN tasks") for line in plan), plan
        # What a GLOB reads as a pattern is only text here.
        for typed in ("*" * 9, "?" * 9, "[0-9a-f]" * 2, tid[:8] + "é"):
            with pytest.raises(Problem):
                auth.resolve_task(c, who, typed)
        # A meeting's task is as absent by its prefix as by its page.
        with pytest.raises(Problem):
            auth.resolve_task(c, who, tasks["live"][:13])
