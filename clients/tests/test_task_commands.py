"""The task engine's bot commands (docs/dev/pipelines-v3-cutover.md, Bot commands): each `tico task ...` line and its
MCP tool send the same request to the plan's route, with the version the bot was given; none reads the task to find
one. A refusal says what is missing and what the bot may run next. The API is a recorder; no server runs."""

import json

import pytest

from clients import hubcli, hubtools, remotecli
from clients.commands import tasks as task_commands
from clients.tico import APIError


class Recorder:
    """The API a tool calls: each request recorded as (method, path, body), the task read answered from `task`."""

    def __init__(self, task=None):
        self.calls, self.task = [], task or {"id": "T1", "version": 3, "labels": ["bug"]}
        self.__dict__["_tico_is_agent_ops"] = False

    def get(self, path, **query):
        self.calls.append(("GET", path, {k: v for k, v in query.items() if v is not None}))
        if path == "me":
            return {"actor": "bot:ops", "kind": "bot"}
        if path == "needs-you":
            return {"items": [{"kind": "ask"}, {"kind": "task"}, {"kind": "ask"}, {"kind": "mention"}]}
        if path == "tasks":
            return {"tasks": [{"id": "T1", "version": 3, "stage_id": "general-todo", "turn": None}]}
        return {"task": self.task}

    def post(self, path, body=None, key=None):
        return self.call("POST", path, body, key)

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        self.calls.append((method, path, body))
        return {"task": {"id": "T1", "version": 4}}

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


