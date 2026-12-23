"""The `tico task` commands that clients/commands/tasks.py runs itself, not through the tool's function: each sends
what the hand parser it replaced sent (clients/hubcli.py and clients/remotecli.py before the task specs)."""

import pytest

from clients.tests.helpers.cli_fixtures import run_line


def test_show_several_is_one_read(monkeypatch):
    result = run_line(["task", "show", "T1", "T2"], monkeypatch)
    assert result["tools"] == [["tico_task_show_many", {"ids": ["T1", "T2"]}]]


def test_show_one_reads_the_task(monkeypatch):
    result = run_line(["task", "show", "T1"], monkeypatch)
    assert ["GET", "tasks/T1?view=detail"] in [call[:2] for call in result["http"]]


def test_show_json_is_local_and_still_reads_the_task(monkeypatch):
    # the --version every change takes is no reason to refuse a read, and is not sent
    result = run_line(["task", "show", "T1", "--json", "--version", "3"], monkeypatch)
    assert result["exit"] == 0
    assert ["GET", "tasks/T1"] in [call[:2] for call in result["http"]]


def test_label_splits_comma_lists(monkeypatch):
    result = run_line(["task", "label", "T1", "--add", "a, b", "--add", "c", "--remove", "d"], monkeypatch)
    name, args = result["tools"][0]
    assert name == "tico_task_label"
    assert args["add"] == ["a", "b", "c"]
    assert args["remove"] == ["d"]


def test_link_sends_the_session_kind_and_the_wake_switch(monkeypatch):
    result = run_line(["task", "link", "T1", "https://example.com/pr/1", "--session", "--no-wake-once"], monkeypatch)
    name, args = result["tools"][0]
    assert name == "tico_task_link"
    assert args["kind"] == "session"
    assert args["wake_once"] is False


def test_link_leaves_out_what_was_not_given(monkeypatch):
    result = run_line(["task", "link", "T1", "https://example.com/pr/1"], monkeypatch)
    args = result["tools"][0][1]
    assert "kind" not in args
    assert "wake_once" not in args


def test_link_sends_on_behalf_of(monkeypatch):
    result = run_line(["task", "link", "T1", "https://example.com/pr/1", "--on-behalf-of", "M1"], monkeypatch)
    assert result["tools"][0][1]["on_behalf_of"] == "M1"


def test_unfollow_is_follow_with_unfollow_true(monkeypatch):
    result = run_line(["task", "unfollow", "T1"], monkeypatch)
    assert result["tools"][0][0] == "tico_task_follow"
    assert result["tools"][0][1]["unfollow"] is True


def test_the_request_operation_id_is_sent(monkeypatch):
    from clients.commands import tasks

    keys = []

    class Api:
        def post(self, path, body=None, key=None, **_):
            keys.append(key)
            return {"ok": True}

    monkeypatch.setenv("HUB_OPERATION_ID", "op-7")
    tasks._call(Api(), "tico_task_run", {"id": "T1"})
    assert keys == ["op-7"]


@pytest.mark.parametrize(
    "argv, tool",
    [
        (["task", "delete", "T1"], "tico_task_delete"),
        (["task", "deleted"], "tico_task_deleted"),
        (["task", "restore", "T1"], "tico_task_restore"),
        (["task", "run", "T1"], "tico_task_run"),
        (["task", "comment-delete", "T1", "C1"], "tico_task_comment_delete"),
        (["task", "comment-withdraw", "T1", "C1"], "tico_task_comment_withdraw"),
        (["task", "comment-edit", "T1", "C1", "fixed", "--ok", "OK1"], "tico_task_comment_edit"),
        (["task", "done", "T1", "-m", "shipped"], "tico_task_done"),
        (["task", "snooze", "T1", "-m", "later"], "tico_task_snooze"),
        (["task", "file", "Write it", "--parent", "T1"], "tico_task_file"),
        (["task", "ask", "T1", "what next?"], "tico_task_ask"),
    ],
)
def test_each_command_calls_its_tool(monkeypatch, argv, tool):
    assert run_line(argv, monkeypatch)["tools"][0][0] == tool


@pytest.mark.parametrize(
    "tool, fields",
    [
        ("tico_task_comment", {"text": "Done."}),
        ("tico_task_comment_edit", {"comment_id": "C1", "text": "Done now."}),
        ("tico_task_comment_delete", {"comment_id": "C1"}),
        ("tico_task_comment_withdraw", {"comment_id": "C1"}),
    ],
)
def test_a_comments_answer_is_the_comment_not_the_whole_conversation(tool, fields):
    from clients import hubtools

    class Api:
        def post(self, path, body=None, key=None, **_):
            assert path.startswith("tasks/T1/comments")
            return {"comment": {"id": "C1"}, "comments": [{"id": "C0"}, {"id": "C1"}], "woke": False}

    assert hubtools.BY_NAME[tool]["fn"](Api(), {"id": "T1", **fields}) == {"comment": {"id": "C1"}, "woke": False}


@pytest.mark.parametrize(
    "tool, fields, kept",
    [
        ("tico_task_move", {"to": "next"}, ()),
        ("tico_task_done", {"note": "Shipped."}, ()),
        ("tico_task_update", {"title": "Ship it"}, ()),
        ("tico_task_snooze", {"why": "Waiting on the vendor"}, ()),
        ("tico_task_unsnooze", {}, ()),
        ("tico_task_answer", {"requirement": "r-1", "value": "ok"}, ()),
        ("tico_task_relate", {"task": "T2"}, ("relations",)),
        ("tico_task_link", {"url": "https://example.com/pr/1"}, ("links",)),
        ("tico_task_attach", {"req": "Spec page", "page": "page:file-1"}, ("attachments",)),
    ],
)
def test_a_changes_answer_leaves_out_the_tasks_lists_it_did_not_touch(tool, fields, kept):
    from clients import hubtools

    lists = {
        "attachments": [{"id": "file-1"}],
        "links": [{"id": "l-1"}],
        "relations": {"parent": None, "after": ["T3"]},
    }

    class Api:
        def get(self, path, **_):
            return {"actor": "bot:finance", "role": "bot"} if path == "me" else {"task": {"version": 3}}

        def post(self, path, body=None, key=None, **_):
            assert path.startswith("tasks/T1")
            return {"task": {"id": "T1", "status": "active", **lists}}

    task = hubtools.BY_NAME[tool]["fn"](Api(), {"id": "T1", "version": 3, **fields})["task"]
    left = [name for name in lists if name not in kept]
    assert task == {
        "id": "T1",
        "status": "active",
        **{name: lists[name] for name in kept},
        "left_out": f"{', '.join(left)}: tico task show has them",
    }


def test_a_changes_answer_with_nothing_to_leave_out_is_as_the_server_sent_it():
    from clients.commands._shared import changed_task

    for answer in (
        {"task": {"id": "T1", "attachments": [], "links": [], "relations": {"parent": None, "after": []}}},
        {"task": {"id": "T1"}},
        {"tasks": ["T1", "T2"]},
        None,
    ):
        assert changed_task(answer) is answer
