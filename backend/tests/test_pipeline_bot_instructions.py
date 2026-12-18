"""What every template's bot is given: the denies that keep ordinary GitHub work open, and the one page skill.

Where Tico's merge queue merges, the bots leave merging to it: that is their instructions, not a deny. Nov 17: a company
on git-flow with no queue stalled a release candidate because its Release Owner was denied `gh pr merge`. So no template
denies ordinary GitHub work (merging, tagging, releasing, `gh api`); each denies only what cannot be undone."""

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

from clients import catalog

CATALOG = Path(__file__).resolve().parents[2] / "templates" / "catalog"


def settings(template):
    """The permissions a bot from `template` is given (its own file, else the catalog's base). Only `deny` counts: Claude
    Code runs with bypassPermissions (runner-rs/src/hosts/claude.rs), so a template ships no `allow` list."""
    rules = json.loads(catalog.files(template)[".claude/settings.json"].read_text())["permissions"]
    assert set(rules) == {"deny"}, template
    return rules


ALL = sorted(c["template"] for c in catalog.cards())
# Ordinary, reversible GitHub work no template denies.
ORDINARY = (
    "gh pr merge",
    "gh pr create",
    "gh pr edit",
    "gh pr ready",
    "gh pr comment",
    "gh pr review",
    "gh api",
    "git tag",
    "--tags",
    "--follow-tags",
    "refs/tags/",
    "gh release create",
    "gh release edit",
    "gh workflow run",
    "gh run rerun",
    "gh run cancel",
)
# What cannot be undone, or is a credential, which every template denies.
FORCE = "--" + "force"
DESTRUCTIVE = (
    f"Bash(git push {FORCE})",
    f"Bash(git push {FORCE} *)",
    "Bash(git push -f*)",
    f"Bash(git push * {FORCE})",
    f"Bash(git push * {FORCE} *)",
    "Bash(gh repo delete *)",
    "Bash(gh release delete *)",
    "Bash(gh run delete *)",
    "Bash(gh cache delete *)",
    "Bash(gh secret *)",
    "Bash(gh variable *)",
    "Bash(gh workflow enable *)",
    "Bash(gh workflow disable *)",
)


@pytest.mark.parametrize("template", ALL)
def test_templates_deny_only_what_cannot_be_undone(template):
    rules = settings(template)["deny"]
    for ordinary in ORDINARY:
        assert not any(ordinary in rule for rule in rules), (template, ordinary)
    assert not any(rule in ("Bash(gh *)", "Bash(gh release *)", "Bash(gh pr *)") for rule in rules), template
    for rule in DESTRUCTIVE:
        assert rule in rules, (template, rule)
    # A push with a lease (after a rebase) is not swallowed by a wider deny.
    assert not any(rule.startswith(f"Bash(git push {FORCE}*") for rule in rules), template


def test_no_template_reads_its_files_on_every_run():
    for path in sorted(CATALOG.glob("*/AGENTS.md")):
        text = " ".join(path.read_text().split())
        assert "first, every run" not in text and "`knowledge/company.md` every run" not in text, path


# The one page skill every bot that writes a spec, a check or a review uses (docs/software-factory.md, "Visual specs").
PAGE_SKILL = "build-the-page"
PAGE_KINDS = ("bug-spec", "screen-spec", "change-spec", "validation", "review", "qa", "release")


def page_skill(template="librarian"):
    """The page skill's files as a bot from `template` is given them, by their path in the skill's folder."""
    prefix = f".claude/skills/{PAGE_SKILL}/"
    given = catalog.files(template)
    return {rel[len(prefix) :]: path.read_bytes() for rel, path in given.items() if rel.startswith(prefix)}


def page_tool():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "page_tool", catalog.files("librarian")[f".claude/skills/{PAGE_SKILL}/page.py"]
    )
    module = importlib.util.module_from_spec(spec)
    # No __pycache__ in the template's folder: a bot would be given it.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "dont_write_bytecode", True)
        spec.loader.exec_module(module)
    return module