# (the command line, the tool and its arguments, the request both send)
COMMANDS = [
    (
        ["task", "done", "T1", "-m", "Shipped the notes", "--version", "3"],
        ("tico_task_done", {"id": "T1", "note": "Shipped the notes", "version": 3}),
        ("POST", "tasks/T1/done", {"version": 3, "note": "Shipped the notes"}),
    ),
    (
        ["task", "move", "T1", "next", "-m", "The reviewer is away", "--version", "3"],
        ("tico_task_move", {"id": "T1", "to": "next", "why": "The reviewer is away", "version": 3}),
        ("POST", "tasks/T1/move", {"to": "next", "version": 3, "why": "The reviewer is away"}),
    ),
    (
        ["task", "move", "T1", "Build", "--version", "3"],
        ("tico_task_move", {"id": "T1", "to": "Build", "version": 3}),
        ("POST", "tasks/T1/move", {"to": "Build", "version": 3}),
    ),
    (
        ["task", "move", "T1", "--to", "Backlog/On ice", "-m", "Parked", "--version", "3"],
        ("tico_task_move", {"id": "T1", "to_pipeline": "Backlog", "to": "On ice", "why": "Parked", "version": 3}),
        ("POST", "tasks/T1/move", {"to": "On ice", "to_pipeline": "Backlog", "version": 3, "why": "Parked"}),
    ),
    (
        ["task", "move", "--from", "Dev/Ideas", "--to", "Backlog", "-m", "Old ideas"],
        (
            "tico_task_move",
            {"from_pipeline": "Dev", "from_stage": "Ideas", "to_pipeline": "Backlog", "why": "Old ideas"},
        ),
        (
            "POST",
            "tasks/move",
            {"from": {"pipeline": "Dev", "stage": "Ideas"}, "to_pipeline": "Backlog", "why": "Old ideas"},
        ),
    ),
    (
        ["task", "move", "--from", "Dev/Ideas", "closed", "-m", "Stale"],
        ("tico_task_move", {"from_pipeline": "Dev", "from_stage": "Ideas", "to": "closed", "why": "Stale"}),
        ("POST", "tasks/move", {"from": {"pipeline": "Dev", "stage": "Ideas"}, "to": "closed", "why": "Stale"}),
    ),
    (
        ["task", "reassign", "--from", "Dev/Ideas", "ana", "-m", "Hers now"],
        ("tico_task_reassign", {"from_pipeline": "Dev", "from_stage": "Ideas", "owner": "ana", "why": "Hers now"}),
        ("POST", "tasks/owner", {"from": {"pipeline": "Dev", "stage": "Ideas"}, "owner": "ana", "why": "Hers now"}),
    ),
    (
        ["task", "snooze", "--from", "Dev/Ideas", "--until", "2026-12-01", "-m", "After the launch"],
        (
            "tico_task_snooze",
            {"from_pipeline": "Dev", "from_stage": "Ideas", "until": "2026-12-01", "why": "After the launch"},
        ),
        (
            "POST",
            "tasks/snooze",
            {"from": {"pipeline": "Dev", "stage": "Ideas"}, "until": "2026-12-01", "why": "After the launch"},
        ),
    ),
    (
        ["task", "close", "T1", "-m", "Not needed", "--version", "3"],
        ("tico_task_close", {"id": "T1", "why": "Not needed", "version": 3}),
        ("POST", "tasks/T1/move", {"to": "closed", "version": 3, "why": "Not needed"}),
    ),
    (
        ["task", "reassign", "T1", "ana", "-m", "Hers to sign", "--version", "3"],
        ("tico_task_reassign", {"id": "T1", "owner": "ana", "why": "Hers to sign", "version": 3}),
        ("POST", "tasks/T1/owner", {"owner": "ana", "version": 3, "why": "Hers to sign"}),
    ),
    (
        [
            "task",
            "ask",
            "T1",
            "--to",
            "chris",
            "OK the plan?",
            "--for",
            "file:12@1",
            "--content",
            '{"version":1}',
            "--show",
            "page:12",
            "--version",
            "3",
        ],
        (
            "tico_task_ask",
            {
                "id": "T1",
                "to": "chris",
                "line": "OK the plan?",
                "subject": "file:12@1",
                "content": {"version": 1},
                "show": ["page:12"],
                "version": 3,
            },
        ),
        (
            "POST",
            "tasks/T1/oks",
            {
                "to": "chris",
                "line": "OK the plan?",
                "version": 3,
                "subject": "file:12@1",
                "content": {"version": 1},
                "show": ["page:12"],
            },
        ),
    ),
    (
        ["task", "ask", "T1", "--withdraw", "--requirement", "r9", "-m", "Found it myself"],
        ("tico_task_ask", {"id": "T1", "withdraw": True, "requirement": "r9", "why": "Found it myself"}),
        ("DELETE", "tasks/T1/asks/r9", {"why": "Found it myself"}),
    ),
    (
        ["task", "answer", "T1", "r9", "no", "-m", "Wrong totals", "--version", "3"],
        ("tico_task_answer", {"id": "T1", "requirement": "r9", "value": "no", "note": "Wrong totals", "version": 3}),
        ("POST", "tasks/T1/asks/r9/answer", {"value": "no", "version": 3, "note": "Wrong totals"}),
    ),
    (
        ["task", "give", "T1", "r9", "--to", "ben", "--version", "3"],
        ("tico_task_give", {"id": "T1", "requirement": "r9", "to": "ben", "version": 3}),
        ("POST", "tasks/T1/asks/r9/give", {"to": "ben", "version": 3}),
    ),
    (
        ["task", "snooze", "T1", "--until", "2026-11-14", "-m", "Vendor replies by Nov 14", "--version", "3"],
        ("tico_task_snooze", {"id": "T1", "until": "2026-11-14", "why": "Vendor replies by Nov 14", "version": 3}),
        ("POST", "tasks/T1/snooze", {"version": 3, "until": "2026-11-14", "why": "Vendor replies by Nov 14"}),
    ),
    (
        ["task", "unsnooze", "T1", "-m", "Back now"],
        ("tico_task_unsnooze", {"id": "T1", "why": "Back now"}),
        ("POST", "tasks/T1/unsnooze", {"why": "Back now"}),
    ),
    (
        ["task", "queue", "T1", "--version", "3"],
        ("tico_task_queue", {"id": "T1", "version": 3}),
        ("POST", "tasks/T1/queue", {"version": 3}),
    ),
    (
        ["task", "release", "T1", "--version", "3"],
        ("tico_task_release", {"id": "T1", "version": 3}),
        ("POST", "tasks/T1/release", {"version": 3}),
    ),
    (
        ["task", "release", "T1", "--tag", "v1.2.0", "--version", "3"],
        ("tico_task_release", {"id": "T1", "tag": "v1.2.0", "version": 3}),
        ("POST", "tasks/T1/release", {"version": 3, "tag": "v1.2.0"}),
    ),
    (
        ["task", "unlink", "T1", "L7"],
        ("tico_task_unlink", {"id": "T1", "link": "L7"}),
        ("DELETE", "tasks/T1/links/L7", {}),
    ),
    (
        ["task", "update", "T1", "--title", "Ship the notes", "--due", "2026-11-14T17:00:00Z", "--version", "3"],
        ("tico_task_update", {"id": "T1", "title": "Ship the notes", "due": "2026-11-14T17:00:00Z", "version": 3}),
        ("POST", "tasks/T1", {"version": 3, "title": "Ship the notes", "due": "2026-11-14T17:00:00Z"}),
    ),
    (
        ["task", "label", "T1", "--add", "docs,launch", "--remove", "bug", "--version", "3"],
        ("tico_task_label", {"id": "T1", "add": ["docs", "launch"], "remove": ["bug"], "version": 3}),
        ("POST", "tasks/T1", {"version": 3, "labels_add": ["docs", "launch"], "labels_remove": ["bug"]}),
    ),
    (
        ["task", "file", "Sign the FCC filing", "--parent", "T1", "--pipeline", "general", "--owner", "ana"],
        ("tico_task_file", {"parent": "T1", "title": "Sign the FCC filing", "pipeline": "general", "owner": "ana"}),
        (
            "POST",
            "tasks",
            {
                "owner": "ana",
                "title": "Sign the FCC filing",
                "due": None,
                "goal_id": None,
                "pipeline": "general",
                "parent": "T1",
            },
        ),
    ),
]


