"""Revocable task privacy fences secondary reads and previously queued context."""

import json
import time

import pytest

from backend import bot_settings as BS
from backend import events, privacy_index, read_cache, task_privacy, threads, views
from backend import sql as SQL
from backend.auth import Identity
from backend.enqueue import enqueue_stored
from backend.store import H, Problem, encode
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner, setup_attempt  # noqa: F401  (fixtures)
from backend.tests.helpers.task_privacy_reads import sql, traced, traced_get


@pytest.fixture(autouse=True)
def private_tasks_have_an_unrelated_manager(api):
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)


def task(api, *, requester="human:cara", owner="human:ben", private=True, title="Sensitive packet", **fields):
    with api.app.state.store.transaction() as c:
        return H.task_create(
            c, requester, title, "Confidential attachment and comment.", owner, private=private, lint=False, **fields
        )


def legacy_message(api, tid, *, body="Private legacy comment"):
    with api.app.state.store.transaction() as c:
        conv = H.open_conversation(c, "human:ben", ["human:ana", "bot:ops"], kind="chat", subject="General")
        msg = H.say(c, "human:ben", "bot:ops", body, conversation_id=conv["id"])
        c.execute("UPDATE messages SET refs=? WHERE id=?", (encode({"task": tid}), msg["id"]))
        return conv, H.message(c, msg["id"])


def test_participant_permission_is_never_reused_for_another_tasks_content(api, monkeypatch):
    from backend import read_deps, row_clock
    from backend.privacy_index import ReadIndex
    from backend.tests.helpers.meeting_items import add, push, record

    rid = record(api, {'private': True, 'participants': ['ben@acme.example']})
    iid = add(api, rid, {'section': 'task', 'text': 'Participant task', 'detail': {'owner': 'human:ana'}})['item']['id']
    allowed = push(api, rid, iid)['item']['result_ref']
    denied = post(api, 'tasks', {'title': 'Unrelated task', 'body': 'Private', 'owner': 'human:ana', 'private': True})[
        'id'
    ]
    parties = row_clock.parties
    # The readable task must be encountered first regardless of the covering index's order.
    monkeypatch.setattr(row_clock, 'parties', lambda c: sorted(parties(c), key=lambda r: r['id'] != allowed))
    machine, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {'thread_id': 'participant-probe'}, machine['token'])
    probes = {}
    with api.app.state.store.transaction() as c:
        a, b = H.task(c, allowed), H.task(c, denied)
        assert [a[k] for k in ('owner_id', 'requester_id', 'readers', 'private')] == [
            b[k] for k in ('owner_id', 'requester_id', 'readers', 'private')
        ]
        room = H.open_conversation(c, 'human:ana', ['human:ben', 'bot:ops'], kind='chat', subject='Provenance probes')
        c.execute(
            'UPDATE messages SET conversation_id=? WHERE id=(SELECT message_id FROM jobs WHERE id=?)',
            (room['id'], attempt['job_id']),
        )
        for tid in (allowed, denied):
            payload = {'nested': {'source': 'task:' + tid}}
            msg = H.say(c, 'human:ana', 'bot:ops', 'Provenance probe', conversation_id=room['id'])
            c.execute('UPDATE messages SET refs=? WHERE id=?', (encode(payload), msg['id']))
            child = H.say(c, 'human:ana', 'bot:ops', 'Inherited probe', conversation_id=room['id'])
            c.execute('UPDATE messages SET refs=? WHERE id=?', (encode({'answers': [msg['id']]}), child['id']))
            H.event(c, 'human:ben', 'participant.probe', 'probe-' + tid, payload)
            c.execute(
                "INSERT INTO linked_docs(id,title,url,kind,added_by,created_at,updated_at) VALUES(?,?,?,'website','human:ana',?,?)",
                (tid, 'Probe', 'https://acme.example/#/task/' + tid, H.now(), H.now()),
            )
            c.execute(
                "INSERT INTO docs(id,path,title,body,created_by_id,created_at,updated_by_id,updated_at) VALUES(?,?,'Probe',?,'human:ana',?,'human:ana',?)",
                (tid, 'probe/' + tid, encode(payload), H.now(), H.now()),
            )
            c.execute(
                "INSERT INTO doc_versions(doc_id,version,title,path,body,actor,created_at) VALUES(?,1,'Probe',?,?,'human:ana',?)",
                (tid, 'probe/' + tid, encode(payload), H.now()),
            )
            c.execute(
                "INSERT INTO history_events(id,subject_type,subject_id,kind,new,created_at) VALUES(?,'task',?,'probe',?,?)",
                (tid, allowed, encode(payload), H.now()),
            )
            probes[tid] = (msg['id'], child['id'])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            'events': [
                {'seq': seq, 'kind': 'message', 'payload': {'source': tid}}
                for seq, tid in enumerate((allowed, denied), 1)
            ]
        },
        machine['token'],
    )
    who = Identity('human:ben', 'human', email='ben@acme.example')
    for settled in (False, True):
        with api.app.state.store.read() as c:
            if settled:
                read_deps.sweep(c)
            index = ReadIndex(c, who, rooms=True)
            for tid, expected in ((allowed, True), (denied, False)):
                assert H.task_private_readable(c, who.actor, H.task(c, tid)) is expected
                for value in (
                    tid,
                    {'nested': ['task:' + tid]},
                    encode({'task_id': tid}),
                    'https://acme.example/tasks/' + tid,
                ):
                    assert index.content(value) is expected
                for mid in probes[tid]:
                    msg = H.message(c, mid)
                    assert index.message(mid, msg['conversation_id'], msg['refs'], msg['in_reply_to']) is expected
                assert index.event('probe-' + tid, 'human:ana', H.now(), encode({'source': tid})) is expected
        for table, key in (
            ('tasks', 'id'),
            ('linked_docs', 'id'),
            ('docs', 'id'),
            ('doc_versions', 'doc_id'),
            ('history_events', 'id'),
        ):
            assert sql(api, f"SELECT {key} FROM {table} WHERE {key} IN ('{allowed}','{denied}')", 'ben-test') == [
                [allowed]
            ], (settled, table)
        for tid, expected in ((allowed, True), (denied, False)):
            for mid in probes[tid]:
                assert bool(sql(api, f"SELECT id FROM messages WHERE id='{mid}'", 'ben-test')) is expected
        assert sql(api, "SELECT target FROM events WHERE action='participant.probe'", 'ben-test') == [
            ['probe-' + allowed]
        ]
        assert sql(
            api, f"SELECT seq FROM attempt_events WHERE attempt_id='{attempt['id']}' AND seq IN (1,2)", 'ben-test'
        ) == [[1]]


def test_private_relations_tags_and_events_do_not_leak_to_owner(api):
    hidden = task(api, labels=["sensitive-only"])
    public = task(api, private=False, requester="human:ana", owner="human:ana", title="Public parent")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,?,'now')",
            (hidden["id"], public["id"], "parent"),
        )
        c.execute(
            "INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,?,'now')",
            (*sorted((hidden["id"], public["id"])), "related"),
        )
        H.event(c, "human:ana", "task.inspect", hidden["id"], {"title": hidden["title"]})
    for suffix in ("", "/comments", "/links", "/files", "/tree"):
        get(api, "tasks/" + hidden["id"] + suffix, expected=404)
    page = get(api, "tasks/" + public["id"])
    assert not page["children"] and page["task"]["parts"]["total"] == 0
    assert page["task"]["relations"] == {} and hidden["id"] not in json.dumps(page)
    listed = get(api, "tasks")
    assert hidden["id"] not in json.dumps(listed)
    assert "sensitive-only" not in json.dumps(get(api, "tags"))
    assert not sql(api, "SELECT id FROM tags WHERE key='sensitive-only'")
    assert not sql(api, "SELECT detail FROM events WHERE action='task.inspect'")
    assert sql(api, "SELECT from_task FROM task_relations") == []
    assert len(sql(api, "SELECT from_task FROM task_relations", "ben-test")) == 2
    assert any(t[0] == hidden["id"] for t in sql(api, "SELECT id FROM tasks", "ben-test"))


