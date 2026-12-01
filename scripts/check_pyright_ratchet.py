"""Ratchet for scripts/check_types.sh: the basedpyright baseline and the legacy module list only shrink, and every backend
module added since the legacy list was written is strict.

basedpyright itself fails on new errors; check_types.sh only warns on baseline entries that no longer fire (flaky inference).
This script adds what it does not do:

    python3 scripts/check_pyright_ratchet.py            fail on a stale legacy entry, and on a module that is neither
                                                        listed as legacy nor strict
    python3 scripts/check_pyright_ratchet.py --base REF also fail when the baseline or the legacy list grew, or when
                                                        pyrightconfig.json loosened (more excludes, a strict path
                                                        removed, a weaker typeCheckingMode), against that git ref
    python3 scripts/check_pyright_ratchet.py --init     write scripts/pyright-legacy-modules.txt from today's modules
                                                        (once; it refuses to overwrite the list)

A module is strict when a path in pyrightconfig.json's "strict" list covers it, or one of its first 10 lines is
`# pyright: strict`. A new module may carry no other `# pyright:` mode comment. A legacy module is exempt; once it is
strict it must be removed from the list, so the list shrinks. Renames since REF carry their legacy and baseline entries
to the new path, so moving a file does not count as growth (`renames_since`: a module re-indented as it moved counts
too), and a strict path that moved with every module it covered is not a removal.

Migrations (backend/migrations/) are exempt from the strict rule: they run once, so they are checked at standard level
only.
"""

import argparse
import collections
import difflib
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

import pyright_baseline  # scripts/ is on sys.path when this runs as a script; the baseline is read through it

ROOT = Path(__file__).resolve().parent.parent
CONFIG = "pyrightconfig.json"
LEGACY = "scripts/pyright-legacy-modules.txt"
DIRECTIVE_LINES = 10
MIGRATIONS = "backend/migrations/"  # run-once scripts: checked at standard level, never forced strict
DIRECTIVE = re.compile(r"^\s*#\s*pyright\s*:\s*(.*?)\s*$")
# basedpyright's typeCheckingMode values, weakest first. A config change may only keep the mode or raise it.
MODE_RANK = {"off": 0, "basic": 1, "standard": 2, "strict": 3, "recommended": 4, "all": 5}


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)


def git_show(ref, path):
    done = git("show", f"{ref}:{path}")
    return done.stdout if done.returncode == 0 else None


def excluded(rel, patterns):
    """True when a pyright exclude pattern covers the file: it matches the file or one of its parent directories."""
    parts = rel.split("/")
    for pattern in patterns:
        pattern = pattern.rstrip("/")
        if any(fnmatch.fnmatchcase("/".join(parts[:end]), pattern) for end in range(1, len(parts) + 1)):
            return True
    return False


def modules(config):
    """Every Python file pyright checks: under an include path, not excluded."""
    found = set()
    for item in config["include"]:
        base = ROOT / item
        candidates = [base] if base.is_file() else base.rglob("*.py")
        for path in candidates:
            rel = path.relative_to(ROOT).as_posix()
            if path.suffix == ".py" and not excluded(rel, config.get("exclude", [])):
                found.add(rel)
    return sorted(found)


def is_strict_path(rel, config):
    return any(rel == item or rel.startswith(item + "/") for item in (p.rstrip("/") for p in config.get("strict", [])))


def pyright_directives(text):
    """(line number, text) of each file-level `# pyright:` comment, except `# pyright: ignore` (a per-line suppression)."""
    for number, line in enumerate(text.splitlines(), 1):
        match = DIRECTIVE.match(line)
        if match and not match.group(1).startswith("ignore"):
            yield number, match.group(1)


def has_strict_directive(text):
    return any(number <= DIRECTIVE_LINES and directive == "strict" for number, directive in pyright_directives(text))


def read_list(text):
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def new_module_problems(path, text):
    directives = list(pyright_directives(text))
    if not any(number <= DIRECTIVE_LINES and directive == "strict" for number, directive in directives):
        return [
            f"new module must be strict: add `# pyright: strict` to {path} (in its first {DIRECTIVE_LINES} lines) "
            "and fix its errors, or baseline the ones a fix would change behavior with "
            "`scripts/check_types.sh --writebaseline` and say why in the PR"
        ]
    return [
        f"{path}:{number}: only `# pyright: strict` is allowed in a new module, not `# pyright: {directive}`"
        for number, directive in directives
        if directive != "strict"
    ]


def _code_lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def renames_since(ref):
    """Old path -> new path for each file moved since `ref`. Git pairs most renames itself. It does not pair a module
    whose move also re-indented it (an install closure made module-level re-indents every line, A-4): such a deleted
    and an added module are paired here when they share a file name and at least half their lines match once leading
    whitespace is set aside. A new module that only shares the name is not paired."""
    renames, gone, added = {}, [], []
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


def git_files(ref, path):
    done = git("ls-tree", "-r", "--name-only", ref, "--", path)
    return done.stdout.split() if done.returncode == 0 else []


