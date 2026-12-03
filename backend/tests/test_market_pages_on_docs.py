"""Market's narrative pages are Core docs (backend/modules/market/market.py, narrative pages): each page is one locked doc under
`market/`, with its own versions and search rows, and a `market_docs` row that keeps the Market name, category and
seed mark. Market's routes, the company-docs routes and the ask read and write them exactly as before."""

import importlib.util
from pathlib import Path

from backend.modules.market import market as M
from backend.store import H
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.market import _librarian
from backend.tests.helpers.task_privacy_reads import sql

MIGRATION = next((Path(__file__).parents[1] / "migrations").glob("*_market_pages_onto_docs.py"))


def migration():
    spec = importlib.util.spec_from_file_location("market_pages_onto_docs", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ANA, BEN = "ana-test", "ben-test"  # the owner and a bot administrator


# Docs API calls by their full path, without backend/tests/helpers/docs.py or a bare "docs" text: scripts/pr_checks.py
# counts both as reading the docs/ pages, and every page edit would then select this file.
def route(doc_id="", *rest):
    return "/".join(("/api/v2/docs", *(p for p in (doc_id, *rest) if p)))


def call(api, method, path, body=None, who=ANA, expected=200):
    r = api.request(method, path, json=body, headers=headers(who))
    assert r.status_code == expected, (path, r.status_code, r.text)
    return r.json()


def make(api, title, body, **fields):
    return call(api, "POST", route(), {"title": title, "body": body, **fields})["doc"]


def core_doc(c, page_id):
    return c.execute(
        "SELECT d.*, m.category, m.seeded FROM market_docs m JOIN docs d ON d.id=m.doc_id WHERE m.page_id=?",
        (page_id,),
    ).fetchone()


def test_a_curator_write_is_a_locked_core_doc_with_versions_and_the_market_routes_read_it(api):
    _librarian(api)
    post(api, "market/pages/overview", {"body": "# Overview\n\nFirst read of the market."})
    post(api, "market/pages/overview", {"body": "# Overview\n\nSecond read of the market."})
    with api.app.state.store.read() as c:
        row = core_doc(c, "market/overview")
        assert row["path"] == "market/overview.md" and row["locked"] == 1 and row["archived"] == 0
        assert row["category"] == "Market / Overview" and row["seeded"] == 0
        versions = [
            v["body"] for v in c.execute("SELECT body FROM doc_versions WHERE doc_id=? ORDER BY version", (row["id"],))
        ]
        assert versions[-2:] == ["# Overview\n\nFirst read of the market.", "# Overview\n\nSecond read of the market."]
        assert row["version"] == len(versions)
        history = c.execute(
            f"SELECT {M.EVENT_COLUMNS} FROM {M.EVENTS} AND subject_type='market_document' "
            "AND subject_id='market/overview' ORDER BY created_at, id"
        ).fetchall()
        assert [h["field"] for h in history][-2:] in (["created", "body"], ["body", "body"])
        assert history[-1]["new"] == "Overview"
        mirror = c.execute("SELECT body, seeded FROM market_pages WHERE id='market/overview'").fetchone()
        assert tuple(mirror) == ("# Overview\n\nSecond read of the market.", 0)  # kept a copy until it is dropped
    assert get(api, "market/pages/overview")["body"] == "# Overview\n\nSecond read of the market."
    listed = api.get("/api/company-docs", headers=headers("ana-test")).json()["documents"]
    overview = next(d for d in listed if d["id"] == "market/overview")
    assert (
        overview["category"] == "Market / Overview" and overview["collection"] == "market" and "content" not in overview
    )
    detail = api.get("/api/company-docs/market/overview", headers=headers("ana-test")).json()
    assert detail["content"] == "# Overview\n\nSecond read of the market." and detail["fetched"] == row["updated_at"]
    assert get(api, "context/document?id=market/overview")["collection"] == "market"


def test_an_unchanged_body_writes_no_new_version_and_a_new_page_keeps_its_first_text(api):
    _librarian(api)
    with api.app.state.store.transaction() as c:
        first = M.write_page(c, M.CURATOR, "market/theses", "Theses", "# Theses\n\nOne.", "Market / Theses")
        kept = M.write_page(c, M.CURATOR, "market/theses", "Theses", "# Theses\n\nTwo.", "Market / Theses")
        assert kept["content"] == first["content"] == "# Theses\n\nOne."
        version = core_doc(c, "market/theses")["version"]
        M.write_page(c, M.CURATOR, "market/theses", "Theses", "# Theses\n\nOne.", "Market / Theses", replace=True)
        assert core_doc(c, "market/theses")["version"] == version


def test_market_search_and_the_ask_find_a_page_once(api):
    _librarian(api)
    post(api, "market/pages/theses", {"body": "# Theses\n\nZanzibarite pricing compresses margins."})
    with api.app.state.store.read() as c:
        excerpts = [e for e in M.retrieve(c, "zanzibarite pricing") if e["kind"] == "document"]
    assert [e["id"] for e in excerpts] == ["market/theses"]
    found = get(api, "context/search?q=zanzibarite")["results"]
    assert [(r["id"], r["collection"]) for r in found] == [("market/theses", "market")]
    in_docs = get(api, "context/search?q=zanzibarite&source=docs")["results"]
    assert [r["path"] for r in in_docs] == ["market/theses.md"]


def test_a_cited_document_must_be_a_market_page(api):
    _librarian(api)
    with api.app.state.store.transaction() as c:
        M.write_page(c, M.CURATOR, "market/channels", "Channels", "# Channels", "Market / Channels")
        assert c.execute("SELECT 1 FROM docs WHERE path='market/channels.md'").fetchone()
        assert M._has_page(c, "market/channels") and not M._has_page(c, "market/nowhere")


def test_rows_an_older_release_left_in_market_pages_are_read_then_moved_into_core_docs(api):
    """A row in the old table with no Core doc reads as before; the migration moves it, keeping its text, category,
    seed mark and time, and a Core doc already at that path keeps it (the moved page takes the next free one)."""
    _librarian(api)
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("DELETE FROM market_docs")
        c.execute("DELETE FROM market_pages")
        for page_id, seeded in (("market/structure-and-size", 0), ("market/channels", 1)):
            c.execute(
                "INSERT INTO market_pages(id,title,category,body,seeded,updated_at) VALUES(?,?,?,?,?,?)",
                (page_id, "Old " + page_id, "Market / Old", "Old text of " + page_id, seeded, "2026-10-01T00:00:00Z"),
            )
        c.execute(
            "INSERT INTO docs(id,path,title,body,created_by_id,created_at,updated_by_id,updated_at) "
            "VALUES('doc-aaaaaaaaaaaa','market/channels.md','A person''s doc','Theirs','human:ana',?,'human:ana',?)",
            (H.now(), H.now()),
        )
        old = M.read_page(c, "market/channels")
        assert old and old["content"] == "Old text of market/channels" and old["seeded"] is True
        assert {p["id"] for p in M.list_pages(c)} == {"market/structure-and-size", "market/channels"}
        before = {p["id"]: p for p in M.list_pages(c)}
        migration().up(c)
        migration().up(c)  # a second run moves nothing twice
        assert c.execute("SELECT COUNT(*) FROM market_docs").fetchone()[0] == 2
        after = {p["id"]: p for p in M.list_pages(c)}
        assert after == before
        moved = core_doc(c, "market/channels")
        assert moved["path"] == "market/channels-2.md" and moved["locked"] == 1 and moved["seeded"] == 1
        assert moved["updated_at"] == "2026-10-01T00:00:00Z"
        assert c.execute("SELECT body FROM docs WHERE id='doc-aaaaaaaaaaaa'").fetchone()["body"] == "Theirs"
        assert c.execute("SELECT COUNT(*) FROM doc_versions WHERE doc_id=?", (moved["id"],)).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM market_pages").fetchone()[0] == 2  # the old table stays for now
        M.write_page(c, M.CURATOR, "market/channels", "Channels", "New text", "Market / Channels", replace=True)
        assert M.read_page(c, "market/channels")["content"] == "New text"
        assert core_doc(c, "market/channels")["seeded"] == 0


def test_a_page_archived_in_docs_is_gone_from_market_until_the_curator_writes_it_again(api):
    _librarian(api)
    with api.app.state.store.transaction() as c:
        M.write_page(c, M.CURATOR, "market/open-questions", "Open questions", "# Q", "Market / Questions")
        c.execute("UPDATE docs SET archived=1 WHERE path='market/open-questions.md'")
        assert M.read_page(c, "market/open-questions") is None
        M.write_page(
            c, M.CURATOR, "market/open-questions", "Open questions", "# Q2", "Market / Questions", replace=True
        )
        assert M.read_page(c, "market/open-questions")["content"] == "# Q2"
        assert core_doc(c, "market/open-questions")["archived"] == 0


def test_an_archived_page_whose_path_another_doc_took_survives_a_restart_and_restores_at_a_free_path(api):
    """Review finding: the seed brought an archived page back at its old path, and the live-path index failed the
    start once another doc held it. The seed leaves it archived; the curator's next write restores it elsewhere."""
    _librarian(api)
    store = api.app.state.store
    with store.transaction() as c:
        M.seed_pages(c)
        M.write_page(
            c, M.CURATOR, "market/theses", "Theses", "# Theses\n\nThe curator's.", "Market / Theses", replace=True
        )
        c.execute("UPDATE docs SET archived=1 WHERE path='market/theses.md'")
    with store.transaction() as c:
        assert "market/theses" not in M.seed_pages(c)  # a start with the path still free
        assert core_doc(c, "market/theses")["body"] == "# Theses\n\nThe curator's."
    make(api, "Theses", "A person's theses.", path="market/theses.md")
    with store.transaction() as c:
        assert "market/theses" not in M.seed_pages(c)
        assert M.read_page(c, "market/theses") is None and core_doc(c, "market/theses")["archived"] == 1
        M.write_page(c, M.CURATOR, "market/theses", "Theses", "# Theses\n\nBack.", "Market / Theses", replace=True)
        back = core_doc(c, "market/theses")
        assert back["archived"] == 0 and back["path"] == "market/theses-2.md"
        assert M.read_page(c, "market/theses")["content"] == "# Theses\n\nBack."
        mine = c.execute("SELECT body FROM docs WHERE path='market/theses.md' AND archived=0").fetchone()
        assert mine["body"] == "A person's theses."


def test_the_docs_routes_cannot_change_a_market_page_so_markets_writers_and_history_always_apply(api):
    """Review finding: a bot administrator Market refuses could edit, unlock, archive or restore a page's doc through
    Docs, skipping Market's writers rule and history. Every Docs write to it is refused; reading it is not."""
    _librarian(api)
    post(api, "market/pages/overview", {"body": "# Overview\n\nThe curator's text."})
    post(api, "market/pages/overview", {"body": "# Overview\n\nThe curator's second text."})
    with api.app.state.store.read() as c:
        row = core_doc(c, "market/overview")
        events = c.execute(f"SELECT COUNT(*) FROM {M.EVENTS} AND subject_id='market/overview'").fetchone()[0]
    post(api, "market/pages/overview", {"body": "# Overview\n\nBen's text."}, token=BEN, expected=403)
    for who in (BEN, ANA):
        for fields in ({"body": "Edited in Docs."}, {"locked": False}, {"archived": True}, {"path": "elsewhere.md"}):
            refused = call(api, "PATCH", route(row["id"]), {"version": row["version"], **fields}, who, 409)
            assert refused["error"]["code"] == "managed", fields
        call(api, "POST", route(row["id"], "restore"), {"version": 1}, who, 409)
    assert call(api, "GET", route(row["id"]), who=BEN)["doc"]["body"] == "# Overview\n\nThe curator's second text."
    with api.app.state.store.read() as c:
        after = core_doc(c, "market/overview")
        assert (after["version"], after["locked"], after["archived"]) == (row["version"], 1, 0)
        assert c.execute(f"SELECT COUNT(*) FROM {M.EVENTS} AND subject_id='market/overview'").fetchone()[0] == events


def test_docs_search_leaves_skipped_docs_out_before_ranking(api):
    """Review finding: the combined search dropped market docs after Core ranked and cut them, in a second read."""
    _librarian(api)
    post(api, "market/pages/theses", {"body": "# Theses\n\nQuixotic quokka pricing."})
    team = make(api, "Notes", "A quokka.")
    with api.app.state.store.read() as c:
        pages = M.page_doc_ids(c)
        assert [h["id"] for h in api.app.state.docs.find(c, "quixotic quokka", 1)] != [team["id"]]
        assert [h["id"] for h in api.app.state.docs.find(c, "quixotic quokka", 1, skip=pages)] == [team["id"]]
    found = get(api, "context/search?q=quokka&limit=2")["results"]
    assert sorted((r["id"], r["collection"]) for r in found) == sorted(
        [(team["id"], "docs"), ("market/theses", "market")]
    )


def test_the_sql_tool_and_the_setup_check_read_the_pages_market_serves(api):
    """Review finding: the SQL tool's market_pages and the Market setup check read older state than Market's routes.
    market_pages is kept a copy of every write; the setup check reads live Core pages and unmoved old rows."""
    from backend.setup_gaps import MARKET_PAGE_WRITTEN, _one

    _librarian(api)
    post(api, "market/pages/channels", {"body": "# Channels\n\nNew in Core."})
    assert sql(api, "SELECT body, seeded FROM market_pages WHERE id='market/channels'") == [
        ["# Channels\n\nNew in Core.", 0]
    ]
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM entities")
        c.execute("UPDATE market_docs SET seeded=1 WHERE page_id!='market/channels'")
        assert _one(c, MARKET_PAGE_WRITTEN)
        c.execute(
            "UPDATE docs SET archived=1 WHERE id=(SELECT doc_id FROM market_docs WHERE page_id='market/channels')"
        )
        assert not _one(c, MARKET_PAGE_WRITTEN)  # an archived page is not a written one
        c.execute(
            "INSERT INTO market_pages(id,title,category,body,seeded,updated_at) VALUES('market/old','Old','Old','x',0,?)",
            (H.now(),),
        )
        assert _one(c, MARKET_PAGE_WRITTEN)  # an old row not yet moved still counts


def test_a_page_written_while_a_combined_search_runs_is_listed_at_most_once(api, monkeypatch):
    """Review finding: the search read Market's doc ids, then Core docs and Market pages, each in its own read; a page
    committed in between was in both lists. The search reads one snapshot now."""
    _librarian(api)
    post(api, "market/pages/theses", {"body": "# Theses\n\nWombat pricing."})
    real = M.page_doc_ids  # context search reaches it through Market's hook (backend/area_hooks.py), as it runs

    def page_doc_ids_then_a_write(c):
        ids = real(c)
        with api.app.state.store.transaction() as w:
            M.write_page(
                w, M.CURATOR, "market/channels", "Channels", "# Channels\n\nWombat resellers.", "Market / Channels"
            )
        return ids

    monkeypatch.setattr(M, "page_doc_ids", page_doc_ids_then_a_write)
    found = [(r["id"], r["collection"]) for r in get(api, "context/search?q=wombat")["results"]]
    monkeypatch.undo()
    assert ("market/theses", "market") in found and len(found) == len(set(r[0] for r in found))
    with api.app.state.store.read() as c:
        channels = core_doc(c, "market/channels")["id"]
    assert all(rid != channels for rid, _ in found)
    later = [(r["id"], r["collection"]) for r in get(api, "context/search?q=wombat")["results"]]
    assert sorted(later) == [("market/channels", "market"), ("market/theses", "market")]