def test_every_agent_has_the_page_skill():
    # Any agent may write a page a person reads (a report, a plan, findings), so every role takes the one page skill.
    templates = sorted(p.parent.name for p in CATALOG.glob("*/card.yaml"))
    assert templates
    missing = [t for t in templates if f".claude/skills/{PAGE_SKILL}/SKILL.md" not in catalog.files(t)]
    assert missing == []


def test_every_agent_with_a_shared_sidebar_has_the_sidebar_skill():
    # Any agent may be asked to arrange its page's sidebar. Not the Assistant, whose sidebar is each person's own with
    # no pins, nor Agent Ops, which acts as the person who asked and so may not arrange its own for a member.
    templates = sorted(p.parent.name for p in CATALOG.glob("*/card.yaml"))
    skill = ".claude/skills/arrange-your-sidebar/SKILL.md"
    without = ("assistant", "agent-ops")
    missing = [t for t in templates if t not in without and skill not in catalog.files(t)]
    assert missing == [] and not [t for t in without if skill in catalog.files(t)]


def png(path, width, height):
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + b"\xc8" * 3 * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    )


def filled(kind, folder):
    """The skill's template for `kind`, filled in as a bot would, with real pictures where it names them."""
    text = page_skill()[f"templates/{kind}.html"].decode()
    for name in re.findall(r'data-shot="([^"]+)"', text):
        png(folder / name.replace("{{screen}}", "drawer").replace("{{page}}", "drawer"), 780, 600)
    (folder / "shots").mkdir(exist_ok=True)
    text = re.sub(r"\{\{x,y\}\} -> \{\{x,y\}\}", "600,120 -> 420,500", text)
    text = text.replace("{{screen}}", "drawer").replace("{{page}}", "drawer")
    text = re.sub(r"\{\{[^}]*\}\}", "the account row", text)
    return text


@pytest.mark.parametrize("kind", PAGE_KINDS)
def test_a_page_built_from_each_template_passes_its_check_once_published(kind, tmp_path):
    # Its contents stay in the page once published: a link to a place in it is not sent to a new tab.
    from backend import visuals

    tool = page_tool()
    (tmp_path / "shots").mkdir()
    draft = tmp_path / "draft.html"
    draft.write_text(filled(kind, tmp_path))
    if "data-shot" in draft.read_text():
        assert tool.problems_in(draft.read_text(), kind) != []  # the screenshots are not in it yet
    tool.build(draft, tmp_path / "page.html")
    page = (tmp_path / "page.html").read_text()
    assert tool.problems_in(page, kind) == []
    # Every arrow is drawn, and nothing of its tag leaks into the page as text (an arrow is written "a -> b").
    assert page.count("<line ") == len(re.findall(r'data-arrows="', draft.read_text()))
    assert '">\n' not in re.sub(r"<[^>]+>", "", page)
    cleaned, removed = visuals.clean(page.encode(), "page")
    assert removed == []
    assert tool.problems_in(cleaned.decode(), kind) == []
    links = re.findall(r'<a href="#[^"]+"[^>]*>', cleaned.decode())
    assert links and all('target="_self"' in a for a in links)


def test_the_example_page_passes_its_own_check():
    tool = page_tool()
    example = page_skill()["examples/change-spec.html"].decode()
    assert tool.problems_in(example, "change-spec") == [] and tool.warnings_in(example, "change-spec") == []


def test_a_page_kit_slip_is_a_hint_that_never_fails_the_check():
    # The kit is the default, never required: a page with kit tags passes its check, and a tag or value the kit does
    # not know is named as a hint. Tico's live blocks are not the kit's.
    tool = page_tool()
    example = page_skill()["examples/change-spec.html"].decode()
    slips = '<tico-chart kind="pie" data="Mon 3"></tico-chart><tico-stats></tico-stats><tico-tasks pipeline="x"></tico-tasks>'
    page = example.replace('<section id="scope">', slips + '<section id="scope">', 1)
    assert tool.problems_in(page, "change-spec") == []
    hints = tool.kit_hints(page)
    assert len(hints) == 2 and "kind is bars or line" in hints[0] and "<tico-stats> is not a kit tag" in hints[1]
    assert tool.kit_hints(page_skill()["examples/widget.html"].decode()) == []


