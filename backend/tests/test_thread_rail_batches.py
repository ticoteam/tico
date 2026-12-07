"""The Threads rail's batched per-message checks keep to what the reader may read: a reply whose run read a page now
refused stays hidden, and a post in a sub-thread the reader may not read does not bring its finished task back, with
priming and without. Fictional people only: ana (owner), ben (bot admin) and cara."""

from backend import read_cache, thread_rail, threads
from backend.store import H
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import get, headers  # noqa: F401  (the fixture and its helper)
from backend.tests.helpers.files import turn
from backend.tests.helpers.pages import page
from backend.tests.helpers.thread_rail_batches import (  # noqa: F401  (the runner fixture)
    EARLIER,
    bot_reply,
    home as _home,
    runner,
    seed_finished_task_replies,
    seed_replies,
)


def _home_count(api, home_id, token="ben-test"):
    rows = [r for r in get(api, "threads/rail", token)["unread"] if r["id"] == home_id]
    return rows[0]["new_count"] if rows else 0


def test_a_reply_whose_run_read_a_refused_page_stays_hidden_on_every_load(api, monkeypatch):
    """AC-2 (spec P09): a reply inherits the file refusal of what its run read (task_privacy.attempt_pages_readable).
    With the page deleted after the run, that reply is hidden on the first load after a provenance change (runs primed
    whole) and on the loads after it (only the runs' messages primed), the same as with no priming at all; and again
    once the Home holds shared-room history, where every message takes the whole check."""
    _, attempt = turn(api)
    fid = page(api, attempt).json()["page"]["file_id"]
    home = _home(api, "bot:ops")
    seed_replies(api, home["id"], 3, "pg")
    with api.app.state.store.transaction() as c:
        named = threads.post(c, "human:ben", home["id"], "See the page", refs={"target": {"file": fid}})
        c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES('run-pg-0',?)", (named["id"],))
        c.execute("UPDATE bot_files SET state='deleted' WHERE id=?", (fid,))
    primed = thread_rail._prime

    def loads():
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE provenance_clock SET value=value+1 WHERE id=1")
        return [_home_count(api, home["id"]) for _ in range(3)]

    for legacy in (False, True):
        if legacy:
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE messages SET legacy_audience='shared:ops', restricted=1 WHERE id=?", (named["id"],))
        monkeypatch.setattr(thread_rail, "_prime", primed)
        batched = loads()
        monkeypatch.setattr(thread_rail, "_prime", lambda c, rows: None)
        alone = loads()
        assert batched == alone, (legacy, batched, alone)
        assert batched == [2, 2, 2], (legacy, batched)  # the reply whose run read the deleted page is hidden


def _revived(api, actor):
    with api.app.state.store.read_transaction() as c:
        return threads.revived_roots(c, threads.actor_viewer(c, actor))


def test_a_post_in_a_sub_thread_the_reader_may_not_read_does_not_bring_its_task_back(api, monkeypatch):
    """A sub-thread can be narrower than its root (its own task), and the batched revival check reads each post's own
    thread: Ben may read the finished task's root but not the sub-thread that names Ana's private task, so a bot's post
    there after the finish brings the root back for Ana and not for him, with priming and without."""
    with api.app.state.store.transaction() as c:
        secret = H.task_create(c, "human:ana", "Private", "Secret", "human:ana", private=True, lint=False)
        # No body: it would be a first chat message after the backdated finish (see seed_finished_task_replies).
        task = H.task_create(c, "human:ana", "Finished sub", "", "human:ben", lint=False)
        [root] = c.execute(
            "SELECT id FROM conversations WHERE task_id=? AND parent_id IS NULL", (task["id"],)
        ).fetchone()
        asked = threads.post(c, "human:ben", root, "Status?")
        H.task_done(c, "human:ana", task["id"], "Done.", seen_version=H.task(c, task["id"])["version"])
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (EARLIER, asked["id"]))
        c.execute("UPDATE history_events SET created_at=? WHERE subject_id=?", (EARLIER, task["id"]))
        side = threads.sub_thread(c, "human:ana", asked["id"])["id"]
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (secret["id"], side))
        bot_reply(c, "ops", side, "sub", asked, task_id=task["id"])
        c.execute("UPDATE messages SET restricted=1")
    batched = {a: _revived(api, a) for a in ("human:ben", "human:ana")}
    monkeypatch.setattr(read_cache, "cache", lambda c: None)
    assert {a: _revived(api, a) for a in batched} == batched
    assert root not in batched["human:ben"] and root in batched["human:ana"], batched
