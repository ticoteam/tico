"""The migration authority (backend/migrations): a new database loads the baseline and converges, booting again changes
nothing, a failed migration rolls back its DDL and its row and runs again once fixed, an applied file never changes,
and a database this code must not open is refused before anything is written to it. test_schema_baseline.py compares a
new database with the oldest one this code upgrades."""

import json
import re
import shutil
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from backend import bot_settings
from backend import hubdb as H
from backend import migrations, settings_admin
from backend.tests.helpers import engine as X
from backend.tests.helpers.migrations import boot, fresh, snapshot

GOOD = {"sql": "CREATE TABLE half(x);\n", "py": "def up(conn):\n    conn.execute('CREATE TABLE half(x)')\n"}
BROKEN = {
    "sql": "CREATE TABLE half(x);\nSELECT * FROM missing;\n",
    "py": "def up(conn):\n    conn.execute('CREATE TABLE half(x)')\n    raise RuntimeError('injected')\n",
}


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _versions(conn):
    return [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]


def _copy_directory(directory):
    """This code's migrations, baseline and floor in a directory of their own, for a test that edits a file."""
    for migration in migrations.files():
        shutil.copy(migration.path, directory / migration.path.name)
    for name in (migrations.BASELINE, migrations.RETIRED_LIST):
        shutil.copy(migrations.DIRECTORY / name, directory / name)


def test_a_new_database_records_every_file_the_baseline_holds_and_has_no_broken_references(tmp_path):
    path = fresh(tmp_path)
    with sqlite3.connect(path) as c:
        recorded = set(_versions(c))
        assert {m.version for m in migrations.files()} <= recorded
        assert migrations.retired() <= recorded  # a new file is at the floor, like one that ran the retired files
        assert "audit_log" in _tables(c) and "cloud_migrations" not in _tables(c)
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []


def test_booting_again_changes_nothing(tmp_path):
    path = fresh(tmp_path)
    first = snapshot(path)
    boot(path)
    assert snapshot(path) == first


def test_a_migration_written_after_the_baseline_runs_on_a_new_file(tmp_path, monkeypatch):
    """The baseline records the files it holds; one it does not (a later PR's) runs on top of it."""
    directory = tmp_path / "migrations"
    directory.mkdir()
    _copy_directory(directory)
    (directory / "20991231000000_later.sql").write_text("CREATE TABLE later(x);\n")
    monkeypatch.setattr(migrations, "DIRECTORY", directory)
    path = tmp_path / "hub.sqlite"
    boot(path)
    with sqlite3.connect(path) as c:
        assert "later" in _tables(c) and "20991231000000_later" in _versions(c)


STRATEGY_HANDOVER = "20261222091219_hand_over_strategy_owner_tasks"
STRATEGY = "strategy-owner"


@pytest.mark.parametrize(
    ("kind", "source"),
    [
        ("sql", "UPDATE bots SET (state)=('archived') WHERE id='design-owner';"),
        (
            "sql",
            "UPDATE bots SET display_name=(SELECT display_name FROM bots WHERE id='design-owner'), "
            "state='archived' WHERE id='design-owner';",
        ),
        (
            "sql",
            "INSERT INTO bots SELECT * FROM bots WHERE id='design-owner' "
            "ON CONFLICT(id) DO UPDATE SET state='archived';",
        ),
        (
            "sql",
            "UPDATE bots INDEXED BY sqlite_autoindex_bots_1 SET state='archived' WHERE id='design-owner';",
        ),
        (
            "py",
            "def set_state(conn, state):\n"
            "    conn.execute('UPDATE bots SET state=? WHERE id=?', (state, 'design-owner'))\n"
            "def up(conn):\n"
            "    set_state(conn, 'archived')\n",
        ),
    ],
    ids=["row-value", "subquery", "upsert", "indexed", "python-helper"],
)
def test_migration_rolls_back_an_archive_that_skips_app_handover(company, tmp_path, kind, source):
    directory = tmp_path / "retirement"
    directory.mkdir()
    (directory / f"20991231000000_retire_design_owner.{kind}").write_text(source)
    (retirement,) = migrations.files(directory)
    with company.transaction() as c:
        X.bot(c, "design-owner")
        H.rename_bot(c, "design-owner", "sample-design-owner")
        # A past archive event does not authorize another retirement after the bot was restored.
        H.event(c, H.TICO_ACTOR, "bot.archived", "design-owner")

    with closing(H.connect(company.settings.db_path)) as c:
        with pytest.raises(migrations.MigrationError, match="retire_builtin_bot"):
            migrations._run(c, retirement)
        assert H.bot(c, "design-owner")["state"] == "active"
        assert retirement.version not in _versions(c)