def test_the_page_check_refuses_what_people_sent_back(tmp_path):
    tool = page_tool()
    (tmp_path / "shots").mkdir()
    draft = tmp_path / "draft.html"
    draft.write_text(filled("screen-spec", tmp_path))
    tool.build(draft, tmp_path / "page.html")
    good = (tmp_path / "page.html").read_text()
    assert tool.problems_in(good, "screen-spec") == []
    first = good.index("<figure")
    drawn = (
        good[:first]
        + '<figure><div class="card">Home · Tasks</div><figcaption>after</figcaption></figure>'
        + good[first:]
    )
    assert any("not a screenshot" in p for p in tool.problems_in(drawn, "screen-spec"))
    # A chart is drawn, and is not a screenshot: it passes.
    chart = good.replace(
        '<section id="scope">', '<figure class="chart"><div class="bars"></div></figure><section id="scope">', 1
    )
    assert tool.problems_in(chart, "screen-spec") == []
    asks = good.replace('<section id="scope">', "<p>Please check it on your phone.</p><section id=\"scope\">", 1)
    assert any("never asks the reader" in p for p in tool.problems_in(asks, "screen-spec"))


def test_a_page_of_its_own_light_colours_needs_dark_values_too(tmp_path):
    # The Spec that read near-black on the app's dark background: its own light colours and no dark values. The template's
    # tokens (fallbacks included), a picture's url() and the red arrows page.py draws are not its own colours and pass.
    tool = page_tool()
    (tmp_path / "shots").mkdir()
    draft = tmp_path / "draft.html"
    draft.write_text(filled("screen-spec", tmp_path))
    tool.build(draft, tmp_path / "page.html")
    good = (tmp_path / "page.html").read_text()
    assert tool.problems_in(good, "screen-spec") == []
    light_only = "colours are hardcoded"
    styled = good.replace("</style>", ".card{background:#fff;color:#1d1d1f;border:1px solid #e5e5e5}\n</style>", 1)
    assert any(light_only in p for p in tool.problems_in(styled, "screen-spec"))
    inline = good.replace('<section id="scope">', '<section id="scope"><p style="color:rgb(34, 34, 34)">x</p>', 1)
    assert any(light_only in p for p in tool.problems_in(inline, "screen-spec"))
    named = good.replace("</style>", "p.note{color:white}\n</style>", 1)
    assert any(light_only in p for p in tool.problems_in(named, "screen-spec"))
    dark = styled.replace(
        "</style>", "@media (prefers-color-scheme: dark){.card{background:#111;color:#eee}}\n</style>", 1
    )
    assert any(light_only in p for p in tool.problems_in(dark, "screen-spec"))
    picture = good.replace(
        "</style>", ".hero{background:url(data:image/png;base64,iVBORw0KGgo=) no-repeat}\n</style>", 1
    )
    assert tool.problems_in(picture, "screen-spec") == []
    prefixed = "<p><strong>Verdict: Pass</strong></p>\n" + good
    assert any("<!doctype html>" in p for p in tool.problems_in(prefixed, "screen-spec"))
    undef = good.replace("</style>", ".x{color:var(--missing-tok)}\n</style>", 1)
    assert any("--missing-tok" in p for p in tool.problems_in(undef, "screen-spec"))