def test_shared_room_message_snapshot_sql_and_inbox_filter_private_refs(api):
    hidden = task(api, requester="human:ben", owner="bot:ops")
    conv, msg = legacy_message(api, hidden["id"])
    for path in (f"conversations/{conv['id']}/messages", f"conversations/{conv['id']}/snapshot", "messages?unread=1"):
        assert "Private legacy comment" not in json.dumps(get(api, path))
    get(api, "messages/" + msg["id"], expected=404)
    assert not sql(api, "SELECT body FROM messages WHERE id='" + msg["id"] + "'")
    assert get(api, "messages/" + msg["id"], "ben-test")["body"] == "Private legacy comment"
    with api.app.state.store.transaction() as c:
        H.say(c, "human:ben", "bot:ops", "Public chat message", conversation_id=conv["id"])
    page = api.get(f"/api/v2/conversations/{conv['id']}/messages", headers=headers()).json()
    assert [m["body"] for m in page["messages"]] == ["Public chat message"]
    assert page["has_more"] is False and page["next_before"] is None
    response = api.get(f"/api/v2/conversations/{conv['id']}/messages?before={msg['id']}", headers=headers())
    assert response.status_code == 422


def test_uploader_file_access_and_cached_comment_are_revoked(api):
    row = task(api, requester="human:ana")
    added = post(api, f"tasks/{row['id']}/files", {"name": "private.md", "text": "Private bytes"}, "ben-test")
    fid = added["file_id"]
    with api.app.state.store.read() as c:
        bid = c.execute("SELECT blob_id FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()[0]
    response = api.get(f"/api/v2/files/{fid}?v=1", headers=headers("ben-test"))
    assert response.content == b"Private bytes" and "no-store" in response.headers["cache-control"]
    key = "private-comment-retry"
    post(api, f"tasks/{row['id']}/comments", {"text": "Private cached comment"}, "ben-test", key=key)
    current = get(api, "tasks/" + row["id"])["task"]
    post(api, "tasks/" + row["id"] + "/owner", {"version": current["version"], "owner": "cara", "why": "Cara has it"})
    for ident in (fid, bid):
        for suffix in ("", "/meta", "/poster", "/thumb", "/versions/1"):
            response = api.get("/api/v2/files/" + ident + suffix, headers=headers("ben-test"))
            assert response.status_code in (403, 404), response.text
    post(api, f"tasks/{row['id']}/comments", {"text": "Private cached comment"}, "ben-test", key=key, expected=404)
    assert not sql(api, "SELECT name FROM blobs WHERE id='" + bid + "'", "ben-test")
    assert api.get(f"/api/v2/files/{fid}", headers=headers("cara-test")).content == b"Private bytes"


def test_private_execution_output_context_and_grants_revoke_after_removing_the_former_assignee(api):
    row = task(api, requester="human:ben", owner="bot:ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    key = "private-claim"
    attempt = claim(api, machine, "ops", key=key)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "private-thread"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {"events": [{"seq": 1, "kind": "message", "payload": {"text": "Private runtime output"}}]},
        machine["token"],
    )
    get(api, f"turns/{attempt['id']}/steps", expected=404)
    get(api, f"turns/{attempt['id']}/steps", "ben-test")
    post(api, "tasks/" + row["id"] + "/owner", {"version": attempt["task"]["version"], "owner": "finance"}, "ben-test")
    get(api, "messages/" + attempt["message"]["id"], attempt["token"])
    post(api, f"tasks/{row['id']}/readers", {"remove": ["ops"]}, "ben-test")
    get(api, "messages/" + attempt["message"]["id"], attempt["token"], expected=404)
    assert api.get(
        f"/api/v2/conversations/{row['conversation_id']}/messages", headers=headers(attempt["token"])
    ).status_code in (403, 404)
    assert api.post(
        "/api/v2/jobs/claim", json={"bot": "ops", "start_places": True}, headers=headers(machine["token"], key)
    ).status_code in (403, 404)
    assert api.post(
        f"/api/v2/attempts/{attempt['id']}/inputs", json={}, headers=headers(machine["token"])
    ).status_code in (403, 409)
    assert not sql(api, "SELECT payload FROM attempt_events WHERE attempt_id='" + attempt["id"] + "'")
    assert "Private runtime output" not in json.dumps(get(api, "bots/ops/execution-review"))


def test_private_execution_writes_company_work_like_any_run_and_its_task_stays_private(api):
    row = task(api, requester="human:ben", owner="bot:ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    attempt = claim(api, machine, "ops")
    public = task(api, private=False, requester="bot:ops", owner="bot:ops", title="Public work")
    post(
        api, "tasks/" + public["id"][:8], {"version": public["version"], "title": "Public work, done"}, attempt["token"]
    )
    made = post(
        api,
        "tasks",
        {"owner": "ops", "title": "Company follow-up", "body": "In my own words", "private": False},
        attempt["token"],
    )
    assert made["private"] is False
    post(api, "updates", {"kind": "daily", "body": "- Shared result"}, attempt["token"])
    # The private task itself is still only its readers'.
    assert not sql(api, "SELECT id FROM tasks WHERE id='" + row["id"] + "'")
    get(api, "tasks/" + row["id"], "cara-test", expected=404)


def test_live_events_stop_when_private_owner_loses_access(api):
    from backend import events

    row = task(api, requester="human:ana")
    store, auth, ben = api.app.state.store, api.app.state.auth, Identity("human:ben", "human", "ben@acme.example")

    def seen(after):
        with store.read() as c:
            sent, cursor, *_ = events.read(
                c,
                auth,
                ben,
                after,
                topics=("tasks", "messages"),
                task_views=lambda rows, *a: rows,
                task_view=lambda r, *a, **k: r,
            )
        return json.dumps([data for *_, data in sent]), cursor

    with store.read() as c:
        start = events.latest(c)
    post(api, "tasks/" + row["id"] + "/comments", {"text": "First packet note"})
    before, cursor = seen(start)
    assert "First packet note" in before and row["id"] in before
    with store.transaction() as c:
        H.task_reassign(c, H.TICO_ACTOR, row["id"], "human:cara", "Moved for the test")
    post(api, "tasks/" + row["id"] + "/comments", {"text": "Second packet note"})
    after, _ = seen(cursor)
    assert "Second packet note" not in after and "Sensitive" not in after
    # A task Ben could open before leaves his lists by its id alone (events._tasks): nothing else of it.
    told = [data for data in json.loads(after) if row["id"] in json.dumps(data)]
    assert all({k for k in data if k not in ("seq", "actor", "at")} == {"id", "kind", "kinds", "gone"} for data in told)


def test_a_task_event_says_what_moved_only_to_who_could_read_it_and_nothing_to_who_never_could(api):
    """`was` (owner, status and pipeline before the batch) goes to a viewer who read the task before and does now; one who
    could never read it gets no row of it at all, not its id."""
    from backend import events
    from backend import task_engine as E

    store, auth = api.app.state.store, api.app.state.auth
    ben, cara = (Identity(f"human:{n}", "human", f"{n}@acme.example") for n in ("ben", "cara"))
    shared = task(api, requester="human:ben", owner="human:cara")
    secret = task(api, requester="human:ana", owner="human:ana", title="Secret packet")

    def sent(who, after):
        with store.read() as c:
            out, *_ = events.read(
                c, auth, who, after, topics=("tasks",), task_views=lambda rows, *a: rows, task_view=lambda r, *a, **k: r
            )
        return [data for *_, data in out]

    with store.read() as c:
        start = events.latest(c)
    with store.transaction() as c:
        H.task_reassign(c, H.TICO_ACTOR, shared["id"], "human:ana", "Moved for the test")
        E.move(c, shared["id"], E.DONE, H.TICO_ACTOR, "Finished")
        H.task_reassign(c, H.TICO_ACTOR, secret["id"], "human:cara", "Moved for the test")
    (mine,) = [data for data in sent(ben, start) if data.get("id") == shared["id"]]
    # the pipeline it was on: a client counting another pipeline's shelves skips it (web/src/live/patch.ts shelfMoved)
    assert mine["was"] == {
        "owner": "human:cara",
        "requester": "human:ben",
        "assignee": shared.get("assignee_id"),
        "status": "open",
        "pipeline": shared["pipeline_id"],
    }
    assert mine["task"]["status"] == E.DONE
    assert secret["id"] not in json.dumps(sent(ben, start))  # never Ben's to read: no row, no id
    # Cara read the shared task before and not now: its id alone, no `was`.
    (hers,) = [data for data in sent(cara, start) if data.get("id") == shared["id"]]
    assert hers.get("gone") is True and "was" not in hers and "task" not in hers
    # Cara now owns the secret task, which she never read before: the task, but no `was` of who had it.
    (now,) = [data for data in sent(cara, start) if data.get("id") == secret["id"]]
    assert "task" in now and "was" not in now


def test_context_search_and_fleet_do_not_disclose_revoked_sources(api):
    row = task(api, requester="human:cara", owner="human:ben")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO linked_docs(id,title,url,kind,description,added_by,created_at,updated_at) "
            "VALUES(?,? ,?,'website',?,'human:ben',?,?)",
            (
                "private-reference",
                "Sensitive packet reference",
                "https://example.test/#/task/" + row["id"],
                "Sensitive packet",
                H.now(),
                H.now(),
            ),
        )
        who = Identity("human:ben", "human", email="ben@acme.example")
        before = views.fleet_snapshot(c, api.app.state.auth, who, lambda row, **k: row)
        assert row["id"] in {t["id"] for t in before["tasks"]}
        H.task_reassign(c, H.TICO_ACTOR, row["id"], "human:ana", "Moved for the test")
        after = views.fleet_snapshot(c, api.app.state.auth, who, lambda row, **k: row)
        assert row["id"] not in {t["id"] for t in after["tasks"]}
    result = get(api, "context/search?q=Sensitive&source=docs", "ben-test")
    assert "private-reference" not in json.dumps(result)


@pytest.mark.parametrize("requester", ["bot:ops"])
def test_verified_legal_requester_is_kept_without_forged_human_grants(api, requester):
    with api.app.state.store.transaction() as c:
        config = H._json(
            c.execute(f"SELECT {BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} WHERE bot='ops'").fetchone()[0], {}
        )
        BS.write(c, 'ops', {**config, 'template': 'general-counsel'})
    source = task(api, requester=requester, owner="bot:ops")
    machine = runner(api)
    with api.app.state.store.read() as c:
        assigned = c.execute("SELECT * FROM assignments WHERE bot='ops'").fetchone()
    if not assigned or assigned["runner_id"] != machine["runner_id"]:
        assign(api, machine, "ops", generation=assigned["generation"] if assigned else 0)
    ready(api, machine, ["ops"])
    attempt = claim(api, machine, "ops")
    followup = post(
        api, "tasks", {"owner": "ops", "title": "Review the agreement", "body": "Review its terms."}, attempt["token"]
    )
    assert followup["private"] and followup["requester_id"] == requester
    assert followup["owner_id"] == "bot:ops"
    get(api, "tasks/" + followup["id"], expected=404)
    get(api, "tasks/" + followup["id"], "ben-test", expected=200 if H.is_human(requester) else 404)
    assert get(api, "tasks/" + source["id"], attempt["token"])["task"]["private"]
    employees = api.get("/api/employees", headers=headers()).json()
    assert next(e for e in employees if e["name"] == "ops")["private_tasks_default"]


def test_actual_bot_membership_intersects_acted_human_in_every_raw_helper(api):
    row = task(api)
    _, msg = legacy_message(api, row["id"])
    machine, _, attempt = setup_attempt(api, "finance")
    acted = Identity(
        "human:ben",
        "human",
        email="ben@acme.example",
        task_actor="bot:finance",
        runner_id=machine["runner_id"],
        attempt_id=attempt["id"],
    )
    with api.app.state.store.transaction() as c:
        api.app.state.store.settings.test_identities["acted-test"] = acted
        assert not task_privacy.task_readable(c, acted, row)
        assert not task_privacy.message_readable(c, task_privacy.actor(acted), msg)
    get(api, "tasks/" + row["id"], "acted-test", expected=404)
    get(api, "messages/" + msg["id"], "acted-test", expected=404)
    assert not sql(api, "SELECT id FROM tasks WHERE id='" + row["id"] + "'", "acted-test")
    assert row["id"] not in json.dumps(get(api, "context/search?q=Sensitive&source=docs", "acted-test"))


def test_deleted_comment_receipt_is_canonical_empty_and_currently_authorized(api):
    row = task(api)
    who = Identity("human:ben", "human", email="ben@acme.example")
    path = f"tasks/{row['id']}/comments"
    original = post(api, path, {"text": "Withdrawn private comment"}, "ben-test", key="withdrawn-comment")
    mid = original["comment"]["id"]
    deleted = post(api, f"{path}/{mid}/delete", {}, "ben-test")
    with api.app.state.store.read() as c:  # what is left is the task's request
        asked = H.task_request(c, row["id"])["id"]
    assert deleted["comment"]["body"] == "" and [m["id"] for m in deleted["comments"]] == [asked]
    retried = post(api, path, {"text": "Withdrawn private comment"}, "ben-test", key="withdrawn-comment")
    assert retried["comment"] == deleted["comment"]
    get(api, "messages/" + mid, "ben-test", expected=404)
    assert not sql(api, f"SELECT body FROM messages WHERE id='{mid}'", "ben-test")
    with api.app.state.store.transaction() as c:
        receipt = H.message(c, mid, include_deleted=True)
        assert task_privacy.require_payload(c, who, receipt) == receipt
        for forged in ({**receipt, "body": "Withdrawn private comment"}, {**receipt, "extra": "Private words"}):
            with pytest.raises(Problem):
                task_privacy.require_payload(c, who, forged)
        H.task_reassign(c, H.TICO_ACTOR, row["id"], "human:ana", "Moved for the test")
        with pytest.raises(Problem):
            task_privacy.require_payload(c, who, receipt)


@pytest.mark.parametrize(
    "sensitive,owner,explicit,expected",
    [
        ("finance", "finance", False, 200),
        ("ops", "ops", False, 403),
    ],
)
def test_delegated_creation_keeps_defaults_and_requires_actual_bot_audience(api, sensitive, owner, explicit, expected):
    machine, _, attempt = setup_attempt(api, "finance")
    acted = Identity(
        "human:ben",
        "human",
        email="ben@acme.example",
        task_actor="bot:finance",
        runner_id=machine["runner_id"],
        attempt_id=attempt["id"],
    )
    api.app.state.store.settings.test_identities["acted-test"] = acted
    with api.app.state.store.transaction() as c:
        if sensitive:
            config = H._json(
                c.execute(
                    f"SELECT {BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} WHERE bot=?", (sensitive,)
                ).fetchone()[0],
                {},
            )
            BS.write(c, sensitive, {**config, 'private_tasks_default': True})
        before = c.execute("SELECT count(*) FROM tasks").fetchone()[0]
        rooms_before = c.execute("SELECT count(*) FROM conversations").fetchone()[0]
    created = post(
        api,
        "tasks",
        {"owner": owner, "title": "Review delegated work", "body": "Review it.", "private": explicit},
        "acted-test",
        expected=expected,
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM tasks").fetchone()[0] == before + (expected == 200)
        if expected != 200:
            assert c.execute("SELECT count(*) FROM conversations").fetchone()[0] == rooms_before
    if expected == 200:
        assert created["private"] and created["requester_id"] == "human:ben" and created["owner_id"] == "bot:finance"
        assert get(api, "tasks/" + created["id"], "acted-test")["task"]["private"]
        # A signed-in person keeps their explicit choice to publish.
        public = post(
            api,
            "tasks",
            {"owner": owner, "title": "Review public work", "body": "Review it.", "private": False},
            "ben-test",
        )
        assert public["private"] is False


@pytest.mark.slow
def test_sql_provenance_work_does_not_scale_with_unrelated_historical_blobs(api):
    hidden = task(api)
    who = Identity("human:ana", "owner", email="ana@acme.example")

    def measure(query):
        statements = []
        started = time.monotonic()
        with api.app.state.store.read() as c:
            conn = SQL.connect(
                api.app.state.store.settings.db_path, c, api.app.state.auth, who, trace=statements.append
            )
            try:
                rows = SQL.run(conn, query, [], 500, 20)["rows"]
            finally:
                conn.close()
        return rows, len(statements), time.monotonic() - started

    def seed_blobs(start, stop):
        with api.app.state.store.transaction() as c:
            c.executemany(
                "INSERT INTO blobs VALUES(?,'human:ana',?,0,'old.txt','text/plain',?)",
                ((f"historical-{n}", f"{n:064x}", H.now()) for n in range(start, stop)),
            )

    before = measure("SELECT id FROM tasks")
    # One row makes the count exercise the same lazy provenance reads as the larger result.
    seed_blobs(0, 1)
    one_blob = measure("SELECT count(*) FROM blobs")
    seed_blobs(1, 54_000)
    after = measure("SELECT id FROM tasks")
    blobs = measure("SELECT count(*) FROM blobs")
    assert before[0] == after[0] == [] and after[1] <= before[1] + 5
    assert one_blob[0] == [[1]] and blobs[0] == [[54_000]] and blobs[1] == one_blob[1]
    with api.app.state.store.transaction() as c:
        c.executemany("INSERT INTO task_assets VALUES(?,?)", ((hidden["id"], f"historical-{n}") for n in range(2000)))
    linked = measure("SELECT count(*) FROM blobs")
    assert linked[0] == [[52_000]] and linked[1] == blobs[1]
    print(
        f"privacy scaling: tasks before {before[1]} source queries/{before[2]:.4f}s, "
        f"54k blobs {after[1]} queries/{after[2]:.4f}s; "
        f"count 1 blob {one_blob[1]} queries/{one_blob[2]:.4f}s, 54k blobs {blobs[1]} queries/{blobs[2]:.4f}s; "
        f"2000 private associations {linked[1]} queries/{linked[2]:.4f}s"
    )


def test_sql_audit_keeps_no_literals_and_provenance_uses_the_result_snapshot(api):
    row = task(api, requester="human:cara", owner="human:ben")
    marker = "PRIVATE-SQL-LITERAL"
    assert sql(api, f"SELECT '{marker}' FROM tasks WHERE id='{row['id']}'", "ben-test") == [[marker]]
    refused = api.post(
        "/api/v2/sql", json={"sql": f"SELECT '{marker}' FROM missing_table"}, headers=headers("ben-test")
    )
    assert refused.status_code in (404, 405), refused.text
    with api.app.state.store.read() as c:
        logs = list(c.execute("SELECT detail FROM events WHERE action='sql.query'"))
        assert all(marker not in r[0] and row["id"] not in r[0] for r in logs)
        conn = SQL.connect(
            api.app.state.store.settings.db_path,
            c,
            api.app.state.auth,
            Identity("human:ben", "human", email="ben@acme.example"),
        )
        try:
            with api.app.state.store.transaction() as write:
                H.task_reassign(write, H.TICO_ACTOR, row["id"], "human:ana", "Moved for the test")
            # An in-flight read has one coherent snapshot; the next request sees revocation.
            assert SQL.run(conn, f"SELECT id FROM tasks WHERE id='{row['id']}'", [], 500, 5)["rows"] == [[row["id"]]]
            with pytest.raises(Problem):
                SQL.run(conn, "SELECT * FROM main.messages", [], 500, 5)
        finally:
            conn.close()
    assert not sql(api, f"SELECT id FROM tasks WHERE id='{row['id']}'", "ben-test")


@pytest.mark.slow
def test_sql_event_privacy_scales_with_matching_attempts_not_their_cross_product(api):
    private = task(api, requester="human:ben", owner="bot:ops")
    machine = runner(api)
    with api.app.state.store.transaction() as c:
        conv = H.open_conversation(c, "human:ana", ["bot:ops"], subject="Public work")
        # The task's job: the request opens its chat quietly, so the job is the owner's notice that follows it.
        private_job = c.execute(
            "SELECT j.id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE m.conversation_id=?",
            (private["conversation_id"],),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,finished_at) "
            "VALUES('synthetic-private',?,'ops',?,1,'synthetic-private','completed',?,?,?)",
            (private_job, machine["runner_id"], H.now(), H.shift(H.now(), minutes=-1), H.now()),
        )
        c.execute(
            "INSERT INTO events VALUES('synthetic-private-event',?,'bot:ops','synthetic.privacy','','{}')",
            (H.shift(H.now(), seconds=-30),),
        )

    def seed(first, last):
        with api.app.state.store.transaction() as c:
            for n in range(first, last):
                started = H.shift("2026-01-01T00:00:00Z", minutes=n * 2)
                finished = H.shift(started, minutes=1)
                mid, jid, aid = (f"synthetic-{kind}-{n}" for kind in ("message", "job", "attempt"))
                c.execute(
                    "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
                    "VALUES(?,?,'human:ana','bot:ops','say','Public request','{}',?)",
                    (mid, conv["id"], started),
                )
                enqueue_stored(c, mid)
                jid = c.execute("SELECT id FROM jobs WHERE message_id=?", (mid,)).fetchone()[0]
                c.execute("UPDATE jobs SET state='completed',attempt_id=? WHERE id=?", (aid, jid))
                c.execute(
                    "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,finished_at) "
                    "VALUES(?,?,'ops',?,1,?,'completed',?,?,?)",
                    (aid, jid, machine["runner_id"], aid, finished, started, finished),
                )
                c.execute(
                    "INSERT INTO events VALUES(?,?,'bot:ops','synthetic.privacy','','{}')",
                    (f"synthetic-event-{n}", started),
                )

    def measure():
        statements = []
        started = time.monotonic()
        with api.app.state.store.read() as c:
            conn = SQL.connect(
                api.app.state.store.settings.db_path,
                c,
                api.app.state.auth,
                Identity("human:ana", "owner", email="ana@acme.example"),
                trace=statements.append,
            )
            try:
                count = SQL.run(conn, "SELECT count(*) FROM events WHERE action='synthetic.privacy'", [], 500, 20)[
                    "rows"
                ][0][0]
            finally:
                conn.close()
        return count, len(statements), time.monotonic() - started

    seed(0, 500)
    before = measure()
    seed(500, 3000)
    after = measure()
    assert before[0] == 500 and after[0] == 3000
    assert after[1] <= before[1] * 6 + 20
    print(
        f"event scaling: 500 attempts/events {before[1]} SQLite statements/{before[2]:.4f}s; "
        f"3000 attempts/events {after[1]} statements/{after[2]:.4f}s"
    )


def test_task_page_reads_a_fixed_number_of_statements_and_hides_private_provenance(api):
    """A task page checks every comment, event and run against the tasks they name. Those checks read together, so a
    long task costs what a short one does, and whatever names a private task stays hidden from who cannot read it."""
    store = api.app.state.store
    with store.transaction() as c:
        hidden = H.task_create(c, "human:cara", "Private plan", "Secret", "human:cara", private=True, lint=False)
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (H.now(),)
        )

    def task_with(size):
        with store.transaction() as c:
            secret = H.task_comment(c, "human:cara", hidden["id"], f"Secret input {size}", wake=False)
            parent = H.task_create(c, "human:ana", f"Release {size}", "Checklist", "bot:ops", lint=False)
            for n in range(size):
                H.task_create(
                    c, "human:ana", f"Step {size}-{n}", "Do it.", "human:ben", parent_id=parent["id"], lint=False
                )
                asked = secret if n == 1 else H.task_comment(c, "human:ana", parent["id"], f"Please do {n}", wake=False)
                aid = f"run-{size}-{n}"
                c.execute(
                    "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
                    ("job-" + aid, asked["id"], H.now(), aid),
                )
                c.execute(
                    "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at) "
                    "VALUES(?,?,'ops','rn',0,?,'completed',?,?)",
                    (aid, "job-" + aid, aid, H.now(), H.now()),
                )
                c.execute("UPDATE attempts SET trigger='task',task_id=?,exit='ok' WHERE id=?", (parent["id"], aid))
                H.task_comment(c, "bot:ops", parent["id"], f"Did {n}", wake=False, extra_refs={"turn_id": aid})
                H.task_comment(
                    c,
                    "human:ana",
                    parent["id"],
                    f"See {n}",
                    wake=False,
                    extra_refs={"see": "task:" + hidden["id"]} if n == 2 else None,
                )
                H._task_event(c, parent["id"], "human:ana", "note", None, hidden["id"] if n == 2 else f"note {n}", "")
        return parent["id"]

    counts = {}
    for size in (3, 30):
        tid = task_with(size)
        (ana, counts[size, "ana"]), (cara, counts[size, "cara"]) = (
            traced_get(api, "tasks/" + tid, "ana-test"),
            traced_get(api, "tasks/" + tid, "cara-test"),
        )
        assert len(ana["children"]) == len(cara["children"]) == size
        # The run that took in Cara's private comment, the comment naming her task and that event are hers alone.
        assert len(cara["runs"]) == size and len(ana["runs"]) == size - 1
        assert len(cara["comments"]) == len(ana["comments"]) + 2 and len(cara["events"]) == len(ana["events"]) + 1
        assert hidden["id"] not in json.dumps(ana)
    assert counts[30, "ana"] <= counts[3, "ana"] + 5 and counts[30, "cara"] <= counts[3, "cara"] + 5


