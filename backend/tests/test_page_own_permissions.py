"""Wave 1b: Pages own their own permissions, pre-migration Same as <container> + Convert,
maintainer-only 1-click Share with participants, Request access, and container-bound raw attachments."""

import json
import sqlite3

import pytest

from backend import blobs as blobs_mod
from backend import files
from backend import media, page_access, pages as pages_mod, sql as S
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, restrict, runner  # noqa: F401
from backend.tests.helpers.company import bot
from backend.tests.helpers.files import turn
from backend.tests.helpers.groups import send
from backend.tests.helpers.page_audience import edit, promoted
from backend.tests.helpers.pages import HTML, page, read


def sql(api, query, token):
    from backend.tests.helpers.sql import query as sql_query

    return sql_query(api, query, token)["rows"]


# --------------------------------------------------------------------------- 1. Pre-migration inherit + Convert


def test_pre_migration_page_exposes_inherit_mode_container_and_one_click_convert(api):
    legal = send(api, "POST", "groups", {"name": "Legal", "add": {"people": ["cara"]}})["id"]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"teams": [legal], "people": ["ben"]}, write={"everyone": True})
    fid, _ = promoted(api)
    # Simulate a pre-migration page (`own_permissions=0, audience IS NULL`).
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET audience=NULL, own_permissions=0 WHERE file_id=?", (fid,))

    shown = read(api, fid, "ben-test").json()
    assert shown["page"]["audience_mode"] == "inherit"
    assert shown["page"]["audience"] is None
    assert shown["page"]["restricted"] is False
    assert shown["page"]["audience_container"]["kind"] == "bot"
    assert shown["page"]["audience_container"]["id"] == "ops"
    assert shown["can_convert"] is True
    assert shown["can_share"] is True

    # Live inherited check: Cara reads via Legal group, and leaving Legal revokes immediately.
    cara_view = read(api, fid, "cara-test")
    assert cara_view.status_code == 200
    assert cara_view.json()["page"]["audience_mode"] == "inherit"
    assert cara_view.json()["can_convert"] is False
    send(api, "PATCH", "groups/" + legal, {"remove": {"people": ["cara"]}})
    assert read(api, fid, "cara-test").status_code == 404
    send(api, "PATCH", "groups/" + legal, {"add": {"people": ["cara"]}})
    assert read(api, fid, "cara-test").status_code == 200

    # Non-maintainer cannot convert.
    r = api.post(f"/api/v2/pages/{fid}/convert", headers=headers("cara-test"))
    assert r.status_code == 403, r.text

    # Maintainer one-click Convert snapshots bot's Read audience into explicit Listed.
    converted = api.post(f"/api/v2/pages/{fid}/convert", headers=headers("ben-test"))
    assert converted.status_code == 200, converted.text
    body = converted.json()
    assert body["converted"] is True
    assert body["can_convert"] is False
    assert body["page"]["audience_mode"] == "listed"
    assert body["page"]["restricted"] is True
    assert body["page"]["audience"]["teams"] == [legal]
    assert body["page"]["audience"]["people"] == ["ben"]
    assert "audience_container" not in body["page"]
    assert read(api, fid, "cara-test").status_code == 200

    # Repeat Convert is idempotent.
    again = api.post(f"/api/v2/pages/{fid}/convert", headers=headers("ben-test"))
    assert again.status_code == 200 and again.json()["converted"] is False


def test_convert_open_container_snapshots_to_explicit_everyone_and_duplicate_snapshots_inherit(api):
    fid, _ = promoted(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET audience=NULL, own_permissions=0 WHERE file_id=?", (fid,))

    # Duplicating a pre-migration inherited page gives the new copy explicit Everyone permissions.
    dup = api.post(f"/api/v2/pages/{fid}/duplicate", json={"title": "Copy"}, headers=headers("ben-test"))
    assert dup.status_code == 200, dup.text
    assert dup.json()["page"]["audience_mode"] == "everyone"
    assert dup.json()["page"]["audience"]["everyone"] is True

    # Converting the original open page snapshots to explicit Everyone.
    converted = api.post(f"/api/v2/pages/{fid}/convert", headers=headers("ben-test"))
    assert converted.status_code == 200, converted.text
    assert converted.json()["converted"] is True
    assert converted.json()["page"]["audience_mode"] == "everyone"
    assert converted.json()["page"]["restricted"] is False
    assert read(api, fid, "cara-test").status_code == 200


# --------------------------------------------------------------------------- 2. New pages own permissions


def test_new_pages_default_to_everyone_in_open_space_and_snapshot_private_containers(api):
    _, attempt = turn(api)  # ben's private DM with ops

    # (a) Open task -> Everyone
    open_tid = post(api, "tasks", {"owner": "ops", "title": "Open work", "body": "Plan", "private": False})["id"]
    open_page = page(api, attempt, name="open.html", task=open_tid, title="Open doc").json()["page"]
    assert open_page["audience_mode"] == "everyone"
    assert open_page["audience"] == {"everyone": True, "people": [], "teams": [], "bots": []}
    assert open_page["restricted"] is False
    assert read(api, open_page["file_id"], "cara-test").status_code == 200

    # (b) Private task -> Listed snapshot of task parties + readers (including groups)
    eng = send(api, "POST", "groups", {"name": "Engineering", "add": {"people": ["ben"]}})["id"]
    priv_tid = post(
        api, "tasks", {"owner": "ops", "title": "Private work", "body": "Secret", "private": True}, token="ben-test"
    )["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps(["group:" + eng]), priv_tid))
    priv_page = page(api, attempt, name="priv.html", task=priv_tid, title="Private doc").json()["page"]
    assert priv_page["audience_mode"] == "listed"
    assert priv_page["restricted"] is True
    assert "ben" in priv_page["audience"]["people"]
    assert "ops" in priv_page["audience"]["bots"]
    assert eng in priv_page["audience"]["teams"]
    assert read(api, priv_page["file_id"], "ben-test").status_code == 200
    assert read(api, priv_page["file_id"], "cara-test").status_code == 404

    # (c) Private DM -> Listed snapshot of DM participants
    dm_page = page(api, attempt, name="dm.html", title="DM doc").json()["page"]
    assert dm_page["audience_mode"] == "listed"
    assert dm_page["audience"]["people"] == ["ben"]
    assert dm_page["audience"]["bots"] == ["ops"]
    assert read(api, dm_page["file_id"], "ben-test").status_code == 200
    assert read(api, dm_page["file_id"], "cara-test").status_code == 404

    # (d) Bot cannot widen a private-task page to Everyone or outside its container
    widen = api.patch(
        f"/api/v2/pages/{priv_page['file_id']}",
        json={"audience": {"everyone": True}},
        headers=headers(attempt["token"]),
    )
    assert widen.status_code == 403, widen.text
    widen_publish = api.post(
        "/api/v2/pages",
        json={"name": "priv.html", "task": priv_tid, "text": HTML.decode(), "audience": {"people": ["cara"]}},
        headers=headers(attempt["token"]),
    )
    assert widen_publish.status_code == 403, widen_publish.text


def test_new_page_in_private_thread_and_private_live_meeting_snapshots_readers(api):
    # Private thread with Ben and ops
    with api.app.state.store.transaction() as c:
        cid = "conv-priv-thread"
        now = H.now()
        c.execute(
            "INSERT INTO conversations(id,kind,subject,scope,owner_id,participants,audience,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                cid,
                "thread",
                "Secret thread",
                "thread",
                "human:ben",
                json.dumps(["human:ben", "bot:ops"]),
                "members",
                now,
                now,
            ),
        )
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (H.new_id(), cid, "human:ben", "owner", "human:ben", now, now),
        )
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (H.new_id(), cid, "bot:ops", "member", "human:ben", now, now),
        )
        snap = page_access.container_audience(
            c, {"scope": "conversation:" + cid, "task_id": None, "conversation_id": cid, "bot_id": "ops"}
        )
        assert snap == {"everyone": False, "people": ["ben"], "teams": [], "bots": ["ops"]}
        info = page_access.container_info(
            c, {"scope": "conversation:" + cid, "task_id": None, "conversation_id": cid, "bot_id": "ops"}
        )
        assert info == {"kind": "conversation", "id": cid, "label": "Secret thread"}

        # Private live meeting
        mid = "lm-priv-1"
        c.execute(
            "INSERT INTO live_meetings(id,title,owner_actor,visibility,state,window_ms,started_at,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (mid, "Exec sync", "human:ben", "private", "live", 30000, now, now, now),
        )
        c.execute(
            "INSERT INTO live_meeting_access(meeting_id,actor,added_by,added_at) VALUES(?,?,?,?)",
            (mid, "human:ana", "human:ben", now),
        )
        c.execute(
            "INSERT INTO live_meeting_bots(meeting_id,bot,joined_by,joined_at) VALUES(?,?,?,?)",
            (mid, "ops", "human:ben", now),
        )
        live_snap = page_access._live_meeting_audience(c, mid)
        assert live_snap == {"everyone": False, "people": ["ana", "ben"], "teams": [], "bots": ["ops"]}


