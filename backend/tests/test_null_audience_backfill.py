"""Tests for Wave 1a-2: NULL-audience thread backfill migration, trigger stamping, and legacy cleanup."""

import importlib

from backend import threads
from backend.auth import Identity
from backend.store import H

MIGRATION = importlib.import_module("backend.migrations.20261204210000_backfill_null_thread_audiences")


def test_null_audience_backfill_migration_covers_every_shape_and_is_idempotent(api):
    """Pre-migration NULL-audience rows backfill to the narrowest matching audience while preserving message privacy."""
    with api.app.state.store.transaction() as c:
        # Drop trigger temporarily to simulate pre-migration NULL rows.
        c.execute("DROP TRIGGER IF EXISTS threads_conversations_audience_stamp")
        task = H.task_create(c, "human:ana", "Audit", "Details.", "bot:ops", lint=False)
        ops_id = H.resolve_bot(c, "ops")["id"]
        cpo_id = H.resolve_bot(c, "cpo")["id"]
        rows = [
            ("m-room", "chat", None, "direct", None, "live-meeting:m1", '["human:ana"]'),
            ("t-room", "task", task["id"], "task", None, None, f'["human:ana","bot:{ops_id}"]'),
            ("p-key", "chat", None, "personal", None, ops_id, f'["human:ben","bot:{ops_id}"]'),
            ("p-nokey", "chat", None, "personal", None, None, f'["human:cara","bot:{ops_id}"]'),
            ("s-key", "chat", None, "shared", None, f"{cpo_id}:extra", f'["human:ana","bot:{cpo_id}"]'),
            ("s-part", "chat", None, "shared", None, None, f'["human:ana","bot:{ops_id}"]'),
            ("s-empty", "chat", None, "shared", None, None, "not-json"),
            ("d-room", "chat", None, "direct", None, None, '["human:ben","human:cara"]'),
        ]
        for cid, kind, tid, scope, owner, rkey, parts in rows:
            c.execute(
                "INSERT INTO conversations(id,kind,task_id,scope,owner_id,room_key,participants,audience,created_at) "
                "VALUES(?,?,?,?,?,?,?,NULL,?)",
                (cid, kind, tid, scope, owner, rkey, parts, H.now()),
            )
        c.execute(
            "INSERT INTO conversations(id,kind,parent_id,root_id,audience,created_at) "
            "VALUES('s-key-sub','chat','s-key','s-key',NULL,?)",
            (H.now(),),
        )
        # Preserve message-level restricted / legacy_audience / hidden_at untouched across migration.
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,body,seq,restricted,legacy_audience,hidden_at,created_at) "
            "VALUES('msg-priv','s-key','bot:cpo','Legacy note',1,1,'shared:cpo','2026-01-01T00:00:00Z',?)",
            (H.now(),),
        )

        # Run migration twice to prove idempotency.
        MIGRATION.up(c)
        MIGRATION.up(c)

        got = {
            r["id"]: (r["audience"], r["owner_id"])
            for r in c.execute(
                "SELECT id,audience,owner_id FROM conversations WHERE id IN "
                "('m-room','t-room','p-key','p-nokey','s-key','s-key-sub','s-part','s-empty','d-room')"
            )
        }
        assert got == {
            "m-room": ("meeting", None),
            "t-room": ("task", None),
            "p-key": ("personal", "human:ben"),
            "p-nokey": ("personal", "human:cara"),
            "s-key": ("shared", f"bot:{cpo_id}"),
            "s-key-sub": ("shared", None),
            "s-part": ("shared", f"bot:{ops_id}"),
            "s-empty": ("shared", None),  # fail-closed when shared room has no identifiable bot
            "d-room": ("participants", None),
        }
        # Shared room with no identifiable bot is unreadable by everyone (including Owner).
        assert threads.readable(c, threads.actor_viewer(c, "human:ana"), "s-empty") is False
        # Special personal room (with room_key) ignores stray thread_members rows.
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES('stray-m','p-key','human:cara','member','human:ana','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        assert threads.readable(c, threads.actor_viewer(c, "human:cara"), "p-key") is False
        assert threads.readable(c, threads.actor_viewer(c, "human:ben"), "p-key") is True
        # Personal child sharing parent's room_key with NULL owner_id does not trigger UNIQUE collision.
        c.execute(
            "INSERT INTO conversations(id,kind,scope,room_key,parent_id,root_id,created_at) "
            "VALUES('p-key-child','chat','personal',?,'p-key','p-key',?)",
            (ops_id, H.now()),
        )
        assert c.execute("SELECT audience,owner_id FROM conversations WHERE id='p-key-child'").fetchone()[:] == (
            "personal",
            None,
        )
        # threads.home() never returns a child reply over the root shared room.
        assert threads.home(c, f"bot:{cpo_id}", create=False)["id"] == "s-key"
        # Private task child with NULL task_id stays hidden from bots in BOTH Python and guarded SQL
        # even when the bot is listed in the root's participants.
        priv = H.task_create(c, "human:ana", "Secret", "Private.", "human:ana", private=True, lint=False)
        c.execute(
            "UPDATE conversations SET participants=? WHERE id=?",
            (f'["human:ana","bot:{ops_id}"]', priv["conversation_id"]),
        )
        c.execute(
            "INSERT INTO conversations(id,kind,parent_id,created_at) VALUES('priv-sub','chat',?,?)",
            (priv["conversation_id"], H.now()),
        )
        # Trigger must stamp root_id to parent's root even when raw INSERT omits root_id.
        assert (
            c.execute("SELECT root_id FROM conversations WHERE id='priv-sub'").fetchone()[0] == priv["conversation_id"]
        )
        ext_v = threads.viewer(api.app.state.auth, Identity(f"bot:{ops_id}", "bot", agent=ops_id))
        assert threads.readable(c, ext_v, "priv-sub") is False
        sql_priv = threads.readable_sql(c, ext_v, "c", tasks="SELECT id FROM tasks WHERE private=0")
        assert c.execute(f"SELECT id FROM conversations c WHERE c.id='priv-sub' AND {sql_priv}").fetchone() is None
        # Task-scoped row with NULL task_id stays unreadable in BOTH Python and SQL (even for listed participant bot).
        c.execute(
            "INSERT INTO conversations(id,kind,scope,audience,participants,created_at) "
            "VALUES('orphan-t','task','task','task',?,?)",
            (f'["bot:{ops_id}"]', H.now()),
        )
        assert threads.readable(c, threads.actor_viewer(c, "human:cara"), "orphan-t") is False
        assert threads.readable(c, ext_v, "orphan-t") is False
        assert c.execute(f"SELECT id FROM conversations c WHERE c.id='orphan-t' AND {sql_priv}").fetchone() is None
        # Stray bot row in thread_members never grants access to a keyed personal room (Python or SQL).
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES('stray-bot','p-key',?,'member','human:ana','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (f"bot:{cpo_id}",),
        )
        cpo_ext = threads.viewer(api.app.state.auth, Identity(f"bot:{cpo_id}", "bot", agent=cpo_id))
        assert threads.readable(c, cpo_ext, "p-key") is False
        sql_cpo = threads.readable_sql(c, cpo_ext, "c", tasks="SELECT id FROM tasks")
        assert c.execute(f"SELECT id FROM conversations c WHERE c.id='p-key' AND {sql_cpo}").fetchone() is None
        # Trigger ignores non-array JSON objects in participants on raw shared room inserts.
        c.execute(
            "INSERT INTO conversations(id,kind,scope,participants,created_at) VALUES('raw-obj','chat','shared',?,?)",
            (f'{{"k":"bot:{ops_id}"}}', H.now()),
        )
        assert c.execute("SELECT audience,owner_id FROM conversations WHERE id='raw-obj'").fetchone()[:] == (
            "shared",
            None,
        )
        # Shared-room reader with read=True, write=False cannot post (`can_post` checks write on bot).
        c.execute(
            "UPDATE bot_config SET access=? WHERE bot=?",
            ('{"see":{"everyone":true},"read":{"everyone":true},"write":{"people":["ana"]}}', ops_id),
        )
        c.execute("UPDATE conversations SET room_key=?,owner_id=? WHERE id='s-part'", (ops_id, f"bot:{ops_id}"))
        ben_v = threads.viewer(api.app.state.auth, api.app.state.auth.settings.test_identities["ben-test"])
        assert threads.can_post(c, ben_v, "s-part") is False
        # Personal room with no room_key gets an owner thread_members row so cara still reads it.
        members = {r[0] for r in c.execute("SELECT actor FROM thread_members WHERE thread_id='p-nokey'")}
        assert members == {"human:cara"}
        assert threads.readable(c, threads.actor_viewer(c, "human:cara"), "p-nokey") is True
        assert threads.readable(c, threads.actor_viewer(c, "human:ben"), "p-nokey") is False
        # Message-level privacy flags remain intact.
        msg = c.execute("SELECT restricted,legacy_audience,hidden_at FROM messages WHERE id='msg-priv'").fetchone()
        assert (msg["restricted"], msg["legacy_audience"], msg["hidden_at"]) == (
            1,
            "shared:cpo",
            "2026-01-01T00:00:00Z",
        )
        # External agent (agent token) still reads its own shared room, not another bot's;
        # internal bot without a turn grant does not get standing read on a shared room.
        ext_ops = threads.viewer(api.app.state.auth, Identity(f"bot:{ops_id}", "bot", agent=ops_id))
        assert threads.readable(c, ext_ops, "s-part") is True
        assert threads.readable(c, ext_ops, "s-key") is False
        int_ops = threads.viewer(api.app.state.auth, Identity(f"bot:{ops_id}", "bot"))
        assert threads.readable(c, int_ops, "s-part") is False
        # Raw INSERT after migration is automatically stamped by the trigger.
        c.execute(
            "INSERT INTO conversations(id,kind,scope,participants,created_at) VALUES('raw-p','chat','personal',?,?)",
            ('["human:ben","bot:ops"]', H.now()),
        )
        raw = c.execute("SELECT audience,owner_id FROM conversations WHERE id='raw-p'").fetchone()
        assert (raw["audience"], raw["owner_id"]) == ("personal", "human:ben")
        assert threads.readable(c, threads.actor_viewer(c, "human:ben"), "raw-p") is True
        assert threads.readable(c, threads.actor_viewer(c, "human:cara"), "raw-p") is False


def test_shared_home_behavior_runner_personal_isolation_and_edge_cases(api):
    """Covers Opus R2 + CodeRabbit findings and explicit-audience edge cases."""
    from backend import reach, thread_create, thread_record, thread_views

    migration = importlib.import_module("backend.migrations.20261204210000_backfill_null_thread_audiences")

    store = api.app.state.store
    auth = api.app.state.auth
    with store.transaction() as c:
        ops_id = H.resolve_bot(c, "ops")["id"]
        # open_conversation stamps explicit audiences for meeting and shared rooms.
        mtg = H.open_conversation(
            c, "human:ana", ["human:ana"], kind="chat", scope="direct", room_key="live-meeting:m-1", announce=False
        )
        assert mtg["audience"] == "meeting"
        sh = H.open_conversation(
            c, "human:ana", ["human:ana", f"bot:{ops_id}"], kind="chat", scope="shared", room_key=ops_id, announce=False
        )
        assert sh["audience"] == "shared" and sh["owner_id"] == f"bot:{ops_id}"
        # Shared room behaves like a bot's Home for plan(), view(), brief(), reach, and can_manage().
        plan = thread_record.plan(c, threads.thread_row(c, sh["id"]), "human:ana")
        assert any(p["actor"] == f"bot:{ops_id}" and p["reason"] == "home" for p in plan)
        ana_v = threads.viewer(auth, auth.settings.test_identities["ana-test"])
        ben_v = threads.viewer(auth, auth.settings.test_identities["ben-test"])
        viewed = thread_views.view(c, ana_v, threads.thread_row(c, sh["id"]))
        assert viewed["home"] == {"actor": f"bot:{ops_id}"}
        briefed = thread_views.brief(c, ana_v, threads.thread_row(c, sh["id"]))
        assert briefed["home"] == {"actor": f"bot:{ops_id}"}
        assert threads.can_manage(c, ana_v, sh["id"]) is True
        assert threads.can_manage(c, ben_v, sh["id"]) is False
        # Keyed personal room is grant-only during a bot runner turn (Python & SQL parity).
        ben_room = H.open_conversation(
            c,
            "human:ben",
            ["human:ben", f"bot:{ops_id}"],
            kind="chat",
            scope="personal",
            owner_actor="human:ben",
            room_key=ops_id,
            announce=False,
        )
        int_ops = threads.viewer(auth, Identity(f"bot:{ops_id}", "bot"))
        assert threads.readable(c, int_ops, ben_room["id"]) is False
        sql_int = threads.readable_sql(c, int_ops, "c", tasks="SELECT id FROM tasks")
        assert (
            c.execute(f"SELECT id FROM conversations c WHERE c.id=? AND {sql_int}", (ben_room["id"],)).fetchone()
            is None
        )
        # Orphan task room (`scope='task'`, `task_id=NULL`) is stamped `'task'` by both trigger and backfill.
        c.execute(
            "INSERT INTO conversations(id,kind,scope,participants,created_at) "
            "VALUES('orphan-task','task','task','[\"human:ana\"]',?)",
            (H.now(),),
        )
        assert c.execute("SELECT audience FROM conversations WHERE id='orphan-task'").fetchone()[0] == "task"
        # Shared room with explicit owner_id and no bot in room_key/participants preserves owner_id on backfill.
        c.execute("DROP TRIGGER IF EXISTS threads_conversations_audience_stamp")
        c.execute(
            "INSERT INTO conversations(id,kind,scope,owner_id,participants,created_at) "
            "VALUES('s-explicit','chat','shared',?,'[\"human:ana\"]',?)",
            (f"bot:{ops_id}", H.now()),
        )
        # Personal unkeyed room with stray member rows removes strays on backfill so reader set stays owner-only.
        c.execute(
            "INSERT INTO conversations(id,kind,scope,owner_id,participants,created_at) "
            "VALUES('p-stray','chat','personal','human:ben','[\"human:ben\"]',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES('tm-stray','p-stray','human:cara','member','human:cara','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        migration.up(c)
        assert c.execute("SELECT audience,owner_id FROM conversations WHERE id='s-explicit'").fetchone()[:] == (
            "shared",
            f"bot:{ops_id}",
        )
        stray_members = {r[0] for r in c.execute("SELECT actor FROM thread_members WHERE thread_id='p-stray'")}
        assert stray_members == {"human:ben"}
        # _open_dm excludes audience='personal' from participants-only fallback when members differ.
        dm_id = thread_create.dm(c, auth.settings.test_identities["ana-test"], ["human:ben"])["id"]
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES('tm-extra',?,'human:cara','member','human:ana','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (dm_id,),
        )
        assert thread_create._open_dm(c, "human:ana", ["human:ben"]) is None
        # reach.check_post includes shared room owner without error.
        reach.check_post(c, int_ops.who, threads.thread_row(c, sh["id"]), [], target=None)
