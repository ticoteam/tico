"""scripts/ty_baseline.py and scripts/check_ty_ratchet.py: per-file pieces, generated single file, per-(file, rule)
growth ratchet (including renames, re-indented moves, and zero-baseline persistence), and ty.toml loosening guards.
Runs on a scratch root, never on the checkout."""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_ty_ratchet  # noqa: E402
import ty_baseline  # noqa: E402

ENTRY = {"rule": "missing-attribute", "startColumn": 4, "endColumn": 12, "lineCount": 1}
OTHER = {"rule": "invalid-argument-type", "startColumn": 10, "endColumn": 20, "lineCount": 1}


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
    return root / "baselines" / "ty" / name


def test_split_then_generate_reproduces_the_single_file_byte_for_byte(tmp_path, monkeypatch):
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    original = ty_baseline.render({"pkg/b.py": [ENTRY, OTHER], "a.py": [ENTRY], "clean.py": []})
    temp = tmp_path / "out.json"
    write_text(temp, original)
    ty_baseline.split(temp)
    folder = tmp_path / "baselines" / "ty"
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*.json")) == ["a.py.json", "pkg/b.py.json"]
    assert ty_baseline.layout_problems() == []
    generated = tmp_path / "regen.json"
    ty_baseline.generate(generated)
    assert generated.read_text(encoding="utf-8") == original


def test_a_piece_with_two_files_or_at_the_wrong_path_is_a_layout_problem(tmp_path, monkeypatch):
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    write_text(piece(tmp_path, "a.py.json"), ty_baseline.render({"a.py": [ENTRY]}))
    assert ty_baseline.layout_problems() == []
    write_text(piece(tmp_path, "a.py.json"), ty_baseline.render({"a.py": [ENTRY], "b.py": [ENTRY]}))
    problems = ty_baseline.layout_problems()
    assert len(problems) == 1 and "holds 2 files" in problems[0]
    write_text(piece(tmp_path, "a.py.json"), ty_baseline.render({"b.py": [ENTRY]}))
    problems = ty_baseline.layout_problems()
    assert len(problems) == 1 and "not in the layout" in problems[0]


def test_generate_refuses_while_generated_baseline_is_tracked(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / ".ty" / "baseline.json", ty_baseline.render({"a.py": [ENTRY]}))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "tracked single file")
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    with pytest.raises(SystemExit):
        ty_baseline.generate()


def test_layout_at_reads_pieces_at_ref_and_returns_none_before_ty(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / "a.py", "x = 1\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "before ty")
    write_text(piece(tmp_path, "a.py.json"), ty_baseline.render({"a.py": [ENTRY]}))
    write_text(piece(tmp_path, "b.py.json"), ty_baseline.render({"b.py": [OTHER]}))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "with pieces")
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    assert ty_baseline.layout_at("HEAD~1") is None
    assert ty_baseline.layout_at("HEAD") == {"a.py": [ENTRY], "b.py": [OTHER]}


def test_the_ratchet_growth_check_catches_rule_swaps_and_stale_pieces(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / "backend" / "a.py", "x = 1\n")
    write_text(tmp_path / "ty.toml", '[src]\ninclude = ["backend"]\n')
    write_text(piece(tmp_path, "backend/a.py.json"), ty_baseline.render({"backend/a.py": [ENTRY]}))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "one entry")
    # Swapping one rule for another (same total count 1) must still fail per (file, rule).
    write_text(piece(tmp_path, "backend/a.py.json"), ty_baseline.render({"backend/a.py": [OTHER]}))
    write_text(piece(tmp_path, "backend/gone.py.json"), ty_baseline.render({"backend/gone.py": [ENTRY]}))
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    monkeypatch.setattr(check_ty_ratchet, "ROOT", tmp_path)
    config = tomllib.loads((tmp_path / "ty.toml").read_text(encoding="utf-8"))
    found = check_ty_ratchet.modules(config)
    problems = check_ty_ratchet.check(config, found, "HEAD")
    assert any("baseline grew: backend/a.py [invalid-argument-type] has 1 entries, HEAD had 0" in p for p in problems)
    assert any("stale baseline piece for unchecked or deleted file: backend/gone.py" in p for p in problems)


