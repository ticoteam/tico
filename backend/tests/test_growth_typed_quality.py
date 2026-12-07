"""A month typed without a quality mark is an estimate, never "actual" (Product task #292, spec
file-603ad4a3c04628384f981880 v2): an unmarked month saves as an estimate, no route saves one as actual, and months saved
before this release keep their marks through the migrations. Each test names the spec's criterion it checks."""

import re
from pathlib import Path

from backend import hubdb as H
from backend.tests.helpers.api import get, post, put

M = "2026-10"


def channel(api, slug="google-search"):
    post(api, "growth/channels", {"slug": slug, "name": slug.replace("-", " ").title()})


def cohort(api, slug, month=M):
    rows = get(api, f"growth/cohorts?channel={slug}&month={month}")["cohorts"]
    return rows[0] if rows else None


def marks(row):
    """(the month's mark, {number: origin · quality})."""
    return row["quality"], {k: f"{o['origin']}·{o['quality']}" for k, o in row["origins"].items()}


def stored(api, slug, month=M):
    """What the database holds, read past the API: the row's quality and each origin's."""
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT g.id, g.quality FROM growth_cohorts g JOIN growth_channels ch ON ch.id=g.channel_id "
            "WHERE ch.slug=? AND g.month=?",
            (slug, month),
        ).fetchone()
        origins = dict(c.execute("SELECT field, quality FROM growth_origins WHERE cohort_id=?", (row[0],)).fetchall())
    return row[1], origins


def test_c1_an_unmarked_month_is_saved_as_an_estimate(api):
    """C1 (the API the command calls; test_hubcli shows the command sends no quality)."""
    channel(api)
    saved = put(api, "growth/cohorts", {"channel": "google-search", "month": M, "spend": 1800, "new_customers": 6})
    assert marks(saved) == ("estimate", {"spend": "typed·estimate", "new_customers": "typed·estimate"})
    assert marks(cohort(api, "google-search")) == marks(saved)


def test_c7_months_saved_before_this_release_keep_their_marks_through_the_migrations(tmp_path):
    """C7: months saved the old way (an unmarked row took the column default 'actual') keep every mark when the
    database is opened again and its migrations run, and no migration writes a growth quality. The reopen guards the
    schema code that runs on every start; the scan of every migration statement and file is what catches a future
    migration that rewrites a quality (this release adds none)."""
    path = tmp_path / "hub.db"
    conn = H.connect(path)
    now = "2026-10-01T00:00:00Z"
    conn.execute(
        "INSERT INTO growth_cohorts (id, month, spend, updated_at) VALUES ('old-default', '2026-08', 900, ?)", (now,)
    )
    conn.execute(
        "INSERT INTO growth_cohorts (id, month, spend, quality, updated_at) VALUES ('old-est', '2026-09', 700, 'estimate', ?)",
        (now,),
    )
    for cid, quality in (("old-default", "actual"), ("old-est", "estimate")):
        conn.execute(
            "INSERT INTO growth_origins (cohort_id, field, origin, quality, by, at) VALUES (?, 'spend', 'typed', ?, 'bot:ops', ?)",
            (cid, quality, now),
        )
    before = (
        [tuple(r) for r in conn.execute("SELECT id, quality FROM growth_cohorts ORDER BY id")],
        [
            tuple(r)
            for r in conn.execute("SELECT cohort_id, field, origin, quality FROM growth_origins ORDER BY cohort_id")
        ],
    )
    assert before[0] == [("old-default", "actual"), ("old-est", "estimate")]
    conn.close()
    again = H.connect(path)
    after = (
        [tuple(r) for r in again.execute("SELECT id, quality FROM growth_cohorts ORDER BY id")],
        [
            tuple(r)
            for r in again.execute("SELECT cohort_id, field, origin, quality FROM growth_origins ORDER BY cohort_id")
        ],
    )
    again.close()
    assert after == before
    writes = re.compile(r"UPDATE\s+growth_(cohorts|origins)\s+SET[^;]*quality", re.I | re.S)
    folder = Path(H.__file__).parent / "migrations"
    assert not [p.name for p in folder.glob("*.py") if writes.search(p.read_text())]


def test_c10_no_route_saves_an_unmarked_month_as_actual(api):
    """C10: the column default is still 'actual'; every way of saving a month without a mark (no quality, quality
    null, a new month with only where its numbers came from) stores estimate, row and origins, read from the
    database."""
    for slug in ("missing", "null", "sources-only"):
        channel(api, slug)
    put(api, "growth/cohorts", {"channel": "missing", "month": M, "spend": 10, "new_customers": 1})
    put(api, "growth/cohorts", {"channel": "null", "month": M, "spend": 10, "new_customers": 1, "quality": None})
    put(api, "growth/cohorts", {"channel": "sources-only", "month": M, "sources": {"spend": "a guess"}})
    assert stored(api, "missing") == ("estimate", {"spend": "estimate", "new_customers": "estimate"})
    assert stored(api, "null") == ("estimate", {"spend": "estimate", "new_customers": "estimate"})
    assert stored(api, "sources-only") == ("estimate", {})
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM growth_cohorts WHERE quality='actual'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM growth_origins WHERE quality='actual'").fetchone()[0] == 0