def test_strategy_owner_handover_repairs_each_open_role_on_upgrade(company):
    with company.transaction() as c:
        strategy = X.bot(c, STRATEGY)
        builder = X.bot(c, "builder")
        reviewer = X.bot(c, "reviewer")
        pipeline = X.pipeline(
            c,
            "eng",
            "Engineering",
            (
                {
                    "name": "Build",
                    "owner": "pick",
                    "pick": {"bots": [builder], "owns_task": True, "how": "turns", "prefer": "anyone"},
                    "requirements": [{"kind": "owner_done"}],
                },
                {"name": "Review", "owner": reviewer, "requirements": [{"kind": "owner_done"}]},
            ),
        )
        owned = H.task_create(c, X.ANA, "Prepare a strategy update", "", strategy, lint=False)["id"]
        assigned = H.task_create(
            c, X.ANA, "Ship the update", "", strategy, pipeline=pipeline["id"], private=False, lint=False
        )["id"]
        review = H.task_move(c, X.ANA, assigned, pipeline["stages"]["Review"], "Ready for review")
        assert (review["owner_id"], review["assignee_id"]) == (reviewer, strategy)
        asked = H.task_create(c, strategy, "Tell us what the team is for", "", "human:ben", lint=False)["id"]
        ended = H.task_create(c, strategy, "Previous update", "", strategy, lint=False)["id"]
        H.task_close(c, X.ANA, ended, "Finished")
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (STRATEGY,))
        c.execute("DELETE FROM schema_migrations WHERE version=?", (STRATEGY_HANDOVER,))

    with closing(H.connect(company.settings.db_path)) as c:
        for task_id, expected in {
            owned: (X.ANA, X.ANA, X.ANA, "reassign"),
            assigned: (reviewer, builder, X.ANA, "assignee_id"),
            asked: ("human:ben", "human:ben", X.ANA, "requester"),
        }.items():
            task = H.task(c, task_id)
            assert (task["owner_id"], task["assignee_id"], task["requester_id"]) == expected[:3]
            history = c.execute(
                "SELECT kind, note FROM history_events WHERE subject_type='task' AND subject_id=? "
                "AND actor_id=? AND old=? AND note<>''",
                (task_id, H.TICO_ACTOR, strategy),
            ).fetchall()
            assert [row["kind"] for row in history] == [expected[3]]
            assert STRATEGY in history[0]["note"]
        assert H.task(c, ended)["requester_id"] == strategy
        assert H.task(c, ended)["assignee_id"] == strategy

        repair = next(m for m in migrations.files() if m.version == STRATEGY_HANDOVER)
        before = c.total_changes
        migrations._module(repair).up(c)
        assert c.total_changes == before


def test_strategy_owner_repair_uses_the_company_person_if_the_operator_left(company):
    repair = next(m for m in migrations.files() if m.version == STRATEGY_HANDOVER)
    with company.transaction() as c:
        strategy = X.bot(c, STRATEGY)
        task_id = H.task_create(c, strategy, "Prepare a strategy update", "", strategy, lint=False)["id"]
        c.execute("UPDATE bot_config SET owner_id='departed' WHERE bot=?", (STRATEGY,))
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (STRATEGY,))

        migrations._module(repair).up(c)

        row = H.task(c, task_id)
        assert (row["owner_id"], row["assignee_id"], row["requester_id"]) == (X.ANA, X.ANA, X.ANA)