# --------------------------------------------------------------------------- 3. 1-click Share + Request access


def test_linking_private_page_never_widens_and_maintainer_one_click_share_adds_participants(api):
    _, attempt = turn(api)
    priv_tid = post(
        api, "tasks", {"owner": "ops", "title": "Origin private", "body": "Origin", "private": True}, token="ben-test"
    )["id"]
    fid = page(api, attempt, name="redlines.html", task=priv_tid, title="Q4 contract redlines").json()["page"][
        "file_id"
    ]
    assert read(api, fid, "cara-test").status_code == 404

    # Shared task with Cara as requester & Ben as commenter
    shared_tid = post(
        api,
        "tasks",
        {"owner": "ops", "title": "Close Acme renewal", "body": "Work", "private": False},
        token="cara-test",
    )["id"]

    # Linking private page to shared task NEVER auto-widens; returns share_offer for maintainer.
    linked = post(api, f"pages/{fid}/links", {"target": "task:" + shared_tid, "role": "related"}, token="ben-test")
    assert read(api, fid, "cara-test").status_code == 404
    assert linked["share_offer"]["target"] == "task:" + shared_tid
    assert linked["share_offer"]["missing_count"] >= 1
    assert linked["share_offer"]["can_share"] is True
    assert linked["share_offer"]["can_request_access"] is False

    # Maintainer clicks 1-click Share with participants -> Cara is added to Listed audience!
    shared = post(api, f"pages/{fid}/share", {"target": "task:" + shared_tid}, token="ben-test")
    assert shared["target"] == "task:" + shared_tid
    assert "cara" in shared["added"]["people"]
    assert shared["page"]["audience_mode"] == "listed"
    assert "cara" in shared["page"]["audience"]["people"]

    # Cara now reads the page on REST, bytes, and SQL (even though origin task priv_tid is still private!).
    assert read(api, fid, "cara-test").status_code == 200
    assert api.get("/api/v2/files/" + fid, headers=headers("cara-test")).status_code == 200
    assert sql(api, f"SELECT id FROM bot_files WHERE id='{fid}'", "cara-test") == [[fid]]
    assert api.get("/api/v2/tasks/" + priv_tid, headers=headers("cara-test")).status_code == 404
    assert read(api, fid, "cara-test").json()["page"]["task_id"] is None

    # Unlinking from the task later does NOT remove Cara (page owns its own permissions).
    unlinked = api.delete(
        f"/api/v2/pages/{fid}/links",
        params={"target": "task:" + shared_tid, "role": "related"},
        headers=headers("ben-test"),
    )
    assert unlinked.status_code == 200
    assert read(api, fid, "cara-test").status_code == 200


def test_share_rechecks_maintainer_in_transaction_and_blocks_bots_and_unconfirmed_delegation(api):
    _, attempt = turn(api)
    fid = page(api, attempt, title="Private spec").json()["page"]["file_id"]
    shared_tid = post(
        api, "tasks", {"owner": "ops", "title": "Shared work", "body": "Work", "private": False}, token="cara-test"
    )["id"]

    # Direct bot call cannot auto-widen via /share or /convert.
    r_bot = api.post(
        f"/api/v2/pages/{fid}/share", json={"target": "task:" + shared_tid}, headers=headers(attempt["token"])
    )
    assert r_bot.status_code == 403, r_bot.text
    r_bot_conv = api.post(f"/api/v2/pages/{fid}/convert", headers=headers(attempt["token"]))
    assert r_bot_conv.status_code == 403, r_bot_conv.text
    assert read(api, fid, "cara-test").status_code == 404

    # Non-maintainer reader gets 403 with can_share=False, can_request_access=True.
    edit(api, fid, {"people": ["ben", "cara"]})
    other_tid = post(
        api, "tasks", {"owner": "finance", "title": "Finance task", "body": "Work", "private": False}, token="cara-test"
    )["id"]
    r_non_mgr = api.post(
        f"/api/v2/pages/{fid}/share", json={"target": "task:" + other_tid}, headers=headers("cara-test")
    )
    assert r_non_mgr.status_code == 403, r_non_mgr.text
    assert r_non_mgr.json()["error"]["can_share"] is False
    assert r_non_mgr.json()["error"]["can_request_access"] is True

    # Unconfirmed delegated turn (bot acting on behalf of human without Confirm card) is refused!
    pages_svc = api.app.state.pages
    unconfirmed = Identity(
        "human:ben", "human", "ben@acme.example", via="assistant", confirmed=False, task_actor="bot:assistant"
    )
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        assert page_access.can_human_share(c, api.app.state.auth, unconfirmed, row) is False
        confirmed = Identity(
            "human:ben", "human", "ben@acme.example", via="assistant", confirmed=True, task_actor="bot:assistant"
        )
        assert page_access.can_human_share(c, api.app.state.auth, confirmed, row) is True
        with pytest.raises(Problem) as refused:
            pages_svc.set_audience(c, unconfirmed, row, page_access.EVERYONE_AUDIENCE_JSON)
        assert refused.value.status == 403


def test_share_with_thread_and_meeting_participants(api):
    _, attempt = turn(api)
    fid = page(api, attempt, title="Private brief").json()["page"]["file_id"]
    assert read(api, fid, "cara-test").status_code == 404

    # Share with a thread's participants
    with api.app.state.store.transaction() as c:
        cid = "conv-share-thread"
        now = H.now()
        c.execute(
            "INSERT INTO conversations(id,kind,subject,scope,owner_id,participants,audience,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                cid,
                "thread",
                "Launch sync",
                "thread",
                "human:ben",
                json.dumps(["human:ben", "human:cara"]),
                "members",
                now,
                now,
            ),
        )
        for actor, role in (("human:ben", "owner"), ("human:cara", "member")):
            c.execute(
                "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (H.new_id(), cid, actor, role, "human:ben", now, now),
            )
    shared = post(api, f"pages/{fid}/share", {"target": "thread:" + cid}, token="ben-test")
    assert "cara" in shared["added"]["people"]
    assert read(api, fid, "cara-test").status_code == 200

    # Share with a recorded meeting's participants
    edit(api, fid, {"people": ["ben"]})
    assert read(api, fid, "cara-test").status_code == 404
    with api.app.state.store.transaction() as c:
        mid = "mtg-share-1"
        now = H.now()
        meta = json.dumps(
            {
                "kind": "meeting",
                "audience": "participants",
                "audience_emails": ["ben@acme.example", "cara@acme.example"],
            }
        )
        c.execute(
            "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at,review_state) VALUES(?,?,?,?,?,?,?)",
            (mid, "Q4 review", "ben@acme.example", meta, now, now, "live"),
        )
    shared_mtg = post(api, f"pages/{fid}/share", {"target": "meeting:" + mid}, token="ben-test")
    assert shared_mtg["target"] == "meeting:" + mid
    assert "cara" in shared_mtg["added"]["people"]
    assert read(api, fid, "cara-test").status_code == 200


