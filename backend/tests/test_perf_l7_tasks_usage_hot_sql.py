"""Task reads, active page pins, heartbeat receipts and Library search on synthetic data."""

from contextlib import closing, contextmanager
import sqlite3

import pytest

from backend import file_library, hubdb, model_subscriptions, page_verdicts, plan_exits, sources, task_reads
from backend.repositories import metadata, save_metadata
from backend.subscription_refresh import plan_key
from backend.tests.helpers.statement_scope import measuring, recorder

OLD = "2026-12-01T09:00:00.000000Z"
CUT = "2026-12-01T10:00:00.400000+00:00"
NEW = "2026-12-01T10:00:00.401000Z"
REPORT = "2026-12-01T10:00:01Z"
KEY = plan_key("plan")

# Many events and finished turns, few unusual filers and open visits. Include the competing non-covering indexes.
STATS = [
    ("events", "events_action_target", "779695 63 1 1"),
    ("events", "events_task_create_filer", "850 850 1 1 1"),
    ("visits", "sqlite_autoindex_visits_1", "90000 1"),
    ("visits", "visits_open_entered", "250 1 1"),
    ("requirement_pages", "requirement_pages_history", "30000 3 2 1"),
    ("requirement_pages", "requirement_pages_current", "18000 2 1 1"),
    ("bot_files", "bot_files_task", "56000 5 4 4 1"),
    ("bot_file_versions", "bot_file_versions_media", "6800 2 1 1 1 1 1 1 1 1"),
    ("attempts", "sqlite_autoindex_attempts_1", "180000 1"),
    ("attempts", "attempts_runner_state", "180000 6000 1200"),
    ("attempts", "attempts_runner_created", "180000 6000 1 1"),
    ("attempt_subscriptions", "sqlite_autoindex_attempt_subscriptions_1", "160000 1 1"),
    ("attempt_subscriptions", "attempt_subscriptions_sub", "160000 8000"),
]


@pytest.fixture(scope="module")
def schema():
    with closing(hubdb.connect(":memory:")) as c:
        yield c


@pytest.fixture
def db(schema):
    with closing(sqlite3.connect(":memory:")) as c:
        schema.backup(c)
        c.row_factory = sqlite3.Row
        yield c


@pytest.fixture(params=[[], STATS], ids=["no-stats", "large"])
def planned(db, request):
    db.execute("ANALYZE sqlite_schema")
    db.execute("DELETE FROM sqlite_stat1")
    db.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
    db.execute("ANALYZE sqlite_schema")
    return db


@contextmanager
def traced(c):
    seen = []
    c.set_trace_callback(recorder(seen))
    try:
        with measuring(seen):
            yield seen
    finally:
        c.set_trace_callback(None)


def plan(c, sql):
    return [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql)]


def test_filers_seek_only_create_events_with_a_possible_filer(planned):
    c = planned
    rows = [
        ("via", "human:ana", '{"via":"botops"}'),
        ("both", "keeper", '{"via":"botops","source":"check-health"}'),
        ("built", "keeper", '{"via":false,"source":"postal-mail"}'),
        ("other", "human:ana", '{"source":"postal-mail"}'),
        ("null", "keeper", '{"via":null,"source":null}'),
        ("broken", "keeper", '{'),
        ("unknown", "keeper", '{"via":"missing","source":"missing"}'),
    ]
    c.executemany("INSERT INTO events(id,target,actor,detail,action) VALUES(?1,?1,?2,?3,'task.create')", rows)
    with traced(c) as seen:
        found = sources.filers(c, [r[0] for r in rows] + ["via", "absent"])
    assert found == {"via": "bot:botops", "both": "bot:botops", "built": "postal-mail"}
    (sql,) = seen
    assert plan(c, sql) == ["SEARCH events USING COVERING INDEX events_task_create_filer (action=? AND target=?)"]


