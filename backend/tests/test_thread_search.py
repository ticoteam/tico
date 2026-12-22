"""Thread message search: the FTS5 index follows edits and deletes, carriers stay out, and a hidden thread or message is
never selected, so nothing about it shows."""

import sqlite3

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import migrations
from backend import thread_search as search

# The visibility a viewer gets in these tests: company threads only, and never a message from one actor.
THREADS = "cv.audience='company'"
MESSAGES = "m.sender_id<>'human:eve'"


def database():
    """A new database: the index, its key table and its triggers are in its schema (backend/migrations/baseline.sql)."""
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.row_factory = sqlite3.Row
    migrations.apply(c)
    c.execute(
        "INSERT INTO conversations(id, kind, subject, audience, created_at) VALUES "
        "('t-open', 'chat', 'Budget', 'company', '2026-11-01'), ('t-private', 'chat', 'Launch', 'members', '2026-11-01')"
    )
    assert search.ensure(c)
    return c


def post(c, mid, thread, body, actor="human:ana", refs=None):
    c.execute(
        "INSERT INTO messages(id, conversation_id, sender_id, body, refs, created_at) VALUES (?,?,?,?,?,?)",
        (mid, thread, actor, body, refs, f"2026-11-01T10:00:0{len(mid) % 10}Z"),
    )


def find(c, query, **kw):
    return search.search(
        c, query, thread_sql=THREADS, message_sql=MESSAGES, readable=kw.pop("readable", lambda m: True), **kw
    )


def ids(result):
    return [hit["message_id"] for hit in result["hits"]]


def test_a_new_message_is_found_with_its_thread():
    c = database()
    post(c, "m1", "t-open", "Quarterly budget review moved to Friday")
    hits = find(c, "budget review")["hits"]
    assert [(h["message_id"], h["thread_id"], h["title"]) for h in hits] == [("m1", "t-open", "Budget")]
    assert "budget" in hits[0]["excerpt"].casefold()


def test_an_edit_replaces_what_is_found():
    c = database()
    post(c, "m1", "t-open", "Quarterly budget review")
    c.execute("UPDATE messages SET body='Pricing call with Acme' WHERE id='m1'")
    assert ids(find(c, "budget")) == []
    assert ids(find(c, "pricing acme")) == ["m1"]


def test_a_tombstone_and_a_hard_delete_leave_no_hits():
    c = database()
    post(c, "m1", "t-open", "Budget notes for Acme")
    post(c, "m2", "t-open", "Budget draft two")
    c.execute("UPDATE messages SET body='', deleted_at='2026-11-01T11:00:00Z' WHERE id='m1'")
    c.execute("DELETE FROM messages WHERE id='m2'")
    assert ids(find(c, "budget")) == []
    assert c.execute("SELECT COUNT(*) FROM message_search_keys WHERE message_id='m2'").fetchone()[0] == 0


def test_a_carrier_is_never_indexed():
    c = database()
    post(c, "carrier", "t-open", "budget carrier text", refs='{"carries": "m1"}')
    assert ids(find(c, "carrier")) == []
    assert ids(find(c, "budget")) == []


def test_a_hidden_thread_or_message_is_never_selected():
    c = database()
    post(c, "private", "t-private", "Launch secret for the board")
    post(c, "eve", "t-open", "Launch plans from Eve", actor="human:eve")
    post(c, "open", "t-open", "Launch timing agreed")
    # The viewer sees one hit, and the hidden ones give no sign of themselves: no cursor, no count.
    page = find(c, "launch", limit=1)
    assert ids(page) == ["open"] and page["next_cursor"] is None
    assert find(c, "secret")["hits"] == [] and find(c, "secret")["next_cursor"] is None


def test_pages_cover_each_visible_hit_once_newest_first():
    c = database()
    for n in range(5):
        post(c, f"m{n}", "t-open", f"status update {n} for the team")
    post(c, "hidden", "t-private", "status update hidden")
    first = find(c, "status update", limit=2)
    second = find(c, "status update", limit=2, before=first["next_cursor"])
    third = find(c, "status update", limit=2, before=second["next_cursor"])
    assert ids(first) == ["m4", "m3"] and ids(second) == ["m2", "m1"] and ids(third) == ["m0"]
    assert third["next_cursor"] is None


def test_query_punctuation_never_reaches_match_as_syntax():
    c = database()
    post(c, "m1", "t-open", "Budget review")
    for query in ('NEAR(budget review)', '"budget', 'budget*', 'budget OR', ':', '', '   '):
        assert "hits" in find(c, query)
    # Parentheses and quotes are dropped, so the words still match; NEAR is just a word that no message has.
    assert ids(find(c, '(budget) "review"')) == ["m1"]
    assert ids(find(c, 'NEAR(budget review)')) == []
    assert search.match_expression('a "b" c-d') == '"a"* AND "b"* AND "c"* AND "d"*'