def test_request_access_works_for_linked_non_maintainer_and_404s_unseen_probes(api):
    _, attempt = turn(api)
    fid = page(api, attempt, title="Secret doc").json()["page"]["file_id"]
    shared_tid = post(
        api, "tasks", {"owner": "ops", "title": "Shared task", "body": "Work", "private": False}, token="cara-test"
    )["id"]

    # Before linking, Cara cannot probe an unseen page id -> 404.
    probe = api.post(f"/api/v2/pages/{fid}/request-access", json={"why": "Please"}, headers=headers("cara-test"))
    assert probe.status_code == 404
    probe_task = api.post(
        f"/api/v2/pages/{fid}/request-access",
        json={"target": "task:" + shared_tid, "why": "Please"},
        headers=headers("cara-test"),
    )
    assert probe_task.status_code == 404

    # Once linked to the task Cara reads, Cara can request access without seeing page content.
    post(api, f"pages/{fid}/links", {"target": "task:" + shared_tid, "role": "related"}, token="ben-test")
    req = post(
        api,
        f"pages/{fid}/request-access",
        {"target": "task:" + shared_tid, "why": "Need to review redlines"},
        token="cara-test",
    )
    assert req == {"requested": True, "can_share": False, "can_request_access": True}
    # Access request audit activity is visible to maintainers in SQL, hidden from non-maintainers.
    assert (
        len(
            sql(
                api,
                f"SELECT detail FROM bot_file_activity WHERE file_id='{fid}' AND action='page.access_requested'",
                "ben-test",
            )
        )
        == 1
    )
    # REST activity log also shows the request to the DM page's maintainer (Ben), while outsiders (Ana, Cara) see none.
    ben_act = api.get(f"/api/v2/files/{fid}/activity", headers=headers("ben-test"))
    assert ben_act.status_code == 200 and any(
        a["action"] == "page.access_requested" for a in ben_act.json()["activity"]
    )
    assert (
        sql(api, f"SELECT detail FROM events WHERE target='{fid}' AND action='page.access_requested'", "ana-test") == []
    )
    assert (
        sql(api, f"SELECT detail FROM events WHERE target='{fid}' AND action='page.access_requested'", "cara-test")
        == []
    )


# --------------------------------------------------------------------------- 4. Raw attachment container binding


def test_raw_attachment_binds_to_container_preserving_blobs_owner_and_dedup(api):
    data = b"Confidential attachment bytes"
    chat = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "Attached file"},
        files={"files": ("secret.txt", data, "text/plain")},
        headers=headers("ben-test"),
    )
    assert chat.status_code == 200, chat.text
    att = chat.json()["message"]["refs"]["attachments"][0]
    bid = att["id"]
    cid = chat.json()["conversation"]["id"]

    # blobs.owner is preserved as uploader (human:ben), and Ben can download while in the conversation.
    with api.app.state.store.read() as c:
        row = c.execute("SELECT owner, digest FROM blobs WHERE id=?", (bid,)).fetchone()
        assert row["owner"] == "human:ben"
        digest = row["digest"]
    assert api.get(att["url"], headers=headers("ben-test")).status_code == 200

    # Uploading identical bytes to a second conversation deduplicates storage by digest while creating a separate blob row.
    chat2 = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "Same bytes"},
        files={"files": ("copy.txt", data, "text/plain")},
        headers=headers("cara-test"),
    )
    assert chat2.status_code == 200, chat2.text
    bid2 = chat2.json()["message"]["refs"]["attachments"][0]["id"]
    assert bid2 != bid
    with api.app.state.store.read() as c:
        assert c.execute("SELECT digest FROM blobs WHERE id=?", (bid2,)).fetchone()[0] == digest

    # Remove Ben from the first conversation (clearing its DM room_key so owner reassigns cleanly) ->
    # Ben loses download AND SQL access even though blobs.owner == human:ben!
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor='human:ben'", (cid,))
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (H.new_id(), cid, "human:cara", "member", "human:cara", H.now(), H.now()),
        )
        c.execute(
            "UPDATE conversations SET owner_id='human:cara', room_key=NULL, audience='members', participants=? WHERE id=?",
            (json.dumps(["human:cara", "bot:ops"]), cid),
        )
    assert api.get(att["url"], headers=headers("ben-test")).status_code == 403
    assert sql(api, f"SELECT id FROM blobs WHERE id='{bid}'", "ben-test") == []
    # Cara (now in that conversation) CAN read it.
    assert api.get(att["url"], headers=headers("cara-test")).status_code == 200

    # Unattached blob (no container reference rows) remains readable by its uploader via blobs.owner.
    with api.app.state.store.transaction() as c:
        unattached = blobs_mod.register(c, Identity("human:ben", "human"), digest, len(data), "draft.txt", "text/plain")
    assert api.get(unattached["url"], headers=headers("ben-test")).status_code == 200
    assert api.get(unattached["url"], headers=headers("cara-test")).status_code == 403
    assert sql(api, f"SELECT id FROM blobs WHERE id='{unattached['id']}'", "ben-test") == [[unattached["id"]]]

    # Derivative blobs (thumb/poster in blob_media) inherit their parent blob's container binding in REST AND SQL.
    # Use a parent blob registered without a pending file_metadata background job so the test is deterministic.
    msg_id = chat.json()["message"]["id"]
    with api.app.state.store.transaction() as c:
        parent_blob = blobs_mod.register(c, Identity("human:ben", "human"), digest, len(data), "img.png", "image/png")
        c.execute("INSERT INTO message_assets(message_id,blob_id) VALUES(?,?)", (msg_id, parent_blob["id"]))
        thumb = blobs_mod.register(c, Identity("human:ben", "human"), digest, len(data), "thumb.png", "image/png")
        c.execute(
            "INSERT OR REPLACE INTO blob_media(blob_id,thumb_blob_id,media_state) VALUES(?,?,'ready')",
            (parent_blob["id"], thumb["id"]),
        )
    assert api.get(thumb["url"], headers=headers("ben-test")).status_code == 403
    assert api.get(thumb["url"], headers=headers("cara-test")).status_code == 200
    assert sql(api, f"SELECT id FROM blobs WHERE id='{thumb['id']}'", "ben-test") == []
    assert sql(api, f"SELECT id FROM blobs WHERE id='{thumb['id']}'", "cara-test") == [[thumb["id"]]]


