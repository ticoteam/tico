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


def test_anchors_match_the_manuals(tmp_path):
    from backend import manual

    text = (
        "# T\n\n## automation_runs.status\n\n#### Setup\n\n## Setup\n\n## _Em_ `__init__.py` [link](x.md)\n\n"
        "## Foo & Bar: baz?\n\n## Straße\n"
    )
    sections = {s["anchor"] for s in manual.page_text("t", text)["sections"]}
    assert sections == check_docs.anchors(text) - {"setup"}  # the h4 is in no section of the manual
