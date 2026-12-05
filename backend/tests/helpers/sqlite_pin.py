"""The exact SQLite a CI job linked: .github/actions/sqlite sets TICO_SQLITE_VERSION to the pin it built, and the
interpreter that runs the tests (conftest.py) or the scale plans (scripts/check_scale_plans.py) must report it. Off CI
the variable is unset and nothing is checked here (backend/tests/test_sqlite_version.py holds the floor)."""

import os
import sqlite3
import sys


def problem(environ=os.environ, have=None):
    """Why this interpreter's SQLite is not the one CI linked, or None when it is (or no CI step set a pin)."""
    if "TICO_SQLITE_VERSION" not in environ:
        return None
    want = environ["TICO_SQLITE_VERSION"]
    have = have or sqlite3.sqlite_version
    if not want.strip():
        return "TICO_SQLITE_VERSION is set but empty: CI's SQLite step (.github/actions/sqlite) did not read a pin"
    if have != want:
        return (
            f"{sys.executable} runs SQLite {have}, not {want} (TICO_SQLITE_VERSION): run .github/actions/sqlite "
            "after setup-python, before the venv is made"
        )
    return None