def test_page_access_container_branches_share_targets_and_reference_checks(api):
    legal = send(api, "POST", "groups", {"name": "Legal", "add": {"people": ["cara"]}})["id"]
    open_tid = post(api, "tasks", {"owner": "ops", "title": "Company task", "body": "Open", "private": False})["id"]
    priv_tid = post(
        api, "tasks", {"owner": "ops", "title": "Private task", "body": "Secret", "private": True}, token="ben-test"
    )["id"]
    _, attempt = turn(api)
    fid = page(api, attempt, title="Shared target coverage").json()["page"]["file_id"]

    with api.app.state.store.transaction() as c:
        now = H.now()
        # Company thread, team thread, bot home, human home, meeting thread, task thread, unknown audience thread
        for cid, subject, aud, gid, owner_id, tid in (
            ("c-company", "All hands", "company", None, "human:ana", None),
            ("c-team", "Legal room", "team", legal, "human:ana", None),
            ("c-bot-home", "", "home", None, "bot:ops", None),
            ("c-human-home", "", "home", None, "human:ben", None),
            ("c-task", "Task thread", "task", None, "human:ben", priv_tid),
            ("c-entity", "Entity room", "entity", None, "human:ben", None),
            ("c-plain", "", "members", None, "human:ben", None),
        ):
            c.execute(
                "INSERT INTO conversations(id,kind,subject,scope,owner_id,participants,audience,audience_group_id,task_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (cid, "thread", subject, "thread", owner_id, json.dumps([owner_id]), aud, gid, tid, now, now),
            )
            c.execute(
                "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (H.new_id(), cid, "human:ben", "owner", "human:ben", now, now),
            )

        assert (
            page_access.container_audience(
                c, {"scope": "conversation:c-company", "task_id": None, "conversation_id": "c-company", "bot_id": "ops"}
            )["everyone"]
            is True
        )
        assert page_access.container_audience(
            c, {"scope": "conversation:c-team", "task_id": None, "conversation_id": "c-team", "bot_id": "ops"}
        )["teams"] == [legal]
        assert (
            page_access.container_audience(
                c,
                {"scope": "conversation:c-bot-home", "task_id": None, "conversation_id": "c-bot-home", "bot_id": "ops"},
            )["everyone"]
            is True
        )
        assert (
            page_access.container_audience(
                c,
                {
                    "scope": "conversation:c-human-home",
                    "task_id": None,
                    "conversation_id": "c-human-home",
                    "bot_id": "ops",
                },
            )["everyone"]
            is True
        )
        assert (
            page_access.container_audience(
                c, {"scope": "conversation:c-task", "task_id": None, "conversation_id": "c-task", "bot_id": "ops"}
            )["everyone"]
            is False
        )
        assert page_access.container_audience(
            c, {"scope": "conversation:c-entity", "task_id": None, "conversation_id": "c-entity", "bot_id": "ops"}
        )["people"] == ["ben"]
        assert (
            page_access.container_audience(
                c, {"scope": "conversation:missing", "task_id": None, "conversation_id": None, "bot_id": "ops"}
            )["people"]
            == []
        )
        assert (
            page_access.container_audience(
                c, {"scope": "task:missing-task", "task_id": "missing-task", "conversation_id": None, "bot_id": "ops"}
            )["people"]
            == []
        )

        # container_info branches (task, home, fallback Private chat, bot)
        assert (
            page_access.container_info(
                c, {"scope": "task:" + open_tid, "task_id": open_tid, "conversation_id": None, "bot_id": "ops"}
            )["label"]
            == "Company task"
        )
        assert (
            page_access.container_info(c, {"scope": "", "task_id": open_tid, "conversation_id": None, "bot_id": "ops"})[
                "kind"
            ]
            == "task"
        )
        assert (
            page_access.container_info(
                c,
                {"scope": "conversation:c-bot-home", "task_id": None, "conversation_id": "c-bot-home", "bot_id": "ops"},
            )["kind"]
            == "conversation"
        )
        assert (
            page_access.container_info(
                c, {"scope": "conversation:c-plain", "task_id": None, "conversation_id": "c-plain", "bot_id": "ops"}
            )["label"]
            == "Private chat"
        )

        # Live meeting target_participants (both private and team) + thread-backed live meeting
        c.execute(
            "INSERT INTO live_meetings(id,title,owner_actor,visibility,state,window_ms,started_at,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("lm-team", "Team sync", "human:ben", "team", "live", 30000, now, now, now),
        )
        c.execute(
            "INSERT INTO live_meeting_access(meeting_id,actor,added_by,added_at) VALUES(?,?,?,?)",
            ("lm-team", "human:cara", "human:ben", now),
        )
        c.execute(
            "INSERT INTO live_meeting_bots(meeting_id,bot,joined_by,joined_at) VALUES(?,?,?,?)",
            ("lm-team", "ops", "human:ben", now),
        )
        c.execute(
            "INSERT INTO live_meetings(id,title,owner_actor,visibility,state,window_ms,started_at,created_at,updated_at,thread_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("lm-threaded", "Thread call", "human:ben", "private", "live", 30000, now, now, now, "c-plain"),
        )
        assert page_access._live_meeting_audience(c, "lm-team")["everyone"] is True
        assert page_access._live_meeting_audience(c, "lm-threaded")["people"] == ["ben"]
        assert page_access._live_meeting_audience(c, "lm-missing")["people"] == []

        ben = Identity("human:ben", "human", "ben@acme.example")
        canonical, participants = page_access.target_participants(c, api.app.state.auth, ben, "meeting:lm-team")
        assert canonical == "meeting:lm-team"
        assert set(participants["people"]) == {"ben", "cara"} and participants["bots"] == ["ops"]

        with pytest.raises(Problem) as bad_target:
            page_access.target_participants(c, api.app.state.auth, ben, "invalid:123")
        assert bad_target.value.status == 422
        with pytest.raises(Problem) as missing_mtg:
            page_access.target_participants(c, api.app.state.auth, ben, "meeting:no-such-meeting")
        assert missing_mtg.value.status == 404

        # target_references_page for thread, recorded meeting (via delivery task), and live meeting
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at,seq) VALUES(?,?,?,?,?,?,1)",
            (H.new_id(), "c-plain", "human:ben", f"See page:{fid}", "{}", now),
        )
        assert page_access.target_references_page(c, api.app.state.auth, ben, "thread:c-plain", fid) == "thread:c-plain"
        assert (
            page_access.target_references_page(c, api.app.state.auth, ben, "meeting:lm-threaded", fid)
            == "thread:c-plain"
        )
        assert page_access.target_references_page(c, api.app.state.auth, ben, "bad", fid) is None
        meta = json.dumps({"kind": "meeting", "audience": "team"})
        c.execute(
            "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at,review_state) VALUES(?,?,?,?,?,?,?)",
            ("mtg-ref", "Weekly", "ben@acme.example", meta, now, now, "live"),
        )
        c.execute(
            "INSERT INTO meeting_deliveries(meeting_id,requested_by,sender_name,destination,instructions,task_id,status,requested_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("mtg-ref", "human:ben", "Ben", "task", "Follow up", open_tid, "delivered", now),
        )
        c.execute(
            "INSERT OR IGNORE INTO page_links(id,page_id,target,role,created_by,created_at) VALUES(?,?,?,?,?,?)",
            (H.new_id(), fid, "task:" + open_tid, "related", "human:ben", now),
        )
        assert (
            page_access.target_references_page(c, api.app.state.auth, ben, "meeting:mtg-ref", fid) == "meeting:mtg-ref"
        )

        # merge_audience + missing_participants edge cases (everyone, teams, bots, person: prefix)
        assert page_access.merge_audience(page_access.EVERYONE_AUDIENCE, {"people": ["cara"], "teams": [], "bots": []})[
            1
        ] == {
            "people": [],
            "teams": [],
            "bots": [],
        }
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        assert page_access.missing_participants(
            c,
            api.app.state.auth,
            row,
            page_access.EVERYONE_AUDIENCE,
            {"people": ["cara"], "teams": [legal], "bots": ["finance"]},
        ) == {
            "people": [],
            "teams": [],
            "bots": [],
        }
        missing = page_access.missing_participants(
            c,
            api.app.state.auth,
            row,
            {"everyone": False, "people": ["ben"], "teams": [], "bots": ["ops"]},
            {"people": ["cara"], "teams": [legal], "bots": ["finance"]},
        )
        assert missing == {"people": ["cara"], "teams": [legal], "bots": ["finance"]}
        assert page_access._actors_to_audience(c, {"person:ben", "group:" + legal, "bot:ops", ""}) == {
            "everyone": False,
            "people": ["ben"],
            "teams": [legal],
            "bots": ["ops"],
        }
        assert page_access._emails_to_human_actors(c, set()) == set()
        assert page_access.is_widening_beyond_container(c, row, None) is False
        assert page_access.audience_mode("not-json") == "inherit"


# --------------------------------------------------------------------------- Sol Round 1 regression tests (Blockers 1-5 & Should-fix 6-9)


def test_upgrade_never_exposes_pre_migration_listed_dm_page_and_convert_intersects(api):
    """Blocker #1: pre-migration Listed rows (`own_permissions=0`) remain container-bounded after upgrade,
    and Convert intersects the container snapshot with the legacy Listed audience."""
    _, attempt = turn(api)  # ben's private DM with ops
    fid = page(api, attempt, title="Legacy DM listed").json()["page"]["file_id"]
    legacy_aud = json.dumps({"everyone": False, "people": ["ben", "cara"], "teams": [], "bots": []})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET audience=?, own_permissions=0 WHERE file_id=?", (legacy_aud, fid))

    # Even though Cara is listed in the legacy audience, the DM container still blocks Cara on REST and SQL.
    assert read(api, fid, "cara-test").status_code == 404
    assert api.get("/api/v2/files/" + fid, headers=headers("cara-test")).status_code == 404
    assert sql(api, f"SELECT id FROM bot_files WHERE id='{fid}'", "cara-test") == []

    # Maintainer Ben sees it as pre-migration inherit (Same as container) with Convert available.
    shown = read(api, fid, "ben-test").json()
    assert shown["page"]["audience_mode"] == "inherit"
    assert shown["page"]["restricted"] is True
    assert shown["can_convert"] is True

    # Convert intersects DM readers ([ben, ops]) with legacy Listed ([ben, cara]) -> only [ben]!
    converted = post(api, f"pages/{fid}/convert", {}, token="ben-test")
    assert converted["converted"] is True
    assert converted["page"]["audience_mode"] == "listed"
    assert converted["page"]["audience"]["people"] == ["ben"]
    assert converted["page"]["audience"]["bots"] == []
    assert read(api, fid, "cara-test").status_code == 404
    assert read(api, fid, "ben-test").status_code == 200


