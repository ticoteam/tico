"""Message search, the read-dependency sweep, org-rule matching, held writes and page identities each do work that
follows what was asked, not how much history the server holds, and answer as reading everything would. Work is counted
in SQLite's own virtual machine steps and in statements, which do not vary with the computer. Synthetic rows only."""

import json
import threading
from types import SimpleNamespace

import pytest

from backend import bot_settings as BS
from backend import files, org_rule_check, org_rules, read_deps, task_match, thread_search
from backend.store import H, encode
from backend.tests.helpers.api import post
from backend.tests.helpers.org_rules import builtin_off, org, rule
from backend.tests.helpers.thread_seed import hold

STEP = 10  # SQLite calls the progress handler once every this many virtual machine steps


def measured(c, work):
    """(what `work` returns, the virtual machine steps it ran, its statements). Installing the callbacks empties the
    snapshot's cache, so `work` starts from a new snapshot's: what it reads twice it must do inside one `work`."""
    ticks, statements = [0], []

    def tick():
        ticks[0] += 1

    c.set_progress_handler(tick, STEP)
    c.set_trace_callback(statements.append)
    try:
        found = work()
    finally:
        c.set_progress_handler(None, 0)
        c.set_trace_callback(None)
    return found, ticks[0] * STEP, statements


# Message search


def history(c, first, count, body="Budget review", refs=None):
    c.execute(
        "INSERT OR IGNORE INTO conversations(id,kind,subject,audience,created_at) "
        "VALUES('history','chat','History','company','2026-11-01')"
    )
    c.executemany(
        "INSERT INTO messages(id,conversation_id,sender_id,kind,body,refs,created_at) "
        "VALUES(?,'history',?,'say',?,?,'2026-11-01T10:00:00Z')",
        [
            (f"h-{i:06}", "human:eve" if i % 7 == 0 else "human:ana", f"{body} {i}", refs and refs(i))
            for i in range(first, first + count)
        ],
    )


def search(c, before=None, limit=20):
    return thread_search.search(
        c,
        "budget",
        thread_sql="cv.audience='company'",
        message_sql="m.sender_id<>'human:eve'",
        readable=lambda m: not m["id"].endswith("3"),
        limit=limit,
        before=before,
    )


def by_full_read(c, limit=20):
    """Every page of `search`'s ids, worked out by reading and sorting every match."""
    rows = c.execute(
        "SELECT m.id, m.sender_id FROM message_search_keys k JOIN messages m ON m.id=k.message_id "
        "WHERE m.body LIKE '%budget%' ORDER BY k.id DESC"
    ).fetchall()
    found = [r[0] for r in rows if r[1] != "human:eve" and not r[0].endswith("3")]
    return [found[i : i + limit] for i in range(0, len(found), limit)]


def test_a_search_page_costs_the_same_however_long_the_history_and_pages_hold_every_match_once(api):
    store = api.app.state.store
    with store.transaction() as c:
        history(c, 0, 400)
        assert thread_search.ensure(c)
    with store.read_transaction() as c:
        _, short, _ = measured(c, lambda: search(c))
    with store.transaction() as c:
        history(c, 400, 4000)
    with store.read_transaction() as c:
        first, long, _ = measured(c, lambda: search(c))
        (_, deep, _) = measured(c, lambda: search(c, before=first["next_cursor"]))
        pages, page = [], first
        while page["hits"]:
            pages.append([h["message_id"] for h in page["hits"]])
            if page["next_cursor"] is None:
                break
            page = search(c, before=page["next_cursor"])
        assert pages == by_full_read(c)
    assert long < 1.5 * short and deep < 1.5 * short, (short, long, deep)