def test_needs_you_reads_a_fixed_number_of_statements_and_hides_private_items(api):
    """Needs you reads its tasks' brief rows and asks for the whole list together, so a long list costs what a short
    one does, and a private task its reader is not a party to stays off the list."""
    store = api.app.state.store
    with store.transaction() as c:
        hidden = H.task_create(c, "human:cara", "Private plan", "Secret", "human:cara", private=True, lint=False)

    def cards(size):
        with store.transaction() as c:
            for n in range(size):
                step = H.task_create(c, "bot:ops", f"Step {size}-{n}", "Do it.", "bot:ops", lint=False)
                shows = X.shown(c)
                H.task_ask(
                    c,
                    "bot:ops",
                    step["id"],
                    "human:ben",
                    f"OK step {n}?",
                    kind="ok",
                    shows=shows,
                    seen_version=step["version"],
                )
                work = H.task_create(c, "human:ana", f"Release {size}-{n}", "Checklist", "human:ana", lint=False)
                H.task_ask(c, "human:ana", work["id"], "human:ben", f"OK the region for {n}?", kind="ok")

    counts, total = {}, 0
    for size in (3, 30):
        cards(size)
        total += 2 * size
        page, counts[size] = traced_get(api, "needs-you", "ben-test")
        assert len(page["items"]) == total
        assert {x["kind"] for x in page["items"]} == {"ask"}
        assert hidden["id"] not in json.dumps(page) and "Private plan" not in json.dumps(page)
    assert counts[30] <= counts[3] + 5