def test_private_run_provenance_blocked_on_create_update_edit_convert_and_duplicate(api):
    """Blocker #2: private-task and private-live-meeting provenance is enforced across create with
    explicit audience, updates to shared/wider pages, Convert, and Duplicate."""
    _, attempt = turn(api)
    priv_tid = post(
        api, "tasks", {"owner": "ops", "title": "Secret work", "body": "Top secret", "private": True}, token="ben-test"
    )["id"]
    open_tid = post(
        api, "tasks", {"owner": "ops", "title": "Open work", "body": "Public", "private": False}, token="cara-test"
    )["id"]

    # Bind attempt to the private task via attempts.task_id so the attempt itself carries private provenance.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET task_id=? WHERE id=?", (priv_tid, attempt["id"]))

    # (a) Creating a new page with explicit audience=Everyone from a private-task attempt is refused (403).
    r_create = api.post(
        "/api/v2/pages",
        json={"name": "leak.html", "task": open_tid, "text": HTML.decode(), "audience": {"everyone": True}},
        headers=headers(attempt["token"]),
    )
    assert r_create.status_code == 403, r_create.text

    # (b) Page created on priv_tid, then shared by maintainer with Cara -> now wider than priv_tid!
    # A bot attempt on priv_tid cannot write a new version onto that now-wider page (even though scope == task:priv_tid).
    priv_fid = page(api, attempt, name="priv-shared.html", task=priv_tid, title="Shared from private").json()["page"][
        "file_id"
    ]
    post(api, f"pages/{priv_fid}/share", {"target": "task:" + open_tid}, token="ben-test")
    assert read(api, priv_fid, "cara-test").status_code == 200
    r_update = api.post(
        "/api/v2/pages",
        json={"page": priv_fid, "name": "priv-shared.html", "text": HTML.decode() + "<p>leak</p>"},
        headers=headers(attempt["token"]),
    )
    assert r_update.status_code == 403, r_update.text

    # (c) Private live-meeting attempt cannot overwrite an Everyone page.
    _, live_attempt = turn(api, bot="finance")
    open_fid = page(api, live_attempt, name="open-fin.html", task=open_tid, title="Open finance page").json()["page"][
        "file_id"
    ]
    assert read(api, open_fid, "cara-test").status_code == 200
    with api.app.state.store.transaction() as c:
        now = H.now()
        mid = "lm-prov-block"
        c.execute(
            "INSERT INTO live_meetings(id,title,owner_actor,visibility,state,window_ms,started_at,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (mid, "Private call", "human:ben", "private", "live", 30000, now, now, now),
        )
        c.execute(
            "INSERT INTO live_meeting_bots(meeting_id,bot,joined_by,joined_at) VALUES(?,?,?,?)",
            (mid, "finance", "human:ben", now),
        )
        msg_id = c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (live_attempt["id"],)
        ).fetchone()[0]
        cid = c.execute("SELECT conversation_id FROM messages WHERE id=?", (msg_id,)).fetchone()[0]
        c.execute("UPDATE conversations SET room_key=? WHERE id=?", ("live-meeting:" + mid, cid))
    r_live = api.post(
        "/api/v2/pages",
        json={"page": open_fid, "name": "open-fin.html", "text": HTML.decode() + "<p>call leak</p>"},
        headers=headers(live_attempt["token"]),
    )
    assert r_live.status_code == 403, r_live.text

    # (d) Pre-migration (own_permissions=0) page on open scope whose stored version has a private live-meeting attempt:
    # Convert AND Duplicate preserve that private-run provenance instead of widening to Everyone.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET audience=NULL, own_permissions=0 WHERE file_id=?", (open_fid,))
    dup = api.post(f"/api/v2/pages/{open_fid}/duplicate", json={"title": "Dup"}, headers=headers("ben-test"))
    assert dup.status_code == 200, dup.text
    assert dup.json()["page"]["audience_mode"] == "listed"
    assert read(api, dup.json()["page"]["file_id"], "cara-test").status_code == 404
    conv = post(api, f"pages/{open_fid}/convert", {}, token="ben-test")
    assert conv["page"]["audience_mode"] == "listed"
    assert read(api, open_fid, "cara-test").status_code == 404


def test_task_audience_respects_restricted_bot_read_and_human_only_assignee(api):
    """Blocker #3: open task with restricted bot Read narrows snapshot; bot assignee never gets access."""
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ben"]}, write={"everyone": True})

    open_tid = post(
        api,
        "tasks",
        {"owner": "ops", "title": "Restricted bot task", "body": "Work", "private": False},
        token="ana-test",
    )["id"]
    priv_tid = post(
        api,
        "tasks",
        {"owner": "ops", "title": "Private bot assignee", "body": "Work", "private": True},
        token="ben-test",
    )["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET assignee_id='bot:finance' WHERE id IN (?,?)", (open_tid, priv_tid))
        open_aud = page_access._task_audience(c, open_tid)
        assert open_aud["everyone"] is False
        assert "ben" in open_aud["people"] and "ana" in open_aud["people"]
        assert "cara" not in open_aud["people"]
        assert "finance" not in open_aud["bots"]

        priv_aud = page_access._task_audience(c, priv_tid)
        assert priv_aud["everyone"] is False
        assert "finance" not in priv_aud["bots"]

        # Human assignee DOES get included on a private task.
        c.execute("UPDATE tasks SET assignee_id='human:cara' WHERE id=?", (priv_tid,))
        priv_human = page_access._task_audience(c, priv_tid)
        assert "cara" in priv_human["people"]


def test_one_click_share_excludes_former_participants_and_historical_senders(api):
    """Blocker #4: 1-click Share only adds participants with current standing, never removed/historical senders."""
    _, attempt = turn(api)
    fid = page(api, attempt, title="Current standing only").json()["page"]["file_id"]
    with api.app.state.store.transaction() as c:
        cid = "conv-former-sender"
        now = H.now()
        c.execute(
            "INSERT INTO conversations(id,kind,subject,scope,owner_id,participants,audience,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, "thread", "Exec thread", "thread", "human:ben", json.dumps(["human:ben"]), "members", now, now),
        )
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (H.new_id(), cid, "human:ben", "owner", "human:ben", now, now),
        )
        # Historical message from Cara, who is no longer a member of the thread.
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at,seq) VALUES(?,?,?,?,?,?,1)",
            (H.new_id(), cid, "human:cara", "Old comment before removal", "{}", now),
        )
    shared = post(api, f"pages/{fid}/share", {"target": "thread:" + cid}, token="ben-test")
    assert "cara" not in shared["added"]["people"]
    assert read(api, fid, "cara-test").status_code == 404


def test_request_access_ignores_hidden_messages_and_raw_substrings(api):
    """Blocker #5: Request access never uses hidden messages or raw substrings as an existence oracle."""
    _, attempt = turn(api)
    fid = page(api, attempt, title="Oracle guard").json()["page"]["file_id"]
    priv_tid = post(
        api, "tasks", {"owner": "ops", "title": "Private", "body": "Secret", "private": True}, token="ben-test"
    )["id"]
    with api.app.state.store.transaction() as c:
        cid = "conv-oracle-test"
        now = H.now()
        c.execute(
            "INSERT INTO conversations(id,kind,subject,scope,owner_id,participants,audience,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                cid,
                "thread",
                "Shared room",
                "thread",
                "human:ben",
                json.dumps(["human:ben", "human:cara"]),
                "company",
                now,
                now,
            ),
        )
        # (a) Message tainted by a private task Cara cannot read, referencing fid -> MUST 404 for Cara!
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at,seq) VALUES(?,?,?,?,?,?,1)",
            (H.new_id(), cid, "human:ben", f"page:{fid}", json.dumps({"task": priv_tid}), now),
        )
        # (b) Readable message containing fid only as an unparsed raw substring inside another word -> MUST 404!
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at,seq) VALUES(?,?,?,?,?,?,2)",
            (H.new_id(), cid, "human:ben", f"prefix{fid}suffix", "{}", now),
        )
    r_denied = api.post(
        f"/api/v2/pages/{fid}/request-access",
        json={"target": "thread:" + cid, "why": "Probing"},
        headers=headers("cara-test"),
    )
    assert r_denied.status_code == 404

    # (c) Readable message with a real parsed page ref -> 200!
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at,seq) VALUES(?,?,?,?,?,?,3)",
            (H.new_id(), cid, "human:ben", f"Please see /api/v2/pages/{fid}", "{}", H.now()),
        )
    r_ok = post(
        api,
        f"pages/{fid}/request-access",
        {"target": "thread:" + cid, "why": "Need access"},
        token="cara-test",
    )
    assert r_ok == {"requested": True, "can_share": False, "can_request_access": True}