def test_stale_reads_current_pins_from_open_visits_in_order(planned):
    c = planned
    c.executemany(
        "INSERT INTO visits(id,task_id,stage_id,entered_at,entered_how,left_at,how) VALUES(?1,?1,'stage',?2,'new',?3,?4)",
        [("open", OLD, None, None), ("closed", OLD, NEW, "met")],
    )
    key = page_verdicts.rubric_hash("Proof")
    c.executemany(
        "INSERT INTO requirement_pages(id,visit_id,requirement_id,file_id,version,attached_by_id,created_at,replaced_at,"
        "rubric_hash,judged_against) VALUES(?1,?2,'req',?1,1,'bot:ops',?3,?4,?5,?)",
        [
            (pin, visit, at, replaced, key, '{"rubric":"Proof"}')
            for pin, visit, at, replaced in [
                ("late", "open", NEW, None),
                ("early", "open", OLD, None),
                ("gone", "closed", OLD, None),
                ("replaced", "open", OLD, NEW),
                ("current", "open", OLD, None),
            ]
        ],
    )
    page_verdicts.owe(c, "current", 1, key)
    assert page_verdicts.stale(c) == [("early", "early", 1, key), ("late", "late", 1, key)]
    steps = plan(c, page_verdicts.ACTIVE_SQL)
    assert steps[:2] == [
        "SCAN v USING COVERING INDEX visits_open_entered",
        "SEARCH p USING INDEX requirement_pages_current (visit_id=?)",
    ]


def test_covers_use_both_covering_indexes_and_skip_archived_files_and_unplayable_video(planned):
    c = planned
    c.executemany(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,task_id,first_activity_at,last_activity_at,"
        "archived) VALUES(?1,'ops','bot',?1,?1,'doc','tico_blob',?2,?3,?3,?4)",
        [("image", "task", OLD, 0), ("hidden", "task", NEW, 1), ("film", "clip", OLD, 0)],
    )
    c.executemany(
        "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at,width,height,"
        "thumb_blob_id,poster_blob_id) VALUES(?1,?2,?1,?1,10,?1,?3,'bot:ops',?4,32,24,?5,?6)",
        [
            ("image", 1, "image/png", OLD, "thumb", None),
            ("image", 2, "video/mp4", NEW, None, None),
            ("hidden", 1, "image/png", NEW, None, None),
            ("film", 1, "video/mp4", OLD, None, "poster"),
        ],
    )
    with traced(c) as seen:
        found = task_reads.covers(c, ["task", "clip", "empty"], asset_ids=set())
    assert found == {
        "task": {"url": "/api/v2/files/image/thumb?v=1", "width": 32, "height": 24},
        "clip": {"url": "/api/v2/files/film/poster?v=1", "width": 32, "height": 24},
    }
    (sql,) = seen
    steps = plan(c, sql)
    assert "SEARCH f USING COVERING INDEX bot_files_task (task_id=? AND archived=? AND locator=?)" in steps
    assert "SEARCH v USING COVERING INDEX bot_file_versions_media (file_id=?)" in steps


def payer(c, *, credential=OLD, created=NEW, delivery="file"):
    c.execute(
        "INSERT INTO model_subscriptions(id,name,kind,sealed,added_by,created_at,updated_at,credential_at) "
        "VALUES('plan','Plan','codex_login','','human:ana',?1,?1,?2)",
        (OLD, credential),
    )
    c.execute("INSERT INTO attempts(id,runner_id,bot_id,created_at) VALUES('turn','runner','ops',?)", (created,))
    c.execute(
        "INSERT INTO attempt_subscriptions(attempt_id,runtime,subscription_id,revision,delivery) "
        "VALUES('turn','codex','plan',1,?)",
        (delivery,),
    )


def reading(at=REPORT, attempt=None):
    return {"origin": "subscription", "subscription_id": "plan", "attempt_id": attempt, "reported_at": at}