def test_a_broad_word_reads_the_index_only_as_far_as_the_requests_asked_for(api, monkeypatch):
    """A word in most messages: which path it takes needs BROAD + 1 rows, and the hits are those of the whole index."""
    store = api.app.state.store
    with store.transaction() as c:
        history(c, 0, 3000, refs=lambda i: encode({"task": f"task-{i}", "request": True}) if i % 100 == 0 else None)
        history(c, 3000, 1, body="Nothing here", refs=lambda i: encode({"task": "task-2900", "request": True}))
        assert thread_search.ensure(c)
    asked = [f"task-{i}" for i in range(0, 3001, 50)]
    with store.read_transaction() as c:
        expected = list(thread_search.Requests(c, "budget").hits(asked))
        assert [tid for tid, _ in expected] == [f"task-{i}" for i in range(0, 3000, 100)]
        monkeypatch.setattr(thread_search, "BROAD", 10)
        broad = thread_search.Requests(c, "budget")
        assert broad.tasks() is None
        keys = broad.keys
        assert keys is not None and len(keys) == 11
        # The first batch reads the index to its own newest request, a later one only what lies past that.
        monkeypatch.setattr(thread_search, "REQUEST_BATCH", 4)
        batches = broad.hit_batches(asked)
        found = list(next(batches))
        assert len(keys) < 1000
        for batch in batches:
            found += batch
        assert found == expected
        assert len(keys) == 3000 and list(keys) == sorted(set(keys))


def test_the_tasks_a_search_keeps_are_the_same_and_labels_are_read_once(api):
    ids = {}
    for title, labels in (("Alpha plan", []), ("Other work", ["alphabet"]), ("Third thing", ["zeta"])):
        body = {"owner": "ben", "title": title, "body": "b", "labels": labels}
        ids[title] = post(api, "tasks", body)["id"]
    with api.app.state.store.read_transaction() as c:

        def kept(words):
            sql, args = task_match.text_sql(c, words)
            return sql, {r[0] for r in c.execute(f"SELECT id FROM tasks WHERE {sql}", args)} & set(ids.values())

        def both():
            return kept(["alpha"]), kept(["third"]), kept(["alpha", "work"])

        (labelled, unlabelled, two), _, statements = measured(c, both)
    assert labelled[1] == {ids["Alpha plan"], ids["Other work"]} and two[1] == {ids["Other work"]}
    assert unlabelled[1] == {ids["Third thing"]}
    assert "task_tags" in labelled[0] and "task_tags" not in unlabelled[0]
    assert len([s for s in statements if "FROM tags" in s]) == 1


# The read-dependency sweep


def unwalked(store, count):
    """History no pass has walked and no queue names, as an older server left it."""
    with store.transaction() as c:
        history(c, 0, count)
    with store.read() as c:
        read_deps.sweep(c)
    with store.transaction() as c:
        for table in ("read_deps", "read_index"):
            c.execute(f"DELETE FROM {table} WHERE key LIKE 'm:h-%'")
        c.execute("DELETE FROM read_dirty")


def walked(c):
    return [r[0] for r in c.execute("SELECT key FROM read_index WHERE key LIKE 'm:h-%' ORDER BY key")]


def stop_after(monkeypatch, keys):
    """A stop signal that is set once `keys` rows were settled, and the keys settled."""
    stop, settled, original = threading.Event(), [], read_deps.settle

    def settle(conn, part, walk=None):
        found = original(conn, part, walk)
        settled.extend(part)
        if len(settled) >= keys:
            stop.set()
        return found

    monkeypatch.setattr(read_deps, "settle", settle)
    return stop, settled


def test_a_search_cut_short_goes_on_after_a_restart_from_the_last_page_it_settled(api, monkeypatch):
    store = api.app.state.store
    unwalked(store, 60)
    monkeypatch.setattr(read_deps, "SAVE_SECONDS", 0)
    with monkeypatch.context() as first:
        stop, before = stop_after(first, 35)
        with store.read() as c:
            read_deps.sweep(c, batch=5, span=10, stop=stop, searched={})
    with store.read() as c:  # a new server: what it knows is what was stored
        kept = read_deps._load_searched(c)
        assert isinstance(kept["messages"], str) and "m:" + kept["messages"] in before
        assert 0 < len(walked(c)) < 60
    with monkeypatch.context() as second:
        _, after = stop_after(second, 10**9)
        with store.read() as c:
            _, _, statements = measured(c, lambda: read_deps.sweep(c, batch=5, span=10, searched=kept))
            assert walked(c) == [f"m:h-{i:06}" for i in range(60)]
            top = c.execute("SELECT max(rowid) FROM messages").fetchone()[0]
    assert not set(before) & set(after)
    pages = [s for s in statements if "FROM messages t WHERE id" in s]
    assert pages and all("id>'h-" in s for s in pages)
    assert kept["messages"] == top