def test_a_hit_the_full_check_refuses_is_not_counted_paged_or_hinted_at():
    c = database()
    for n in range(9):
        post(c, f"m{n}", "t-open", "budget")
    shown = {"m8", "m6", "m1"}
    readable = lambda m: m["id"] in shown
    first = find(c, "budget", limit=2, readable=readable)
    assert ids(first) == ["m8", "m6"] and first["next_cursor"]
    second = find(c, "budget", limit=2, readable=readable, before=first["next_cursor"])
    assert ids(second) == ["m1"] and second["next_cursor"] is None
    # An exact fit has no further page, and a viewer who reads nothing gets nothing that says there was something.
    exact = find(c, "budget", limit=3, readable=readable)
    assert len(ids(exact)) == 3 and exact["next_cursor"] is None
    assert find(c, "budget", readable=lambda m: False) == {"hits": [], "next_cursor": None}


def test_a_page_past_the_scan_budget_goes_on_from_its_last_hit_and_an_empty_one_ends(monkeypatch):
    monkeypatch.setattr(search, "SCAN_BATCH", 2)
    monkeypatch.setattr(search, "SCAN_MAX", 4)
    c = database()
    for n in range(8):
        post(c, f"m{n}", "t-open", "budget")
    readable = lambda m: m["id"] in ("m7", "m1")
    first = find(c, "budget", readable=readable)
    assert ids(first) == ["m7"] and first["next_cursor"]
    assert find(c, "budget", readable=lambda m: m["id"] == "m0") == {"hits": [], "next_cursor": None}


def test_every_batch_is_decided_in_one_snapshot_primed_together_and_none_is_left_open(monkeypatch):
    """A search on a connection with no snapshot opens its own, reads the rows each batch's checks need together, and
    rolls it back at the end; a caller's own snapshot is used as it is and left open."""
    monkeypatch.setattr(search, "SCAN_BATCH", 2)
    c = database()
    for n in range(5):
        post(c, f"m{n}", "t-open", "budget")
    primed, inside = [], []
    monkeypatch.setattr(search, "_prime", lambda conn, rows: primed.append([r["id"] for r in rows]))
    found = find(c, "budget", readable=lambda m: inside.append(c.in_transaction) or True)
    assert ids(found) == ["m4", "m3", "m2", "m1", "m0"]
    assert primed == [["m4", "m3"], ["m2", "m1"], ["m0"]]
    assert inside and all(inside) and not c.in_transaction
    c.execute("BEGIN")
    assert ids(find(c, "budget", limit=1)) == ["m4"]
    assert c.in_transaction, "the caller's snapshot is the caller's to end"
    c.rollback()


def test_a_batchs_rooms_and_restricted_messages_are_primed_from_stored_rows(monkeypatch):
    from backend import task_privacy

    c = database()
    post(c, "m-plain", "t-open", "budget")
    post(c, "m-named", "t-open", "budget")
    c.execute("UPDATE messages SET restricted=CASE id WHEN 'm-plain' THEN 0 ELSE 1 END")
    rooms, messages = [], []
    monkeypatch.setattr(task_privacy, "prime_rooms", lambda conn, cids: rooms.append(set(cids)))
    monkeypatch.setattr(task_privacy, "prime_messages", lambda conn, rows: messages.append([r["id"] for r in rows]))
    assert sorted(ids(find(c, "budget"))) == ["m-named", "m-plain"]
    assert rooms == [{"t-open"}] and messages == [["m-named"]]


def test_a_common_word_reads_only_the_newest_messages_it_needs(monkeypatch):
    """The visibility SQL runs for one batch of the newest matches, not for each message that holds the word."""
    monkeypatch.setattr(search, "SCAN_BATCH", 3)
    c = database()
    for n in range(40):
        post(c, f"m{n}", "t-open", "budget")
    asked = []
    c.create_function("asked", 1, lambda mid: asked.append(mid) or 1)
    found = search.search(
        c, "budget", thread_sql=THREADS, message_sql="asked(m.id)", readable=lambda m: True, limit=2, before=None
    )
    assert ids(found) == ["m39", "m38"] and found["next_cursor"]
    assert asked == ["m39", "m38", "m37"]


def test_each_hit_shows_the_words_around_its_own_match():
    """The excerpts are read for the page's hits alone, and each stays with its message when one between is refused."""
    c = database()
    filler = " ".join(["filler"] * 60)
    for name in ("alpha", "beta", "gamma"):
        post(c, name, "t-open", f"{filler} {name} budget review {filler}")
    found = find(c, "budget", readable=lambda m: m["id"] != "beta")
    assert ids(found) == ["gamma", "alpha"]
    for hit in found["hits"]:
        assert f"{hit['message_id']} budget review" in hit["excerpt"]
        assert len(hit["excerpt"].split()) <= search.EXCERPT_WORDS + 2
