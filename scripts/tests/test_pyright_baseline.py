"""scripts/pyright_baseline.py: the per-file pieces, the generated single file, migration from it, and the ratchet's growth
check reading pieces at a ref. The tests run on a scratch root, never on the checkout."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_pyright_ratchet  # noqa: E402
import pyright_baseline  # noqa: E402

ENTRY = {"code": "reportAttributeAccessIssue"}
OTHER = {"code": "reportMissingImports"}


def git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@acme.example",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@acme.example",
            "PATH": "/usr/bin:/bin:/usr/local/bin",
        },
    )


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def piece(root, name):
    return root / "baselines" / "pyright" / name


def test_split_then_generate_reproduces_the_single_file_byte_for_byte(tmp_path, monkeypatch):
    monkeypatch.setattr(pyright_baseline, "ROOT", tmp_path)
    original = pyright_baseline.render({"./pkg/b.py": [ENTRY, OTHER], "./a.py": [ENTRY], "./clean.py": []})
    write_text(tmp_path / ".basedpyright" / "baseline.json", original)
    pyright_baseline.split()
    folder = tmp_path / "baselines" / "pyright"
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*.json")) == ["a.py.json", "pkg/b.py.json"]
    assert pyright_baseline.layout_problems() == []
    pyright_baseline.generate()
    assert (tmp_path / ".basedpyright" / "baseline.json").read_text(encoding="utf-8") == original


def test_a_piece_with_two_files_or_at_the_wrong_path_is_a_layout_problem(tmp_path, monkeypatch):
    monkeypatch.setattr(pyright_baseline, "ROOT", tmp_path)
    write_text(piece(tmp_path, "a.py.json"), pyright_baseline.render({"./a.py": [ENTRY]}))
    assert pyright_baseline.layout_problems() == []
    write_text(piece(tmp_path, "a.py.json"), pyright_baseline.render({"./a.py": [ENTRY], "./b.py": [ENTRY]}))
    problems = pyright_baseline.layout_problems()
    assert len(problems) == 1 and "holds 2 files" in problems[0]
    write_text(piece(tmp_path, "a.py.json"), pyright_baseline.render({"./b.py": [ENTRY]}))
    problems = pyright_baseline.layout_problems()
    assert len(problems) == 1 and "not in the layout" in problems[0]


def test_layout_at_reads_the_single_file_before_the_split_and_the_pieces_after(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / ".basedpyright" / "baseline.json", pyright_baseline.render({"./a.py": [ENTRY]}))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "single file")
    (tmp_path / ".basedpyright" / "baseline.json").unlink()
    write_text(piece(tmp_path, "a.py.json"), pyright_baseline.render({"./a.py": [ENTRY]}))
    write_text(piece(tmp_path, "b.py.json"), pyright_baseline.render({"./b.py": [OTHER]}))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "pieces")
    monkeypatch.setattr(pyright_baseline, "ROOT", tmp_path)
    assert pyright_baseline.layout_at("HEAD~1") == {"./a.py": [ENTRY]}
    assert pyright_baseline.layout_at("HEAD") == {"./a.py": [ENTRY], "./b.py": [OTHER]}
    assert pyright_baseline.layout_at("HEAD~2") is None


def test_migrate_untracks_the_single_file_and_generate_refuses_while_it_is_tracked(tmp_path, monkeypatch):
    text = pyright_baseline.render({"./a.py": [ENTRY], "./b.py": [OTHER]})
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / ".basedpyright" / "baseline.json", text)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "before the split")
    monkeypatch.setattr(pyright_baseline, "ROOT", tmp_path)
    with pytest.raises(SystemExit):
        pyright_baseline.generate()
    assert pyright_baseline.migrate() == 0
    assert pyright_baseline.layout_problems() == []
    assert pyright_baseline.load_layout() == {"./a.py": [ENTRY], "./b.py": [OTHER]}
    ls = subprocess.run(
        ["git", "-C", str(tmp_path), "ls-files", "--", ".basedpyright/baseline.json"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert ls.stdout == ""
    pyright_baseline.generate()
    assert (tmp_path / ".basedpyright" / "baseline.json").read_text(encoding="utf-8") == text


def test_the_ratchet_growth_check_counts_pieces_against_a_ref_with_pieces(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / "a.py", "x = 1\n")
    write_text(piece(tmp_path, "a.py.json"), pyright_baseline.render({"./a.py": [ENTRY]}))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "one entry")
    write_text(piece(tmp_path, "a.py.json"), pyright_baseline.render({"./a.py": [ENTRY, OTHER]}))
    monkeypatch.setattr(pyright_baseline, "ROOT", tmp_path)
    monkeypatch.setattr(check_pyright_ratchet, "ROOT", tmp_path)
    problems = check_pyright_ratchet.growth("HEAD", {}, [])
    assert problems == ["baseline grew: a.py has 2 entries, HEAD had 1; fix the error instead of baselining it"]


ROUTES = "".join(
    f"    @app.get('/r{i}')\n    def r{i}(request):\n        return read(lambda c: c.execute('SELECT {i}'))\n\n"
    for i in range(30)
)


def _moved_repo(tmp_path, monkeypatch, *, strict, include=("backend",)):
    """A base with a legacy module and a strict package at the top of backend/, then both moved under
    backend/modules/x/: the module's install closure made module-level (every line re-indented), the package as is."""
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / "backend" / "routes.py", "def install(app):\n" + ROUTES)
    write_text(tmp_path / "backend" / "books" / "ledger.py", "x: int = 1\n")
    write_text(tmp_path / "backend" / "other.py", "x = 1\n")  # the base has a baseline, so growth is checked
    write_text(piece(tmp_path, "backend/other.py.json"), pyright_baseline.render({"./backend/other.py": [ENTRY]}))
    write_text(tmp_path / "scripts" / "pyright-legacy-modules.txt", "# legacy\nbackend/routes.py\n")
    config = {"include": ["backend"], "strict": ["backend/books"], "typeCheckingMode": "standard"}
    write_text(tmp_path / "pyrightconfig.json", json.dumps(config))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "backend" / "modules" / "x").mkdir(parents=True)
    git(tmp_path, "mv", "backend/books", "backend/modules/x/books")
    git(tmp_path, "rm", "-q", "backend/routes.py")
    dedented = "router = make()\n\n" + "\n".join(
        line[4:] if line.startswith("    ") else line for line in ROUTES.split("\n")
    )
    write_text(tmp_path / "backend" / "modules" / "x" / "routes.py", dedented.replace("@app.", "@router."))
    write_text(tmp_path / "scripts" / "pyright-legacy-modules.txt", "# legacy\nbackend/modules/x/routes.py\n")
    config = {
        "include": list(include),
        "strict": ["backend/modules/x/books" if strict else "backend/records"],
        "typeCheckingMode": "standard",
    }
    write_text(tmp_path / "pyrightconfig.json", json.dumps(config))
    git(tmp_path, "add", "-A")
    monkeypatch.setattr(pyright_baseline, "ROOT", tmp_path)
    monkeypatch.setattr(check_pyright_ratchet, "ROOT", tmp_path)
    return config