def test_a_stored_place_whose_walk_is_gone_is_not_trusted(api, monkeypatch):
    store = api.app.state.store
    unwalked(store, 20)
    monkeypatch.setattr(read_deps, "SAVE_SECONDS", 0)
    stop, _ = stop_after(monkeypatch, 10)
    with store.read() as c:
        read_deps.sweep(c, batch=5, span=5, stop=stop, searched={})
        assert "messages" in read_deps._load_searched(c)
    with store.transaction() as c:
        c.execute("DELETE FROM read_deps")
    with store.read() as c:
        assert "messages" not in read_deps._load_searched(c)


def test_each_search_statement_is_bounded_by_its_page(api):
    store = api.app.state.store
    with store.transaction() as c:
        history(c, 0, 1200)
    with store.read() as c:
        read_deps.sweep(c)
        assert c.execute("SELECT count(*) FROM read_dirty").fetchone()[0] == 0
        top = c.execute("SELECT max(rowid) FROM messages").fetchone()[0]
        total = c.execute("SELECT count(*) FROM messages").fetchone()[0]
        for after in (0, 1):  # by id from the start, and by rowid past the rows already searched
            pages = read_deps._unwalked(c, "messages", "m:", after, top, 100)
            one, small, first = measured(c, lambda: next(pages))
            pages = read_deps._unwalked(c, "messages", "m:", after, top, 1000)
            _, large, _ = measured(c, lambda: next(pages))
            assert one[1] == [] and len(first) == 1
            assert 5 * small < large
            everything, _, statements = measured(
                c, lambda: list(read_deps._unwalked(c, "messages", "m:", after, top, 100))
            )
            assert not any(keys for _, keys in everything)
            assert len(statements) <= total // 100 + 2


# Org rules


def test_matching_a_write_reads_no_rule_source_and_each_part_of_the_roster_once(api):
    org(api)
    support = rule(api, {"kind": "internal", "text": "Log every refund.", "who": {"groups": ["support"]}})["id"]
    store = api.app.state.store

    def matched(c):
        return [r["id"] for r in org_rules.matching(c, "bot:finance", ["human:cara", "bot:ops"])]

    with store.transaction() as c:
        # The write moves the connection's change count, as a post does before it is matched.
        c.execute("INSERT INTO registry_metadata VALUES('w8b','1')")
        ids, _, statements = measured(c, lambda: [matched(c) for _ in range(4)])
        assert ids == [ids[0]] * 4 and support in ids[0]
        assert not [s for s in statements if "FROM entities" in s or "FROM bots" in s]
        assert len([s for s in statements if "key='people'" in s]) <= 1
        # A change of group in the same write is seen at once.
        c.execute("UPDATE bot_config SET team='product' WHERE bot='finance'")
        BS.update(c, "finance", {"team": "product"})
        assert support not in matched(c)


def test_a_rules_context_holds_what_reading_it_whole_did_and_keeps_each_readers_own_notes_apart(api):
    org(api)
    with api.app.state.store.read_transaction() as c:
        ctx, other = org_rules._ctx(c), org_rules._ctx(c)
        assert ctx and other  # `ctx or _ctx(c)`: one that has read nothing is still used
        bots = c.execute("SELECT id, slug, display_name FROM bots").fetchall()
        sources = org_rules.ES.rule_sources(c)
        roster = org_rules.G._roster(c)
        whole = {
            "roster": roster,
            "configs": org_rules.G._configs(c),
            "people": roster["people"],
            "groups": {"support": "Support", "support-tier-2": "Support Tier 2"},
            "bots": {r["id"]: r["display_name"] or r["slug"] for r in bots},
            "bot_slugs": {r["slug"]: r["id"] for r in bots},
            "sources": {r["id"]: {"id": r["id"], "name": r["name"], "kind": r["kind"]} for r in sources},
        }
        assert {part: ctx[part] for part in whole} == whole
        ctx["readable"] = {"ana": True}
        assert "readable" not in other
        with pytest.raises(KeyError):
            other["readable"]


