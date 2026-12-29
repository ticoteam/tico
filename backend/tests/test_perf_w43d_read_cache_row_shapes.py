"""Rows primed into the read cache from a batch have the shape SQLite answers for the statement they are primed under."""

from contextlib import contextmanager

import pytest

from backend import execution, page_links, pages, read_cache, roster_clock, views
from backend import bot_settings as BS
from backend.performance import attempt_snapshots
from backend.run_diagnostics import metadata as diagnostics
from backend.tests.helpers.pins import page

AT = "2026-12-01T10:00:00Z"
LATER = "2026-12-02T10:00:00Z"
DIAGNOSTICS_SQL = (
    "SELECT end_reason,ended_at,last_event,last_event_at,heartbeat_at,stalled_at "
    "FROM attempt_diagnostics WHERE attempt_id=?"
)
LOAD_SQL = "SELECT at_start,at_end FROM attempt_load_snapshots WHERE attempt_id=?"


def _same_row(primed, raw):
    assert tuple(primed) == tuple(raw)
    assert list(primed.keys()) == list(raw.keys())
    assert dict(primed) == dict(raw)
    assert len(primed) == len(raw)
    assert primed[:] == raw[:] and primed[-1] == raw[-1]
    assert [primed[i] for i in range(len(raw))] == [raw[i] for i in range(len(raw))]
    assert [primed[name] for name in raw.keys()] == list(raw)


class _Snapshot:
    """A read snapshot that records its statements. The trace is set before anything is primed: setting one empties
    the connection's read cache."""

    def __init__(self, c):
        self.c, self.seen = c, []
        c.set_trace_callback(self.seen.append)

    def cached(self, read):
        """`read()`'s answer, which must take no statement."""
        self.seen.clear()
        found = read()
        assert self.seen == []
        return found

    def same_one(self, statement, args, exists=True):
        """`one` and `one_dict` answer from the primed row, as SQLite answers `statement`."""
        raw = self.c.execute(statement, args).fetchone()
        primed = self.cached(lambda: read_cache.one(self.c, statement, args))
        as_dict = self.cached(lambda: read_cache.one_dict(self.c, statement, args))
        assert (raw is not None) == exists
        if raw is None:
            assert primed is None and as_dict is None
            return
        _same_row(primed, raw)
        assert as_dict == dict(raw)

    def same_rows(self, statement, args, count):
        raw = self.c.execute(statement, args).fetchall()
        primed = self.cached(lambda: read_cache.rows(self.c, statement, args))
        assert len(primed) == len(raw) == count
        for kept, row in zip(primed, raw, strict=True):
            _same_row(kept, row)


@contextmanager
def _snapshot(store):
    with store.read_transaction() as c:
        yield _Snapshot(c)


def test_a_projected_row_reads_as_the_narrow_select(api):
    with api.app.state.store.read() as c:
        wide = c.execute("SELECT 'k' AS id,1 AS a,NULL AS b").fetchone()
        raw = c.execute("SELECT 1 AS a,NULL AS b").fetchone()
    primed = read_cache.projected(wide, ("a", "b"))
    _same_row(primed, raw)
    for row in (primed, raw):
        for missing in ("id", 2):
            with pytest.raises(IndexError):
                row[missing]


def test_attempt_details_rows(api):
    store = api.app.state.store
    with store.transaction() as c:
        for aid in ("w43d-full", "w43d-bare"):
            c.execute(
                "INSERT INTO attempts(id,bot_id,state,created_at,started_at,finished_at,result) "
                "VALUES(?,'ops','failed',?,?,?,'{\"error\":\"boom\"}')",
                (aid, AT, AT, LATER),
            )
        c.execute(
            "INSERT INTO attempt_diagnostics(attempt_id,end_reason,ended_at,last_event,last_event_at,heartbeat_at,"
            "stalled_at) VALUES('w43d-full','lost',?,'tool',?,?,NULL)",
            (LATER, AT, LATER),
        )
        c.execute("INSERT INTO attempt_load_snapshots VALUES('w43d-full','{\"cpu\":1}','{\"cpu\":2}')")

    with _snapshot(store) as snap:
        c = snap.c
        views.prime_attempt_details(c, ["w43d-full", "w43d-bare", "w43d-absent"])
        for aid, attempt, extras in (
            ("w43d-full", True, True),
            ("w43d-bare", True, False),
            ("w43d-absent", False, False),
        ):
            snap.same_one(views.ATTEMPT_DETAIL_SQL, (aid,), attempt)
            snap.same_one(DIAGNOSTICS_SQL, (aid,), extras)
            snap.same_one(LOAD_SQL, (aid,), extras)
        # The readers ask with these statements, so they take the primed rows.
        assert snap.cached(lambda: diagnostics(c, "w43d-full"))["end_reason"] == "lost"
        assert snap.cached(lambda: attempt_snapshots(c, "w43d-full")) == {
            "load_start": {"cpu": 1},
            "load_end": {"cpu": 2},
        }


