"""The Tico manual: this release's docs, searchable, read-only and apart from the company's docs (docs/docs.md)."""

import os
from pathlib import Path

from backend import manual
from backend.tests.helpers.docs import call, make

ROOT = Path(__file__).resolve().parents[2]


def test_the_manual_is_read_only_and_never_mixed_with_company_docs(api):
    mine = make(api, "Watchers at Acme", "Our watchers poll the warehouse every hour.")
    # The Docs page's search and the company's list know nothing of the manual.
    assert [r["path"] for r in call(api, "GET", "docs/search?q=watchers")["results"]] == [mine["path"]]
    assert not any(d["path"].startswith(("manual", "docs/")) for d in call(api, "GET", "docs")["docs"])
    # Together, the company's own doc comes first and each result says which collection it is from.
    both = call(api, "GET", "docs/search?q=watchers&collection=all")["results"]
    assert any(r["collection"] == "company" and r["id"] == mine["id"] for r in both)
    assert any(r["collection"] == "manual" for r in both)
    assert [r["score"] for r in both] == sorted((r["score"] for r in both), reverse=True)
    # Nothing writes to it.
    call(api, "PATCH", "docs/manual:watchers", {"version": 1, "body": "x"}, expected=405)
    call(api, "POST", "docs/manual:watchers/restore", {"version": 1}, expected=405)
    assert call(api, "GET", "docs/manual/watchers")["doc"]["body"] == (ROOT / "docs/watchers.md").read_text()


