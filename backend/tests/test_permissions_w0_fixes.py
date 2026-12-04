"""Focused regression proofs for Permissions Simplification Wave 0 bug & parity fixes."""

import json

from backend import auth as hub_auth
from backend import credentials, events, privacy_index, task_privacy, threads, views_needs
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import get, headers, post, put
from backend.tests.helpers.credential_sharing import jira, local
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401  (fixture)


def test_co_owner_parent_id_credential_delegation_is_effective(api):
    """Under Wave 3a (`parent_id` sunset), a co-owner in bot_config.bot_owners cannot delegate someone else's credential
    (403), but CAN directly grant a company credential they added, and all three read paths recognize it."""
    local(api)
    other = jira(api)
    # Base fixture: ana (owner, token ana-test), cara (member, token cara-test).
    post(api, f"credentials/{other['id']}/grants", {"subject": "human:cara"})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ana', bot_owners=? WHERE bot='ops'", (json.dumps(["cara"]),))
    refused = api.post(
        f"/api/v2/credentials/{other['id']}/grants",
        json={"subject": "bot:ops"},
        headers=headers("cara-test"),
    )
    assert refused.status_code == 403
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='finance'")
    cred = post(
        api,
        "credential-set",
        {"name": "Cara Jira", "env": "CARA_JIRA", "for_bot": "finance", "value": "s3cr3t-cara-jira-token"},
        "cara-test",
    )
    resp = api.post(
        f"/api/v2/credentials/{cred['id']}/grants",
        json={"subject": "bot:ops"},
        headers=headers("cara-test"),
    )
    assert resp.status_code == 200, resp.text
    with api.app.state.store.read() as c:
        assert credentials.effective_grant(c, cred["id"], "bot:ops") is not None
        assert cred["id"] in credentials.explicitly_granted(c, "bot:ops")
    with api.app.state.store.read() as c:
        credentials.prime_granted(c, ["bot:ops"])
        assert cred["id"] in credentials.explicitly_granted(c, "bot:ops")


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
        cara = hub_auth.Identity("human:cara", "human")
        ana = hub_auth.Identity("human:ana", "owner")
        idx_cara = privacy_index.ReadIndex(c, cara)
        idx_ana = privacy_index.ReadIndex(c, ana)
        assert idx_cara.blob("blob-trashed") is False
        assert idx_ana.blob("blob-deleted-task-only") is False
        assert task_privacy.blob_readable(c, "human:ana", "blob-deleted-task-only") is False
        assert task_privacy.blob_readable(c, "human:cara", "blob-trashed") is False
        assert idx_cara.blob("blob-letter") is False
        assert idx_ana.blob("blob-letter") is True
    # Also verify SQL API returns blob-letter for ana, hides it from ben, and hides blob-deleted-task-only from uploader ana.
    r_del = api.post(
        "/api/v2/sql",
        json={"sql": "SELECT id FROM blobs WHERE id='blob-deleted-task-only'"},
        headers=headers("ana-test"),
    )
    assert r_del.status_code == 200 and r_del.json()["rows"] == []
    r_ana = api.post(
        "/api/v2/sql", json={"sql": "SELECT id FROM blobs WHERE id='blob-letter'"}, headers=headers("ana-test")
    )
    assert r_ana.status_code == 200 and r_ana.json()["rows"] == [["blob-letter"]]
    r_ben = api.post(
        "/api/v2/sql", json={"sql": "SELECT id FROM blobs WHERE id='blob-letter'"}, headers=headers("ben-test")
    )
    assert r_ben.status_code == 200 and r_ben.json()["rows"] == []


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
        who = hub_auth.Identity("human:cara", "human")
        rows = task_privacy.page(c, who, "conv-legacy-home", auth=api.app.state.auth)["messages"]
        assert [m["id"] for m in rows] == []


