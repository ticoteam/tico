"""recent_bots dates each bot by its newest readable message, checking no more of them than that takes."""

from backend.store import H
from backend.tests.helpers.api import get, post  # noqa: F401
from backend import views
from backend import task_privacy as privacy


def test_recent_bots_checks_only_the_newest_messages_and_skips_deleted_lines(api, monkeypatch):
    for n in range(42):
        post(api, "chat/ops", {"text": f"line {n}"})
    with api.app.state.store.transaction() as c:
        newest = [
            r[0]
            for r in c.execute(
                "SELECT id FROM messages WHERE sender_id='human:ana' AND recipient_id='bot:ops' "
                "ORDER BY created_at DESC"
            )
        ][:41]
        c.executemany("UPDATE messages SET deleted_at=? WHERE id=?", [(H.now(), mid) for mid in newest])
    calls = []
    real = privacy.readable_messages

    def counted(c, actor, messages):
        rows = list(messages)
        calls.append(len(rows))
        return real(c, actor, rows)

    monkeypatch.setattr(privacy, "readable_messages", counted)
    who = api.app.state.store.settings.test_identities["ana-test"]
    with api.app.state.store.read_transaction() as c:
        bots = views.recent_bots(c, api.app.state.auth, who, since="2000-01-01T00:00:00Z", limit=5, needs=[])
    ops = next(b for b in bots if b["bot"] == "ops")
    # The 41 newest lines are deleted: the card still shows the one readable line and its conversation.
    assert ops["you_said"]["text"] == "line 0"
    assert ops["conversation_id"]
    assert calls == [1]  # deleted lines are not checked at all
    assert any(b["bot"] == "ops" for b in get(api, "me/recent")["bots"])


def test_an_unreadable_newest_message_does_not_date_the_bot(api, monkeypatch):
    """Every message but the oldest is refused: the rounds go on until that one, and it dates the bot. When the newest
    passes, it is the only one checked."""
    for n in range(12):
        post(api, "chat/ops", {"text": f"line {n}"})
    with api.app.state.store.transaction() as c:
        ids = [
            r[0]
            for r in c.execute(
                "SELECT id FROM messages WHERE sender_id='human:ana' AND recipient_id='bot:ops' ORDER BY rowid"
            )
        ]
        for n, mid in enumerate(ids):
            c.execute("UPDATE messages SET created_at=? WHERE id=?", (f"2026-01-01T00:00:{n:02d}Z", mid))
    who = api.app.state.store.settings.test_identities["ana-test"]
    for readable, checked in ((ids[0], [1, 4, 7]), (ids[-1], [1])):
        calls = []

        def only(c, actor, rows, readable=readable, calls=calls):
            calls.append(len(rows))
            return [r for r in rows if r["id"] == readable]

        monkeypatch.setattr(privacy, "readable_messages", only)
        with api.app.state.store.read_transaction() as c:
            bots = views.recent_bots(c, api.app.state.auth, who, since="2000-01-01T00:00:00Z", limit=5, needs=[])
        at = f"2026-01-01T00:00:{ids.index(readable):02d}Z"
        assert next(b for b in bots if b["bot"] == "ops")["last_interaction"] == at and calls == checked
