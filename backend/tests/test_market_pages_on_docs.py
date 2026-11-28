"""Market's narrative pages are Core docs (backend/market.py, narrative pages): each page is one locked doc under
`market/`, with its own versions and search rows, and a `market_docs` row that keeps the Market name, category and
seed mark. Market's routes, the company-docs routes and the ask read and write them exactly as before."""

import importlib.util
from pathlib import Path

from backend import market as M
from backend.store import H
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.market import _librarian

MIGRATION = next((Path(__file__).parents[1] / "migrations").glob("*_market_pages_onto_docs.py"))


def migration():
    spec = importlib.util.spec_from_file_location("market_pages_onto_docs", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
        assert (
            c.execute("SELECT 1 FROM market_pages WHERE id='market/overview' AND body LIKE '%Second%'").fetchone()
            is None
        )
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
