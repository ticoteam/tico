"""The migration that retires the ❓ marks (backend/migrations/20261206143114_retire_qmarks_batch_opinions.py): on a
file migrated to just before it, a ❓ still open on an open task (or in a direct chat) to a person still on the roster
becomes a question as one is asked now, `refs.asks` on its message beside the refs it had and its person @mentioned
there, so it still waits on them; a cleared one, one on a closed task, one whose message is gone and one to someone the
roster no longer has are not carried, and `question_marks` goes."""

import json
import shutil

from backend import migrations
from backend.tests.helpers.migrations import at_floor

NAME = "20261206143114_retire_qmarks_batch_opinions"
NOW = "2026-12-06T09:00:00.000000Z"


def _just_before(tmp_path):
    directory = tmp_path / "migrations"
    directory.mkdir()
    before = max(m.version for m in migrations.files() if m.version < NAME)
    for migration in migrations.files():
        if migration.version <= before:
            shutil.copy(migration.path, directory / migration.path.name)
    shutil.copy(migrations.DIRECTORY / migrations.RETIRED_LIST, directory / migrations.RETIRED_LIST)
    conn = at_floor(tmp_path / "hub.sqlite")
    migrations.apply(conn, directory)
    return conn, directory


def _task(c, task_id, room, status="open"):
    c.execute(
        "INSERT INTO tasks (id, title, owner_id, conversation_id) VALUES (?, 'Pick the DSN', 'bot:ops', ?)",
        (task_id, room),
    )
    if status != "open":  # only move() changes a task's status: its guard lets this one write through
        c.execute("UPDATE task_move_guards SET open=1, task_id=? WHERE id=1", (task_id,))
        c.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
        c.execute("UPDATE task_move_guards SET open=0, task_id=NULL WHERE id=1")


def _mark(c, mark, room, task_id, person="human:ana", *, cleared=None, deleted=None, refs=None):
    c.execute(
        "INSERT OR IGNORE INTO conversations (id, task_id, created_at) VALUES (?, ?, ?)", (room, task_id or None, NOW)
    )
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, kind, body, refs, created_at, deleted_at) "
        "VALUES (?, ?, 'bot:ops', 'say', 'Which DSN should production use?', ?, ?, ?)",
        ("m-" + mark, room, json.dumps(refs or {"task": task_id, "question": {"id": mark}}), NOW, deleted),
    )
    c.execute(
        "INSERT INTO question_marks (id, message_id, conversation_id, room_id, task_id, bot_id, person_id, line, "
        "created_at, cleared_at) VALUES (?, ?, ?, ?, ?, 'bot:ops', ?, 'Which DSN?', ?, ?)",
        (mark, "m-" + mark, room, room, task_id, person, NOW, cleared),
    )


def _asks(c):
    return {
        r[0]: r[1]
        for r in c.execute("SELECT id, json_extract(refs, '$.asks') FROM messages WHERE id LIKE 'm-%' ORDER BY id")
    }


def test_an_open_question_is_carried_as_an_ask_and_the_rest_are_not(tmp_path):
    conn, directory = _just_before(tmp_path)
    conn.execute("INSERT OR IGNORE INTO humans (id, name, email) VALUES ('ana', 'Ana', 'ana@acme.example')")
    _task(conn, "t-open", "c-open")
    _task(conn, "t-done", "c-done", "done")
    _mark(conn, "q1", "c-open", "t-open", refs={"task": "t-open", "shows": ["page:f1"], "question": {"id": "q1"}})
    _mark(conn, "q2", "dm-1", "")  # a direct chat's ❓
    _mark(conn, "q3", "c-open2", "t-open", cleared=NOW)
    _mark(conn, "q4", "c-done", "t-done")
    _mark(conn, "q5", "c-gone", "t-open", deleted=NOW)
    _mark(conn, "q6", "c-left", "t-open", person="human:nobody")

    [this] = [m for m in migrations.files() if m.version == NAME]
    shutil.copy(this.path, directory / this.path.name)
    migrations.apply(conn, directory)

    assert _asks(conn) == {
        "m-q1": "human:ana",
        "m-q2": "human:ana",
        "m-q3": None,
        "m-q4": None,
        "m-q5": None,
        "m-q6": None,
    }
    refs = json.loads(conn.execute("SELECT refs FROM messages WHERE id='m-q1'").fetchone()[0])
    assert refs["shows"] == ["page:f1"] and refs["task"] == "t-open", "the refs it had stay"
    mentioned = conn.execute("SELECT message_id, actor, kind FROM message_mentions ORDER BY message_id").fetchall()
    assert mentioned == [("m-q1", "human:ana", "mention"), ("m-q2", "human:ana", "mention")]
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='question_marks'").fetchone()
