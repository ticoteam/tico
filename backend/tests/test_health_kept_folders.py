"""Health's Task worktrees check names a folder the runner's restore kept beside a task's checkout
(runner-rs/src/worktrees.rs move_aside), as a note on a check that stays green."""

import json

from backend.store import H
from backend.tests.helpers.api import get
from backend.tests.helpers.run_failures import setup


def _worktree(api, detail):
    with api.app.state.store.transaction() as c:
        task = c.execute("SELECT id FROM tasks WHERE owner_id='bot:ops' ORDER BY rowid LIMIT 1").fetchone()[0]
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,computer_id,path,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                H.new_id(),
                task,
                "worktree",
                "file:///work/product",
                "work",
                "present",
                "human:ana",
                H.now(),
                "",
                "tasks/abcd1234/org__product",
                json.dumps(detail),
            ),
        )


def _worktrees(api):
    return next(row for row in get(api, "health")["checks"] if row["id"] == "worktrees")


def test_a_kept_folder_is_named_on_a_green_worktrees_check(api, monkeypatch):
    setup(api, monkeypatch, tasks=1)
    kept = ".left-behind/org__product-20261128T201000Z"
    _worktree(api, {"size_mb": 3, "restore_source": f"Kept earlier files in {kept}; local (remote unavailable)"})
    check = _worktrees(api)
    assert check["status"] == "ok", check
    assert f"kept earlier files of a task in tasks/abcd1234/{kept}" in check["summary"], check


def test_a_restore_without_a_kept_folder_adds_no_note(api, monkeypatch):
    setup(api, monkeypatch, tasks=1)
    _worktree(api, {"size_mb": 3, "restore_source": "local (remote unavailable)"})
    check = _worktrees(api)
    assert check["status"] == "ok" and "kept earlier files" not in check["summary"], check


def test_a_kept_folder_whose_name_holds_a_semicolon_is_named_whole(api, monkeypatch):
    setup(api, monkeypatch, tasks=1)
    kept = ".left-behind/product; notes-20261128T201000Z-2"
    _worktree(api, {"size_mb": 3, "restore_source": f"Kept earlier files in {kept}; local (remote unavailable)"})
    assert f"in tasks/abcd1234/{kept}" in _worktrees(api)["summary"]
