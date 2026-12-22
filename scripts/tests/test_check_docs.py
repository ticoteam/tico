"""The docs drift gate: broken links and anchors, an index that misses a page, and retired names are each caught."""

from scripts import check_docs


def docs(tmp_path, pages, readme=None):
    (tmp_path / "docs").mkdir()
    for name, text in pages.items():
        (tmp_path / "docs" / name).write_text(text)
    if readme is not None:
        (tmp_path / "README.md").write_text(readme)
    return tmp_path


def index(*names):
    return "# Docs\n\n" + "".join(f"- [{n}]({n})\n" for n in names)


def test_a_clean_tree_passes(tmp_path, capsys):
    root = docs(
        tmp_path,
        {
            "README.md": index("a.md", "b.md"),
            "a.md": "# A\n\n## automation_runs.status\n\nSee [b](b.md#setup-1), [here](#automation_runsstatus) and "
            "[the site](https://acme.example/x.md#nope).\n",
            "b.md": "---\ntitle: B\n---\n# B\n\n## Setup\n\n## Setup\n\n<a id=\"kept\"></a>\n\nSettings → Agents.\n",
        },
        readme="See [B](docs/b.md#kept) and [the code](backend/app.py).\n",
    )
    assert check_docs.check(root) == []
    assert check_docs.main(["--root", str(root)]) == 0
    assert "check_docs: 0 problem(s)" in capsys.readouterr().err


def test_a_missing_page_or_anchor_is_named_with_its_line(tmp_path, capsys):
    root = docs(
        tmp_path,
        {
            "README.md": index("a.md", "b.md"),
            "a.md": "# A\n\n[gone](gone.md)\n[b](b.md#setup-1)\n[self](#nowhere)\n`[in code](gone.md)`\n"
            "```\n[in a block](gone.md)\n```\n",
            "b.md": "# B\n\n## Setup\n\n```\n## Setup\n```\n",
        },
        readme="[a](docs/a.md#a) [x](docs/x.md)\n",
    )
    assert check_docs.check(root) == [
        "docs/a.md:3: link: gone.md names no file",
        "docs/a.md:4: anchor: b.md#setup-1 names no heading or <a id> in b.md",
        "docs/a.md:5: anchor: #nowhere names no heading or <a id> in docs/a.md",
        "README.md:1: link: docs/x.md names no file",
    ]
    assert check_docs.main(["--root", str(root)]) == 1
    assert "check_docs: 4 problem(s) (anchor 2, link 2)" in capsys.readouterr().err


def test_the_index_must_link_every_page(tmp_path):
    root = docs(tmp_path, {"README.md": index("a.md"), "a.md": "# A\n", "b.md": "# B\n"})
    assert check_docs.check(root) == ["docs/README.md:1: index: docs/b.md is not linked"]


def test_retired_names_are_caught_outside_code_and_hub_commands_inside_it(tmp_path):
    page = (
        "# A\n\nAsk BotOps or Bot Ops.\nOpen **Settings > Bots** or Settings → General → Health.\n"
        "Settings &gt; Health and Settings → History.\n`#/bot/botops` and `Settings > Bots` stay; botops too.\n"
        "Run `hub worktree list`; `hub` was its old name.\n```\n$ hub task show 1\nSettings > Bots\n```\n"
    )
    root = docs(tmp_path, {"README.md": index("a.md"), "a.md": page}, readme="Settings > Bots in the README.\n")
    assert [p.split(": ", 2)[0] + " " + p.split(": ", 2)[2] for p in check_docs.check(root)] == [
        "docs/a.md:3 Agent Ops is the built-in's name (BotOps is retired)",
        "docs/a.md:4 Settings > Bots is now Settings > Agents",
        "docs/a.md:4 Settings > Health is now Settings > Status > Health",
        "docs/a.md:5 Settings > Health is now Settings > Status > Health",
        "docs/a.md:5 Settings > History is now Settings > Status > History",
        "docs/a.md:7 `hub worktree list` (the command is `tico`)",
        "docs/a.md:9 `$ hub task show 1` (the command is `tico`)",
    ]


def test_a_heading_inside_any_fence_is_no_anchor(tmp_path):
    page = (
        "# A\n\n[fake](#fake-heading) [tilde](#tilde-fake) [real](#real)\n\n````markdown\n```\n## Fake heading\n"
        "```\n````\n\n~~~\n## Tilde fake\n```\n~~~\n\n## Real\n"
    )
    root = docs(tmp_path, {"README.md": index("a.md"), "a.md": page})
    assert [p.split(": ")[2] for p in check_docs.check(root)] == [
        "#fake-heading names no heading or <a id> in docs/a.md",
        "#tilde-fake names no heading or <a id> in docs/a.md",
    ]


def test_hub_is_flagged_only_as_a_command_not_in_a_rename_note_or_another_language(tmp_path):
    page = (
        "# A\n\n`hub recordings ...` became `tico meeting ...`.\n`hub task` was renamed to `tico task`.\n"
        "Run `hub worktree` now.\nOpen Settings › Bots.\n```python\nhub = connect()\nhub run(x)\n```\n"
        "```console\n$ hub doc read x\n```\n```\nhub file ls\n```\n"
    )
    root = docs(tmp_path, {"README.md": index("a.md"), "a.md": page})
    assert [p.split(": wording: ")[0] for p in check_docs.check(root)] == [
        "docs/a.md:5",
        "docs/a.md:6",
        "docs/a.md:12",
        "docs/a.md:15",
    ]


def test_a_retired_name_is_caught_where_it_wraps_and_reported_once_on_the_line_it_starts(tmp_path):
    page = (
        "# A\n\nPick a model in **Settings >\nModels**, then Tools\n→ Add → Key.\n\n> Quoted: Settings >\n> Humans.\n\n"
        "**Settings** > **Slack** and Settings > Slack.\n"
    )
    root = docs(tmp_path, {"README.md": index("a.md"), "a.md": page})
    assert [p.split(": wording: ")[0] for p in check_docs.check(root)] == [
        "docs/a.md:3",
        "docs/a.md:4",
        "docs/a.md:7",
        "docs/a.md:10",
    ]


def test_the_new_names_a_mac_setting_and_words_across_a_paragraph_or_code_are_not_retired_names(tmp_path):
    page = (
        "# A\n\n**Library > Apps > Add tool > API**, Settings > General > Repositories, Settings > Providers.\n"
        "On a Mac open **System Settings → Users & Groups**.\n\nOpen Settings\n\n> Models are listed there.\n\n"
        "Settings\n```\n> Models\n```\n"
    )
    root = docs(tmp_path, {"README.md": index("a.md"), "a.md": page})
    assert check_docs.check(root) == []