def remember(c, **windows):
    with traced(c) as seen:
        model_subscriptions.remember_turn_usage(c, "runner", {"codex": windows})
    return seen


def receipts(seen):
    return [sql for sql in seen if "attempt_subscriptions" in sql]


def test_receipt_plans_seek_the_runner_newest_first_or_both_primary_keys(planned, monkeypatch):
    c = planned
    payer(c)
    for routing in (False, True):
        monkeypatch.setattr(plan_exits, "enabled", lambda c: routing)
        for attempt, cutover in [(None, CUT), ("turn", CUT), ("turn", None)]:
            save_metadata(c, KEY, {"turn_cutover_at": cutover})
            (sql,) = receipts(remember(c, weekly=reading(attempt=attempt)))
            steps = plan(c, sql)
            assert "SEARCH s USING INDEX sqlite_autoindex_attempt_subscriptions_1 (attempt_id=? AND runtime=?)" in steps
            assert ("plan_exit_bindings" in sql) == routing
            assert "registry_metadata" not in sql and "model_subscriptions" not in sql
            if attempt and (routing or cutover):
                assert "SEARCH a USING INDEX sqlite_autoindex_attempts_1 (id=?)" in steps
            else:
                assert (
                    steps[0] == "SEARCH a USING COVERING INDEX attempts_runner_created (runner_id=? AND created_at>?)"
                )
                assert not any("TEMP B-TREE" in s for s in steps)
                if cutover:
                    assert "2026-12-01T09:59:59.400000Z" in sql


def test_repeated_windows_share_metadata_and_skip_receipts(db):
    payer(db)
    windows = dict(weekly=reading(), five_hour=reading(), model_weekly=reading())
    remember(db, **windows)
    saved = metadata(db, KEY)
    assert saved == {"turn_" + k: v for k, v in windows.items()}
    seen = remember(db, **windows)
    assert receipts(seen) == []
    assert sum(KEY in sql for sql in seen) == 1
    assert sum("FROM model_subscriptions" in sql for sql in seen) == 1
    save_metadata(db, KEY, {"turn_cutover_at": CUT})
    assert receipts(remember(db, weekly=reading(CUT), five_hour=reading(OLD))) == []
    save_metadata(db, KEY, {"turn_cutover_at": "unreadable"})
    assert receipts(remember(db, **windows)) == []
    save_metadata(db, KEY, {})
    db.execute("UPDATE model_subscriptions SET credential_at=NULL")
    assert receipts(remember(db, **windows)) == []
    db.execute("DELETE FROM model_subscriptions")
    assert receipts(remember(db, **windows)) == []


@pytest.mark.parametrize("suffix", ["Z", "+00:00"])
def test_cutover_respects_sqlite_precision_and_credential_time(db, suffix):
    payer(db)
    cutover = CUT.replace("+00:00", suffix)
    for created, reported, attempt, accepted in [
        (OLD, REPORT, None, False),
        (CUT.replace("+00:00", "Z"), REPORT, "turn", False),
        (NEW.replace("401000", "400100"), REPORT, None, False),
        (NEW, NEW.replace("401000", "400100"), None, False),
        (NEW, CUT, None, False),
        (NEW, NEW, None, True),
        (NEW, OLD, "turn", True),
        (NEW, REPORT, "other", False),
    ]:
        save_metadata(db, KEY, {"turn_cutover_at": cutover})
        db.execute("UPDATE attempts SET created_at=?", (created,))
        remember(db, weekly=reading(reported, attempt))
        assert ("turn_weekly" in metadata(db, KEY)) == accepted, (created, reported, attempt)
    db.execute("UPDATE model_subscriptions SET credential_at=?", (REPORT,))
    remember(db, weekly=reading(), five_hour=reading(attempt="turn"))
    assert metadata(db, KEY) == {"turn_cutover_at": cutover}