def test_each_page_is_a_title_one_line_contents_and_short_sections(tmp_path):
    # A boxed opening buries the point. Every page is a title, one line saying what it is (its summary), clickable
    # contents linking every H2, headings in order and one-line bullets, never a form to fill in. A release report names
    # at most three risks and its changelog is written for customers.
    tool = page_tool()
    (tmp_path / "shots").mkdir()
    pages = {}
    for kind in ("bug-spec", "screen-spec", "release"):
        draft = tmp_path / f"{kind}.html"
        draft.write_text(filled(kind, tmp_path))
        tool.build(draft, tmp_path / f"{kind}-page.html")
        pages[kind] = (tmp_path / f"{kind}-page.html").read_text()
        assert tool.problems_in(pages[kind], kind) == []
    spec = pages["screen-spec"]
    no_line = re.sub(r'<p class="desc">.*?</p>', "", spec, count=1, flags=re.S)
    assert any("no line under the title" in p for p in tool.problems_in(no_line, "screen-spec"))
    boxed = spec.replace('<p class="desc">This is', '<p class="desc"><b>Goal:</b> To', 1)
    assert any('starting "This is"' in p for p in tool.problems_in(boxed, "screen-spec"))
    long_line = spec.replace('<p class="desc">This is', '<p class="desc">This is' + " very" * 40, 1)
    assert any("the line under the title has" in p for p in tool.problems_in(long_line, "screen-spec"))
    no_toc = re.sub(r'<nav class="toc".*?</nav>', "", spec, count=1, flags=re.S)
    assert any("no contents" in p for p in tool.problems_in(no_toc, "screen-spec"))
    unlinked = spec.replace('<li><a href="#scope">Scope</a></li>', "", 1)
    assert 'the contents do not link "#scope"' in tool.problems_in(unlinked, "screen-spec")
    stray = spec.replace('<section id="plan">', '<h2>Notes</h2><section id="plan">', 1)
    assert any("an H2 that does not open" in p for p in tool.problems_in(stray, "screen-spec"))
    skipped = spec.replace("<h2>Scope</h2>", "<h2>Scope</h2><h4>In</h4>", 1)
    assert any("an H4 right after an H2" in p for p in tool.problems_in(skipped, "screen-spec"))
    two_titles = spec.replace("<h2>Scope</h2>", "<h1>Scope</h1>", 1)
    assert any("2 H1 headings" in p for p in tool.problems_in(two_titles, "screen-spec"))
    blob = spec.replace("<h2>Scope</h2>", "<h2>Scope</h2><p>" + " ".join(["word"] * 60) + "</p>", 1)
    assert any("a paragraph of 60 words" in p for p in tool.problems_in(blob, "screen-spec"))
    picks = spec.replace("<h2>Scope</h2>", '<h2>Scope</h2><form><input type="radio" name="d1">As written</form>', 1)
    assert any("a form or a button" in p for p in tool.problems_in(picks, "screen-spec"))
    bare_radio = spec.replace("<h2>Scope</h2>", '<h2>Scope</h2><input type="radio" name="d1">', 1)
    assert any("a form or a button" in p for p in tool.problems_in(bare_radio, "screen-spec"))
    ui_tab = spec.replace("<h2>Scope</h2>", '<h2>Scope</h2><input type="radio" class="ui-tab" name="s" id="s1">', 1)
    assert tool.problems_in(ui_tab, "screen-spec") == []
    tab_in_form = spec.replace(
        "<h2>Scope</h2>", '<h2>Scope</h2><form><input type="radio" class="ui-tab" name="s"></form>', 1
    )
    assert any("a form or a button" in p for p in tool.problems_in(tab_in_form, "screen-spec"))
    long_bullet = spec.replace("<h2>Scope</h2>", "<h2>Scope</h2><ul><li>" + " ".join(["word"] * 40) + "</li></ul>", 1)
    assert tool.problems_in(long_bullet, "screen-spec") == []
    assert any("a bullet of 40 words" in w for w in tool.warnings_in(long_bullet, "screen-spec"))
    no_cause = pages["bug-spec"].replace('id="cause"', "", 1)
    assert 'no section id="cause"' in tool.problems_in(no_cause, "bug-spec")
    four = re.sub(
        r'(<section id="risks">.*?)</ol>', r"\1" + "<li>more</li>" * 3 + "</ol>", pages["release"], count=1, flags=re.S
    )
    assert any("4 risks" in p for p in tool.problems_in(four, "release"))
    internal = pages["release"].replace("<p class=\"plus\">", "<p class=\"plus\">Fixed in PR #4325. ", 1)
    found = tool.problems_in(internal, "release")
    assert any("'PR' in the changelog" in p for p in found) and any("'#4325' in the changelog" in p for p in found)
    # Nov 18: a spec may be long when clarity needs it, so its length warns and passes; a release report's still fails.
    padding = "<ul>" + "<li>row row row row</li>" * 500 + "</ul></section>"
    long_spec = pages["screen-spec"].replace("</section>", padding, 1)
    assert tool.problems_in(long_spec, "screen-spec") == []
    assert any("words" in w for w in tool.warnings_in(long_spec, "screen-spec"))
    long_release = pages["release"].replace("</section>", padding, 1)
    assert any("words; a release page" in p for p in tool.problems_in(long_release, "release"))
    assert tool.warnings_in(long_release, "release") == []


