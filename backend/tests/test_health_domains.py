"""The domains split out of health.py (M-6a): every moved name still reads as `health.<name>` and is the moved
module's own object, each domain module loads without health (so health can import it at its top), and the moved
code reaches health's names at call time through `HE`, so a test that patches `health.<name>` (_fenced_queue_reason,
DIAGNOSTIC_LIMIT, view) patches the moved callers too, a moved constant included."""

import ast
import builtins
import subprocess
import symtable
import sys
from pathlib import Path

import pytest

from backend import health, health_fleet, health_github, health_server

ROOT = Path(__file__).resolve().parents[2]

MOVED = {
    health_fleet: (
        "_login_dependencies",
        "_gateway_covered",
        "_login_problem",
        "runner_route_latency",
        "SESSION_WORKTREES_MAX",
        "SESSION_WORKTREES_DISK_SHARE",
        "_session_worktrees",
        "_disk_row",
        "_computers",
        "_hosted_warnings",
        "_reported",
        "_rejected",
        "_needs_sign_in",
        "_plans_held",
        "_subscription_runtimes",
        "_has_working_subscription",
        "_rejected_summary",
        "_computer_login_fixes",
        "_rejected_fixes",
        "SILENT_MINUTES",
        "silent_computers",
        "quiet_minutes",
        "_bot_computers",
        "_queue_items",
        "_queue_words",
        "_silent_words",
        "_fenced_queue_reason",
        "_claimable",
        "queue_counts",
        "_waiting",
        "_limit",
        "refused_queues",
        "_movable",
        "runtime_choice",
        "TURNS_ON_PURPOSE",
        "turns_late",
        "_stuck",
        "holding_turns",
        "visible_turns",
        "_turn_words",
        "OUTSIDE_WAIT",
        "updating_words",
        "_can",
    ),
    health_github: (
        "PUBLISH_WARNING",
        "_unpublished",
        "_withheld",
        "_history_check",
        "missing_repositories",
        "failed_repository_copies",
        "repository_fix",
        "GITHUB_HEALTH",
        "token_failure",
        "_github",
        "_github_repo_create",
        "_github_workflows",
        "_app_lacks",
        "_github_release_cut",
        "_github_merge_ok",
        "_github_workflow_edits",
        "note_github_token",
        "DENIES_WARNING",
        "GITHUB_WRITES",
        "WRITE_VERBS",
        "harness_denies",
        "_harness_denies_check",
    ),
    health_server: (
        "BACKUP_UNSENT_FILES",
        "PROXIES",
        "_age_status",
        "_unsent_limit",
        "_backups",
        "_key_files_words",
        "SEALED_FIX",
        "_sealed_secrets",
        "KEY_LOST",
        "_signin",
        "_server_settings",
        "storage_settings",
        "storage_view",
    ),
}


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in MOVED.items() for n in names])
def test_each_moved_name_is_the_same_object_through_health(module, name):
    assert getattr(health, name) is getattr(module, name)
    if callable(getattr(module, name)):
        assert getattr(module, name).__module__ == module.__name__


def test_each_domain_lists_what_health_re_exports():
    for module, names in MOVED.items():
        assert sorted(module.__all__) == sorted(names), module.__name__
    every = [n for names in MOVED.values() for n in names]
    assert len(every) == len(set(every))


@pytest.mark.parametrize("module", sorted(m.__name__ for m in MOVED))
def test_a_domain_module_loads_without_health(module):
    probe = f"import sys, {module}; print('backend.health' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False", done.stderr


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_every_health_name_a_moved_module_reads_is_on_health(module):
    # The moved code reaches health's names at call time (`HE.H`, `HE.read_cache`): an import health no longer uses
    # itself must stay, or the moved code fails only when it runs.
    tree = ast.parse(Path(module.__file__).read_text())
    read = {
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "HE"
    }
    assert read  # the walk found the reads
    assert sorted(name for name in read if not hasattr(health, name)) == []


