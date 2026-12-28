"""parser_for builds one command's section of the CLI, not the whole parser: a line must parse, and fail, exactly as it
does on the whole parser, and every command must be in the section table that finds its section."""

import argparse
import contextlib
import io
import subprocess
import sys
from pathlib import Path

import pytest

from clients import hubcli

ROOT = Path(__file__).resolve().parents[2]
OFFS = (frozenset(), frozenset({"finance"}))


def _subcommands(p):
    return next((a for a in p._actions if isinstance(a, argparse._SubParsersAction)), None)


def _shape(p):
    """Everything a parser parses and prints by, recursively, as plain data."""
    actions = []
    for a in p._actions:
        sub = a.choices if isinstance(a, argparse._SubParsersAction) else None
        actions.append(
            (
                type(a).__name__,
                tuple(a.option_strings),
                a.dest,
                a.nargs,
                repr(a.const),
                repr(a.default),
                getattr(a.type, "__name__", repr(a.type)),
                a.required,
                a.help,
                a.metavar,
                {name: _shape(c) for name, c in sub.items()} if sub else repr(a.choices),
            )
        )
    groups = [(g.title, [a.dest for a in g._group_actions]) for g in p._mutually_exclusive_groups]
    return (p.prog, p.description, p.epilog, p.usage, sorted(p._defaults.items(), key=repr), actions, groups)


@pytest.mark.parametrize("off", OFFS, ids=["all-on", "finance-off"])
def test_each_section_adds_its_own_commands_and_together_they_are_the_whole_cli(off):
    whole = _subcommands(hubcli.parser(off))
    seen = []
    for words, build in hubcli._SECTIONS:
        section = _subcommands(hubcli._section_parser(build, off))
        added = list(section.choices)
        assert added == [w for w in words if w in whole.choices], (
            words
        )  # Finance's section adds nothing where it is off
        seen += added
        for word in added:
            assert _shape(section.choices[word]) == _shape(whole.choices[word]), word
        # the help line of each command, as the whole CLI's help lists it
        helps = {c.dest: c.help for c in section._choices_actions}
        assert helps == {c.dest: c.help for c in whole._choices_actions if c.dest in helps}, words
    assert seen == list(whole.choices)


def test_a_line_that_names_no_command_gets_the_whole_parser():
    for argv in ([], ["--help"], ["--version"], ["-h"], ["no-such-command"], ["tsak", "list"]):
        assert hubcli.parser_for(argv) is hubcli.parser(), argv
    assert hubcli.parser_for(["task", "list"]) is not hubcli.parser()
    assert hubcli.parser_for(["finance"], frozenset({"finance"})) is hubcli.parser(frozenset({"finance"}))


def _parse(p, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = vars(hubcli.parse(p, argv))
        except SystemExit as exc:
            result = exc.code
    return result, out.getvalue(), err.getvalue()


@pytest.mark.parametrize(
    "argv",
    [
        ["task", "list", "--mine"],
        ["task", "show", "T-1", "--json"],
        ["message", "send", "dm:acme", "hi"],
        ["repo", "list"],
        ["github", "status"],
        ["setup", "show", "--bogus"],  # a flag the command does not take: the hint names commands that take it
        ["task", "lst"],  # a misspelt word under a command
        ["task", "relate"],  # a missing argument: usage and an example line
        ["bot", "show", "--help"],
    ],
)
def test_a_section_parses_and_refuses_a_line_as_the_whole_parser_does(argv):
    assert _parse(hubcli.parser_for(argv), argv) == _parse(hubcli.parser(), argv)


def test_a_group_with_no_command_lists_its_own(capsys):
    for argv, own in ((["task"], "snooze"), (["task", "worktree"], "attach")):
        assert hubcli.main(argv) != 0
        err = capsys.readouterr().err
        assert err.startswith(f"usage: tico {' '.join(argv)} ") and own in err and "whoami" not in err
    hubcli.main([])
    assert "whoami" in capsys.readouterr().err


def test_help_and_a_mistyped_command_name_the_commands_once(capsys):
    """argparse writes every command in the usage line and again over the list, 115 of them at the top."""
    for argv in (["--help"], ["task", "--help"], ["frobnicate"], ["task", "frobnicate"]):
        hubcli.main(argv)
        said = "".join(capsys.readouterr())
        assert said.count("comment-withdraw" if argv[0] == "task" else "event-types") == 1, argv
        assert "{" not in said.split("\n\n")[0], argv
        assert "maybe you meant" not in said, argv


def test_every_command_says_what_it_does():
    def silent(parser, words=()):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                said = {choice.dest.split(" ")[0]: choice.help for choice in action._choices_actions}
                for name, sub in {id(sub): (name, sub) for name, sub in reversed(action.choices.items())}.values():
                    if not said.get(name):
                        yield " ".join((*words, name))
                    yield from silent(sub, (*words, name))

    assert list(silent(hubcli.parser())) == []


def test_a_help_line_loads_no_network_stack_and_importing_the_cli_loads_no_tool_table():
    """A help or usage line answers without sending anything, so it never pays for urllib, OpenSSL or the gateway client;
    the tool table (clients/commands, behind clients/hubtools) loads only for a section whose commands it describes."""
    code = (
        "import sys; from clients import hubcli;"
        "print(sorted(m for m in ('clients.commands', 'clients.hubtools') if m in sys.modules));"
        "hubcli.parser_for(['task', 'list']).format_help();"
        "print(sorted(m for m in ('http.client', 'ssl', 'hashlib', 'urllib.request', 'clients.gateway') if m in sys.modules))"
    )
    # Site startup can load coverage, which imports hashlib before the CLI runs.
    out = subprocess.run(
        [sys.executable, "-S", "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert out.split() == ["[]", "[]"]