def test_routing_and_legacy_receipts_keep_their_distinct_binding_rules(db, monkeypatch):
    payer(db)
    db.execute("INSERT INTO plan_exit_bindings VALUES('attempt','turn',7)")
    route = plan_exits.Route("runner", 7)
    wrong = plan_exits.Route("runner", 8)
    elsewhere = plan_exits.Route("elsewhere", 7)
    for routing, selected, delivery, attempt, at, accepted in [
        (False, None, "model_exit", "other", OLD, True),
        (False, None, "", "turn", REPORT, False),
        (True, None, "shell", None, REPORT, True),
        (True, None, "file", "turn", REPORT, False),
        (True, None, "model_exit", "turn", REPORT, False),
        (True, route, "file", "turn", "2026-12-01T10:00:00Z", True),
        (True, route, "file", "turn", OLD, False),
        (True, route, "file", None, REPORT, False),
        (True, route, "file", "other", REPORT, False),
        (True, route, "shell", "turn", REPORT, False),
        (True, route, "model_exit", "turn", REPORT, False),
        (True, wrong, "file", "turn", REPORT, False),
        (True, elsewhere, "file", "turn", REPORT, False),
    ]:
        monkeypatch.setattr(plan_exits, "enabled", lambda c: routing)
        monkeypatch.setattr(plan_exits, "routed", lambda *args, **kw: selected)
        monkeypatch.setattr(plan_exits, "for_turn", lambda *args: selected)
        db.execute("UPDATE attempt_subscriptions SET delivery=?", (delivery,))
        previous = {"turn_weekly": reading(), "turn_weekly_exit": ["old", 5]}
        if selected:
            previous["turn_cutover_at"] = CUT
        save_metadata(db, KEY, previous)
        incoming = reading(at, attempt)
        remember(db, weekly=incoming)
        expected = {"turn_weekly": incoming} if accepted else previous
        if accepted and selected:
            expected["turn_weekly_exit"] = list(selected)
            expected["turn_cutover_at"] = CUT
        assert metadata(db, KEY) == expected, (routing, selected, delivery, attempt, at)


def test_search_bounds_body_reads_without_dropping_a_later_winner(api, monkeypatch):
    state = api.app.state
    who = state.store.settings.test_identities["ana-test"]
    with state.store.transaction() as c:
        c.executemany(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,first_activity_at,last_activity_at) "
            "VALUES(?1,'ops','bot',?1,?2,'document','tico_blob',?3,?3)",
            [(f"memo-{i:03}", f"Memo {i}", OLD) for i in range(200)],
        )
        rows = [
            dict(r)
            for r in c.execute("SELECT *,NULL AS page_cadence FROM bot_files WHERE id GLOB 'memo-*' ORDER BY id")
        ]
    rows[0]["title"] = "Harbour Z"
    rows[1]["title"] = "Harbour B"
    rows[2]["title"] = "Harbour A"
    batches = []

    def texts(c, ids):
        batches.append(ids)
        return {fid: "harbour " * (5 if fid == "memo-199" else 1) for fid in ids if fid != "memo-003"}

    monkeypatch.setattr(state.library, "_candidates", lambda *args: rows)
    monkeypatch.setattr(state.library.files, "visible", lambda c, who, r, cache: r["id"] != "memo-004")
    monkeypatch.setattr(file_library, "file_texts", texts)

    def search():
        results = state.library.search(who, "harbour", limit=2)["results"]
        return [(r["id"], r["score"], r["excerpt"]) for r in results]

    assert search() == [("memo-002", 52, "harbour"), ("memo-001", 52, "harbour")]
    assert [len(ids) for ids in batches] == [8, 2]
    assert "memo-004" not in batches[0]
    batches.clear()
    rows[-1]["title"] = "Harbour C"
    assert search() == [
        ("memo-199", 60, "harbour harbour harbour harbour harbour"),
        ("memo-002", 52, "harbour"),
    ]
    assert [len(ids) for ids in batches] == [8, 2, 1] and batches[-1] == ["memo-199"]