@pytest.mark.parametrize("shared", (True, False))
def test_cooling_off_rows(api, monkeypatch, shared):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,state,created_at) VALUES('w43d','w43d','active',?)", (AT,))
        c.execute("INSERT INTO bots(id,slug,state,created_at) VALUES('w43d-bare','w43d-bare','active',?)", (AT,))
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('w43d','ana')")
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('w43d-rn','Mac','ana','w43d-th',?)",
            (AT,),
        )
        for bot in ("w43d", "w43d-bare"):
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) "
                "VALUES(?,'w43d-rn',1,?,'human:ana')",
                (bot, AT),
            )
    if not shared:
        monkeypatch.setattr(roster_clock, "configs", lambda c, **_: None)
    with _snapshot(store) as snap:
        c = snap.c
        assert (roster_clock.configs(c) is not None) == shared
        assert execution.cooling_off_loads(c) is not None
        snap.same_one(BS.ONE_SQL, ("w43d",))
        snap.same_one(execution.PLACE_SQL, ("w43d",))
        snap.same_one(BS.ONE_SQL, ("w43d-bare",), exists=False)
        snap.same_one(execution.PLACE_SQL, ("w43d-bare",))


def test_page_version_and_writer_rows(api):
    store = api.app.state.store
    fid, empty = page(api, "ops"), page(api, "ops", "No version")
    with store.transaction() as c:
        c.execute("INSERT INTO blobs VALUES('w43d-blob','ops','d',1,'p.html','text/html',?)", (AT,))
        for version, actor, source, at in (
            (1, "bot:ops", None, AT),
            (2, "human:ana", None, AT),
            (3, "bot:ops", "source", LATER),
        ):
            c.execute(
                "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,source_digest,size,name,mime,actor,"
                "created_at) VALUES(?,?,'w43d-blob','stored',?,1,'p.html','text/html',?,?)",
                (fid, version, source, actor, at),
            )
        c.execute("UPDATE bot_files SET current_version=3 WHERE id=?", (fid,))
        c.execute("UPDATE bot_files SET current_version=1 WHERE id=?", (empty,))

    with _snapshot(store) as snap:
        c = snap.c
        pages.prime_views(
            c,
            c.execute(
                "SELECT id,current_version,scope,task_id FROM bot_files WHERE id IN (?,?)", (fid, empty)
            ).fetchall(),
        )
        snap.same_one(pages.VIEW_VERSION_SQL, (fid, 3))
        snap.same_one(pages.VIEW_VERSION_SQL, (empty, 1), exists=False)
        snap.same_rows(page_links.WRITERS_SQL, (fid,), 2)
        snap.same_rows(page_links.WRITERS_SQL, (empty,), 0)


def test_metadata_rows(api):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("INSERT INTO registry_metadata(key,value) VALUES('w43d-key','\"kept\"')")
    with _snapshot(store) as snap:
        c = snap.c
        read_cache.prime_metadata(c, ["w43d-key", "w43d-absent"])
        snap.same_rows(read_cache.METADATA, ("w43d-key",), 1)
        snap.same_rows(read_cache.METADATA, ("w43d-absent",), 0)
        assert snap.cached(lambda: read_cache.metadata(c, "w43d-key"))["value"] == '"kept"'
        assert snap.cached(lambda: read_cache.metadata(c, "w43d-absent")) is None


def test_prime_rejects_mismatched_row_shapes_and_scalars(api):
    store = api.app.state.store
    with _snapshot(store) as snap:
        c = snap.c
        wide = c.execute("SELECT 'k' AS id, 'running' AS state").fetchone()
        with pytest.raises(ValueError, match="do not match SELECT columns"):
            read_cache.prime(c, "SELECT state FROM jobs WHERE id=?", {("k",): wide})
        with pytest.raises(ValueError, match="non-row value"):
            read_cache.prime(c, "SELECT state FROM jobs WHERE id=?", {("k",): "running"})
        # A statement whose columns are not known still answers rows, never a bare value.
        with pytest.raises(ValueError, match="non-row value"):
            read_cache.prime(c, "SELECT * FROM jobs WHERE id=?", {("k",): "running"})
        with pytest.raises(ValueError, match="non-row value"):
            read_cache.prime_rows(c, "SELECT * FROM jobs WHERE id=?", {("k",): ["running"]})
        read_cache.prime(c, "SELECT * FROM jobs WHERE id=?", {("k",): wide})
        with pytest.raises(ValueError, match="do not match SELECT columns"):
            read_cache.prime_rows(c, "SELECT value FROM registry_metadata WHERE key=?", {("k",): [wide]})
        # Projected rows, one_col, and same-width positional tuples are accepted.
        read_cache.prime(c, "SELECT state FROM jobs WHERE id=?", {("k",): read_cache.one_col("state", "running")})
        # Warm cache entries still fail fast when re-primed with a mismatched shape.
        with pytest.raises(ValueError, match="do not match SELECT columns"):
            read_cache.prime(c, "SELECT state FROM jobs WHERE id=?", {("k",): wide})
        read_cache.prime(c, "SELECT 1 FROM jobs WHERE id=?", {("k",): (1,)})
        with pytest.raises(ValueError, match="expected 1"):
            read_cache.prime(c, "SELECT 1 FROM jobs WHERE id=?", {("k",): (1, 2)})
        with pytest.raises(ValueError, match="expected 1"):
            read_cache.prime(c, "SELECT count(*) FROM jobs WHERE id=?", {("k",): {"a": 1, "b": 2}})
        # Quoted identifiers, escaped quotes in literals, FROM-less SELECTs, and non-SELECTs parse cleanly.
        read_cache.prime(c, 'SELECT "state", \'a\'\'b\' AS label', {("k",): {"state": "ok", "label": "x"}})
        read_cache.prime(c, "PRAGMA user_version", {("k",): (1,)})
