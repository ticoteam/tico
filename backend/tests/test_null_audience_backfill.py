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
            "s-key-sub": ("shared", f"bot:{cpo_id}"),
            "s-part": ("shared", f"bot:{ops_id}"),
            "s-empty": ("participants", None),  # narrowest fallback when shared room has no bot
            "d-room": ("participants", None),
        }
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
