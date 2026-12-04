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
    # The raw base-table authorizer bypass block (for predicate="1" market tables) must never name entities/entity_links.
    bypass = re.search(r"if table in \{([^}]+)\}:\s*return sqlite3\.SQLITE_OK", src, re.DOTALL)
    assert bypass is not None
    allowed = bypass.group(1)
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
        c.execute(
            "INSERT INTO history_events(id, subject_type, subject_id, kind, actor_id, created_at) VALUES "
            "('he-ent', 'market_entity', 'ent-secret', 'created', 'system', '2026-01-01T00:00:00Z'),"
            "('he-edge', 'market_edge', 'lnk-secret', 'created', 'system', '2026-01-01T00:00:00Z')"
        )

    # Ben cannot see Ana's restricted entity, link, or their history_events via SQL (nor bypass via count(*)).
    r_ben = api.post("/api/v2/sql", json={"sql": "SELECT id FROM entities ORDER BY id"}, headers=headers("ben-test"))
    assert r_ben.status_code == 200, r_ben.text
    ben_ids = [row[0] for row in r_ben.json()["rows"]]
    assert "ent-open" in ben_ids
    assert "ent-secret" not in ben_ids

    r_ben_links = api.post("/api/v2/sql", json={"sql": "SELECT id FROM entity_links"}, headers=headers("ben-test"))
    assert r_ben_links.status_code == 200, r_ben_links.text
    assert [row[0] for row in r_ben_links.json()["rows"]] == []

    r_ben_hist = api.post(
        "/api/v2/sql",
        json={"sql": "SELECT id FROM history_events WHERE id IN ('he-ent','he-edge')"},
        headers=headers("ben-test"),
    )
    assert r_ben_hist.status_code == 200, r_ben_hist.text
    assert [row[0] for row in r_ben_hist.json()["rows"]] == []

    r_ben_cnt = api.post(
        "/api/v2/sql", json={"sql": "SELECT count(*) FROM entities WHERE id='ent-secret'"}, headers=headers("ben-test")
    )
    assert r_ben_cnt.status_code == 200, r_ben_cnt.text
    assert r_ben_cnt.json()["rows"] == [[0]]

    # Ana (author of the note_me source) sees both the entity, the link, and their history_events.
    r_ana = api.post("/api/v2/sql", json={"sql": "SELECT id FROM entities ORDER BY id"}, headers=headers("ana-test"))
    assert r_ana.status_code == 200, r_ana.text
    ana_ids = [row[0] for row in r_ana.json()["rows"]]
    assert "ent-open" in ana_ids and "ent-secret" in ana_ids

    r_ana_links = api.post("/api/v2/sql", json={"sql": "SELECT id FROM entity_links"}, headers=headers("ana-test"))
    assert r_ana_links.status_code == 200, r_ana_links.text
    assert [row[0] for row in r_ana_links.json()["rows"]] == ["lnk-secret"]

    r_ana_hist = api.post(
        "/api/v2/sql",
        json={"sql": "SELECT id FROM history_events WHERE id IN ('he-ent','he-edge') ORDER BY id"},
        headers=headers("ana-test"),
    )
    assert r_ana_hist.status_code == 200, r_ana_hist.text
    assert [row[0] for row in r_ana_hist.json()["rows"]] == ["he-edge", "he-ent"]
    assert hub_sql is not None