def test_promote_preserves_explicit_listed_audience_without_widening(api):
    """Should-fix #6: promoting a Listed DM page to bot-wide preserves its explicit Listed audience."""
    _, attempt = turn(api)
    fid = page(api, attempt, title="Keep listed on promote").json()["page"]["file_id"]
    assert read(api, fid, "cara-test").status_code == 404
    r = api.patch("/api/v2/files/" + fid, json={"promote": True}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    shown = read(api, fid, "ben-test").json()["page"]
    assert shown["audience_mode"] == "listed"
    assert shown["audience"]["people"] == ["ben"]
    assert read(api, fid, "cara-test").status_code == 404


def test_sql_and_rest_parity_on_shared_page_metadata_versions_and_activity_log(api):
    """Should-fix #7: SQL redacts private origin IDs on shared pages, lists versions matching REST,
    and REST activity_log hides maintainer-only access events from non-maintainers."""
    _, attempt = turn(api)
    priv_tid = post(
        api, "tasks", {"owner": "ops", "title": "Origin secret", "body": "Secret", "private": True}, token="ben-test"
    )["id"]
    fid = page(api, attempt, name="shared-meta.html", task=priv_tid, title="Shared meta").json()["page"]["file_id"]
    shared_tid = post(
        api, "tasks", {"owner": "ops", "title": "Shared task", "body": "Public", "private": False}, token="cara-test"
    )["id"]
    post(api, f"pages/{fid}/links", {"target": "task:" + shared_tid, "role": "related"}, token="ben-test")
    post(api, f"pages/{fid}/request-access", {"target": "task:" + shared_tid, "why": "Please"}, token="cara-test")
    post(api, f"pages/{fid}/share", {"target": "task:" + shared_tid}, token="ben-test")

    # SQL redacts private origin scope, task_id, and conversation_id for Cara.
    bf_rows = sql(api, f"SELECT id, scope, task_id, conversation_id FROM bot_files WHERE id='{fid}'", "cara-test")
    assert bf_rows == [[fid, "page", None, None]]

    # SQL bot_file_versions lists the shared page's version (matching REST), with private attempt_id masked to None.
    ver_rows = sql(api, f"SELECT version, attempt_id FROM bot_file_versions WHERE file_id='{fid}'", "cara-test")
    assert ver_rows == [[1, None]]
    rest_vers = get(api, f"files/{fid}/versions", token="cara-test")["versions"]
    assert [v["version"] for v in rest_vers] == [1]

    # REST activity_log hides maintainer-only access events from non-maintainer Cara, while Ben sees them.
    cara_actions = {a["action"] for a in get(api, f"files/{fid}/activity", token="cara-test")["activity"]}
    assert not (cara_actions & {"page.access_changed", "page.shared", "page.access_requested", "page.converted"})
    ben_actions = {a["action"] for a in get(api, f"files/{fid}/activity", token="ben-test")["activity"]}
    assert {"page.access_changed", "page.shared", "page.access_requested"} <= ben_actions


def test_inherited_page_list_uses_constant_queries_across_distinct_bots(api):
    """Should-fix #9: listing 1 vs 10 inherited pages across 10 distinct bots runs O(1) SQL statements."""
    store = api.app.state.store
    fids = []
    with store.transaction() as c:
        now = H.now()
        for i in range(10):
            slug = f"inh-bot-{i}"
            c.execute(
                "INSERT INTO bots(id,slug,display_name,state,created_at) VALUES(?,?,?,'active',?)",
                (slug, slug, f"Inherited Bot {i}", now),
            )
            fid = f"file-inh{i:021d}"
            bid = f"blob-inh-{i}"
            c.execute(
                "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) VALUES(?,?,?,?,?,?,?)",
                (bid, "bot:" + slug, f"{i:064x}", 10, "p.html", "text/html", now),
            )
            c.execute(
                "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,state,archived,first_activity_at,last_activity_at) "
                "VALUES(?,?,?,?,?,'html','text/html','tico_blob',1,'ready',0,?,?)",
                (fid, slug, "bot", "id-" + slug, f"Legacy Page {i}", now, now),
            )
            c.execute(
                "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
                "VALUES(?,1,?,?,10,'p.html','text/html',?,?)",
                (fid, bid, f"{i:064x}", "bot:" + slug, now),
            )
            c.execute(
                "INSERT INTO pages(file_id,cadence,audience,own_permissions,created_at,updated_at) VALUES(?,'none',NULL,0,?,?)",
                (fid, now, now),
            )
            fids.append(fid)

    who = Identity("human:ana", "owner", "ana@acme.example")
    # Warm once before measuring statement counts.
    api.app.state.pages.many(who, fids)

    def count_queries():
        statements = []
        orig_connect = store.read_transaction

        class TracingCursor:
            def __init__(self, conn):
                self._conn = conn

            def __enter__(self):
                self._c = self._conn.__enter__()
                self._c.set_trace_callback(statements.append)
                return self._c

            def __exit__(self, *exc):
                self._c.set_trace_callback(None)
                return self._conn.__exit__(*exc)

        store.read_transaction = lambda: TracingCursor(orig_connect())
        try:
            shown = api.app.state.pages.many(who, fids)["pages"]
            return shown, statements
        finally:
            store.read_transaction = orig_connect

    # Listing 10 inherited pages across 10 distinct bots adds ZERO per-bot label queries.
    inherited_shown, inherited_stmts = count_queries()
    assert len(inherited_shown) == 10
    assert all(p["audience_mode"] == "inherit" and p["audience_container"]["kind"] == "bot" for p in inherited_shown)
    assert all(p["audience_container"]["label"] == p["bot_name"] for p in inherited_shown)
    assert not any("FROM bots" in q and "WHERE id=" in q for q in inherited_stmts), inherited_stmts

    # Also verify no extra label queries vs 10 owned pages (same container-label cost = 0).
    with store.transaction() as c:
        c.execute(
            "UPDATE pages SET audience=?, own_permissions=1 WHERE file_id IN (%s)" % ",".join("?" * len(fids)),
            [page_access.EVERYONE_AUDIENCE_JSON, *fids],
        )
    owned_shown, owned_stmts = count_queries()
    assert len(owned_shown) == 10
    assert all(p["audience_mode"] == "everyone" for p in owned_shown)
    # Inherited pages reuse the already-batched (or roster-cached) names lookup and execute no per-bot label SELECTs.
    bot_label_selects_inherit = sum("FROM bots" in q for q in inherited_stmts)
    bot_label_selects_owned = sum("FROM bots" in q for q in owned_stmts)
    assert bot_label_selects_inherit <= 1 and bot_label_selects_inherit <= bot_label_selects_owned


def test_plain_upload_to_existing_owned_page_enforces_provenance(api):
    """Opus R2 Blocker #1: POST /api/v2/files/uploads to an existing Everyone owned page from a private task
    attempt must be refused with 403 rather than leaking private-run bytes into v2."""
    ops = bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])

    # Create an open Everyone owned page on bot:ops with name="shared.html" (bot-scoped).
    created = api.post(
        "/api/v2/pages",
        json={"name": "shared.html", "title": "Shared report", "text": "<p>v1 public</p>", "scope": "bot"},
        headers=headers(ops),
    )
    assert created.status_code == 200, created.text
    fid = created.json()["page"]["file_id"]
    assert read(api, fid, "cara-test").status_code == 200

    # Start a private task run for Ben on ops.
    priv_task = post(
        api, "tasks", {"owner": "ops", "title": "Private audit", "body": "SECRET", "private": True}, "ben-test"
    )["id"]
    attempt = claim(api, machine, "ops")

    # Plain upload (NOT /api/v2/pages) targeting the same (bot, name) with scope=bot must be blocked.
    upload_bot_scope = api.post(
        "/api/v2/files/uploads",
        params={"bot": "ops", "name": "shared.html", "scope": "bot", "attempt": attempt["id"]},
        content=b"<p>SECRET v2</p>",
        headers={**headers(attempt["token"]), "content-type": "text/html"},
    )
    assert upload_bot_scope.status_code == 403, upload_bot_scope.text

    # Also test an open-task owned page targeted via plain upload with matching task=.
    open_task = post(api, "tasks", {"owner": "ops", "title": "Open task", "body": "Public", "private": False})["id"]
    open_page = api.post(
        "/api/v2/pages",
        json={"name": "open-shared.html", "title": "Open", "text": "<p>v1</p>", "task": open_task},
        headers=headers(ops),
    )
    assert open_page.status_code == 200, open_page.text
    open_fid = open_page.json()["page"]["file_id"]
    assert read(api, open_fid, "cara-test").status_code == 200

    upload_open_task = api.post(
        "/api/v2/files/uploads",
        params={"bot": "ops", "name": "open-shared.html", "task": open_task, "attempt": attempt["id"]},
        content=b"<p>SECRET v2</p>",
        headers={**headers(attempt["token"]), "content-type": "text/html"},
    )
    assert upload_open_task.status_code == 403, upload_open_task.text

    # Cara still only sees v1 with original bytes intact (never SECRET v2).
    r1 = read(api, fid, "cara-test")
    assert r1.status_code == 200 and r1.json()["page"]["version"] == 1
    b1 = api.get(f"/api/v2/files/{fid}", headers=headers("cara-test"))
    assert b1.status_code == 200 and b1.content == b"<p>v1 public</p>"
    r2 = read(api, open_fid, "cara-test")
    assert r2.status_code == 200 and r2.json()["page"]["version"] == 1
    b2 = api.get(f"/api/v2/files/{open_fid}", headers=headers("cara-test"))
    assert b2.status_code == 200 and b2.content == b"<p>v1</p>"
    _ = priv_task