@pytest.mark.parametrize("argv, tool, request_", COMMANDS, ids=[" ".join(c[0][:2]) for c in COMMANDS])
def test_each_command_and_its_tool_send_the_plans_request_with_the_version_given(monkeypatch, argv, tool, request_):
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    monkeypatch.delenv("HUB_OPERATION_ID", raising=False)
    cli = Recorder()
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: cli)
    args = hubcli.parser().parse_args(argv)
    assert remotecli.tool_name(args.fn) == tool[0], "a command is its tool's name"
    remotecli.run(args)
    mcp = Recorder()
    hubtools.BY_NAME[tool[0]]["fn"](mcp, tool[1])
    assert hubtools.argument_error(tool[1], hubtools.BY_NAME[tool[0]]["inputSchema"]) is None
    assert cli.writes() == mcp.writes() == [request_]
    reads = [path for method, path, _ in mcp.calls if method == "GET"]
    assert "tasks/T1" not in reads, "no tool reads the task before writing"


def test_the_tools_send_human_as_it_is_for_the_server_to_check():
    """`human` names a person for the task's `human` role, and only the server may say who that can be (a person who
    can sign in and read the task): the tools send it as given, never as a raw role write. "" takes the role off; `me`
    is the caller."""
    api = Recorder()
    hubtools.BY_NAME["tico_task_create"]["fn"](api, {"title": "Ship the notes", "human": "me"})
    hubtools.BY_NAME["tico_task_update"]["fn"](api, {"id": "T1", "human": "ana", "version": 3})
    hubtools.BY_NAME["tico_task_update"]["fn"](api, {"id": "T1", "human": "", "version": 3})
    sent = [body for _, _, body in api.writes()]
    assert [body["human"] for body in sent] == ["bot:ops", "ana", ""]
    assert all("roles" not in body for body in sent)


@pytest.mark.parametrize(
    "name, args",
    [
        ("tico_task_reassign", {"id": "T1", "owner": "ana", "version": 3}),
        ("tico_task_done", {"id": "T1", "version": 3}),
        ("tico_task_move", {"id": "T1", "to": "next", "why": "x", "version": 3}),
        ("tico_task_close", {"id": "T1", "why": "x", "version": 3}),
        ("tico_task_answer", {"id": "T1", "requirement": "r9", "value": "ok", "version": 3}),
    ],
)
def test_the_assistant_cites_the_persons_message_on_a_change_they_asked_for(name, args):
    seen = []

    class Assistant(Recorder):
        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            seen.append((method, path, delegate))
            return {"task": {"id": "T1"}}

    hubtools.BY_NAME[name]["fn"](Assistant(), {**args, "on_behalf_of": "turn"})
    assert [delegate for method, _, delegate in seen if method != "GET"] == ["turn"]
    assert "on_behalf_of" in hubtools.BY_NAME[name]["inputSchema"]["properties"]
    words = ["task", name.removeprefix("tico_task_"), *{"tico_task_reassign": ["T1", "ana"]}.get(name, ["T1"])]
    if name == "tico_task_move":
        words.append("next")
    if name == "tico_task_answer":
        words += ["r9", "ok"]
    assert hubcli.parser().parse_args([*words, "--on-behalf-of", "turn"]).on_behalf_of == "turn"


def test_a_relation_is_a_note_and_a_blocking_one_says_what_to_do_instead(monkeypatch, capsys):
    api = Recorder()
    hubtools.task_relate(api, {"id": "T1", "task": "T2", "kind": "duplicate_of"})
    assert api.writes() == [("POST", "tasks/T1/relations", {"task": "T2", "kind": "duplicate_of", "remove": False})]
    assert "enum" not in hubtools.BY_NAME["tico_task_relate"]["inputSchema"]["properties"]["kind"]
    for kind in ("blocks", "blocked_by"):
        with pytest.raises(ValueError) as refused:
            hubtools.task_relate(Recorder(), {"id": "T1", "task": "T2", "kind": kind})
        assert str(refused.value) == hubtools.BLOCKING_GONE and "depends_on" in str(refused.value)
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    cli = Recorder()
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: cli)
    assert remotecli.main(hubcli.parser().parse_args(["task", "relate", "T1", "T2", "--kind", "blocks"])) == 64
    assert json.loads(capsys.readouterr().out)["detail"] == hubtools.BLOCKING_GONE and cli.writes() == []


def test_depends_on_takes_three_words_and_unrelate_takes_it_off(monkeypatch):
    """`tico task relate 307 depends_on 304` (the spec's words), `--kind depends_on` and the MCP tool all write the same
    relation; `tico task unrelate` takes it off."""
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    sent = []
    for words in (
        ["relate", "T1", "depends_on", "#T2"],
        ["relate", "T1", "T2", "--kind", "depends_on"],
        ["unrelate", "T1", "depends_on", "T2"],
    ):
        cli = Recorder()
        monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: cli)
        remotecli.run(hubcli.parser().parse_args(["task", *words]))
        sent.append(cli.writes())
    write = ("POST", "tasks/T1/relations", {"task": "T2", "kind": "depends_on", "remove": False})
    assert sent == [[write], [write], [(*write[:2], {**write[2], "remove": True})]]
    api = Recorder()
    hubtools.task_relate(api, {"id": "T1", "task": "T2", "kind": "depends_on"})
    assert api.writes() == [write]
    same = Recorder()
    hubtools.task_relate(same, {"id": "T1", "task": "depends_on", "other": "T2", "kind": "depends-on"})
    assert same.writes() == [write]
    with pytest.raises(ValueError, match="Two kinds"):
        hubtools.task_relate(Recorder(), {"id": "T1", "task": "depends_on", "other": "T2", "kind": "follow_up"})


