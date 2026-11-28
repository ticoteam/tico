"""Market's narrative pages move onto Core docs (backend/market.py, narrative pages). Each page becomes one locked doc
at `<page id>.md` (`market/overview.md`), with its text as version 1, and a `market_docs` row keeps what Core docs have
no column for: the Market name the routes and citations use, its category and whether it is still the seed's own text.

`market_pages` stays as it is until a later release drops it; a row left there with no `market_docs` row is still read
(market.read_page). A Core doc a person already keeps at the same path keeps it: the page takes the next free
`name-2.md`. The search parse and full-text row are made at the next start (docs.ensure_schema), as for any doc whose
parse is missing."""

import secrets

TICO = "keeper"  # hubdb_core.TICO_ACTOR: the move is Tico's, not the curator's


def free_path(conn, want):
    stem, _, ext = want.rpartition(".")
    path, n = want, 2
    while conn.execute("SELECT 1 FROM docs WHERE archived=0 AND path=? COLLATE NOCASE", (path,)).fetchone():
        path, n = f"{stem}-{n}.{ext}", n + 1
    return path


def up(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS market_docs("
        " page_id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL UNIQUE REFERENCES docs(id),"
        " category TEXT NOT NULL,"
        " seeded INTEGER NOT NULL DEFAULT 0)"
    )
    rows = conn.execute(
        "SELECT id,title,category,body,seeded,updated_at FROM market_pages "
        "WHERE id NOT IN (SELECT page_id FROM market_docs) ORDER BY id"
    ).fetchall()
    for page_id, title, category, body, seeded, updated_at in rows:
        doc_id = "doc-" + secrets.token_hex(6)
        path = free_path(conn, page_id + ".md")
        conn.execute(
            "INSERT INTO docs(id,path,title,body,locked,version,created_by_id,created_at,updated_by_id,updated_at) "
            "VALUES(?,?,?,?,1,1,?,?,?,?)",
            (doc_id, path, title, body, TICO, updated_at, TICO, updated_at),
        )
        conn.execute(
            "INSERT INTO doc_versions(doc_id,version,title,path,body,actor,created_at,note) VALUES(?,1,?,?,?,?,?,?)",
            (doc_id, title, path, body, TICO, updated_at, "Moved from the Market page store"),
        )
        conn.execute(
            "INSERT INTO market_docs(page_id,doc_id,category,seeded) VALUES(?,?,?,?)",
            (page_id, doc_id, category, 1 if seeded else 0),
        )