def test_provenance_includes_input_listed_pages_and_restricted_bot_open_tasks(api):
    """Opus R2 Should-fix #2: a run reading a Listed input page or running on an open task whose bot has a
    restricted Read policy cannot write to an Everyone owned page (403)."""
    ops = bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])

    # P1: Listed page (Ben + ops only); P2: Everyone owned page.
    p1_res = api.post(
        "/api/v2/pages",
        json={"name": "p1-listed.html", "title": "P1 Listed", "text": "<p>P1</p>", "scope": "bot"},
        headers=headers(ops),
    )
    assert p1_res.status_code == 200, p1_res.text
    p1 = p1_res.json()["page"]["file_id"]
    edit(api, p1, {"people": ["ben"], "bots": ["ops"]})
    p2_res = api.post(
        "/api/v2/pages",
        json={"name": "p2-public.html", "title": "P2 Public", "text": "<p>P2</p>", "scope": "bot"},
        headers=headers(ops),
    )
    assert p2_res.status_code == 200, p2_res.text
    p2 = p2_res.json()["page"]["file_id"]
    assert read(api, p1, "cara-test").status_code == 404
    assert read(api, p2, "cara-test").status_code == 200

    # Start a run on an open task whose job message references Listed page P1 via refs.target.
    post(api, "tasks", {"owner": "ops", "title": "Review P1", "body": "Summarize", "private": False})
    attempt = claim(api, machine, "ops")
    store = api.app.state.store
    with store.transaction() as c:
        job_row = c.execute(
            "SELECT m.id, m.refs FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id WHERE a.id=?",
            (attempt["id"],),
        ).fetchone()
        assert job_row is not None
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps({"target": "page:" + p1}), job_row["id"]))

    # Writing from that run to Everyone page P2 must be blocked (403).
    blocked = api.post(
        "/api/v2/pages",
        json={"page": p2, "name": "p2-public.html", "text": "<p>leaked P1</p>"},
        headers=headers(attempt["token"]),
    )
    assert blocked.status_code == 403, blocked.text

    # Also verify a brand-new page created by that run snapshots P1's Listed audience (not Everyone).
    derived = api.post(
        "/api/v2/pages",
        json={"name": "p1-summary.html", "title": "Summary", "text": "<p>summary</p>", "scope": "bot"},
        headers=headers(attempt["token"]),
    )
    assert derived.status_code == 200, derived.text
    derived_fid = derived.json()["page"]["file_id"]
    assert read(api, derived_fid, "cara-test").status_code == 404

    # Restrict bot:ops Read policy to Ben only and start a run on an open task for ops.
    with store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ben"], "bots": ["ops"]}, write={"everyone": True})
    open_tid = post(
        api, "tasks", {"owner": "ops", "title": "Restricted bot open task", "body": "Work", "private": False}
    )["id"]
    open_attempt = claim(api, machine, "ops")
    blocked_open = api.post(
        "/api/v2/pages",
        json={"page": p2, "name": "p2-public.html", "text": "<p>leaked from restricted bot task</p>"},
        headers=headers(open_attempt["token"]),
    )
    assert blocked_open.status_code == 403, blocked_open.text
    _ = open_tid


def test_activity_log_avoids_per_row_file_queries(api):
    """Opus R2 Should-fix #3: GET /api/v2/files/{fid}/activity hoists file_visible/may_manage once outside the loop
    and does not run per-row bot_files lookups across many activity rows."""
    ops = bot(api, "ops")
    fid = api.post(
        "/api/v2/pages",
        json={"name": "busy.html", "title": "Busy", "text": "<p>v1</p>", "scope": "bot"},
        headers=headers(ops),
    ).json()["page"]["file_id"]
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        for i in range(30):
            c.execute(
                "INSERT INTO bot_file_activity(file_id,actor,action,detail,created_at) VALUES(?,?,?,?,?)",
                (fid, "human:ben", "modified", json.dumps({"n": i}), now),
            )
        c.execute(
            "INSERT INTO bot_file_activity(file_id,actor,action,detail,created_at) VALUES(?,?,?,?,?)",
            (fid, "human:ben", "page.access_requested", json.dumps({"requester": "human:cara"}), now),
        )

    who = Identity("human:cara", "human", "cara@acme.example")
    # Warm caches first.
    api.app.state.files.activity_log(who, fid)

    statements = []
    orig_read = store.read

    class TracingRead:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            self._c = self._conn.__enter__()
            self._c.set_trace_callback(statements.append)
            return self._c

        def __exit__(self, *exc):
            self._c.set_trace_callback(None)
            return self._conn.__exit__(*exc)

    store.read = lambda: TracingRead(orig_read())
    try:
        res = api.app.state.files.activity_log(who, fid)
    finally:
        store.read = orig_read

    assert len(res["activity"]) >= 30
    assert not any(a["action"] == "page.access_requested" for a in res["activity"])
    bot_files_selects = [q for q in statements if "FROM bot_files" in q]
    assert len(bot_files_selects) <= 3, (
        f"Expected O(1) bot_files queries, got {len(bot_files_selects)}: {bot_files_selects}"
    )


def test_bot_cannot_widen_owned_listed_page_by_resetting_audience_to_null(api):
    """Opus R2 Polish #5: a bot cannot widen a Listed owned page by sending audience=None."""
    ops = bot(api, "ops")
    fid = api.post(
        "/api/v2/pages",
        json={"name": "listed-owned.html", "title": "Listed", "text": "<p>v1</p>", "scope": "bot"},
        headers=headers(ops),
    ).json()["page"]["file_id"]
    edit(api, fid, {"people": ["ben"], "bots": ["ops"]})
    assert read(api, fid, "cara-test").status_code == 404

    # Bot attempting PATCH audience=None on an open-bot Listed owned page must be refused (403).
    denied_patch = api.patch(f"/api/v2/pages/{fid}", json={"audience": None}, headers=headers(ops))
    assert denied_patch.status_code == 403, denied_patch.text
    assert read(api, fid, "cara-test").status_code == 404


def test_origin_readable_cache_keys_include_viewer_identity_for_task_actor(api):
    """CodeRabbit Major #1: _origin_readable must not share cached container decisions across `who` and `task_actor`."""
    from backend import files as files_mod

    _, attempt = turn(api)  # Ben's private DM with ops
    fid = page(api, attempt, title="DM page").json()["page"]["file_id"]
    # Restrict so neither Ben nor Ana is in `audience`, forcing both to hit `may_manage` + `_origin_readable`.
    edit(api, fid, {"people": ["cara"]})
    # Ben CAN read his DM (`_origin_readable` -> True); Ana (Owner) CANNOT read Ben's DM (`_origin_readable` -> False).
    ben = Identity("human:ben", "human", "ben@acme.example")
    ana = Identity("human:ana", "owner", "ana@acme.example")
    who = Identity("human:ben", "human", "ben@acme.example", task_actor="human:ana")
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        shared_cache = {}
        assert files_mod._origin_readable(c, api.app.state.auth, ben, row, shared_cache) is True
        assert files_mod._origin_readable(c, api.app.state.auth, ana, row, shared_cache) is False
        assert files_mod.page_audience_visible(c, api.app.state.auth, who, row, {}) is False