def growth(ref, config, legacy):
    """Problems versus git ref `ref`. Skipped while the ref has no baseline (the first PR that adds one)."""
    old_files = pyright_baseline.layout_at(ref)  # either layout: the single file of before the split, or the pieces
    if old_files is None:
        print(f"pyright ratchet: {ref} has no type baseline yet; growth checks skipped")
        return []
    renames = renames_since(ref)
    problems = []
    old_counts = collections.Counter()
    for key, entries in old_files.items():
        path = pyright_baseline.rel_of(key)
        old_counts[renames.get(path, path)] += len(entries)
    for key, entries in sorted(pyright_baseline.load_layout().items()):
        path = pyright_baseline.rel_of(key)
        if not (ROOT / path).exists():
            continue  # a key for a deleted or renamed file: basedpyright's lock mode already fails on it
        if len(entries) > old_counts.get(path, 0):
            problems.append(
                f"baseline grew: {path} has {len(entries)} entries, {ref} had {old_counts.get(path, 0)}; "
                "fix the error instead of baselining it"
            )
    old_legacy = git_show(ref, LEGACY)
    if old_legacy is not None:
        carried = {renames.get(path, path) for path in read_list(old_legacy)}
        for path in sorted(p for p in set(legacy) - carried if (ROOT / p).exists()):
            problems.append(f"legacy list grew: {path} (a new module must be strict; the list only shrinks)")
    old_config_text = git_show(ref, CONFIG)
    if old_config_text is not None:
        old_config = json.loads(old_config_text)
        for pattern in sorted(set(config.get("exclude", [])) - set(old_config.get("exclude", []))):
            problems.append(f"pyrightconfig.json exclude added: {pattern} (excluded code is not checked)")
        checked = set(modules(config))
        for path in sorted(set(old_config.get("strict", [])) - set(config.get("strict", []))):
            covered = [p for p in git_files(ref, path) if p.endswith(".py")]
            if covered and all(
                renames.get(p) in checked and is_strict_path(renames.get(p, ""), config) for p in covered
            ):
                continue  # the path moved: every module it covered is checked, and strict by path, where it is now
            problems.append(f"pyrightconfig.json strict path removed: {path}")
        old_mode = old_config.get("typeCheckingMode", "standard")
        if MODE_RANK.get(config.get("typeCheckingMode"), -1) < MODE_RANK.get(old_mode, -1):
            problems.append(
                f"pyrightconfig.json typeCheckingMode weakened: {old_mode} -> {config.get('typeCheckingMode')}"
            )
    return problems


def init(config, found):
    path = ROOT / LEGACY
    if path.exists():
        print(f"{LEGACY} exists; edit it by hand and only remove lines", file=sys.stderr)
        return 1
    legacy = [rel for rel in found if not is_strict_path(rel, config)]
    lines = [
        "# Backend modules that predate the strict rule, one path per line. Generated once by",
        "# `python3 scripts/check_pyright_ratchet.py --init`. This list only shrinks: remove a line when its module is",
        "# deleted or becomes strict. A new module is never added here; it must carry `# pyright: strict` (migrations are exempt).",
    ]
    path.write_text("\n".join(lines + legacy) + "\n", encoding="utf-8")
    print(f"wrote {LEGACY}: {len(legacy)} modules ({len(found) - len(legacy)} already strict by path)")
    return 0


def check(config, found, base):
    problems = pyright_baseline.layout_problems()
    legacy_text = (ROOT / LEGACY).read_text(encoding="utf-8") if (ROOT / LEGACY).exists() else None
    if legacy_text is None:
        return [f"missing {LEGACY}; create it once with `python3 scripts/check_pyright_ratchet.py --init`"]
    legacy = read_list(legacy_text)
    if legacy != sorted(set(legacy)):
        problems.append(f"{LEGACY} must be sorted with no duplicates")
    checked = set(found)
    for path in legacy:
        if path not in checked:
            problems.append(f"stale legacy entry, no such checked module (remove its line): {path}")
        elif is_strict_path(path, config) or has_strict_directive((ROOT / path).read_text(encoding="utf-8")):
            problems.append(f"legacy module is strict now (remove its line from {LEGACY}): {path}")
    legacy_set = set(legacy)
    for path in found:
        if path in legacy_set or is_strict_path(path, config) or path.startswith(MIGRATIONS):
            continue
        problems += new_module_problems(path, (ROOT / path).read_text(encoding="utf-8"))
    if base:
        problems += growth(base, config, legacy)
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--init", action="store_true", help=f"write {LEGACY} from today's modules (once)")
    parser.add_argument("--base", metavar="REF", help="git ref to compare growth against (e.g. origin/main)")
    args = parser.parse_args(argv)
    config = json.loads((ROOT / CONFIG).read_text(encoding="utf-8"))
    found = modules(config)
    if args.init:
        return init(config, found)
    problems = check(config, found, args.base)
    for problem in problems:
        print(problem)
    if problems:
        print(f"pyright ratchet: {len(problems)} problem(s); see scripts/check_pyright_ratchet.py")
        return 1
    strict = sum(1 for rel in found if is_strict_path(rel, config))
    print(
        f"pyright ratchet: ok ({len(found)} modules: {strict} strict by path, the rest legacy or strict by directive)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