def test_depends_on_until_released_goes_to_the_api_from_the_cli_and_the_mcp_tool(monkeypatch):
    """`tico task relate <id> depends_on <task> --until released` and the MCP tool's `until` send `until: released`; it
    goes with depends_on only."""
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    cli = Recorder()
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: cli)
    remotecli.run(hubcli.parser().parse_args(["task", "relate", "T1", "depends_on", "T2", "--until", "released"]))
    write = ("POST", "tasks/T1/relations", {"task": "T2", "kind": "depends_on", "remove": False, "until": "released"})
    assert cli.writes() == [write]
    api = Recorder()
    hubtools.task_relate(api, {"id": "T1", "task": "T2", "kind": "depends_on", "until": "released"})
    assert api.writes() == [write]
    assert hubtools.BY_NAME["tico_task_relate"]["inputSchema"]["properties"]["until"]["enum"] == ["released"]
    with pytest.raises(ValueError, match="goes with depends_on"):
        hubtools.task_relate(Recorder(), {"id": "T1", "task": "T2", "kind": "follow_up", "until": "released"})


def test_give_takes_the_person_as_to_or_as_a_third_word_and_needs_one(monkeypatch, capsys):
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    sent = []
    for words in (["--to", "ben"], ["ben"]):
        cli = Recorder()
        monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: cli)
        remotecli.run(hubcli.parser().parse_args(["task", "give", "T1", "r9", *words, "--version", "3"]))
        sent.append(cli.writes())
    assert sent[0] == sent[1] == [("POST", "tasks/T1/asks/r9/give", {"to": "ben", "version": 3})]
    cli = Recorder()
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: cli)
    assert remotecli.main(hubcli.parser().parse_args(["task", "give", "T1", "r9", "--version", "3"])) == 64
    assert json.loads(capsys.readouterr().out)["detail"] == "Say who it goes to: --to <person>" and not cli.writes()


def test_label_sends_server_side_deltas_without_reading_the_task_first():
    api = Recorder(task={"id": "T1", "version": 7, "labels": ["bug"]})
    hubtools.task_label(api, {"id": "T1", "add": ["docs"], "version": 3})
    assert api.writes() == [("POST", "tasks/T1", {"version": 3, "labels_add": ["docs"]})]
    assert [p for m, p, _ in api.calls if m == "GET"] == []


def test_label_as_taught_needs_no_version_and_posts_deltas_directly(monkeypatch):
    # policies/handoffs.md teaches `tico task label <id> --add x` with no version: deltas merge atomically on the server.
    api = Recorder(task={"id": "T1", "version": 7, "labels": ["bug"]})
    hubtools.task_label(api, {"id": "T1", "add": ["pricing-page"]})
    assert api.writes() == [("POST", "tasks/T1", {"labels_add": ["pricing-page"]})]
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    cli = Recorder(task={"id": "T1", "version": 7, "labels": []})
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: cli)
    assert remotecli.main(hubcli.parser().parse_args(["task", "label", "T1", "--add", "pricing-page"])) == 0
    assert cli.writes() == [("POST", "tasks/T1", {"labels_add": ["pricing-page"]})]


@pytest.mark.parametrize(
    "name, args",
    [
        ("tico_task_done", {"id": "T1", "note": "x"}),
        ("tico_task_move", {"id": "T1", "to": "next", "why": "x"}),
        ("tico_task_close", {"id": "T1", "why": "x"}),
        ("tico_task_reassign", {"id": "T1", "owner": "ana"}),
        ("tico_task_ask", {"id": "T1", "to": "chris", "line": "OK?", "subject": "file:12@1", "content": {}}),
        ("tico_task_answer", {"id": "T1", "requirement": "r9", "value": "ok"}),
        ("tico_task_give", {"id": "T1", "requirement": "r9", "to": "ben"}),
        ("tico_task_snooze", {"id": "T1", "why": "x"}),
        ("tico_task_update", {"id": "T1", "title": "x"}),
    ],
)
def test_without_a_version_a_change_says_to_add_the_version_and_sends_nothing(name, args):
    api = Recorder()
    with pytest.raises(ValueError, match=r"^Add --version N"):
        hubtools.BY_NAME[name]["fn"](api, args)
    assert api.calls == []
    # Over MCP it is the tool's own answer, not a schema error: the bot is told what to run.
    reply = hubtools.Protocol(Recorder(), kind="bot").handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    )
    assert reply["result"]["structuredContent"] == {
        "error": "usage",
        "detail": hubtools.version_needed("T1"),
        "retryable": False,
    }


def test_without_a_version_the_cli_prints_the_same_line_and_exits_with_the_usage_code(monkeypatch, capsys):
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    api = Recorder()
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: api)
    assert remotecli.main(hubcli.parser().parse_args(["task", "done", "T1", "-m", "x"])) == 64
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"error": "usage", "detail": hubtools.version_needed("T1"), "retryable": False}
    assert api.writes() == []


