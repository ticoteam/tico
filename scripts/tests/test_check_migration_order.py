"""Independent timestamped migrations can merge in either order; new legacy names and collisions cannot."""

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import check_migration_order as guard

NOW = datetime(2026, 11, 4, 23, 59, 59, tzinfo=timezone.utc)


def paths(*names):
    return [f"backend/migrations/{name}" for name in names]


def errors(added, head, base):
    return guard.errors(added, head, base, "main", now=NOW)


def test_a_new_legacy_name_gets_an_exact_timestamped_rename():
    added = paths("0094_x.py")
    assert errors(added, added, paths("0096_main.py")) == [
        "backend/migrations/0094_x.py: new migrations use YYYYMMDDHHMMSS UTC timestamps. Rename with: "
        "git mv backend/migrations/0094_x.py backend/migrations/20261104235959_x.py"
    ]


def test_timestamp_additions_can_sort_before_the_base_tips_newest():
    added = paths("20261103000000_first.sql", "20261104235958_second.py")
    base = paths("0001_old.sql", "0096_base.py", "20261105000000_newer.py")
    head = base + added + paths("__init__.py", "renames.py", "0097_notes.txt")
    assert errors(added + head[-3:], head, base) == []
    # Existing legacy names (and even existing duplicates) do not make an unrelated PR fail.
    assert errors([], paths("0001_old.sql", "0001_duplicate.py"), base) == []


def test_duplicate_additions_across_sql_and_python_get_distinct_free_timestamps():
    added = paths("20261104235958_a.sql", "20261104235958_b.py", "20261104235959_kept.sql")
    assert errors(added, added, paths("20261105000000_base.py")) == [
        "backend/migrations/20261104235958_a.sql: version also used by 20261104235958_b.py. Rename with: "
        "git mv backend/migrations/20261104235958_a.sql backend/migrations/20261105000001_a.sql",
        "backend/migrations/20261104235958_b.py: version also used by 20261104235958_a.sql. Rename with: "
        "git mv backend/migrations/20261104235958_b.py backend/migrations/20261105000002_b.py",
    ]


def test_an_addition_cannot_reuse_a_heads_or_base_tips_timestamp():
    added = paths("20261104235958_new.py")
    for head, base in [(paths("20261104235958_old.sql") + added, []), (added, paths("20261104235958_old.sql"))]:
        assert errors(added, head, base) == [
            "backend/migrations/20261104235958_new.py: version also used by 20261104235958_old.sql. Rename with: "
            "git mv backend/migrations/20261104235958_new.py backend/migrations/20261104235959_new.py"
        ]
    # Independently adding the exact same filename on both branches also collides.
    assert "main already contains backend/migrations/20261104235958_new.py" in errors(added, added, added)[0]


def test_an_edit_to_a_migration_the_base_has_is_refused_but_a_new_ones_is_not():
    base = paths("20261117023225_company_floor_widget.py")
    new = paths("20261118000000_new.py")
    assert errors([], base + new, base) == []
    found = guard.errors(new, base + new, base, "main", now=NOW, edited=base + new)
    assert found == [
        "backend/migrations/20261117023225_company_floor_widget.py: main already has this migration, and a server "
        "that applied it refuses a changed file. Restore it (git show <base>:<path> > <path>) and put the change in a "
        "new migration"
    ]


@pytest.mark.slow
def test_git_diff_uses_the_merge_base_and_current_tip_and_checks_renamed_paths(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", *args],
            cwd=tmp_path,
            text=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Acme",
                "GIT_AUTHOR_EMAIL": "dev@acme.example",
                "GIT_COMMITTER_NAME": "Acme",
                "GIT_COMMITTER_EMAIL": "dev@acme.example",
            },
        )

    def commit():
        git("add", "-A")
        git("-c", "commit.gpgsign=false", "commit", "-qm", "fixture")

    directory = tmp_path / "backend/migrations"
    directory.mkdir(parents=True)
    (directory / "0001_old.sql").write_text("SELECT 1;\n")
    (directory / "0002_deleted.sql").write_text("SELECT 2;\n")
    (directory / "0091_renamed.sql").write_text("SELECT 91;\n")
    git("init", "-q", "-b", "main")
    commit()
    git("checkout", "-qb", "feature")
    (directory / "0001_old.sql").write_text("SELECT 3;\n")
    (directory / "0002_deleted.sql").unlink()
    (directory / "0091_renamed.sql").rename(directory / "0092_renamed.sql")
    commit()
    legacy_head = git("rev-parse", "HEAD").strip()
    (directory / "0092_renamed.sql").rename(directory / "20261104000000_renamed.sql")
    commit()
    colliding_head = git("rev-parse", "HEAD").strip()
    git("checkout", "-q", "main")
    (directory / "0096_main.py").write_text("def up(conn): pass\n")
    (directory / "20261104000000_main.py").write_text("def up(conn): pass\n")
    (directory / "20261106000000_newer.sql").write_text("SELECT 6;\n")
    commit()
    # Both a legacy rename and a timestamp collision fail against the advanced tip, absent from the PR tree.
    assert (
        "git mv backend/migrations/0092_renamed.sql backend/migrations/"
        in guard.check("main", legacy_head, root=tmp_path)[0]
    )
    assert "version also used by 20261104000000_main.py" in guard.check("main", colliding_head, root=tmp_path)[0]
    git("checkout", "-q", "feature")
    (directory / "20261104000000_renamed.sql").rename(directory / "20261105000000_renamed.sql")
    commit()
    # The edit to a migration main already has is refused; put back, the branch passes.
    assert guard.check("main", root=tmp_path) == [
        "backend/migrations/0001_old.sql: main already has this migration, and a server that applied it refuses a "
        "changed file. Restore it (git show <base>:<path> > <path>) and put the change in a new migration"
    ]
    (directory / "0001_old.sql").write_text("SELECT 1;\n")
    commit()
    assert guard.check("main", root=tmp_path) == []
    git("-c", "commit.gpgsign=false", "merge", "--no-edit", "main")
    # Legacy files inherited by merging main are allowed; the timestamp still sorts before main's newest.
    assert guard.check("main", root=tmp_path) == []

    # Exercise actual CLI exit statuses from an isolated checkout, including a missing base ref.
    script = tmp_path / "scripts/check_migration_order.py"
    script.parent.mkdir()
    script.write_text(Path(guard.__file__).read_text())
    for head, base, status in [
        (legacy_head, "main", 1),
        (colliding_head, "main", 1),
        ("HEAD", "main", 0),
        ("HEAD", "missing-base", 2),
    ]:
        result = subprocess.run(
            [sys.executable, str(script), "--base", base, "--head", head], cwd=tmp_path, capture_output=True, text=True
        )
        assert result.returncode == status, result.stdout + result.stderr