def test_the_manual_is_rebuilt_when_the_release_or_a_file_changes(monkeypatch, tmp_path):
    widgets = tmp_path / "widgets.md"
    widgets.write_text("# Widgets\n\n## Polishing\n\nUse the polish command on a widget.\n")
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    monkeypatch.setenv("TICO_VERSION", "1.0.0")
    first = manual.search("polish widget")[0]
    assert (
        first["version"] == "1.0.0"
        and first["url"].endswith("/v1.0.0/docs/widgets.md#polishing")
        and first["path"] == "docs/widgets.md"
    )
    monkeypatch.setenv("TICO_VERSION", "1.0.1")
    assert manual.search("polish widget")[0]["url"].startswith("https://github.com/ticoteam/tico/blob/v1.0.1/")
    before = widgets.stat()
    updated = "# Widgets\n\n## Buffing\n\nUse the buff wax command on a widget.\n"
    widgets.write_text(updated)
    # Coarse timestamps and tools that preserve mtime must not hide even an equal-size edit.
    os.utime(widgets, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert widgets.stat().st_size == before.st_size and widgets.stat().st_mtime_ns == before.st_mtime_ns
    assert manual.search("polish") == [] and manual.search("buff wax")[0]["title"] == "Widgets > Buffing"
    assert manual.read("widgets")["body"] == updated


def test_anchors_are_the_ones_github_gives(monkeypatch, tmp_path):
    (tmp_path / "states.md").write_text(
        "# States\n\n## automation_runs.status\n\nQueued runs wait.\n\n## Setup\n\nOne.\n\n#### Setup\n\nDeeper.\n\n"
        "## Setup\n\nThree setups in, the polish step.\n\n```\n## Setup\n```\n\n## _Emphasis_ and `__init__.py`\n\nText.\n"
    )
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    page = manual.pages()["states"]
    assert [s["anchor"] for s in page["sections"]] == [
        "states",
        "automation_runsstatus",
        "setup",
        "setup-2",  # the h4 took setup-1; a code block's line is no heading
        "emphasis-and-__init__py",
    ]
    assert manual.search("polish step")[0]["url"].endswith("/docs/states.md#setup-2")


def test_code_is_never_a_heading_whatever_its_fence(monkeypatch, tmp_path):
    (tmp_path / "fences.md").write_text(
        "# Fences\n\n````markdown\n```\n## Fake heading\n```\n## Still fake\n````\n\n~~~\n## Tilde fake\n```\n"
        "## Still tilde\n~~~\n\n    ## Indented code\n\n```inline``` text\n\n## Real\n\nThe zebra step.\n"
    )
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    assert [s["anchor"] for s in manual.pages()["fences"]["sections"]] == ["fences", "real"]
    assert manual.search("zebra")[0]["url"].endswith("/docs/fences.md#real")


def test_front_matter_is_neither_title_nor_text(monkeypatch, tmp_path):
    (tmp_path / "widgets.md").write_text(
        "---\ntitle: wrong\ntags: [zanzibar]\n---\n# Widgets\n\n## Polishing\n\nUse the polish command.\n"
    )
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    page = manual.pages()["widgets"]
    assert page["title"] == "Widgets" and [s["anchor"] for s in page["sections"]] == ["widgets", "polishing"]
    assert manual.search("zanzibar") == [] and manual.search("polish")[0]["title"] == "Widgets > Polishing"


def test_the_docs_index_page_is_never_an_answer(monkeypatch, tmp_path):
    (tmp_path / "README.md").write_text("# Tico docs\n\n- [Widgets](widgets.md): polish widgets.\n")
    (tmp_path / "widgets.md").write_text("# Widgets\n\nUse the polish command on a widget.\n")
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    assert [r["path"] for r in manual.search("polish widgets")] == ["docs/widgets.md"]
    assert [p["path"] for p in manual.listing()] == ["docs/widgets.md"] and manual.read("README") is None


def test_a_section_reads_alone_and_the_page_reads_whole(monkeypatch, tmp_path):
    text = (
        "# Widgets\n\n## Polishing\n\nPolish.\n\n### Wax\n\nWax it.\n\n## Polishing\n\nAgain.\n\n## Storing\n\nDry.\n"
    )
    (tmp_path / "widgets.md").write_text(text)
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    assert manual.read("widgets")["body"] == text and manual.read("widgets", section=None)["body"] == text
    first = manual.read("docs/widgets.md", section="polishing")
    assert first["body"] == "## Polishing\n\nPolish.\n\n### Wax\n\nWax it.\n\n" and first["url"].endswith("#polishing")
    second = manual.read("widgets", section="#polishing-1")
    assert second["body"] == "## Polishing\n\nAgain.\n\n" and second["url"].endswith("#polishing-1")
    assert manual.read("widgets", section="Storing")["body"] == "## Storing\n\nDry.\n"
    assert manual.read("widgets", section="no such heading") is None


def test_a_section_is_found_by_its_unicode_anchor_and_never_by_an_empty_name(monkeypatch, tmp_path):
    (tmp_path / "streets.md").write_text("# Streets\n\n## ???\n\nOdd.\n\n## Straße\n\nOne.\n\n## Straße\n\nTwo.\n")
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    second = manual.read("streets", section="straße-1")
    assert second["body"] == "## Straße\n\nTwo.\n" and second["url"].endswith("#straße-1")
    assert manual.read("streets", section="STRASSE-1")["body"] == second["body"]
    assert manual.read("streets", section="#") is None and manual.read("streets", section=" # ") is None


def test_an_agent_reads_one_section_of_a_manual_page(api, monkeypatch, tmp_path):
    from backend.tests.helpers.mcp import call as tool

    (tmp_path / "states.md").write_text(
        "# States\n\n## automation_runs.status\n\nQueued.\n\n## webhook_sends.state\n\nSent.\n"
    )
    monkeypatch.setattr(manual, "DOCS_DIR", tmp_path)
    err, read = tool(api, "tico_doc_read", {"ref": "manual:docs/states.md#automation_runsstatus"})
    assert not err and read["doc"]["body"] == "## automation_runs.status\n\nQueued.\n\n"
    assert read["doc"]["url"].endswith("/docs/states.md#automation_runsstatus")
    assert call(api, "GET", "docs/manual/states?section=webhook_sends.state")["doc"]["body"].endswith("Sent.\n")
    err, missing = tool(api, "tico_doc_read", {"ref": "manual:states#no-such-heading"})
    assert missing["refused"] == "docs"