def test_threads_message_sql_quotes_inner_conversations_and_bot_readable_sql_handles_own_ask(api):
    """threads.message_sql uses inner() table names and readable_sql matches bot own-ask parity."""
    with api.app.state.store.read() as c:
        who = hub_auth.Identity("human:ana", "owner")
        v = threads.viewer(api.app.state.auth, who)
        sql_out = threads.message_sql(c, v, "", inner=lambda name: f"__inner_{name}")
        assert "FROM conversations " not in sql_out

        bot_who = hub_auth.Identity("bot:ops", "bot", runner_id="r1", attempt_id="a1")
        bv = threads.viewer(api.app.state.auth, bot_who)
        bot_sql = threads.readable_sql(c, bv, "", inner=lambda name: f"__inner_{name}", tasks="SELECT id FROM tasks")
        assert "kind='ask'" in bot_sql
        assert "r.audience='personal'" in bot_sql


def test_needs_still_shown_rejects_deleted_or_taken_back_question_mark(api):
    """Held Needs-you cache pages reject deleted messages AND cleared/withdrawn question_marks."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO conversations(id, kind, audience, created_at, updated_at) "
            "VALUES ('conv-q', 'chat', 'company', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO messages(id, conversation_id, sender_id, body, seq, created_at) "
            "VALUES ('msg-q-live', 'conv-q', 'bot:ops', 'Still readable message', 1, '2026-01-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO question_marks(id, message_id, conversation_id, room_id, bot_id, person_id, line, created_at, cleared_at, cleared_reason) "
            "VALUES ('qm-cleared', 'msg-q-live', 'conv-q', 'conv-q', 'bot:ops', 'human:ana', 'Line', '2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', 'taken_back')"
        )
    with api.app.state.store.read() as c:
        who = hub_auth.Identity("human:ana", "owner")
        missing_msg = {
            "kind": "question",
            "id": "q-1",
            "message_id": "msg-does-not-exist",
            "conversation_id": "conv-q",
            "detail": "Secret question body",
            "choices": ["Yes", "No"],
        }
        assert views_needs.needs_still_shown(c, api.app.state.auth, who, [missing_msg]) is False
        taken_back = {
            "kind": "question",
            "id": "q-2",
            "mark_id": "qm-cleared",
            "message_id": "msg-q-live",
            "conversation_id": "conv-q",
        }
        assert views_needs.needs_still_shown(c, api.app.state.auth, who, [taken_back]) is False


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
        cara = hub_auth.Identity("human:cara", "human")
        ana = hub_auth.Identity("human:ana", "owner")
        ben = hub_auth.Identity("human:ben", "human")
        assert events._trashed_visible(c, api.app.state.auth, cara, "t-del-1") is False
        assert events._trashed_visible(c, api.app.state.auth, ana, "t-del-1") is True
        # Cara was the human assignee on t-del-2 (only present inside nested rows.tasks[0]), so she gets gone=True while ben does not.
        assert events._trashed_visible(c, api.app.state.auth, cara, "t-del-2") is True
        assert events._trashed_visible(c, api.app.state.auth, ben, "t-del-2") is False


def test_agent_ops_requires_confirm_for_bot_access_owners_archive_and_delegated_unconfirmed_covers_tools_owner(
    api, agent_ops
):
    """Agent Ops REST writes match settings_entries.py confirm gates, and delegated_unconfirmed covers tools-owner."""
    assert hub_auth.delegated_unconfirmed(hub_auth.Identity("human:ana", "owner", via="tools-owner")) is True
    assert (
        hub_auth.delegated_unconfirmed(hub_auth.Identity("human:ana", "owner", via="tools-owner", confirmed=True))
        is False
    )

    ana = turn(api, agent_ops, person="ana-test", text="Change ops access, owners, and archive it")
    rev = get(api, "bots/ops/access")["revision"]
    for method, path, body in (
        (
            "PUT",
            "bots/ops/access",
            {"see": {"everyone": True}, "read": {"people": ["ana"]}, "write": {"everyone": True}, "revision": rev},
        ),
        ("POST", "bots/ops/co-owners", {"add": ["ana"]}),
        ("POST", "bots/ops/archive", {"expected_revision": rev}),
    ):
        res = act(api, ana, method, path, body)
        assert res.status_code == 200 and res.json().get("needs_confirm"), (method, path, res.text)