@pytest.mark.slow
def test_putting_back_the_released_file_after_main_edited_it_passes(tmp_path):
    def git(*args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "Acme", "GIT_AUTHOR_EMAIL": "dev@acme.example"}
        env |= {"GIT_COMMITTER_NAME": "Acme", "GIT_COMMITTER_EMAIL": "dev@acme.example"}
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True, env=env)

    def commit():
        git("add", "-A")
        git("-c", "commit.gpgsign=false", "commit", "-qm", "fixture")

    shipped = tmp_path / "backend/migrations/20261117023225_floor.py"
    shipped.parent.mkdir(parents=True)
    shipped.write_text("def up(conn): pass\n")
    git("init", "-q", "-b", "main")
    commit()
    git("tag", "v0.6.15")
    shipped.write_text("def up(conn): return\n")  # main edits it after the release
    commit()
    git("checkout", "-qb", "fix")
    shipped.write_text("def up(conn): pass\n")  # the fix puts the released file back
    commit()
    assert guard.check("main", root=tmp_path) == []
    shipped.write_text("def up(conn): return None\n")  # anything else is still an edit
    commit()
    assert "main already has this migration" in guard.check("main", root=tmp_path)[0]


def test_foreign_keys_off_migration_must_declare_foreign_key_tables():
    bad = paths("20261226000001_rebuild.py")
    good = paths("20261226000002_rebuild_scoped.py")
    found = guard.content_errors(
        bad + good,
        {
            bad[0]: "FOREIGN_KEYS_OFF = True\ndef up(conn):\n    pass\n",
            good[0]: "FOREIGN_KEYS_OFF = True\nFOREIGN_KEY_TABLES = ('tasks',)\ndef up(conn):\n    pass\n",
        },
    )
    assert len(found) == 1
    assert bad[0] in found[0] and "FOREIGN_KEY_TABLES" in found[0]


def test_sql_migration_cannot_disable_foreign_keys_directly():
    bad = paths("20261226000003_fk_off.sql")
    good = paths("20261226000004_commented.sql")
    found = guard.content_errors(
        bad + good,
        {
            bad[0]: "PRAGMA foreign_keys = OFF;\nDROP TABLE t;\n",
            good[0]: "-- PRAGMA foreign_keys = OFF is never used in .sql\nCREATE TABLE t(id TEXT);\n",
        },
    )
    assert len(found) == 1
    assert bad[0] in found[0] and "PRAGMA foreign_keys = OFF" in found[0]


def test_cutover_prerequisites_and_fk_tables_must_reference_existing_migrations():
    head = paths("20261226000001_a.sql", "20261226000002_b.py")
    bad_init = (
        "CUTOVER_PREREQUISITES = {'20261226000002_b': ('20261226000099_missing.sql',)}\n"
        "FOREIGN_KEY_TABLES = {'20261226000001_a': ()}\n"
    )
    found = guard.content_errors([], {}, init_source=bad_init, head_files=head)
    assert any("20261226000099_missing.sql" in msg for msg in found)
    assert any("non-empty tuple" in msg for msg in found)
    good_init = (
        "CUTOVER_PREREQUISITES = {'20261226000002_b': ('20261226000001_a.sql',)}\n"
        "FOREIGN_KEY_TABLES = {'20261226000002_b': ('tasks',)}\n"
    )
    assert guard.content_errors([], {}, init_source=good_init, head_files=head) == []


@pytest.mark.parametrize("prerequisite", ("20261226000001_a", "20261117023225_floor.sql"))
def test_a_cutover_prerequisite_must_name_a_file_the_loader_can_open(prerequisite):
    """The loader opens each value beside the migration, so a name without its extension or a retired file is a miss."""
    found = guard.content_errors(
        [],
        {},
        init_source=f"CUTOVER_PREREQUISITES = {{'20261226000002_b': ({prerequisite!r},)}}\n",
        head_files=paths("20261117023225_floor.sql", "20261226000001_a.sql", "20261226000002_b.py"),
        retired=["20261117023225_floor"],  # retired.txt lists versions, without the extension
    )
    assert len(found) == 1
    assert repr(prerequisite) in found[0]
