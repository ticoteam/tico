"""Lint & runtime guard for Directory entity visibility (referenced by backend/entities/visible.py).

Keeps backend/sql.py from ever exposing `entities` or `entity_links` with an unrestricted `"1"` predicate or a raw
base-table SQLite authorizer bypass, and proves restricted entity sources stay hidden via POST /api/v2/sql.
"""

from pathlib import Path
import re

from backend import sql as hub_sql
from backend.tests.helpers.api import headers


ROOT = Path(__file__).resolve().parents[2]


def test_sql_never_exposes_entities_or_entity_links_unfiltered():
    src = (ROOT / "backend" / "sql.py").read_text(encoding="utf-8")
    assert not re.search(r'"entities"\s*:\s*"1"', src), "entities SQL view must enforce entities.visible"
    assert not re.search(r'"entity_links"\s*:\s*"1"', src), "entity_links SQL view must filter by visible entities"
    # A raw base-table authorizer bypass, if one is ever added, must never name entities/entity_links.
    bypass = re.search(r"if table in \{([^}]+)\}:\s*return sqlite3\.SQLITE_OK", src, re.DOTALL)
    allowed = bypass.group(1) if bypass else ""
    assert '"entities"' not in allowed
    assert '"entity_links"' not in allowed


def test_sql_hides_restricted_directory_entities_and_links(api):
    store = api.app.state.store
    # Base fixture has ana-test (owner) and ben-test (admin, sees SQL). Create a restricted note_me entity for ana.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO entities(id, type, name, created_by, created_at, updated_at) VALUES "
            "('ent-open', 'company', 'Open Corp', 'system', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),"
            "('ent-secret', 'person', 'Secret Contact', 'system', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO entity_sources(id, entity_id, source_type, source_id, visibility, created_at) VALUES "
            "('src-secret', 'ent-secret', 'note_me', 'human:ana', 'restricted', '2026-01-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO entity_links(id, from_entity_id, link_key, to_entity_id, created_by, created_at, updated_at) VALUES "
            "('lnk-secret', 'ent-open', 'works_at', 'ent-secret', 'system', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )

    from backend.tests.helpers.sql import query as sql_query

    # Ben cannot see Ana's restricted entity or link via guarded SQL views (nor bypass via count(*)).
    r_ben = sql_query(api, "SELECT id FROM entities ORDER BY id", token="ben-test")
    ben_ids = [row[0] for row in r_ben["rows"]]
    assert "ent-open" in ben_ids
    assert "ent-secret" not in ben_ids

    r_ben_links = sql_query(api, "SELECT id FROM entity_links", token="ben-test")
    assert [row[0] for row in r_ben_links["rows"]] == []

    r_ben_cnt = sql_query(api, "SELECT count(*) FROM entities WHERE id='ent-secret'", token="ben-test")
    assert r_ben_cnt["rows"] == [[0]]

    # Ana (author of the note_me source) sees both the entity and the link.
    r_ana = sql_query(api, "SELECT id FROM entities ORDER BY id", token="ana-test")
    ana_ids = [row[0] for row in r_ana["rows"]]
    assert "ent-open" in ana_ids and "ent-secret" in ana_ids

    r_ana_links = sql_query(api, "SELECT id FROM entity_links", token="ana-test")
    assert [row[0] for row in r_ana_links["rows"]] == ["lnk-secret"]

    assert hub_sql is not None