@pytest.mark.parametrize("via_release", [False, True], ids=["app", "release"])
def test_retirement_archives_the_bot_and_hands_over_its_work_when_its_operator_left(company, tmp_path, via_release):
    directory = tmp_path / "retirement"
    directory.mkdir()
    (directory / "20991231000000_retire_design_owner.py").write_text(
        "from backend.migrations import retire_builtin_bot\n\n"
        "def up(conn):\n    retire_builtin_bot(conn, 'design-owner')\n"
    )
    (retirement,) = migrations.files(directory)
    with company.transaction() as c:
        bot = X.bot(c, "design-owner")
        task_id = H.task_create(c, bot, "Finish the design", "", bot, lint=False)["id"]
        bot_settings.update(c, "design-owner", {"reports_to": "human:ana"})
        c.execute("UPDATE bot_config SET reports_to='human:ana' WHERE bot='design-owner'")
        report = H.actor_id(X.bot(c, "direct-report"))
        c.execute("UPDATE bot_config SET reports_to=? WHERE bot=?", (bot, report))
        assert X.wakes(c, task_id, bot)
        c.execute("UPDATE bot_config SET owner_id='departed' WHERE bot='design-owner'")
        if not via_release:
            settings_admin.archive_bot(c, X.ANA, "design-owner")

    with closing(H.connect(company.settings.db_path)) as c:
        if via_release:
            migrations._run(c, retirement)
        assert H.bot(c, bot)["state"] == "archived"
        assert bot_settings.read(c, "design-owner")["status"] == "archived"
        assert not c.execute("SELECT 1 FROM assignments WHERE bot='design-owner'").fetchone()
        assert c.execute("SELECT reports_to FROM bot_config WHERE bot=?", (report,)).fetchone()[0] == X.ANA
        assert not c.execute("SELECT 1 FROM jobs WHERE bot_id='design-owner' AND state='queued'").fetchone()
        row = H.task(c, task_id)
        assert (row["owner_id"], row["assignee_id"], row["requester_id"]) == (X.ANA, X.ANA, X.ANA)
        before = c.total_changes
        migrations._module(retirement).up(c)
        assert c.total_changes == before


def test_native_hub_participant_access_observes_meeting_deletion_without_cloud_boot(tmp_path):
    from backend.modules.channels.calls import meeting_audience

    c = H.connect(tmp_path / 'native.sqlite')
    try:
        H.sync_registry(
            c, {}, {'people': [{'id': 'ana', 'email': 'ana@acme.example'}, {'id': 'ben', 'email': 'ben@acme.example'}]}
        )
        task = H.task_create(c, 'human:ana', 'Prepare the plan', '', 'human:ana', private=True, lint=False)
        c.execute(
            "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at) "
            "VALUES('source','Planning','ana@acme.example',?, 'now','now')",
            (json.dumps({'kind': 'meeting', 'private': True, 'participants': [{'email': 'ben@acme.example'}]}),),
        )
        c.execute(
            "INSERT INTO meeting_items(id,meeting_id,section,text,status,created_by,result_ref,created_at,updated_at) "
            "VALUES('sent','source','task','Prepare the plan','pushed','human:ana',?,'now','now')",
            (task['id'],),
        )
        meeting_audience.grant(c, task['id'], ['human:ben'], 'human:ana')
        assert H.task_private_readable(c, 'human:ben', task)
        c.execute("INSERT INTO media_control(meeting_id,deleted_at) VALUES('source','now')")
        assert not H.task_private_readable(c, 'human:ben', task)
        assert H.task_private_readable(c, 'human:ana', task)
    finally:
        c.close()


FAMILY = (
    "CREATE TABLE parent(id TEXT PRIMARY KEY, name TEXT);\n"
    "CREATE TABLE child(id TEXT PRIMARY KEY, parent_id TEXT REFERENCES parent(id) ON DELETE CASCADE);\n"
    "INSERT INTO parent VALUES('p1','one');\nINSERT INTO child VALUES('c1','p1');\n"
)
REBUILD = (
    "FOREIGN_KEYS_OFF = True\n\n\ndef up(conn):\n"
    "    conn.execute('ALTER TABLE parent RENAME TO parent_old')\n"
    "    conn.execute(\"CREATE TABLE parent(id TEXT PRIMARY KEY, name TEXT CHECK (name <> ''))\")\n"
    "    conn.execute('INSERT INTO parent SELECT * FROM parent_old')\n"
    "    conn.execute('DROP TABLE parent_old')\n"
)