def test_withdraw_finds_the_one_ask_the_bot_may_take_back_and_names_them_when_there_are_several():
    one = {
        "id": "T1",
        "to_leave": [{"requirement_id": "r1", "may": ["done"]}, {"requirement_id": "r9", "may": ["withdraw"]}],
    }
    api = Recorder(task=one)
    hubtools.task_ask(api, {"id": "T1", "withdraw": True})
    assert api.writes() == [("DELETE", "tasks/T1/asks/r9", {})]  # an OK only
    two = {"id": "T1", "to_leave": [{"requirement_id": r, "may": ["withdraw"]} for r in ("r8", "r9")]}
    with pytest.raises(ValueError, match="--requirement r8, r9"):
        hubtools.task_ask(Recorder(task=two), {"id": "T1", "withdraw": True})
    with pytest.raises(ValueError, match="No ask of yours"):
        hubtools.task_ask(Recorder(task={"id": "T1", "to_leave": []}), {"id": "T1", "withdraw": True})


def test_action_approval_requires_exact_content_before_sending():
    api = Recorder()
    args = {"id": "T1", "to": "chris", "line": "Send?", "kind": "ok", "subject": "file:12@1", "version": 1}
    with pytest.raises(ValueError, match="--content"):
        hubtools.task_ask(api, args)
    assert api.calls == []


def test_an_ask_names_who_and_the_line_before_anything_is_sent():
    api = Recorder()
    with pytest.raises(ValueError, match="give to and line"):
        hubtools.task_ask(api, {"id": "T1", "version": 3})
    assert api.calls == []


@pytest.mark.parametrize("extra", [[], ["--kind", "ok"], ["--kind", "ok", "--show", "page:12"]])
def test_a_question_is_refused_with_the_comment_that_asks_instead_before_anything_is_sent(extra):
    """A question is a comment that @mentions the person: `tico task ask` sends only OKs."""
    argv = [
        "task",
        "ask",
        "T1",
        "Which tone?",
        "--to",
        "chris",
        "--why",
        "It goes out Friday.",
        "--version",
        "3",
        *extra,
    ]
    args = {k: v for k, v in vars(hubcli.parser().parse_args(argv)).items() if k != "fn" and v is not None}
    api = Recorder()
    with pytest.raises(ValueError, match="A question is a comment"):
        hubtools.task_ask(api, args)
    assert api.calls == []


@pytest.mark.parametrize("flag", [["--choices", "a,b"], ["--recommend", "a"], ["--title", "t"], ["--details", "d"]])
def test_the_removed_ask_flags_and_kind_answer_are_errors(flag, capsys):
    argv = ["task", "ask", "T1", "Which tone?", "--to", "chris", *flag]
    with pytest.raises(SystemExit):
        hubcli.parser().parse_args(argv)
    with pytest.raises(SystemExit):
        hubcli.parser().parse_args(["task", "ask", "T1", "x", "--to", "chris", "--kind", "answer"])
    with pytest.raises(SystemExit):
        hubcli.parser().parse_args(["task", "thumbs", "T1", "R1", "up"])


TASK = {
    "id": "t_9f3a",
    "number": 214,
    "title": "Build checkout flow",
    "status": "open",
    "version": 12,
    "pipeline": {"id": "general", "name": "General"},
    "stage": {"id": "general-todo", "name": "To do", "kind": "work", "by_hand": False},
    "owner_id": "bot:builder",
    "turn": {"state": "bot", "who": "bot:builder", "line": "stopped early, try 2 of 3"},
    "to_leave": [
        {"requirement_id": "r1", "kind": "owner_done", "line": "Owner says done", "met": True, "standing": "Done"},
        {
            "requirement_id": "r2",
            "kind": "ok",
            "line": "OK from Chris",
            "met": False,
            "standing": "Sent back: the totals are wrong",
            "who": "human:chris",
            "may": ["withdraw"],
        },
    ],
    "next": {"id": "general-review", "name": "Review"},
    "filed_by": "t_parent",
    "filed": [{"id": "t_sub", "kind": "sub_task", "status": "open", "title": None}],
}


def test_show_prints_the_version_where_it_is_the_turn_what_it_takes_to_leave_next_and_who_filed_it():
    api = Recorder(task=TASK)
    shown = hubtools.task_show(api, {"id": "t_9f3a"})
    assert shown["task"] == TASK, "the task as the server sent it, with the lines beside it"
    assert shown["text"].splitlines() == [
        "#214 Build checkout flow   version 12",
        "General · To do · owner bot:builder",
        "Turn: bot:builder (stopped early, try 2 of 3)",
        "To leave To do:",
        "  met      Owner says done  id r1",
        "  not met  OK from Chris  Sent back: the totals are wrong  (waits on human:chris)  id r2  you may: withdraw",
        "Next: Review",
        "Filed by: t_parent",
        "Filed: t_sub (not yours to read) (open)",
    ]