def test_empty_baseline_still_enforces_ratchet_once_ty_toml_exists(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / "backend" / "a.py", "x = 1\n")
    write_text(tmp_path / "ty.toml", '[src]\ninclude = ["backend"]\n')
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "clean zero baseline")
    write_text(piece(tmp_path, "backend/a.py.json"), ty_baseline.render({"backend/a.py": [ENTRY]}))
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    monkeypatch.setattr(check_ty_ratchet, "ROOT", tmp_path)
    config = tomllib.loads((tmp_path / "ty.toml").read_text(encoding="utf-8"))
    problems = check_ty_ratchet.growth("HEAD", config)
    assert any("baseline grew: backend/a.py [missing-attribute] has 1 entries, HEAD had 0" in p for p in problems)


ROUTES = "".join(
    f"    @app.get('/r{i}')\n    def r{i}(request):\n        return read(lambda c: c.execute('SELECT {i}'))\n\n"
    for i in range(30)
)


def test_a_module_moved_and_reindented_keeps_its_baseline_without_growth(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / "backend" / "routes.py", "def install(app):\n" + ROUTES)
    write_text(tmp_path / "ty.toml", '[src]\ninclude = ["backend"]\n')
    write_text(piece(tmp_path, "backend/routes.py.json"), ty_baseline.render({"backend/routes.py": [ENTRY, OTHER]}))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    git(tmp_path, "rm", "-q", "backend/routes.py")
    git(tmp_path, "rm", "-q", "baselines/ty/backend/routes.py.json")
    dedented = "router = make()\n\n" + "\n".join(
        line[4:] if line.startswith("    ") else line for line in ROUTES.split("\n")
    )
    write_text(tmp_path / "backend" / "modules" / "x" / "routes.py", dedented.replace("@app.", "@router."))
    write_text(
        piece(tmp_path, "backend/modules/x/routes.py.json"),
        ty_baseline.render({"backend/modules/x/routes.py": [ENTRY, OTHER]}),
    )
    git(tmp_path, "add", "-A")
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    monkeypatch.setattr(check_ty_ratchet, "ROOT", tmp_path)
    config = tomllib.loads((tmp_path / "ty.toml").read_text(encoding="utf-8"))
    assert check_ty_ratchet.check(config, check_ty_ratchet.modules(config), "HEAD") == []


def test_ty_toml_loosening_and_overrides_are_rejected(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    write_text(tmp_path / "backend" / "a.py", "x = 1\n")
    write_text(tmp_path / "clients" / "c.py", "y = 1\n")
    write_text(piece(tmp_path, "backend/a.py.json"), ty_baseline.render({"backend/a.py": [ENTRY]}))
    write_text(
        tmp_path / "ty.toml",
        '[src]\ninclude = ["backend", "clients"]\nexclude = ["**/tests"]\n'
        '[rules]\ndivision-by-zero = "error"\n'
        "[terminal]\nerror-on-warning = true\n",
    )
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    write_text(
        tmp_path / "ty.toml",
        '[src]\ninclude = ["backend"]\nexclude = ["**/tests", "backend/a.py"]\n'
        '[rules]\nall = "warn"\ndivision-by-zero = "warn"\nmissing-attribute = "ignore"\n'
        '[analysis]\nallowed-unresolved-imports = ["foo"]\nreplace-imports-with-any = ["bar"]\n'
        "[terminal]\nerror-on-warning = false\n"
        '[[overrides]]\ninclude = ["backend/**"]\n[overrides.rules]\ndivision-by-zero = "ignore"\n',
    )
    monkeypatch.setattr(ty_baseline, "ROOT", tmp_path)
    monkeypatch.setattr(check_ty_ratchet, "ROOT", tmp_path)
    config = tomllib.loads((tmp_path / "ty.toml").read_text(encoding="utf-8"))
    problems = check_ty_ratchet.growth("HEAD", config)
    assert any("src.exclude added: backend/a.py" in p for p in problems)
    assert any("src.include removed: clients" in p for p in problems)
    assert any("rules.all lowered to warn" in p for p in problems)
    assert any("rules.division-by-zero weakened: error -> warn" in p for p in problems)
    assert any("rules.missing-attribute lowered to ignore" in p for p in problems)
    assert any("[[overrides]] is not allowed" in p for p in problems)
    assert any("terminal.error-on-warning turned off" in p for p in problems)
    assert any("allowed-unresolved-imports added: foo" in p for p in problems)
    assert any("replace-imports-with-any added: bar" in p for p in problems)
