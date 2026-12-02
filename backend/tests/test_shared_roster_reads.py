"""Every bot's row (H.bots), one bot's declaration (BS.one) and the Rules Owner's page copies (counsel.page_copies)
shared between requests: read once per change, always the rows the reader's own snapshot holds."""

from backend import bot_settings as BS
from backend import counsel, hubdb, row_clock
from backend.store import H

COPIES = "FROM rule_reads r JOIN bot_files f"


def request(store, read, statement):
    """`read(c)` in a fresh read snapshot, and how many statements containing `statement` SQLite ran for it."""
    ran = []
    with store.read() as c:
        c.execute("BEGIN")
        # Set before the snapshot's first read: setting it empties the snapshot's own cache (store._pooled).
        c.set_trace_callback(lambda sql: ran.append(sql) if statement in sql else None)
        try:
            found = read(c)
        finally:
            c.set_trace_callback(None)
            c.commit()
    return found, len(ran)


def test_every_bots_row_is_shared_until_a_bot_changes_and_a_finished_turn_shows_at_once(api):
    store = api.app.state.store
    listed, ran = request(store, H.bots, row_clock.BOTS)
    with store.read() as c:
        assert listed == [dict(r) for r in c.execute("SELECT * FROM bots ORDER BY slug")]
    assert ran == 1 and request(store, H.bots, row_clock.BOTS) == (listed, 0)
    slug = listed[0]["id"]
    roster, ran = request(store, H.bot_roster, "FROM bots")
    assert ran == 1 and roster == [{k: v for k, v in b.items() if k != "last_turn_at"} for b in listed]
    with store.transaction() as c:
        turn = hubdb.turn_start(c, "bot:" + slug, slug, trigger="message", trigger_kind="message")
        hubdb.turn_finish(c, "bot:" + slug, turn["id"], "ok", "done")
        finished = c.execute("SELECT last_turn_at FROM bots WHERE id=?", (slug,)).fetchone()[0]
    after, ran = request(store, H.bots, row_clock.BOTS)
    assert ran == 1 and finished and {b["id"]: b for b in after}[slug]["last_turn_at"] == finished
    # The roster leaves the turn's time out, so the turn moved nothing it reads.
    assert request(store, H.bot_roster, "FROM bots") == (roster, 0)
    # The archived ones are picked from the shared rows H.bots read above: no statement of their own.
    assert request(store, H.archived_bots, "FROM bots") == (frozenset(), 0)
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (slug,))
        # A writer reads its own uncommitted rows.
        assert slug in H.archived_bots(c) and {b["id"]: b for b in H.bots(c)}[slug]["state"] == "archived"
        assert [b["id"] for b in H.bots(c, state="archived")] == [slug]
    assert request(store, H.archived_bots, "FROM bots") == (frozenset({slug}), 1)
    assert {b["id"]: b for b in request(store, H.bot_roster, "FROM bots")[0]}[slug]["state"] == "archived"
    # Each caller gets its own dicts.
    with store.read() as c:
        H.bots(c)[0]["slug"] = "changed"
        assert H.bots(c)[0]["slug"] != "changed"


def test_one_bots_declaration_comes_from_the_shared_roster_and_a_writer_reads_its_own(api):
    store = api.app.state.store
    with store.read() as c:
        bots = [b["id"] for b in H.bots(c)]
        direct = {bot: c.execute(BS.ONE_SQL, (bot,)).fetchone() for bot in [*bots, "nobody"]}

    def every(c):
        return {bot: BS.one(c, bot) for bot in [*bots, "nobody"]}

    found, ran = request(store, every, BS.ONE_SQL)
    assert ran == 0 and found["nobody"] is None
    for bot in bots:
        assert (found[bot][0], found[bot]["config"], dict(found[bot])) == (
            direct[bot][0],
            direct[bot]["config"],
            dict(direct[bot]),
        )
    with store.transaction() as c:
        assert BS.one(c, bots[0])["config"] == direct[bots[0]]["config"]
        BS.update(c, bots[0], {"model": "claude-opus-5-5"})
        # Its own write, not yet committed: the shared map is not this snapshot's, so it reads its row.
        assert '"claude-opus-5-5"' in BS.one(c, bots[0])[0]
    with store.read() as c:
        assert BS.one(c, bots[0])[0] == c.execute(BS.ONE_SQL, (bots[0],)).fetchone()[0]
        assert H._one(c, BS.ONE_SQL, (bots[0],)) == {"config": BS.one(c, bots[0])[0]}


def seed_copy(c, task="read-1", file="page-1"):
    now = H.now()
    c.execute(
        "INSERT INTO tasks(id,title,body,requester_id,owner_id,status,private,created_at,updated_at) "
        "VALUES(?,'Read','Copied page','human:ana','bot:counsel','open',1,?,?)",
        (task, now, now),
    )
    c.execute(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
        "VALUES(?,'ops','bot',?,'Plan','page','text/html',?,?,?)",
        (file, file, file, now, now),
    )
    c.execute("INSERT INTO pages(file_id,created_at,updated_at) VALUES(?,?,?)", (file, now, now))
    c.execute(
        "INSERT INTO rule_reads(task_id,file_id,version,requested_by,created_at) VALUES(?,?,1,'human:ana',?)",
        (task, file, now),
    )


def test_page_copies_are_shared_until_a_rule_read_its_file_page_or_task_changes(api):
    store = api.app.state.store
    with store.transaction() as c:
        seed_copy(c)
        seed_copy(c, "read-2", "page-2")
        c.execute(
            "INSERT INTO tasks(id,title,body,requester_id,owner_id,status,created_at,updated_at) "
            "VALUES('other','Other','x','human:ana','bot:ops','open',?,?)",
            (H.now(), H.now()),
        )

    def copies():
        return request(store, counsel.page_copies, COPIES)

    def changed(sql, *args):
        with store.transaction() as c:
            c.execute(sql, args)
            mine = counsel.page_copies(c)  # a writer's own rows, never the shared ones
        found, ran = copies()
        assert mine == found
        return found, ran

    found, ran = copies()
    assert ran == 1 and set(found) == {"read-1", "read-2"} and copies() == (found, 0)
    # Nothing a rule read names: shared as it was.
    assert changed("UPDATE tasks SET body='y' WHERE id='other'")[1] == 0
    assert changed("UPDATE tasks SET title='Renamed' WHERE id='read-1'")[1] == 0
    found, ran = changed("UPDATE tasks SET body=? WHERE id='read-1'", counsel.REMOVED_PAGE)
    assert ran == 1 and found["read-1"]["removed"] == 1
    found, ran = changed("UPDATE bot_files SET title='Renamed' WHERE id='page-1'")
    assert ran == 1 and found["read-1"]["page"]["title"] == "Renamed"
    found, ran = changed("UPDATE rule_reads SET version=2 WHERE task_id='read-1'")
    assert ran == 1 and found["read-1"]["version"] == 2
    found, ran = changed("DELETE FROM pages WHERE file_id='page-2'")
    assert ran == 1 and set(found) == {"read-1"}
    found, ran = changed("DELETE FROM rule_reads WHERE task_id='read-1'")
    assert ran == 1 and found == {}
    assert copies()[1] == 0
    with store.transaction() as c:
        seed_copy(c, "read-3", "page-3")
    assert set(copies()[0]) == {"read-3"}
    found, ran = changed("DELETE FROM tasks WHERE id='read-3'")
    assert ran == 1 and found == {}