def test_show_prints_its_lines_and_json_prints_the_task(monkeypatch, capsys):
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: Recorder(task=TASK))
    assert remotecli.main(hubcli.parser().parse_args(["task", "show", "t_9f3a"])) == 0
    assert capsys.readouterr().out.startswith("#214 Build checkout flow   version 12\n")
    assert remotecli.main(hubcli.parser().parse_args(["task", "show", "t_9f3a", "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["task"]["version"] == 12


def test_show_reads_the_comments_and_runs_only_when_they_can_be_printed(monkeypatch, capsys):
    """The lines say nothing of them, and a busy task's are most of its answer: --json and --fields read the whole."""
    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    api = Recorder(task=TASK)
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: api)

    def asked(line, **main):
        api.calls.clear()
        assert remotecli.main(hubcli.parser().parse_args(["task", "show", "t_9f3a", *line]), **main) == 0
        return [query for _, path, query in api.calls if path == "tasks/t_9f3a"]

    assert asked([]) == [{"view": "detail"}]
    assert asked(["--json"]) == [{}]
    capsys.readouterr()
    assert asked([], fields=["task.version"]) == [{}]
    assert json.loads(capsys.readouterr().out) == {"task.version": 12}


REFUSAL = APIError(
    "task_not_met",
    "Not moved. Not met: Checks pass (lint, unit).",
    409,
    extra={
        "missing": ["Checks pass (lint, unit)"],
        "next": ['tico task move E-214 next -m "why" --version 12', 'tico task close E-214 -m "why" --version 12'],
        "version": 12,
    },
)


def test_a_refusal_carries_what_is_missing_and_the_commands_allowed_next_over_mcp():
    class Refusing(Recorder):
        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            raise REFUSAL

    reply = hubtools.Protocol(Refusing(), kind="bot").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "tico_task_move", "arguments": {"id": "E-214", "to": "next", "version": 12}},
        }
    )
    assert reply["result"]["isError"] is True
    payload = reply["result"]["structuredContent"]
    assert (payload["error"], payload["missing"], payload["version"]) == ("task_not_met", REFUSAL.extra["missing"], 12)
    assert payload["next"] == REFUSAL.extra["next"]


def test_the_cli_prints_a_refusal_as_lines_and_exits_two(monkeypatch, capsys):
    class Refusing(Recorder):
        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            raise REFUSAL

    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    monkeypatch.setattr(remotecli, "Client", lambda *a, **kw: Refusing())
    assert remotecli.main(hubcli.parser().parse_args(["task", "move", "E-214", "next", "--version", "12"])) == 2
    assert capsys.readouterr().out.splitlines() == [
        "Not moved. Not met: Checks pass (lint, unit).",
        "Missing:",
        "  Checks pass (lint, unit)",
        "You can:",
        '  tico task move E-214 next -m "why" --version 12',
        '  tico task close E-214 -m "why" --version 12',
    ]


def test_a_stale_version_says_which_version_the_task_has_now():
    changed = {"error": "task_changed", "detail": "Changed since you looked.", "version": 13}
    assert hubtools.refusal_text(changed, "T1").splitlines() == [
        "Changed since you looked.",
        "It is version 13 now: run `tico task show T1` and decide again.",
    ]


def test_needs_you_counts_each_kind_and_lists_the_items_oldest_first():
    view = hubtools.needs_you_show(Recorder(), {"limit": 2})
    assert view == {
        "total": 4,
        "by_kind": {"ask": 2, "task": 1, "mention": 1},
        "items": [{"kind": "ask"}, {"kind": "task"}],
        "more": 2,
    }
    assert hubtools.needs_you_show(Recorder(), {"kind": "ask"})["items"] == [{"kind": "ask"}, {"kind": "ask"}]


def test_a_kind_matches_a_tasks_row_by_any_wait_on_it_once():
    """Needs you lists one row per task, its waits in `children`: a pause under an OK finds that task's row, once."""
    row = {
        "kind": "ask",
        "task_id": "T1",
        "children": [{"kind": "ask", "id": "a1"}, {"kind": "paused", "id": "p1"}],
    }

    class Grouped(Recorder):
        def get(self, path, **query):
            return (
                {"items": [row, {"kind": "ask", "task_id": "T2"}]}
                if path == "needs-you"
                else super().get(path, **query)
            )

    assert hubtools.needs_you_show(Grouped(), {"kind": "paused"})["items"] == [row]
    assert len(hubtools.needs_you_show(Grouped(), {"kind": "ask"})["items"]) == 2


def test_the_old_mention_kind_is_still_accepted_and_matches_nothing():
    """Needs you lists no @ now (#4762); an old `--kind mention` still parses and gives an empty list."""
    assert hubcli.parser().parse_args(["needs-you", "show", "--kind", "mention"]).fn == "needs-you show"

    class Today(Recorder):
        def get(self, path, **query):
            return (
                {"items": [{"kind": "ask"}, {"kind": "question"}]}
                if path == "needs-you"
                else super().get(path, **query)
            )

    assert hubtools.needs_you_show(Today(), {"kind": "mention"})["items"] == []


def test_the_old_engines_tools_are_gone_and_a_call_by_one_is_an_unknown_tool():
    for name in (
        "tico_task_question",
        "tico_task_bulk",
        "tico_task_check_back",
        "tico_task_later",
        "tico_task_waive_qa",
        "tico_task_wait",
        "tico_task_types",
        "tico_approval_approve",
        "tico_pipeline_manager",
        "tico_requirements",
        "tico_task_answers",
    ):
        assert name not in hubtools.BY_NAME
        reply = hubtools.Protocol(Recorder(), kind="bot").handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}
        )
        assert reply["error"]["message"] == f"Unknown tool: {name}", name
    assert {"bot", "agent"} <= set(hubtools.offered_to(hubtools.BY_NAME["tico_task_unsnooze"]))