def test_task_list_reads_a_fixed_number_of_statements_and_hides_private_tasks(api):
    """A list reads each row's origin (the person up its chain of parents) and its turn for the whole page together,
    so 300 tasks cost what 30 do. A private task stays off another member's list and stops the chain: a bot's
    sub-task under it names no person to a reader who cannot open it."""
    store = api.app.state.store
    with store.transaction() as c:
        hidden = H.task_create(c, "human:cara", "Private plan", "Secret", "human:cara", private=True, lint=False)
        shared = H.task_create(c, "human:ana", "Release", "Checklist", "bot:ops", lint=False)

    def tasks_for(size):
        with store.transaction() as c:
            for n in range(size):
                H.task_create(
                    c,
                    "human:cara" if n % 2 else "bot:ops",
                    f"Step {size}-{n}",
                    "Do it.",
                    "bot:ops",
                    parent_id=(hidden if n % 2 else shared)["id"],
                    private=bool(n % 2),  # filed private: a private parent alone makes nothing private
                    lint=False,
                )

    path, counts = "tasks?status=open", {}
    for size in (30, 300):
        tasks_for(size)
        for brief in ("&brief=true", ""):
            ben, counts[size, "ben", brief] = traced_get(api, path + brief, "ben-test")
            cara, counts[size, "cara", brief] = traced_get(api, path + brief, "cara-test")
            assert hidden["id"] not in json.dumps(ben) and "Private plan" not in json.dumps(ben)
            assert hidden["id"] in {t["id"] for t in cara["tasks"]}
            under = {
                int(t["title"].split("-")[1]) % 2: t["from_person"]
                for t in ben["tasks"]
                if t["title"].startswith("Step ")
            }
            assert under == {0: "human:ana"}  # the private sub-tasks stay off Ben's list
            assert all(t["turn"] for t in ben["tasks"] if t["title"].startswith("Step "))
    for key in ("ben", "cara"):
        for brief in ("&brief=true", ""):
            assert counts[300, key, brief] <= counts[30, key, brief] + 5, counts


