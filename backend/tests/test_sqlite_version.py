"""The SQLite under Python's sqlite3 is the one the images ship (SQLITE_VERSION in docker/versions.env) or newer.

The query planner changes between releases, and the plan tests (test_*_plan.py, scripts/check_scale_plans.py) pin the
plans 3.54.1 picks: a hosted runner's Ubuntu SQLite (3.45.1) planned a full index scan where the images seek. The
images build that SQLite (docker/sqlite.sh) and CI jobs link the same build (.github/actions/sqlite); there
conftest.py also holds every test interpreter to the exact pin (TICO_SQLITE_VERSION)."""

import sqlite3
from pathlib import Path

PIN = Path(__file__).resolve().parents[2] / "docker" / "versions.env"


def pinned():
    for line in PIN.read_text().splitlines():
        if line.startswith("SQLITE_VERSION="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"{PIN} has no SQLITE_VERSION")


def test_python_runs_the_pinned_sqlite_or_newer():
    want = pinned()
    assert sqlite3.sqlite_version_info >= tuple(map(int, want.split("."))), (
        f"Python's sqlite3 is SQLite {sqlite3.sqlite_version}; Tico runs {want} (SQLITE_VERSION in docker/versions.env) "
        "and its plan tests expect that planner. In CI, add .github/actions/sqlite after setup-python; on a dev "
        "machine, use a Python whose sqlite3 links a newer SQLite (Homebrew's python links Homebrew's sqlite)."
    )


def test_ci_holds_the_test_interpreter_to_the_exact_pin_and_refuses_an_empty_one():
    from backend.tests.helpers import sqlite_pin

    assert sqlite_pin.problem({}, have="3.45.1") is None  # off CI: the floor above applies
    assert sqlite_pin.problem({"TICO_SQLITE_VERSION": "3.54.1"}, have="3.54.1") is None
    assert "not 3.54.1" in sqlite_pin.problem({"TICO_SQLITE_VERSION": "3.54.1"}, have="3.55.0")
    assert "set but empty" in sqlite_pin.problem({"TICO_SQLITE_VERSION": ""}, have="3.54.1")
    assert "set but empty" in sqlite_pin.problem({"TICO_SQLITE_VERSION": " "}, have="3.54.1")