def _call(name, arguments):
    """The answer to one MCP call, and what it asked the API."""
    api = Recorder()
    reply = hubtools.Protocol(api, kind="member").handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    return reply["result"]["structuredContent"], api.calls


def test_an_argument_a_tool_does_not_have_is_answered_with_the_ones_it_takes():
    wrong, calls = _call("tico_thread_show", {"thread": "t1", "mailbox": "ana@acme.com"})
    takes = ", ".join(hubtools.BY_NAME["tico_thread_show"]["inputSchema"]["properties"])
    assert wrong["detail"] == f"tico_thread_show has no mailbox. It takes {takes}" and calls == []
    # The right one missing and a wrong one sent, at once: both are said.
    both, _ = _call("tico_email_search", {"mailbox": "ana@acme.com", "query": "invoice"})
    assert both["detail"].startswith("tico_email_search needs q (") and both["detail"].endswith(". It has no query")


@pytest.mark.parametrize("sent", [["open"], "open", '["open"]'])
def test_a_list_sent_as_text_is_read_as_the_list_it_is(sent):
    assert _call("tico_task_list", {"status": sent}) == _call("tico_task_list", {"status": ["open"]})
    assert _call("tico_task_list", {"status": sent})[1]


def test_text_that_is_not_the_list_or_object_asked_for_is_still_refused():
    refused, calls = _call("tico_task_list", {"status": "opened"})
    assert refused["detail"].startswith("arguments.status[0]: use one of open") and calls == []
    refused, calls = _call("tico_api", {"method": "POST", "path": "tasks", "body": "not json"})
    assert refused["detail"] == "arguments.body: expected object" and calls == []


def test_task_show_text_names_people_and_bots_and_a_filed_task_by_its_title():
    """`tico task show` names the owner, whose turn it is and who a requirement waits on from the answer's `actors`
    (backend/names.py), never as `human:morgan`; a wait on a filed task reads as its title, with its id last."""
    task = {
        "id": "T1",
        "title": "Import the Acme CRM",
        "version": 3,
        "owner_id": "human:morgan",
        "stage": {"name": "To do"},
        "pipeline": {"name": "General"},
        "turn": {"state": "tasks", "who": "b1a8732e-0000", "line": "Check the CRM import"},
        "to_leave": [{"requirement_id": "r1", "line": "Morgan says OK", "met": False, "who": "human:morgan"}],
    }
    actors = {"human:morgan": "Morgan Reed"}
    text = hubtools.task_text(task, actors)
    assert "owner Morgan Reed" in text and "(waits on Morgan Reed)" in text
    assert "Turn: waits on Check the CRM import (b1a8732e-0000)" in text
    assert "human:morgan" not in text
    bot_turn = {**task, "turn": {"state": "bot", "who": "bot:builder", "line": "stopped early, try 2 of 3"}}
    assert "Turn: Builder (stopped early" in hubtools.task_text(bot_turn, {"bot:builder": "Builder"})


def test_unlink_finds_the_link_by_its_url_and_says_so_when_there_is_none():
    class Links(Recorder):
        def get(self, path, **query):
            self.calls.append(("GET", path, query))
            return {"links": [{"id": "L1", "url": "https://github.com/acme/app/pull/1"}, {"id": "L2", "url": "x"}]}

    api = Links()
    hubtools.BY_NAME["tico_task_unlink"]["fn"](api, {"id": "T1", "link": "https://github.com/Acme/app/pull/1/"})
    assert api.writes() == [("DELETE", "tasks/T1/links/L1", {})]
    with pytest.raises(ValueError, match="No link to https://github.com/acme/app/pull/9"):
        hubtools.BY_NAME["tico_task_unlink"]["fn"](Links(), {"id": "T1", "link": "https://github.com/acme/app/pull/9"})


def test_task_show_says_it_waits_for_a_free_bot_and_who_each_pick_gave_it_to():
    """One of several (backend/stage_pick.py): a task nobody is free for waits with state `pick`, its `who` the stage;
    every pick is a history event of field `pick` whose note is the line."""
    task = {
        "id": "T1",
        "title": "Add negate",
        "version": 4,
        "stage": {"name": "Review 2"},
        "pipeline": {"name": "Engineering"},
        "turn": {"state": "pick", "who": "engineering-review-2", "line": "Waiting for a free Reviewer"},
        "to_leave": [],
    }
    events = [
        {"field": "move", "new": "engineering-build", "note": ""},
        {"field": "pick", "new": "bot:builder-2", "note": "Build given to Builder 2 · took turns"},
        {"field": "pick", "new": None, "note": "Review 2: Waiting for a free Reviewer"},
    ]
    text = hubtools.task_text(task, {}, events)
    assert "Turn: Waiting for a free Reviewer" in text and "engineering-review-2" not in text
    assert "Picked: Build given to Builder 2 · took turns" in text.splitlines()
    assert "Picked: Review 2: Waiting for a free Reviewer" in text.splitlines()

    class Shown(Recorder):
        def get(self, path, **query):
            return {"task": task, "events": events, "actors": {}}

    assert "Picked: Build given to Builder 2" in hubtools.BY_NAME["tico_task_show"]["fn"](Shown(), {"id": "T1"})["text"]