# Held writes


def test_with_nothing_held_a_person_costs_one_statement_a_snapshot(api):
    hold(api, state="sent")
    ana = SimpleNamespace(actor="human:ana", via="", task_actor="", role="person")
    with api.app.state.store.read_transaction() as c:
        found, _, statements = measured(
            c, lambda: [org_rule_check.held_for(c, ana, ("reply", "threads")) for _ in range(3)]
        )
    assert found == [[], [], []]
    assert len(statements) == 1 and "org_rule_holds" in statements[0]


def bots_below_by_sql(c, person):
    """The org chart below `person`, one query of the two places `reports_to` is kept a level."""
    found, frontier, seen = [], [person], {person}
    while frontier:
        rows = c.execute(
            f"SELECT bc.bot FROM bot_config bc {BS.JOIN} WHERE bc.reports_to IN (SELECT value FROM json_each(?1)) OR "
            "(COALESCE(bc.reports_to,'')='' AND json_extract(s.extra,'$.reports_to') IN "
            "(SELECT value FROM json_each(?1)))",
            (json.dumps(frontier),),
        ).fetchall()
        frontier = [r[0] for r in rows if r[0] not in seen]
        seen.update(frontier)
        found += frontier
    return sorted(f"bot:{b}" for b in found)


def test_the_bots_below_a_person_are_those_of_the_org_chart_without_a_query_a_level(api):
    store = api.app.state.store
    chart = [
        ("lead", "human:ben", {}),
        ("by-settings", "", {"reports_to": "human:ben"}),
        ("column-wins", "human:cara", {"reports_to": "human:ben"}),
        ("under", "lead", {}),
        ("deeper", None, {"reports_to": "under"}),
        ("loop-a", "loop-b", {}),
        ("loop-b", "loop-a", {}),
        ("nobody", "", {}),
    ]
    with store.transaction() as c:
        for bot, above, extra in chart:
            c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,'active')", (bot, bot, bot))
            c.execute("INSERT INTO bot_config(bot,team,owner_id,reports_to) VALUES(?,'','ana',?)", (bot, above))
            BS.write(c, bot, extra)
    people = ("human:ben", "human:cara", "human:ana", "loop-a", "human:nobody")
    with store.read_transaction() as c:
        expected = {p: bots_below_by_sql(c, p) for p in people}
        assert {"bot:lead", "bot:by-settings", "bot:under", "bot:deeper"} <= set(expected["human:ben"])
        assert "bot:column-wins" in expected["human:cara"] and "bot:column-wins" not in expected["human:ben"]
        assert {p: sorted(org_rule_check._bots_below(c, p)) for p in people} == expected
        _, _, statements = measured(c, lambda: [org_rule_check._bots_below(c, p) for p in people])
        assert not [s for s in statements if "bot_config" in s]  # the chart is shared between snapshots
    # A write that moves a bot sees its own chart, before it commits.
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:cara' WHERE bot='lead'")
        assert sorted(org_rule_check._bots_below(c, "human:cara")) == bots_below_by_sql(c, "human:cara")
        assert "bot:lead" in org_rule_check._bots_below(c, "human:cara")


def test_a_hold_made_in_a_write_is_listed_by_that_write(api):
    ana = SimpleNamespace(actor="human:ana", via="", task_actor="", role="person")
    with api.app.state.store.transaction() as c:
        assert org_rule_check.held_for(c, ana, ("reply",)) == []
        c.execute(
            "INSERT INTO org_rule_holds(id,operation,payload,author,nonce,state,reviewer,created_at) "
            "VALUES('held-1','reply','{}','bot:finance','n','held','human:ana',?)",
            (H.now(),),
        )
        assert [h["id"] for h in org_rule_check.held_for(c, ana, ("reply",))] == ["held-1"]