def _function_globals(table):
    out = set()
    for child in table.get_children():
        if child.get_type() == "function":
            out |= {s.get_name() for s in child.get_symbols() if s.is_global() and s.is_referenced()}
        out |= _function_globals(child)
    return out


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_moved_code_reaches_health_names_only_through_he(module):
    """A bare call to a health name (its own moved ones included) would miss a test's patch of `health.<name>`. A
    default argument is read once at load, as it was in health.py (`silent_computers`' SILENT_MINUTES)."""
    text = Path(module.__file__).read_text()
    tree = ast.parse(text)
    imported = {
        (a.asname or a.name).split(".")[0]
        for n in tree.body
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in n.names
    }
    bare = _function_globals(symtable.symtable(text, module.__file__, "exec")) - imported - set(dir(builtins)) - {"_HE"}
    assert sorted(bare & set(dir(health))) == []


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_a_moved_module_imports_nothing_health_binds(module):
    """A module health imports too (json, os, shlex, datetime) is read through `HE`, so a test that patches
    `health.datetime` or `health.os` still reaches the moved code, as it did when the code was in health.py."""
    tree = ast.parse(Path(module.__file__).read_text())
    type_only = {
        id(n)
        for block in tree.body
        if isinstance(block, ast.If) and ast.unparse(block.test) == "TYPE_CHECKING"
        for stmt in block.body  # its `else:` runs, so its imports count
        for n in ast.walk(stmt)
    }
    # Every import that runs, the ones inside functions too: `import json` in a function would bind its own json.
    imported = {
        (a.asname or a.name).split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, (ast.Import, ast.ImportFrom)) and id(n) not in type_only
        for a in n.names
    }
    assert sorted(imported & set(dir(health))) == []


def test_health_still_binds_the_modules_the_moved_code_reads():
    import json
    import os
    import shlex
    from datetime import datetime, timezone

    assert (health.json, health.os, health.shlex, health.datetime, health.timezone) == (
        json,
        os,
        shlex,
        datetime,
        timezone,
    )


def test_a_patch_of_health_datetime_reaches_moved_quiet_minutes(monkeypatch):
    from datetime import datetime, timezone

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 30, 12, 0, tzinfo=tz)

    monkeypatch.setattr(health, "datetime", Frozen)
    assert health.quiet_minutes("2026-11-30T11:00:00Z") == 60
    assert health.quiet_minutes("") == 0
    assert health.timezone is timezone


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_moved_code_does_not_name_its_own_module(module):
    # A moved `getLogger(__name__)` would log as backend.health_<x>, not backend.health (#4998's lesson). Code only:
    # a comment naming these is fine, and so is a logger with a fixed name.
    tree = ast.parse(Path(module.__file__).read_text())
    own = [
        ast.unparse(n)
        for n in ast.walk(tree)
        if (isinstance(n, ast.Name) and n.id in ("__name__", "__file__", "__spec__"))
        or (isinstance(n, ast.Attribute) and n.attr == "__module__")
    ]
    assert own == []


def test_a_patch_of_a_health_helper_reaches_moved_queue_words(monkeypatch):
    row = {"queued": 2, "dead": 0}
    assert "PLURAL" not in health._queue_words(row, 20)
    monkeypatch.setattr(health, "_plural", lambda n, one, many=None: "PLURAL")
    assert "PLURAL" in health._queue_words(row, 20)


def test_a_patch_of_a_moved_name_on_health_reaches_its_own_module(monkeypatch):
    row = {
        "computer": "Mac",
        "running": 1,
        "turns": [{"task_title": "", "name": "Ana", "since": "2026-11-30T04:05:00"}],
    }
    assert health.OUTSIDE_WAIT in health.updating_words(row)
    monkeypatch.setattr(health, "OUTSIDE_WAIT", "OUTSIDE-SENTINEL")
    monkeypatch.setattr(health, "_turn_words", lambda turn, titled=True: "TURN-SENTINEL")
    words = health.updating_words(row)
    assert "OUTSIDE-SENTINEL" in words and "TURN-SENTINEL" in words


def test_a_patch_of_a_moved_constant_on_health_reaches_the_server_checks(monkeypatch):
    monkeypatch.setattr(health.replication, "sync_interval_seconds", lambda: 60)
    assert health._unsent_limit() == health.BACKUP_UNSENT_FILES
    monkeypatch.setattr(health, "BACKUP_UNSENT_FILES", 7)
    assert health._unsent_limit() == 120


def test_a_patch_of_one_domain_reaches_another_through_health(monkeypatch):
    # GitHub's unpublished-history check reads the fleet's readiness warnings through health.
    monkeypatch.setattr(health, "_reported", lambda c, prefix, limit=200: [("ana", f"{prefix}x"), ("bo", "y")])
    assert health._unpublished(None, withheld=("bo",)) == [("ana", health.PUBLISH_WARNING + "x")]
