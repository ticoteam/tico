"""Ratchet for scripts/check_types.sh: the ty baseline only shrinks, new modules must pass ty with zero baselined
diagnostics, and ty.toml cannot be loosened.

ty itself fails on any diagnostic not in .ty/baseline.json. This script adds what ty does not enforce on its own:

    python3 scripts/check_ty_ratchet.py            fail on malformed or stale baseline pieces (deleted/excluded files)
    python3 scripts/check_ty_ratchet.py --base REF also fail when any file's baseline count grew, or when ty.toml
                                                   loosened (more excludes, an include removed, a rule weakened,
                                                   error-on-warning disabled, or allowed-unresolved-imports added)

Renames since REF carry their baseline entries to the new path, so moving a file does not count as growth
(`renames_since`: a module re-indented as it moved counts too).
"""

import argparse
import collections
import difflib
import fnmatch
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import ty_baseline  # scripts/ is on sys.path when this runs as a script

ROOT = Path(__file__).resolve().parent.parent
CONFIG = "ty.toml"
# Rule severities weakest first. A ty.toml change may only keep or raise a rule's severity.
RULE_RANK = {"ignore": 0, "warn": 1, "error": 2}


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)


def git_show(ref: str, path: str) -> str | None:
    done = git("show", f"{ref}:{path}")
    return done.stdout if done.returncode == 0 else None


def excluded(rel: str, patterns: list[str]) -> bool:
    """True when a ty.toml src.exclude pattern covers the file or one of its parent directories."""
    parts = rel.split("/")
    for raw in patterns:
        pattern = raw.rstrip("/")
        if pattern.startswith("**/"):
            suffix = pattern[3:]
            if any(
                fnmatch.fnmatchcase("/".join(parts[start:end]), suffix)
                for start in range(len(parts))
                for end in range(start + 1, len(parts) + 1)
            ):
                return True
        elif any(fnmatch.fnmatchcase("/".join(parts[:end]), pattern) for end in range(1, len(parts) + 1)):
            return True
    return False


def modules(config: dict[str, Any]) -> list[str]:
    """Every Python file ty.toml's src.include covers and src.exclude does not exclude."""
    src = config.get("src", {})
    includes = src.get("include", ["."])
    excludes = src.get("exclude", [])
    found: set[str] = set()
    for item in includes:
        base = ROOT / item
        if not base.exists():
            continue
        candidates = [base] if base.is_file() else base.rglob("*.py")
        for path in candidates:
            rel = path.relative_to(ROOT).as_posix()
            if path.suffix == ".py" and not excluded(rel, excludes):
                found.add(rel)
    return sorted(found)


def _code_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def renames_since(ref: str) -> dict[str, str]:
    """Old path -> new path for each file moved since `ref`. Git pairs most renames itself. It does not pair a module
    whose move also re-indented it: such a deleted and an added module are paired here when they share a file name and
    at least half their lines match once leading whitespace is set aside."""
    renames: dict[str, str] = {}
    gone: list[str] = []
    added: list[str] = []
    for line in git("diff", "--name-status", "-M", ref).stdout.splitlines():
        fields = line.split("\t")
        if len(fields) == 3 and fields[0].startswith("R"):
            renames[fields[1]] = fields[2]
        elif len(fields) == 2 and fields[0] in ("D", "A") and fields[1].endswith(".py"):
            (gone if fields[0] == "D" else added).append(fields[1])
    for old in gone:
        old_text = git_show(ref, old)
        for new in (n for n in added if n.rsplit("/", 1)[-1] == old.rsplit("/", 1)[-1]):
            new_path = ROOT / new
            if old_text is None or not new_path.exists() or new in renames.values():
                continue
            same = difflib.SequenceMatcher(
                None, _code_lines(old_text), _code_lines(new_path.read_text(encoding="utf-8")), autojunk=False
            )
            if same.ratio() >= 0.5:
                renames[old] = new
                break
    return renames


def git_files(ref: str, path: str) -> list[str]:
    done = git("ls-tree", "-r", "--name-only", ref, "--", path)
    return done.stdout.split() if done.returncode == 0 else []