# Page identities


def digest_of(n):
    return f"{n:064x}"


def pages(c, first, count):
    now = H.now()
    for i in range(first, first + count):
        # Pages share bytes in pairs, one of each fourth pair is deleted, and some have previews and a source.
        page, digest = f"page-{i:05}", digest_of(i // 2)
        for blob in (f"blob-{i:05}", f"poster-{i:05}", f"thumb-{i:05}"):
            c.execute(
                "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
                "VALUES(?,'bot:ops',?,1,'page.html','text/html',?)",
                (blob, f"{blob}-bytes", now),
            )
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,state,current_version,"
            "first_activity_at,last_activity_at) VALUES(?,'ops','bot',?,'Page','page','text/html',?,?,1,?,?)",
            (page, f"{page}.html", f"{page}.html", "deleted" if i % 8 == 0 else "ready", now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,audience,own_permissions,created_at,updated_at) VALUES(?,?,1,?,?)",
            (page, encode({"everyone": True}), now, now),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,poster_blob_id,thumb_blob_id,digest,source_digest,"
            "size,name,mime,actor,created_at) VALUES(?,1,?,?,?,?,?,1,'page.html','text/html','bot:ops',?)",
            (page, f"blob-{i:05}", f"poster-{i:05}", f"thumb-{i:05}", digest, digest_of(9000 + i // 3), now),
        )
        c.execute("INSERT INTO page_identities(identity,file_id) VALUES(?,?)", (f"purged-{i // 2:05}", page))


def test_page_identities_in_a_write_are_those_of_the_whole_map(api):
    store = api.app.state.store
    with store.transaction() as c:
        pages(c, 0, 24)
        whole = dict(files._build_page_identities(c))
        assert {"page-00000", "blob-00001", "poster-00001", "thumb-00001", digest_of(9000), "purged-00000"} <= set(
            whole
        )
        asked = [*whole, digest_of(4), "no-such-identity"]
        assert files.page_identities(c, asked) == whole
        for identity in asked:  # one at a time, as a write asks, whatever this snapshot already looked up
            assert files.page_identities(c, [identity]) == ({identity: whole[identity]} if identity in whole else {})
        # The page's next version, in the same write: its new bytes are found and nothing looked up before is kept.
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES('page-00005',2,'blob-00006',?,1,'page.html','text/html','bot:ops',?)",
            (digest_of(77), H.now()),
        )
        c.execute("UPDATE bot_files SET state='deleted' WHERE id='page-00003'")
        whole = dict(files._build_page_identities(c))
        assert whole[digest_of(77)] == {"page-00005"}
        assert files.page_identities(c, [*asked, digest_of(77)]) == whole
    with store.read_transaction() as c:
        assert files.page_identities(c, [*asked, digest_of(77)]) == whole


def test_a_write_looks_up_its_own_page_identities_however_many_pages_there_are(api):
    store = api.app.state.store
    with store.transaction() as c:
        pages(c, 0, 20)
        _, few, _ = measured(c, lambda: files.page_identities(c, ["blob-00001", digest_of(1)]))
        pages(c, 20, 400)
        found, many, _ = measured(c, lambda: files.page_identities(c, ["blob-00001", digest_of(1)]))
        assert found == {"blob-00001": {"page-00001"}, digest_of(1): {"page-00002", "page-00003"}}
        _, whole, _ = measured(c, lambda: files._build_page_identities(c))
        ask = ["digest", "blob-00001"]
        _, _, once = measured(c, lambda: files.page_identities(c, ask))
        _, _, thrice = measured(c, lambda: [files.page_identities(c, ask) for _ in range(3)])
        assert len(thrice) == len(once)  # looked up once a snapshot
    assert many < 1.5 * few and 10 * many < whole, (few, many, whole)


def test_no_identity_asks_nothing(api):
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO registry_metadata VALUES('w8b','1')")
        found, _, statements = measured(c, lambda: files.page_identities(c, ["", None, 7]))
    assert found == {} and statements == []