def test_a_module_moved_and_reindented_and_a_strict_package_moved_whole_are_not_growth(tmp_path, monkeypatch):
    """A-4 moved Finance under backend/modules/finance/: git pairs no rename for a route module whose install closure
    became module-level (every line re-indented), and the strict path moved with its package. Neither loosens anything:
    the module keeps its legacy entry and every module the old strict path covered is strict at its new path."""
    config = _moved_repo(tmp_path, monkeypatch, strict=True)
    assert check_pyright_ratchet.growth("HEAD", config, ["backend/modules/x/routes.py"]) == []


def test_a_strict_path_whose_modules_are_no_longer_strict_is_still_a_removal(tmp_path, monkeypatch):
    config = _moved_repo(tmp_path, monkeypatch, strict=False)
    assert check_pyright_ratchet.growth("HEAD", config, ["backend/modules/x/routes.py"]) == [
        "pyrightconfig.json strict path removed: backend/books"
    ]


def test_a_strict_package_moved_outside_what_pyright_checks_is_still_a_removal(tmp_path, monkeypatch):
    """The new strict path names the moved package, but `include` no longer reaches it: pyright checks none of it."""
    include = ("backend/other.py", "backend/modules/x/routes.py")
    config = _moved_repo(tmp_path, monkeypatch, strict=True, include=include)
    assert check_pyright_ratchet.growth("HEAD", config, ["backend/modules/x/routes.py"]) == [
        "pyrightconfig.json strict path removed: backend/books"
    ]


def test_a_new_module_with_an_old_modules_name_and_other_code_is_still_new(tmp_path, monkeypatch):
    config = _moved_repo(tmp_path, monkeypatch, strict=True)
    write_text(tmp_path / "backend" / "modules" / "x" / "routes.py", "def other():\n    return 1\n" * 3)
    git(tmp_path, "add", "-A")
    assert check_pyright_ratchet.growth("HEAD", config, ["backend/modules/x/routes.py"]) == [
        "legacy list grew: backend/modules/x/routes.py (a new module must be strict; the list only shrinks)"
    ]