def growth(ref: str, config: dict[str, Any]) -> list[str]:
    """Problems versus git ref `ref`. Skipped while the ref has no ty baseline yet (the first PR that adds one)."""
    old_files = ty_baseline.layout_at(ref)
    if old_files is None:
        print(f"ty ratchet: {ref} has no ty baseline yet; growth checks skipped")
        return []
    renames = renames_since(ref)
    problems: list[str] = []
    old_counts: collections.Counter[str] = collections.Counter()
    for key, entries in old_files.items():
        path = ty_baseline.rel_of(key)
        old_counts[renames.get(path, path)] += len(entries)
    for key, entries in sorted(ty_baseline.load_layout().items()):
        path = ty_baseline.rel_of(key)
        if not (ROOT / path).exists():
            continue  # stale piece check in check() reports deleted files
        if len(entries) > old_counts.get(path, 0):
            problems.append(
                f"baseline grew: {path} has {len(entries)} entries, {ref} had {old_counts.get(path, 0)}; "
                "fix the error instead of baselining it"
            )
    old_config_text = git_show(ref, CONFIG)
    if old_config_text is not None:
        old_config = tomllib.loads(old_config_text)
        old_src = old_config.get("src", {})
        new_src = config.get("src", {})
        for pattern in sorted(set(new_src.get("exclude", [])) - set(old_src.get("exclude", []))):
            problems.append(f"ty.toml src.exclude added: {pattern} (excluded code is not checked)")
        checked = set(modules(config))
        for path in sorted(set(old_src.get("include", [])) - set(new_src.get("include", []))):
            covered = [
                p for p in git_files(ref, path) if p.endswith(".py") and not excluded(p, old_src.get("exclude", []))
            ]
            if covered and all(renames.get(p, p) in checked for p in covered):
                continue
            problems.append(f"ty.toml src.include removed: {path}")
        old_rules = old_config.get("rules", {})
        new_rules = config.get("rules", {})
        for rule, level in sorted(new_rules.items()):
            old_level = old_rules.get(rule)
            if old_level is None:
                if level in ("ignore", "warn"):
                    problems.append(f"ty.toml rules.{rule} lowered to {level}")
            elif RULE_RANK.get(level, -1) < RULE_RANK.get(old_level, -1):
                problems.append(f"ty.toml rules.{rule} weakened: {old_level} -> {level}")
        for rule, old_level in sorted(old_rules.items()):
            if rule not in new_rules and old_level == "error":
                problems.append(f"ty.toml rules.{rule} removed (was {old_level})")
        old_eow = old_config.get("terminal", {}).get("error-on-warning", True)
        new_eow = config.get("terminal", {}).get("error-on-warning", True)
        if old_eow and not new_eow:
            problems.append("ty.toml terminal.error-on-warning turned off")
        old_allowed = set(old_config.get("analysis", {}).get("allowed-unresolved-imports", []))
        new_allowed = set(config.get("analysis", {}).get("allowed-unresolved-imports", []))
        for pattern in sorted(new_allowed - old_allowed):
            problems.append(f"ty.toml analysis.allowed-unresolved-imports added: {pattern}")
    return problems


def check(config: dict[str, Any], found: list[str], base: str | None) -> list[str]:
    problems = ty_baseline.layout_problems()
    checked = set(found)
    for path in sorted(ty_baseline.load_layout()):
        if path not in checked:
            problems.append(
                f"stale baseline piece for unchecked or deleted file: {path} "
                "(remove its piece under baselines/ty/ or run scripts/check_types.sh --writebaseline)"
            )
    if base:
        problems += growth(base, config)
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--base", metavar="REF", help="git ref to compare growth against (e.g. origin/main)")
    args = parser.parse_args(argv)
    config = tomllib.loads((ROOT / CONFIG).read_text(encoding="utf-8"))
    found = modules(config)
    problems = check(config, found, args.base)
    for problem in problems:
        print(problem)
    if problems:
        print(f"ty ratchet: {len(problems)} problem(s); see scripts/check_ty_ratchet.py")
        return 1
    baselined = ty_baseline.load_layout()
    total = sum(len(entries) for entries in baselined.values())
    print(f"ty ratchet: ok ({len(found)} modules checked, {total} baselined diagnostics in {len(baselined)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