def test_attach_task_to_existing_wider_owned_page_enforces_provenance(api):
    """CodeRabbit Major #2: attach_task uploading a same-name file from a narrower run onto an existing wider
    owned Page on the task must be refused with 403 and leave the Page at version 1."""
    ops = bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])

    # Create the open task and publish a wider Everyone owned page on it; drain its queued job first.
    open_tid = post(api, "tasks", {"owner": "ops", "title": "Open task", "body": "Public", "private": False})["id"]
    first_attempt = claim(api, machine, "ops")
    post(api, f"attempts/{first_attempt['id']}/started", {"thread_id": "t"}, machine["token"])
    post(
        api,
        f"attempts/{first_attempt['id']}/complete",
        {"outcome": "completed", "text": "Done", "last_seq": 0},
        machine["token"],
    )
    created = api.post(
        "/api/v2/pages",
        json={"name": "deliverable.html", "title": "Deliverable", "text": "<p>v1 public</p>", "task": open_tid},
        headers=headers(ops),
    )
    assert created.status_code == 200, created.text
    fid = created.json()["page"]["file_id"]

    # Private task run attempts attach_task on open_tid with the same filename -> 403, version remains 1.
    priv_tid = post(
        api, "tasks", {"owner": "ops", "title": "Private audit", "body": "SECRET", "private": True}, "ben-test"
    )["id"]
    attempt = claim(api, machine, "ops")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT task_id FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0] == priv_tid
    who = Identity("bot:ops", "bot", attempt_id=attempt["id"])
    with api.app.state.store.transaction() as c:
        item = blobs_mod.register(c, who, "a" * 64, 15, "deliverable.html", "text/html")
        with pytest.raises(Problem) as exc_info:
            api.app.state.files.attach_task(c, who, open_tid, item, "a" * 64, "ops")
        assert exc_info.value.status == 403

    shown = read(api, fid, "cara-test")
    assert shown.status_code == 200 and shown.json()["page"]["version"] == 1
    body = api.get(f"/api/v2/files/{fid}", headers=headers("cara-test"))
    assert body.status_code == 200 and body.content == b"<p>v1 public</p>"


def test_restricted_run_cannot_clear_listed_audience_on_open_container(api):
    """CodeRabbit Major #3: clearing Listed audience (`audience=None`) from a restricted editing run on an open
    container must not count the unstored editing attempt in predicted readers -> refused with 403."""
    ops = bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])

    fid = api.post(
        "/api/v2/pages",
        json={"name": "narrow.html", "title": "Narrow", "text": "<p>v1</p>", "scope": "bot"},
        headers=headers(ops),
    ).json()["page"]["file_id"]
    edit(api, fid, {"people": ["ben"], "bots": ["ops"]})
    assert read(api, fid, "cara-test").status_code == 404

    # Private task run (Ben + ops) tries to clear audience=None on this open-bot Listed page via PATCH.
    post(api, "tasks", {"owner": "ops", "title": "Private", "body": "Work", "private": True}, "ben-test")
    attempt = claim(api, machine, "ops")
    denied = api.patch(f"/api/v2/pages/{fid}", json={"audience": None}, headers=headers(attempt["token"]))
    assert denied.status_code == 403, denied.text
    assert read(api, fid, "cara-test").status_code == 404


def test_conversation_live_meeting_cycle_and_replay_share_offer_and_activity_sql_redaction(api):
    """CodeRabbit Minor #5, #7, #8: live-meeting/conversation recursion guard, fresh replay share_offer, and
    redacting inaccessible former container IDs in bot_file_activity SQL view."""
    # #5: live_meeting with thread_id pointing back to a conversation bound to that live_meeting does not recurse.
    _, attempt = turn(api)
    store = api.app.state.store
    with store.read() as c:
        conv_id = c.execute(
            "SELECT m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id WHERE a.id=?",
            (attempt["id"],),
        ).fetchone()[0]
    from backend import live_privacy

    with store.transaction() as c:
        now = H.now()
        old_room_key = c.execute("SELECT room_key FROM conversations WHERE id=?", (conv_id,)).fetchone()[0]
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,visibility,thread_id,window_ms,started_at,created_at,updated_at) "
            "VALUES('lm-cyc','human:ben','Cycle','ended','private',?,30000,?,?,?)",
            (conv_id, now, now, now),
        )
        c.execute(
            "INSERT INTO live_meeting_access(meeting_id,actor,added_by,added_at) VALUES('lm-cyc','human:ben','human:ben',?)",
            (now,),
        )
        c.execute(
            "UPDATE conversations SET room_key=? WHERE id=?",
            (live_privacy.ROOM_PREFIX + "lm-cyc", conv_id),
        )
    with store.read() as c:
        assert "lm-cyc" in live_privacy.sources(c).conversation(conv_id)
        aud = page_access._conversation_audience(c, conv_id)
        assert not aud["everyone"] and "ben" in aud["people"]
    with store.transaction() as c:
        c.execute("UPDATE conversations SET room_key=? WHERE id=?", (old_room_key, conv_id))

    # #7: idempotent replay of POST /pages/{fid}/links rebuilds fresh share_offer (omits after share).
    fid = page(api, attempt, title="Replay page").json()["page"]["file_id"]
    shared_tid = post(
        api, "tasks", {"owner": "ops", "title": "Replay task", "body": "Work", "private": False}, token="cara-test"
    )["id"]
    idem = "idem-link-replay-1"
    hdrs = {**headers("ben-test"), "Idempotency-Key": idem}
    first = api.post(
        f"/api/v2/pages/{fid}/links", json={"target": "task:" + shared_tid, "role": "related"}, headers=hdrs
    )
    assert first.status_code == 200 and first.json().get("share_offer") is not None
    # Now share with the task's participants; replaying the exact same link request must NOT return stale share_offer.
    post(api, f"pages/{fid}/share", {"target": "task:" + shared_tid}, token="ben-test")
    replay = api.post(
        f"/api/v2/pages/{fid}/links", json={"target": "task:" + shared_tid, "role": "related"}, headers=hdrs
    )
    assert replay.status_code == 200 and "share_offer" not in replay.json()

    # #8: promoting from a private DM records {"from": "conversation:<conv_id>"} in bot_file_activity;
    # Cara (who reads the shared page but NOT Ben's DM) sees redacted {"from": "page"} in SQL, never conv_id!
    promo = api.patch(f"/api/v2/files/{fid}", json={"promote": True}, headers=headers("ben-test"))
    assert promo.status_code == 200, promo.text
    rows = sql(api, f"SELECT detail FROM bot_file_activity WHERE file_id='{fid}' AND action='promoted'", "cara-test")
    assert len(rows) == 1
    assert conv_id not in str(rows[0][0])
    assert json.loads(rows[0][0])["from"] == "page"


def test_owned_page_reads_skip_a_database_without_pages_and_fail_loudly_without_own_permissions():
    """A database with no pages table has no owned pages. A pages table without own_permissions is one whose migrations
    never ran (the column comes from 20261204223000): it raises rather than read every page as unowned."""
    bare = sqlite3.connect(":memory:")
    bare.row_factory = sqlite3.Row
    assert files.owned_pages(bare) == {} and files.owned_page_rows(bare, ["f1"]) == {}
    assert files._check_owned_page_provenance(bare, "f1", "a1") is None
    unmigrated = sqlite3.connect(":memory:")
    unmigrated.row_factory = sqlite3.Row
    unmigrated.execute(
        "CREATE TABLE bot_files(id TEXT,bot_id TEXT,scope TEXT,task_id TEXT,conversation_id TEXT,state TEXT,"
        "archived INTEGER,current_version INTEGER)"
    )
    unmigrated.execute("CREATE TABLE pages(file_id TEXT, audience TEXT)")
    for read_owned in (
        lambda: files.owned_pages(unmigrated),
        lambda: files.owned_page_rows(unmigrated, ["f1"]),
        lambda: files._check_owned_page_provenance(unmigrated, "f1", "a1"),
    ):
        with pytest.raises(sqlite3.OperationalError, match="own_permissions"):
            read_owned()