def test_tag_list_reads_a_fixed_number_of_statements_and_hides_tags_only_on_private_tasks(api, monkeypatch):
    """The tag list reads every tag's links and attach events together, so a tag on 100 tasks costs what one on 10
    does, and passes exactly the tags tag_readable passes one by one: a tag only on another's private tasks, still
    named by an attach event after it came off, stays hidden. A tag on a company-visible task needs no links or
    attach events at all: reading them for every tag held tens of MB per list on TIDY."""
    store = api.app.state.store
    loaded = set()

    def tag_attaches(c, tags):
        loaded.update(tags)
        return attaches(c, tags)

    attaches = task_privacy.tag_attaches
    monkeypatch.setattr(task_privacy, "tag_attaches", tag_attaches)

    def attach(size):
        with store.transaction() as c:
            for n in range(size):
                hidden = H.task_create(
                    c, "human:cara", f"Plan {size}-{n}", "Secret", "human:cara", private=True, lint=False
                )
                H._set_task_tags(c, "human:cara", hidden["id"], [f"secret-{size}", "mixed"])
                H._set_task_tags(c, "human:cara", hidden["id"], ["mixed"])  # the attach event stays
                shared = H.task_create(c, "human:ana", f"Step {size}-{n}", "Do it.", "bot:ops", lint=False)
                H._set_task_tags(c, "human:ana", shared["id"], ["mixed", f"open-{size}"])

    counts = {}
    for size in (10, 100):
        attach(size)
        for token, person in (("ben-test", "human:ben"), ("cara-test", "human:cara")):
            loaded.clear()
            listed, counts[size, person] = traced_get(api, "tags", token)
            listing_loaded = set(loaded)
            with store.read() as c:
                one_by_one = [t["id"] for t in H.tags(c) if task_privacy.tag_readable(c, Identity(person, "human"), t)]
            assert [t["id"] for t in listed["tags"]] == one_by_one
            keys = {t["key"] for t in listed["tags"]}
            assert {"mixed", f"open-{size}"} <= keys
            assert (f"secret-{size}" in keys) == (person == "human:cara")
            with store.read() as c:
                by_key = {t["key"]: t["id"] for t in H.tags(c)}
            assert by_key[f"secret-{size}"] in listing_loaded
            public = {by_key["mixed"], by_key[f"open-{size}"]}
            assert not listing_loaded & public, "a tag on a company-visible task loads no links or attach events"
    assert counts[100, "human:ben"] <= counts[10, "human:ben"] + 5, counts
    assert counts[100, "human:cara"] <= counts[10, "human:cara"] + 5, counts


