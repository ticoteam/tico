"""A read reaches the hub's modules without an import statement per row: on the free-threaded server each one also
counts references on objects every request thread shares."""

import builtins
import collections
import sys

from backend.tests.helpers.api import get, post

KEPT = {"hubdb", "read_cache", "row_clock"}


def test_a_warm_task_read_does_not_import_the_hub_again_for_each_row(api, monkeypatch):
    task = post(api, "tasks", {"owner": "ana", "title": "Review the draft", "body": "Please review."})
    for n in range(12):
        post(api, f"tasks/{task['id']}/comments", {"text": f"Note {n}"})
    path = f"tasks/{task['id']}"
    get(api, path)
    real, seen = builtins.__import__, collections.Counter()

    def counted(name, globals=None, locals=None, fromlist=(), level=0):
        if level and KEPT.intersection(fromlist or ()):
            caller = sys._getframe(1)
            seen[f"{caller.f_code.co_filename.rsplit('/', 1)[-1]}:{caller.f_lineno}"] += 1
        return real(name, globals, locals, fromlist, level)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", counted)
        read = get(api, path)
    assert len(read["comments"]) == 13  # the body and the notes
    assert max(seen.values()) < 13, seen.most_common(10)  # no line runs once per message