def _family(tmp_path, second):
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "20261101000001_family.sql").write_text(FAMILY)
    (directory / "20261101000002_rebuild.py").write_text(second)
    conn = sqlite3.connect(tmp_path / "hub.sqlite", isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA legacy_alter_table=ON")
    return conn, directory


def test_a_foreign_keys_off_migration_rebuilds_a_parent_without_cascading_and_restores_the_setting(tmp_path):
    conn, directory = _family(tmp_path, REBUILD)
    try:
        migrations.apply(conn, directory)
        assert conn.execute("SELECT id FROM child").fetchall() == [("c1",)]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert _versions(conn) == ["20261101000001_family", "20261101000002_rebuild"]
    finally:
        conn.close()


def test_a_foreign_keys_off_migration_that_breaks_a_reference_rolls_back(tmp_path):
    conn, directory = _family(tmp_path, REBUILD.replace("SELECT * FROM parent_old", "SELECT * FROM parent_old WHERE 0"))
    try:
        with pytest.raises(
            migrations.MigrationError, match="20261101000002_rebuild left rows referring to missing rows"
        ):
            migrations.apply(conn, directory)
        assert conn.execute("SELECT id FROM parent").fetchall() == [("p1",)]
        assert "parent_old" not in _tables(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert _versions(conn) == ["20261101000001_family"]
    finally:
        conn.close()


def test_a_broken_reference_the_file_already_had_does_not_block_a_foreign_keys_off_migration(tmp_path):
    conn, directory = _family(tmp_path, REBUILD)
    conn.execute("CREATE TABLE stray(id TEXT PRIMARY KEY, parent_id TEXT REFERENCES parent(id))")
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("INSERT INTO stray VALUES('s1','gone')")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        migrations.apply(conn, directory)
        assert _versions(conn) == ["20261101000001_family", "20261101000002_rebuild"]
    finally:
        conn.close()


SCOPED = REBUILD.replace("FOREIGN_KEYS_OFF = True\n", "FOREIGN_KEYS_OFF = True\nFOREIGN_KEY_TABLES = ('parent',)\n")


def test_a_scoped_foreign_keys_off_migration_checks_its_tables_and_their_children(tmp_path):
    conn, directory = _family(tmp_path, SCOPED.replace("SELECT * FROM parent_old", "SELECT * FROM parent_old WHERE 0"))
    try:
        conn.executescript(FAMILY)
        assert migrations._checked_tables(conn, ("parent",)) == ["child", "parent"]
        conn.executescript("DROP TABLE child; DROP TABLE parent;")
        with pytest.raises(
            migrations.MigrationError, match="20261101000002_rebuild left rows referring to missing rows"
        ):
            migrations.apply(conn, directory)
        assert _versions(conn) == ["20261101000001_family"]
    finally:
        conn.close()


def test_a_scoped_foreign_keys_off_migration_does_not_read_unrelated_tables(tmp_path, monkeypatch):
    conn, directory = _family(tmp_path, SCOPED)
    conn.execute("CREATE TABLE other(id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE elsewhere(id TEXT PRIMARY KEY, other_id TEXT REFERENCES other(id))")
    checked = []
    real = migrations._broken_references
    monkeypatch.setattr(
        migrations, "_broken_references", lambda c, tables=None: checked.append(tables) or real(c, tables)
    )
    try:
        migrations.apply(conn, directory)
        assert _versions(conn) == ["20261101000001_family", "20261101000002_rebuild"]
        assert checked == [["child", "parent"], ["child", "parent"]]
    finally:
        conn.close()


def test_a_scoped_rebuild_that_renames_a_parent_aside_still_counts_the_children_it_breaks(tmp_path):
    """Without legacy_alter_table the rename repoints child at parent_old, so only the list from before names it."""
    conn, directory = _family(tmp_path, SCOPED.replace("SELECT * FROM parent_old", "SELECT * FROM parent_old WHERE 0"))
    conn.execute("PRAGMA legacy_alter_table=OFF")
    try:
        with pytest.raises(migrations.MigrationError, match="left rows referring to missing rows"):
            migrations.apply(conn, directory)
        assert _versions(conn) == ["20261101000001_family"]
    finally:
        conn.close()


def test_named_tables_match_whatever_their_case(tmp_path):
    conn = sqlite3.connect(tmp_path / "hub.sqlite", isolation_level=None)
    try:
        conn.executescript(FAMILY)
        assert migrations._checked_tables(conn, ("PARENT",)) == ["child", "parent"]
    finally:
        conn.close()


def test_every_new_foreign_keys_off_migration_names_the_tables_it_checks():
    """A whole-database foreign_key_check took ~10 minutes of start on TIDY (8.5 GB) and rolled two releases back."""
    unscoped = []
    for migration in migrations.files():
        if migration.kind != "py" or migration.version < "20261218225657":
            continue
        module = migrations._module(migration)
        if getattr(module, "FOREIGN_KEYS_OFF", False) and not (
            getattr(module, "FOREIGN_KEY_TABLES", None) or migrations.FOREIGN_KEY_TABLES.get(migration.version)
        ):
            unscoped.append(migration.version)
    assert unscoped == []


@pytest.mark.parametrize("kind", ["sql", "py"])
def test_failed_migration_rolls_back_its_ddl_and_row_then_runs_once_fixed(tmp_path, kind):
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "20261101000001_base.sql").write_text("CREATE TABLE base(x);\n")
    later = directory / f"20261104235959_half.{kind}"
    later.write_text(BROKEN[kind])
    conn = sqlite3.connect(tmp_path / "hub.sqlite", isolation_level=None)
    try:
        with pytest.raises((sqlite3.Error, RuntimeError)):
            migrations.apply(conn, directory)
        assert _tables(conn) == {"schema_migrations", "base"}
        assert _versions(conn) == ["20261101000001_base"]
        later.write_text(GOOD[kind])
        migrations.apply(conn, directory)
        assert "half" in _tables(conn)
        assert _versions(conn) == ["20261101000001_base", "20261104235959_half"]
    finally:
        conn.close()


@pytest.mark.parametrize("name", ["20261202235900_history_log_order_indexes.sql", "20261199235959_probe.sql"])
def test_a_changed_applied_file_refuses_to_boot(tmp_path, monkeypatch, name):
    """A file the baseline recorded and one a database ran after it: neither may change once applied."""
    directory = tmp_path / "migrations"
    directory.mkdir()
    _copy_directory(directory)
    shipped = directory / name
    if not shipped.exists():
        shipped.write_text("CREATE TABLE probe(x);\n")
    monkeypatch.setattr(migrations, "DIRECTORY", directory)
    path = tmp_path / "hub.sqlite"
    boot(path)
    shipped.write_text(shipped.read_text() + "\n-- edited after it ran\n")
    before = snapshot(path)
    with pytest.raises(migrations.MigrationError, match=f"{shipped.stem} was applied"):
        boot(path)
    assert snapshot(path) == before


def test_pending_files_run_in_mixed_version_order_even_below_an_applied_version(tmp_path):
    conn = sqlite3.connect(tmp_path / "hub.sqlite", isolation_level=None)
    conn.execute("CREATE TABLE ran(version TEXT)")
    (tmp_path / "20261101000002_base.sql").write_text("INSERT INTO ran VALUES('20261101000002_base');\n")
    (tmp_path / "20261105000000_newer.py").write_text(
        "def up(conn):\n    conn.execute(\"INSERT INTO ran VALUES('20261105000000_newer')\")\n"
    )
    try:
        migrations.apply(conn, tmp_path)
        recorded = conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
        # Another PR lands after the newer migration has run, with pending files on both sides of it.
        (tmp_path / "20261101000001_earlier.sql").write_text("INSERT INTO ran VALUES('20261101000001_earlier');\n")
        (tmp_path / "20261104235959_pending.py").write_text(
            "def up(conn):\n    conn.execute(\"INSERT INTO ran VALUES('20261104235959_pending')\")\n"
        )
        (tmp_path / "20261106000000_last.sql").write_text("INSERT INTO ran VALUES('20261106000000_last');\n")
        expected = [
            "20261101000001_earlier",
            "20261101000002_base",
            "20261104235959_pending",
            "20261105000000_newer",
            "20261106000000_last",
        ]
        assert [m.version for m in migrations.files(tmp_path)] == expected
        migrations.apply(conn, tmp_path)
        assert _versions(conn) == expected
        assert conn.execute("SELECT version FROM ran ORDER BY rowid").fetchall() == [
            (v,)
            for v in (
                "20261101000002_base",
                "20261105000000_newer",
                "20261101000001_earlier",
                "20261104235959_pending",
                "20261106000000_last",
            )
        ]
        assert (
            conn.execute(
                "SELECT * FROM schema_migrations WHERE version IN (?,?) ORDER BY version",
                ("20261101000002_base", "20261105000000_newer"),
            ).fetchall()
            == recorded
        )
        before = conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
        migrations.apply(conn, tmp_path)
        assert conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall() == before
        assert conn.execute("SELECT count(*) FROM ran").fetchone()[0] == 5
    finally:
        conn.close()


def test_duplicate_versions_across_sql_and_python_are_refused_before_either_runs(tmp_path):
    version = "20261104235959"
    (tmp_path / f"{version}_a.sql").write_text("CREATE TABLE should_not_exist(x);\n")
    (tmp_path / f"{version}_b.py").write_text("def up(conn): pass\n")
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with pytest.raises(migrations.MigrationError, match="Two migration files share a number"):
            migrations.apply(conn, tmp_path)
        assert "should_not_exist" not in _tables(conn)
        assert _versions(conn) == []
    finally:
        conn.close()


@pytest.mark.parametrize(
    "version",
    ["20261104235959_from_the_future", "20991231000000_from_a_newer_tico"],
)
def test_a_database_with_a_migration_this_code_does_not_know_is_refused_untouched(tmp_path, version):
    path = fresh(tmp_path)
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (version, "0" * 64, "2026-11-02T00:00:00.000000Z"))
    before = snapshot(path)
    with pytest.raises(migrations.MigrationError, match=re.escape(version)):
        boot(path)
    assert snapshot(path) == before