def busy(api):
    """Another bot's write: it moves the provenance clock, so the next request rebuilds what it caches by it."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE provenance_clock SET value=value+1 WHERE id=1")


def running_turn(api):
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    work = post(api, "tasks", {"owner": "ops", "title": "Release", "body": "Ship it."})
    attempt = claim(api, r)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t"}, r["token"])
    with api.app.state.store.read() as c:
        cid = c.execute("SELECT conversation_id FROM tasks WHERE id=?", (work["id"],)).fetchone()[0]
    return r, work, attempt, cid


def queue(c, mid, cid, refs, *, sender="human:ana", in_reply_to=None):
    """A message to bot:ops as stored, with the job it queues."""
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,refs,in_reply_to) "
        "VALUES(?,?,?,'bot:ops','say','More',?,?,?)",
        (mid, cid, sender, H.now(), encode(refs), in_reply_to),
    )
    enqueue_stored(c, mid)


def test_long_run_reads_a_fixed_number_of_statements_and_keeps_private_provenance(api):
    """Each event batch and input poll of a running turn checks the run against every task its inputs name, through
    the messages they reply to and answer. Those are read together, so a run that took in 50 inputs costs what one
    that took in 5 does, and a private task named only by a message an input replies to still fences the run."""
    store = api.app.state.store
    r, work, attempt, cid = running_turn(api)
    aid = attempt["id"]
    hidden = task(api, requester="human:cara", owner="bot:ops")  # Cara's; Ana is no party to it
    with store.transaction() as c:
        queue(c, "plan", cid, {"see": "task:" + hidden["id"]}, sender="human:cara")
        c.execute("UPDATE jobs SET state='completed' WHERE message_id='plan'")  # never an input of this run

    def took(size):
        with store.transaction() as c:
            start = c.execute("SELECT count(*) FROM attempt_inputs WHERE attempt_id=?", (aid,)).fetchone()[0]
            for i in range(start, size):
                ref = H.task_create(c, "human:ana", f"Ref {i}", "x", "human:ben", lint=False)["id"]
                # Chains of five: each input replies to the one before it and answers the two before that.
                queue(
                    c,
                    f"input-{i}",
                    cid,
                    {
                        "task": work["id"],
                        "see": "task:" + ref,
                        "answers": [f"input-{k}" for k in range(max(i - i % 5, i - 2), i)],
                    },
                    in_reply_to=f"input-{i - 1}" if i % 5 else ("plan" if i == 0 else None),
                )
                c.execute("UPDATE jobs SET state='input',attempt_id=? WHERE message_id=?", (aid, f"input-{i}"))
                c.execute(
                    "INSERT INTO attempt_inputs(attempt_id,message_id,acked_at) VALUES(?,?,?)",
                    (aid, f"input-{i}", H.now()),
                )

    counts = {}
    for size in (5, 50):
        took(size)
        busy(api)
        _, events = traced(
            api,
            lambda: post(
                api,
                f"attempts/{aid}/events",
                {"events": [{"seq": len(counts) + 1, "kind": "delta", "payload": {"text": "x"}}]},
                r["token"],
            ),
        )
        busy(api)
        polled, inputs = traced(api, lambda: post(api, f"attempts/{aid}/inputs", {}, r["token"]))
        counts[size] = len(events), len(inputs)
        assert polled["messages"] == []
        busy(api)
        with store.read() as c:
            assert hidden["id"] in task_privacy.attempt_tasks(c, aid)
            assert task_privacy.attempt_readable(c, "human:cara", aid)
            assert not task_privacy.attempt_readable(c, "human:ana", aid)
    assert counts[50][0] <= counts[5][0] + 5 and counts[50][1] <= counts[5][1] + 5, counts


def test_input_poll_passes_over_private_backlog_without_the_write_lock(api, monkeypatch):
    """A running turn polls for inputs a few times a second. A message queued in its room that names another private
    task is never folded into the run (it would make the run private) and waits for its own. The poll that passes over
    such a backlog reads only: no write transaction, and no more statements for 30 of them than for 3. A message the
    run may take still goes through the write transaction and reaches it."""
    store = api.app.state.store
    r, work, attempt, cid = running_turn(api)
    aid = attempt["id"]
    hidden = task(api, requester="human:cara", owner="bot:ops")
    writes, transaction = [], store.transaction

    def counted():
        writes.append(1)
        return transaction()

    monkeypatch.setattr(store, "transaction", counted)
    counts = {}
    for size in (3, 30):
        with transaction() as c:
            for i in range(len(counts) * 3, size):
                queue(c, f"held-{i}", cid, {"see": "task:" + hidden["id"]}, sender="human:cara")
        busy(api)
        writes.clear()
        polled, statements = traced(api, lambda: post(api, f"attempts/{aid}/inputs", {}, r["token"]))
        counts[size] = len(statements)
        assert polled["messages"] == [] and not writes
    assert counts[30] <= counts[3] + 5, counts
    with transaction() as c:
        queue(c, "follow-up", cid, {})
    polled = post(api, f"attempts/{aid}/inputs", {}, r["token"])
    assert [m["id"] for m in polled["messages"]] == ["follow-up"] and writes
    with store.read() as c:
        assert [row[0] for row in c.execute("SELECT message_id FROM attempt_inputs WHERE attempt_id=?", (aid,))] == [
            "follow-up"
        ]
        assert "queued" in {row[0] for row in c.execute("SELECT state FROM jobs WHERE message_id LIKE 'held-%'")}


def test_status_reads_a_fixed_number_of_statements_and_hides_private_queued_work(api):
    """Status lists every queued and running job whose message its reader may read. Each job's room, with the meeting
    it may have come from, is read with the rest, so 100 queued tasks cost what 10 do, and a private task's job stays
    off the list of a member who is no party to it."""
    store = api.app.state.store

    def queue_tasks(size, start):
        with store.transaction() as c:
            for n in range(start, size):
                H.task_create(
                    c,
                    "human:cara" if n % 2 else "human:ana",
                    f"Step {n}",
                    "Do it.",
                    "bot:ops",
                    private=bool(n % 2),
                    lint=False,
                )

    counts, start = {}, 0
    for size in (10, 100):
        queue_tasks(size, start)
        start = size
        busy(api)
        (ana, counts[size]), (cara, _) = (
            traced(api, lambda: api.get("/api/status", headers=headers()).json()),
            traced(api, lambda: api.get("/api/status", headers=headers("cara-test")).json()),
        )
        counts[size] = len(counts[size])
        mine = {item["title"] for item in ana["queued"]}
        assert {f"Step {n}" for n in range(0, size, 2)} <= mine and not {f"Step {n}" for n in range(1, size, 2)} & mine
        assert {f"Step {n}" for n in range(size)} <= {item["title"] for item in cara["queued"]}
    assert counts[100] <= counts[10] + 5, counts


def test_bot_inbox_reads_a_fixed_number_of_statements_and_hides_private_messages(api):
    """A bot that never marks messages read keeps a long unread backlog, checked on every inbox read. The newest are
    read together, so 100 unread cost what 10 do, and a message naming a private task the bot is no party to stays
    out of its inbox."""
    store = api.app.state.store
    r, work, attempt, cid = running_turn(api)
    hidden = task(api, requester="human:cara", owner="human:ben")  # nothing to do with bot:ops

    def unread(size, start):
        with store.transaction() as c:
            for n in range(start, size):
                queue(c, f"note-{n}", cid, {"see": "task:" + hidden["id"]} if n % 2 else {"task": work["id"]})

    counts, start = {}, 0
    for size in (10, 100):
        unread(size, start)
        start = size
        busy(api)
        inbox, statements = traced(api, lambda: get(api, "messages?unread=1", attempt["token"]))
        counts[size] = len(statements)
        shown = {m["id"] for m in inbox["messages"]}
        assert {f"note-{n}" for n in range(0, size, 2)} <= shown and not {
            f"note-{n}" for n in range(1, size, 2)
        } & shown
    assert counts[100] <= counts[10] + 5, counts


def test_person_origin_rows_are_checked_in_one_row_and_match_the_one_row_read(api):
    # Tico Team's Needs you: `SELECT *, (rule) AS visible_here` stepped every card and ancestor again after prime_tasks
    # had read them, each row the GIL given up and taken back (50 ms to 1.4 s on a busy server). The rule is now
    # checked in one row; the primed rows must be what the one-row read gives, for every reader.
    rows = [
        task(api),
        task(api, requester="human:ben", owner="bot:ops"),
        task(api, requester="bot:ops", owner="human:cara"),
        task(api, requester="human:ben", owner="human:ben", title="Guest packet"),
        task(api, private=False, requester="human:ana", owner="bot:ops", title="Company parent"),
        task(api, private=False, requester="bot:ops", owner="bot:ops", title="Bot work"),
    ]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET readers=json_array('human:cara') WHERE id=?", (rows[3]["id"],))
        for done in (rows[1], rows[5]):
            H.task_close(c, H.TICO_ACTOR, done["id"], "Finished for the test")
        c.execute(
            "INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,'parent','now')",
            (rows[1]["id"], rows[4]["id"]),
        )
    ids = [row["id"] for row in rows] + ["no-such-task"]
    store, auth, people = api.app.state.store, api.app.state.auth, api.app.state.store.settings.test_identities
    readers = [
        (people["ana-test"], None),
        (people["ben-test"], None),
        (people["ben-test"], {"ops"}),
        (people["cara-test"], None),
        (Identity("bot:ops", "bot"), None),
    ]
    outcomes = set()
    for who, unreadable in readers:
        for read_first in (True, False):  # Needs you reads its chain first; a task list's ancestors are not read
            with store.read_transaction() as c:
                seen = []
                c.set_trace_callback(seen.append)  # set first: setting it empties the snapshot's cache
                visible = auth.task_sql(c, who, unreadable=unreadable)
                if read_first:
                    H.prime_tasks(c, ids)
                before = len(seen)
                readable = views._prime_person_origins(c, visible, ids)
                statements = seen[before:]
                one = views._VISIBLE_TASK_SQL % visible
                for tid in ids:
                    primed, row = read_cache.one(c, one, (tid,)), c.execute(one, (tid,)).fetchone()
                    assert (primed is None) == (row is None), (who.actor, tid)
                    assert row is None or list(dict(primed).items()) == list(dict(row).items())
                assert readable == {tid for tid in ids if c.execute(one, (tid,)).fetchone()}
                if read_first:
                    assert statements and all(len(c.execute(sql).fetchall()) <= 1 for sql in statements), statements
                c.set_trace_callback(None)
            outcomes.add(frozenset(readable))
    assert len(outcomes) >= 3  # the readers see different tasks: the rule is exercised, not trivial


def test_a_task_number_search_finds_a_private_finished_task_only_for_who_may_read_it(api):
    """The Tasks search reads a typed number with GET /api/v2/tasks?number=N, across every view, status and snooze
    (spec "Task search finds a task by its number"): a private closed task comes back to its party and to nobody
    else, so the search never says such a task exists."""
    store = api.app.state.store
    with store.transaction() as c:
        hidden = H.task_create(c, "human:cara", "Private plan", "Secret", "human:cara", private=True, lint=False)
        c.execute("UPDATE tasks SET number=? WHERE id=?", (98765, hidden["id"]))
        H.task_close(c, "human:cara", hidden["id"], note="Done with it")
    for brief in ("&brief=1", ""):
        cara = get(api, "tasks?number=98765" + brief, "cara-test")
        assert [t["id"] for t in cara["tasks"]] == [hidden["id"]]
        ben = get(api, "tasks?number=98765" + brief, "ben-test")
        assert ben["tasks"] == [] and "Private plan" not in json.dumps(ben)


def test_messages_primed_once_a_snapshot_are_not_walked_again_until_a_write(api, monkeypatch):
    """Two readers' checks of the same stored messages (a status page's job list, then each reader's counts) prime
    their provenance once a snapshot: the second prime reads and walks nothing, and a write in the snapshot makes the
    next prime read it again. What each reader is shown is unchanged."""
    store = api.app.state.store
    with store.transaction() as c:
        hidden = H.task_create(c, "human:cara", "Private plan", "Secret", "human:cara", private=True, lint=False)
        plan = H.task_create(c, "human:ana", "Release", "Checklist", "bot:ops", lint=False)
        secret = H.task_comment(c, "human:cara", hidden["id"], "Secret input", wake=False)
        first = H.task_comment(c, "human:ana", plan["id"], "Please do it", wake=False)
        reply = H.task_comment(
            c, "bot:ops", plan["id"], "Did it", wake=False, extra_refs={"see": "task:" + hidden["id"]}
        )
    ids = [secret["id"], first["id"], reply["id"]]
    walks, read, real, fetch = [], [], H.prime_message_rows, H.prime_messages
    monkeypatch.setattr(H, "prime_message_rows", lambda c, rows: walks.append(1) or real(c, rows))
    monkeypatch.setattr(H, "prime_messages", lambda c, wanted: read.append(1) or fetch(c, wanted))
    ana, cara = (task_privacy.actor(store.settings.test_identities[t]) for t in ("ana-test", "cara-test"))
    with store.read_transaction() as c:  # no trace in it: setting one starts the snapshot's reads again
        rows = [dict(row) for row in c.execute("SELECT * FROM messages WHERE id IN (?,?,?)", ids)]
        shown = {m["id"] for m in task_privacy.readable_messages(c, ana, rows)}
        assert (len(walks), len(read)) == (1, 2)  # the messages, then their provenance
        task_privacy.prime_messages(c, rows)
        hers = {m["id"] for m in task_privacy.readable_messages(c, cara, rows)}
        assert (len(walks), len(read)) == (1, 3)  # her check reads the stored rows by id, and primes nothing again
        c.execute("CREATE TEMP TABLE written(x)")  # any write drops what the snapshot read
        task_privacy.prime_messages(c, rows)
        assert len(walks) == 2
    assert shown == {first["id"]} and hers == set(ids)


def test_a_snapshot_answers_a_rule_that_reads_the_assignee_and_the_live_meeting(api):
    """An Owner's or Admin's chain read (visibility/readable.py task_chain_sql) checks the task's assignee and the live
    meeting it came from: the stand-in row `_could_read` judges a snapshot with carries both, not just six columns."""
    from backend import task_reads

    shared = task(api, requester="human:ben", owner="human:cara")
    ref = json.dumps(["human:cara", "human:ben", 1, None, None, "open", "human:ben"])
    rule = "(tasks.live_meeting_id IS NULL AND assignee_id='human:ben')"
    with api.app.state.store.read() as c:
        assert task_reads._could_read(c, rule, shared["id"], ref)
        assert not task_reads._could_read(c, rule.replace("human:ben", "human:ana"), shared["id"], ref)


def test_a_snapshot_of_a_meetings_task_stays_unreadable_once_the_task_is_deleted(api):
    """The live meeting a task came from is read from its row, else from its copy in the trash, so a deleted meeting's
    task stays out of a rule that keeps meeting tasks from it."""
    from backend import task_reads
    from backend.task_delete import delete_tasks

    t = task(api, requester="human:ben", owner="human:cara")
    ref = json.dumps(["human:cara", "human:ben", 1, None, None, "open", None])
    rule = "(tasks.live_meeting_id IS NULL)"
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE tasks SET live_meeting_id='lm-1' WHERE id=?", (t["id"],))
    with store.read() as c:
        assert not task_reads._could_read(c, rule, t["id"], ref)
    with store.transaction() as c:
        delete_tasks(c, [t["id"]], apply=True, actor="human:ana", keep_work=True)
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM tasks WHERE id=?", (t["id"],)).fetchone()[0] == 0
        assert not task_reads._could_read(c, rule, t["id"], ref)  # the trash copy still names the meeting
        assert task_reads._could_read(c, "(tasks.owner_id='human:cara')", t["id"], ref)  # a rule that never asks


def test_read_index_blob_hides_orphaned_and_versioned_trashed_blobs_and_letters(api):
    """ReadIndex.blob mirrors task_privacy.blob_readable for trashed task files (including versioned rows) and letters."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO blobs(id, owner, digest, size, name, content_type, created_at) VALUES "
            "('blob-trashed', 'human:ana', 'deadbeef', 10, 'note.txt', 'text/plain', '2026-01-01T00:00:00Z'),"
            "('blob-deleted-task-only', 'human:ana', 'feedface', 10, 'only.txt', 'text/plain', '2026-01-01T00:00:00Z'),"
            "('blob-letter', 'human:ana', 'cafebabe', 12, 'scan.pdf', 'application/pdf', '2026-01-01T00:00:00Z')"
        )
        c.execute("INSERT INTO task_trash_assets(task_id, blob_id) VALUES ('task-gone', 'blob-trashed')")
        # Even when a bot_file_versions row still references the deleted task (with or without task_trash_assets),
        # ReadIndex.blob must refuse the missing task just like task_privacy.blob_readable.
        c.execute(
            "INSERT INTO bot_files(id, bot_id, scope, identity, title, kind, locator, current_version, task_id, first_activity_at, last_activity_at) VALUES "
            "('bf-gone', 'ops', 'task:task-gone', 'note.txt', 'note.txt', 'file', 'note.txt', 1, 'task-gone', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),"
            "('bf-gone-2', 'ops', 'task:task-gone-2', 'only.txt', 'only.txt', 'file', 'only.txt', 1, 'task-gone-2', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id, version, blob_id, digest, size, name, mime, actor, created_at) VALUES "
            "('bf-gone', 1, 'blob-trashed', 'deadbeef', 10, 'note.txt', 'text/plain', 'human:ana', '2026-01-01T00:00:00Z'),"
            "('bf-gone-2', 1, 'blob-deleted-task-only', 'feedface', 10, 'only.txt', 'text/plain', 'human:ana', '2026-01-01T00:00:00Z')"
        )
        # Private letter linked to a private task owned by ana: ana can read via SQL, ben/cara cannot, and no TypeError.
        c.execute(
            "INSERT INTO tasks(id, title, status, owner_id, requester_id, private, created_at, updated_at) "
            "VALUES ('task-priv-ltr', 'Private letter task', 'open', 'human:ana', 'human:ana', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        outbox = c.execute("SELECT id FROM letter_outboxes LIMIT 1").fetchone()
        if not outbox:
            c.execute(
                "INSERT INTO letter_outboxes(id, kind, name, created_at, updated_at) "
                "VALUES ('ob-1', 'company', 'Company', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
            outbox_id = "ob-1"
        else:
            outbox_id = outbox[0]
        c.execute(
            "INSERT INTO letters(id, outbox_id, requested_by, task_id, recipient, recipient_hash, return_address, "
            "mail_class, color, duplex, source_blob_id, created_at, updated_at) "
            "VALUES ('ltr-1', ?, 'human:ana', 'task-priv-ltr', '{}', 'h1', '{}', 'first_class', 0, 0, "
            "'blob-letter', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (outbox_id,),
        )
    with api.app.state.store.read() as c:
        cara = Identity("human:cara", "human")
        ana = Identity("human:ana", "owner")
        idx_cara = privacy_index.ReadIndex(c, cara)
        idx_ana = privacy_index.ReadIndex(c, ana)
        assert idx_cara.blob("blob-trashed") is False
        assert idx_ana.blob("blob-deleted-task-only") is False
        assert task_privacy.blob_readable(c, "human:ana", "blob-deleted-task-only") is False
        assert task_privacy.blob_readable(c, "human:cara", "blob-trashed") is False
        assert idx_cara.blob("blob-letter") is False
        assert idx_ana.blob("blob-letter") is True
    from backend.tests.helpers.sql import query as sql_query

    # Also verify guarded SQL views return blob-letter for ana, hide it from ben, and hide blob-deleted-task-only from uploader ana.
    assert sql_query(api, "SELECT id FROM blobs WHERE id='blob-deleted-task-only'", token="ana-test")["rows"] == []
    assert sql_query(api, "SELECT id FROM blobs WHERE id='blob-letter'", token="ana-test")["rows"] == [["blob-letter"]]
    assert sql_query(api, "SELECT id FROM blobs WHERE id='blob-letter'", token="ben-test")["rows"] == []


def test_task_privacy_page_enforces_legacy_gate(api):
    """task_privacy.page() filters migrated legacy_audience='shared:<bot>' messages just like message_readable()."""
    rev = get(api, "bots/ops/access")["revision"]
    put(
        api,
        "bots/ops/access",
        {
            "see": {"everyone": True},
            "read": {"people": ["ana"]},
            "write": {"everyone": True},
            "revision": rev,
        },
    )
    with api.app.state.store.transaction() as c:
        cid = "conv-legacy-home"
        c.execute(
            "INSERT INTO conversations(id, kind, audience, owner_id, created_at, updated_at) "
            "VALUES (?, 'chat', 'home', 'bot:ops', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (cid,),
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, body, seq, legacy_audience, created_at) "
            "VALUES ('msg-legacy-1', ?, 'bot:ops', 'old shared note', 1, 'shared:ops', '2026-01-01T00:00:00Z')",
            (cid,),
        )
    with api.app.state.store.read() as c:
        who = Identity("human:cara", "human")
        rows = task_privacy.page(c, who, "conv-legacy-home", auth=api.app.state.auth)["messages"]
        assert [m["id"] for m in rows] == []


def test_threads_message_sql_quotes_inner_conversations_and_bot_readable_sql_handles_own_ask(api):
    """threads.message_sql uses inner() table names and readable_sql matches bot own-ask parity."""
    with api.app.state.store.read() as c:
        who = Identity("human:ana", "owner")
        v = threads.viewer(api.app.state.auth, who)
        sql_out = threads.message_sql(c, v, "", inner=lambda name: f"__inner_{name}")
        assert "FROM conversations " not in sql_out

        bot_who = Identity("bot:ops", "bot", runner_id="r1", attempt_id="a1")
        bv = threads.viewer(api.app.state.auth, bot_who)
        bot_sql = threads.readable_sql(c, bv, "", inner=lambda name: f"__inner_{name}", tasks="SELECT id FROM tasks")
        assert "kind='ask'" in bot_sql
        assert "r.audience='personal'" in bot_sql


def test_trashed_visible_handles_real_task_delete_snapshot_and_unreadable_bot(api):
    """SSE _trashed_visible reads task_delete's nested rows.tasks[0] snapshot (including assignee_id) and bot read rules."""
    rev = get(api, "bots/ops/access")["revision"]
    put(
        api,
        "bots/ops/access",
        {
            "see": {"everyone": True},
            "read": {"people": ["ana"]},
            "write": {"everyone": True},
            "revision": rev,
        },
    )
    with api.app.state.store.transaction() as c:
        # Match task_delete.py:382 exact shape: {"rows": {"tasks": [...]}, "pointers": {...}}.
        snap_unreadable = {
            "rows": {"tasks": [{"id": "t-del-1", "owner_id": "bot:ops", "requester_id": "human:ana", "private": 0}]},
            "pointers": {},
        }
        snap_assigned = {
            "rows": {
                "tasks": [
                    {
                        "id": "t-del-2",
                        "owner_id": "human:ana",
                        "requester_id": "human:ana",
                        "assignee_id": "human:cara",
                        "private": 1,
                    }
                ]
            },
            "pointers": {},
        }
        c.execute(
            "INSERT INTO task_trash(task_id, title, requester, owner, status, private, deleted_at, deleted_by, rows) VALUES "
            "('t-del-1', 'Ops task', 'human:ana', 'bot:ops', 'open', 0, '2026-01-01T00:00:00Z', 'human:ana', ?),"
            "('t-del-2', 'Assigned private', 'human:ana', 'human:ana', 'open', 1, '2026-01-01T00:00:00Z', 'human:ana', ?)",
            (json.dumps(snap_unreadable), json.dumps(snap_assigned)),
        )
    with api.app.state.store.read() as c:
        cara = Identity("human:cara", "human")
        ana = Identity("human:ana", "owner")
        ben = Identity("human:ben", "human")
        assert events._trashed_visible(c, api.app.state.auth, cara, "t-del-1") is False
        assert events._trashed_visible(c, api.app.state.auth, ana, "t-del-1") is True
        # Cara was the human assignee on t-del-2 (only present inside nested rows.tasks[0]), so she gets gone=True while ben does not.
        assert events._trashed_visible(c, api.app.state.auth, cara, "t-del-2") is True
        assert events._trashed_visible(c, api.app.state.auth, ben, "t-del-2") is False