def test_the_qa_page_check_names_each_part_a_person_reads_first(tmp_path):
    # Task #389 (Chris, Nov 13: the QA review "should look really, really clear"): Nov 14's five QA pages had the
    # criteria table but no verdict strip, no diagram of how the change works and no rollback. The check names each.
    tool = page_tool()
    (tmp_path / "shots").mkdir()
    draft = tmp_path / "draft.html"
    draft.write_text(filled("qa", tmp_path))
    tool.build(draft, tmp_path / "page.html")
    good = (tmp_path / "page.html").read_text()
    assert tool.problems_in(good, "qa") == []

    def cut(name):
        return re.sub(rf'<section id="{name}">.*?</section>', "", good, count=1, flags=re.S)

    for name in ("strip", "how", "risk"):
        assert f'no section id="{name}"' in tool.problems_in(cut(name), "qa"), name
    three = good.replace('<div class="tile ok">', '<div class="x">', 1)
    assert any("3 tiles; it has 4" in p for p in tool.problems_in(three, "qa"))
    no_diagram = good.replace('class="box changed"', 'class="box"')
    assert any("has no diagram" in p for p in tool.problems_in(no_diagram, "qa"))
    # A one-file change may name its file instead of a diagram: one row and the total (the total row is not a file).
    good = good.replace("<tr><td><b>the account row</b></td>", "<tr><td><b>Total: 2 files</b></td>", 1)
    arch, legend_end = good.index('<div class="arch">'), good.index("</p>", good.index('<p class="legend">')) + 4
    two_files = good[:arch] + good[legend_end:]
    assert any("has no diagram" in p for p in tool.problems_in(two_files, "qa")), "two files and the total"
    no_total = two_files.replace("<tr><td><b>Total: 2 files</b></td><td></td><td><b>the account row</b></td></tr>", "")
    assert any("has no diagram" in p for p in tool.problems_in(no_total, "qa")), "two files, no total row"
    one_file = two_files.replace(
        "<tr><td>the account row</td><td>the account row</td><td>the account row</td></tr>", ""
    )
    assert not any("diagram" in p for p in tool.problems_in(one_file, "qa"))
    # A diagram of the changed part alone gives no context.
    first = good.index('<div class="box changed">')
    lone = good[: first + 1] + re.sub(r'<div class="box[^"]*">.*?</div>', "", good[first + 1 :], flags=re.S)
    assert any("shows one box" in p for p in tool.problems_in(lone, "qa"))
    no_rollback = good.replace("<h3>Rollback</h3>", "<h3>Undo</h3>")
    assert any('no "Rollback" heading' in p for p in tool.problems_in(no_rollback, "qa"))
    no_data = good.replace("Stored data:", "Also:")
    assert any("whether stored data changes" in p for p in tool.problems_in(no_data, "qa"))
    log = "<pre>" + "\n".join(f"job {n}: pass" for n in range(15)) + "</pre>"
    raw = good.replace('<section id="proof">', log + '<section id="proof">', 1)
    assert any("15 lines: fold" in p for p in tool.problems_in(raw, "qa"))
    folded = good.replace(
        '<section id="proof">', f"<details><summary>CI</summary>{log}</details>" + '<section id="proof">', 1
    )
    assert tool.problems_in(folded, "qa") == []