@pytest.mark.parametrize(
    "args, why",
    [
        ({"id": None, "from_pipeline": "Dev", "from_stage": None, "to_pipeline": "Backlog"}, "needs from_pipeline"),
        ({"id": None, "from_pipeline": "Dev", "from_stage": "Ideas"}, "Say where it goes"),
        ({"id": "T1", "from_pipeline": "Dev", "from_stage": "Ideas", "to_pipeline": "Backlog"}, "not both"),
        ({"id": None, "to": "next"}, "Say which task"),
        ({"id": "T1"}, "Say where it goes"),
    ],
)
def test_a_task_move_that_names_no_task_or_no_place_sends_nothing(args, why):
    api = Recorder()
    with pytest.raises(ValueError, match=why):
        hubtools.BY_NAME["tico_task_move"]["fn"](api, args)
    assert api.writes() == []


@pytest.mark.parametrize(
    "place, why",
    [
        ({"id": None, "to": "next", "to_place": "Backlog/On ice", "from_place": None}, "Give the stage"),
        ({"id": None, "to": None, "to_place": None, "from_place": "Dev/Ideas"}, "Say where they go"),
        ({"id": "T1", "to": None, "to_place": "Backlog", "from_place": "Dev/Ideas"}, "Give a task, or --from"),
        ({"id": None, "to": None, "to_place": "Backlog", "from_place": "Dev"}, "names a stage"),
        ({"id": None, "to": None, "to_place": None, "from_place": None}, "Say which task"),
    ],
)
def test_the_cli_refuses_a_move_place_it_cannot_read_before_it_sends(place, why):
    api = Recorder()
    fields = {k: place[k] for k in ("id", "to") if place[k]}
    with pytest.raises(APIError, match=why):
        task_commands._move(api, fields, to_place=place["to_place"], from_place=place["from_place"])
    assert api.writes() == []


def test_approve_sends_a_document_approvals_whole_key_and_its_visit():
    """A document approval with several pages is OK'd by its whole submission key (`approval.page_version`, every page
    at its version) and the visit it was asked on: one page's `<file>@<version>` is refused by the engine as stale."""
    entry = {
        "requirement_id": "r1",
        "line": "Spec",
        "may": ["ok", "no"],
        "page": {"file_id": "f1", "version": 2, "ref": "page:f1@2"},
        "approval": {
            "document": "Spec",
            "visit_id": "v1",
            "file_id": "f1",
            "version": 2,
            "pages": [{"file_id": "f1", "version": 2}, {"file_id": "f2", "version": 1}],
            "page_version": "f1@2,f2@1",
        },
    }
    api = Recorder({"id": "T1", "version": 3, "to_leave": [entry]})
    hubtools.BY_NAME["tico_task_approve"]["fn"](api, {"id": "T1", "version": 3})
    assert api.writes() == [
        (
            "POST",
            "tasks/T1/asks/r1/answer",
            {"value": "ok", "version": 3, "page_version": "f1@2,f2@1", "visit_id": "v1"},
        )
    ]
    # One page on a document approval: its key and visit too.
    entry["approval"] = {"document": "Spec", "visit_id": "v1", "file_id": "f1", "version": 2}
    api = Recorder({"id": "T1", "version": 3, "to_leave": [entry]})
    hubtools.BY_NAME["tico_task_approve"]["fn"](api, {"id": "T1", "version": 3})
    assert api.writes()[0][2] == {"value": "ok", "version": 3, "page_version": "f1@2", "visit_id": "v1"}


def test_the_dry_run_allows_file_references_but_requires_a_title_and_rejects_storage_links():
    long_ask = "Approve reports/launch.md? " + " ".join(["word"] * 150)
    assert hubcli.task_problems("bot:ops", "human:ana", "launch plan", long_ask) == ("human:ana", [])
    leak = "Sign the draft at s3://acme-bucket/nda.pdf today?"
    _, problems = hubcli.task_problems("bot:ops", "human:ana", "Sign it", leak)
    assert len(problems) == 1 and "s3:// link" in problems[0] and "acme-bucket" not in problems[0]
    assert hubcli.task_problems("bot:ops", "human:ana", "", "x")[1] == [
        "give it a title that says what you are asking for"
    ]
    assert hubcli.task_problems("bot:ops", "human:ana", "Sign it", leak, "sales")[1] == []


def test_ok_use_over_mcp_sends_a_note_longer_than_the_old_300_character_cap():
    """The API takes an OK-use note of any length (backend/models_tasks.py OkUse); the MCP schema no longer refuses
    one over 300 characters before it gets there."""
    api = Recorder()
    note = " ".join(["Sent the signed order form to the vendor and filed the copy."] * 15)
    assert len(note) > 900
    reply = hubtools.Protocol(api, kind="bot").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "tico_ok_use",
                "arguments": {"requirement": "r1", "subject": "task:T1", "content": {"x": 1}, "note": note},
            },
        }
    )
    assert not reply["result"].get("isError"), reply["result"]
    assert api.writes() == [("POST", "oks/r1/use", {"subject": "task:T1", "content": {"x": 1}, "note": note})]