def test_a_database_missing_an_older_retired_migration_is_refused_untouched(tmp_path):
    """The floor's newest migration alone does not make a database at the floor: one that lacks an older retired file
    lacks what it made, so it is refused before anything is written instead of failing later on a missing table."""
    path = fresh(tmp_path)
    gone = sorted(migrations.retired())
    with sqlite3.connect(path) as c:
        c.execute("DELETE FROM schema_migrations WHERE version=?", (gone[len(gone) // 2],))
        assert c.execute("SELECT 1 FROM schema_migrations WHERE version=?", (gone[-1],)).fetchone()
    before = snapshot(path)
    with pytest.raises(migrations.MigrationError, match="older than 0.6.450"):
        boot(path)
    with pytest.raises(migrations.MigrationError, match="older than 0.6.450"):
        migrations.preflight(path)
    assert snapshot(path) == before


def test_concurrent_first_starts_on_a_new_file_load_the_baseline_once_and_all_succeed(tmp_path):
    """Two starts (two processes, or a request's connection beside the start) that both find the file empty: one loads
    the baseline and runs the files after it, the others wait for its write lock, find it loaded and run nothing twice.
    Each round is a new file, so the race is met many times."""
    import threading

    for round_ in range(8):
        path = tmp_path / f"hub-{round_}.sqlite"
        barrier, errors = threading.Barrier(4), []

        def start():
            barrier.wait()
            try:
                H.connect(path).close()
            except Exception as exc:  # the assertion below names it
                errors.append(repr(exc))

        threads = [threading.Thread(target=start) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        with sqlite3.connect(path) as c:
            versions = _versions(c)
            assert len(versions) == len(set(versions)) and {m.version for m in migrations.files()} <= set(versions)
            assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        single = tmp_path / f"single-{round_}.sqlite"
        H.connect(single).close()
        assert snapshot(path)[0] == snapshot(single)[0]


def test_a_file_another_start_ran_since_the_records_were_read_is_skipped(tmp_path):
    """Under its write lock a pending file looks at the records again: one another start ran meanwhile is not run twice."""
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "20261101000001_once.sql").write_text("CREATE TABLE once(x);\n")
    (only,) = migrations.files(directory)
    conn = sqlite3.connect(tmp_path / "hub.sqlite", isolation_level=None)
    try:
        conn.execute(migrations.TABLE)
        conn.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (only.version, only.checksum, "elsewhere"))
        migrations._run(conn, only)  # the records this start read did not have it
        assert "once" not in _tables(conn) and not conn.in_transaction
        assert conn.execute("SELECT applied_at FROM schema_migrations").fetchall() == [("elsewhere",)]
    finally:
        conn.close()


def test_a_baseline_that_ends_inside_a_statement_is_refused(tmp_path):
    (tmp_path / migrations.BASELINE).write_text("CREATE TABLE whole(x);\nCREATE TABLE cut(x\n")
    with pytest.raises(migrations.MigrationError, match="ends inside a statement"):
        migrations._baseline(tmp_path / migrations.BASELINE)


def test_a_log_without_its_index_is_read_from_an_owner_only_copy_beside_the_database_and_never_from_tmp(tmp_path):
    """A hub copied with its -wal but not its -shm is read from a copy (SQLite needs an index it can write). The copy is
    the database's size: staged in /tmp it lands in a container's memory, so it goes beside the file and is removed."""
    source, data = tmp_path / "source", tmp_path / "data"
    source.mkdir()
    data.mkdir()
    with sqlite3.connect(source / "hub.db") as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute("CREATE TABLE kept(x)")
        live.execute("INSERT INTO kept VALUES('only in the log')")
        live.commit()
        shutil.copyfile(source / "hub.db", data / "hub.db")
        shutil.copyfile(source / "hub.db-wal", data / "hub.db-wal")
    before = {p.name: p.read_bytes() for p in data.iterdir()}
    with migrations.read_only(data / "hub.db") as conn:
        assert conn.execute("SELECT x FROM kept").fetchall() == [("only in the log",)]
        staged = [p for p in data.iterdir() if p.name.startswith(".hub.db-preflight-")]
        assert len(staged) == 1 and staged[0].is_dir()
        assert staged[0].stat().st_mode & 0o777 == 0o700
    assert {p.name: p.read_bytes() for p in data.iterdir()} == before


def test_a_person_has_many_open_assistant_rooms_and_one_of_every_other_personal_room(tmp_path):
    """20261206082536_assistant_threads: Assistant rooms ('assistant') are many per person; every other personal room
    key (the Librarian's, a bot's) stays one open per person, on a new file and after the file runs again."""
    path = fresh(tmp_path)
    migration = next(m for m in migrations.files() if m.version == "20261206082536_assistant_threads")

    def room(c, rid, key, closed=None):
        c.execute(
            "INSERT INTO conversations(id,kind,subject,participants,created_at,scope,owner_id,room_key,audience,closed_at) "
            "VALUES(?,'chat','','[]','2026-12-06',?,'human:ana',?,'personal',?)",
            (rid, "personal", key, closed),
        )

    for replay in (False, True):
        with sqlite3.connect(path, isolation_level=None) as c:
            if replay:
                for statement in migrations.statements(migration.path.read_text(encoding="utf-8")):
                    c.execute(statement)
            c.execute("DELETE FROM conversations")
            room(c, "main", "assistant")
            room(c, "second", "assistant")  # a thread beside Main
            room(c, "docs", "docs")
            room(c, "old-docs", "docs", closed="2026-12-05")  # a closed one never counts
            with pytest.raises(sqlite3.IntegrityError):
                room(c, "docs-2", "docs")
            plan = " ".join(
                str(r[-1])
                for r in c.execute(
                    "EXPLAIN QUERY PLAN SELECT id FROM conversations WHERE scope='personal' AND owner_id=? "
                    "AND room_key=? AND closed_at IS NULL",
                    ("human:ana", "docs"),
                )
            )
            assert "one_active_personal_room" in plan, plan


def test_sqlite_progress_changes_during_one_migration_statement(tmp_path, monkeypatch):
    folder = tmp_path / "migrations"
    folder.mkdir()
    migration = folder / "20261230000000_build_index.sql"
    migration.write_text(
        "CREATE TABLE work AS WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<100000)"
        " SELECT n, see_progress() AS sample FROM seq;\n"
        "CREATE INDEX work_value ON work(n);\n"
    )
    marker = tmp_path / "progress"
    ticks = iter(range(0, 1000_000_000_000, 2_000_000_000))
    monkeypatch.setattr(migrations, "time", SimpleNamespace(monotonic_ns=ticks.__next__, monotonic=lambda: 0))
    observed = set()
    timed = []

    def see_progress():
        observed.add(marker.read_text())
        return ""

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.create_function("see_progress", 0, see_progress)
        migrations.apply(conn, folder, progress_path=marker, finished=lambda *record: timed.append(record))
        assert conn.execute("SELECT COUNT(*) FROM work").fetchone()[0] == 100_000
        migrations.apply(conn, folder, progress_path=marker, finished=lambda *record: timed.append(record))
    assert len(observed) > 1 and not marker.exists()
    assert timed == [(migration.stem, 0)]
