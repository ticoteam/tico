#!/usr/bin/env python3
"""Reject PR-added legacy migration names and duplicate versions, and edits to a migration the base already has
(stdlib and git only).

A merged migration may already be in a release, and a server refuses to start when an applied migration's file
changed (backend/migrations `_verify`, checksums): put the change in a new migration instead.

Fetch the base branch tip with full history before running this check; --head is the PR head, not its merge commit.
"""

import argparse
import ast
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = "backend/migrations"
# Match the loader's numbered SQL and Python files without importing the server.
NAME = re.compile(r"backend/migrations/(\d{4}|\d{14})_[a-z0-9_]+\.(sql|py)")
SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
SQL_PRAGMA_FK_OFF = re.compile(r"\bPRAGMA\s+foreign_keys\s*=\s*(?:OFF|0|FALSE)\b", re.I)


def migrations(paths):
    return {path: match.group(1) for path in paths if (match := NAME.fullmatch(path))}


def _const_bool_true(node):
    return isinstance(node, ast.Constant) and node.value is True


def _nonempty_str_collection(node):
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)) or not node.elts:
        return False
    return all(isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.strip() for elt in node.elts)


def _py_top_level_bindings(source):
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    bindings = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            bindings[stmt.target.id] = stmt.value
    return bindings


def content_errors(added, contents, *, init_source=None, head_files=(), retired=()):
    """Safety checks on newly added migration files and migration dependency maps (stdlib only).

    1. A new Python migration setting `FOREIGN_KEYS_OFF = True` must declare a non-empty `FOREIGN_KEY_TABLES = (...)`
       so startup checks only the affected tables instead of running a 5-minute full-database `PRAGMA foreign_key_check`
       (PR #6657, v0.6.544 startup timeout).
    2. A new SQL migration may not run `PRAGMA foreign_keys = OFF`: table rebuilds that disable foreign keys must use
       a Python migration with `FOREIGN_KEYS_OFF = True` and `FOREIGN_KEY_TABLES = (...)`.
    3. `CUTOVER_PREREQUISITES` and `FOREIGN_KEY_TABLES` in `backend/migrations/__init__.py` must reference real
       migration versions/filenames so ordering prerequisites never silently miss. A prerequisite is the full name of
       a file still in the directory: the loader opens it there.
    """
    found = []
    for path in sorted(migrations(added)):
        source = contents.get(path)
        if source is None:
            continue
        if path.endswith(".py"):
            bindings = _py_top_level_bindings(source)
            if _const_bool_true(bindings.get("FOREIGN_KEYS_OFF")):
                if not _nonempty_str_collection(bindings.get("FOREIGN_KEY_TABLES")):
                    found.append(
                        f"{path}: sets FOREIGN_KEYS_OFF = True without a non-empty FOREIGN_KEY_TABLES = ('table', ...). "
                        "A whole-database PRAGMA foreign_key_check can stall production startup; name the rewritten tables."
                    )
        elif path.endswith(".sql"):
            stripped = SQL_COMMENT.sub(" ", source)
            if SQL_PRAGMA_FK_OFF.search(stripped):
                found.append(
                    f"{path}: uses PRAGMA foreign_keys = OFF in a .sql migration. Use a .py migration with "
                    "FOREIGN_KEYS_OFF = True and FOREIGN_KEY_TABLES = (...) so foreign keys are verified before commit."
                )

    if init_source is not None and head_files:
        bindings = _py_top_level_bindings(init_source)
        disk_files = {Path(p).name for p in head_files if NAME.fullmatch(p)}
        # retired.txt lists versions, which are file names without the extension.
        present_files = {name for name in disk_files if Path(name).stem not in retired}
        known_files = disk_files | set(retired)
        known_stems = {Path(name).stem for name in known_files}
        prereqs = bindings.get("CUTOVER_PREREQUISITES")
        if isinstance(prereqs, ast.Dict):
            for key_node, val_node in zip(prereqs.keys, prereqs.values, strict=True):
                if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                    if key_node.value not in known_stems and key_node.value not in known_files:
                        found.append(
                            f"{DIRECTORY}/__init__.py: CUTOVER_PREREQUISITES key {key_node.value!r} does not match "
                            "any migration file or retired.txt entry"
                        )
                if isinstance(val_node, (ast.Tuple, ast.List, ast.Set)):
                    for elt in val_node.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            if elt.value not in present_files:
                                found.append(
                                    f"{DIRECTORY}/__init__.py: CUTOVER_PREREQUISITES prerequisite {elt.value!r} "
                                    "is not the full name (with .sql or .py) of a migration file in the directory that is not retired"
                                )
        fk_tables = bindings.get("FOREIGN_KEY_TABLES")
        if isinstance(fk_tables, ast.Dict):
            for key_node, val_node in zip(fk_tables.keys, fk_tables.values, strict=True):
                if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                    if key_node.value not in known_stems and key_node.value not in known_files:
                        found.append(
                            f"{DIRECTORY}/__init__.py: FOREIGN_KEY_TABLES key {key_node.value!r} does not match "
                            "any migration file or retired.txt entry"
                        )
                if not _nonempty_str_collection(val_node):
                    found.append(
                        f"{DIRECTORY}/__init__.py: FOREIGN_KEY_TABLES entry must be a non-empty tuple of table names"
                    )
    return found


def errors(added, head, base, base_name, *, now=None, edited=()):
    """Only additions need timestamps; consider both trees for collisions and free rename suggestions. `edited` are
    the migrations the PR changed: any `base` already has is refused."""
    frozen = [
        f"{path}: {base_name} already has this migration, and a server that applied it refuses a changed file. "
        "Restore it (git show <base>:<path> > <path>) and put the change in a new migration"
        for path in sorted(migrations(edited))
        if path in migrations(base)
    ]
    added, head, base = migrations(added), migrations(head), migrations(base)
    by_number = defaultdict(set)
    for path, number in (base | head).items():
        by_number[number].add(path)
    used = set(by_number)
    next_free = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    found = []
    for path, number in sorted(added.items()):
        reasons = []
        if len(number) == 4:
            reasons.append("new migrations use YYYYMMDDHHMMSS UTC timestamps")
        if path in base:
            reasons.append(f"{base_name} already contains {path}")
        others = sorted(by_number[number] - {path})
        if others:
            reasons.append("version also used by " + ", ".join(Path(other).name for other in others))
        if not reasons:
            continue
        while next_free.strftime("%Y%m%d%H%M%S") in used:
            next_free += timedelta(seconds=1)
        timestamp = next_free.strftime("%Y%m%d%H%M%S")
        suffix = Path(path).name.split("_", 1)[1]
        target = f"{DIRECTORY}/{timestamp}_{suffix}"
        found.append(f"{path}: " + "; ".join(reasons) + f". Rename with: git mv {path} {target}")
        used.add(timestamp)
    return found + frozen


def _as_released(git, head, path, *, before=None):
    """True when `path` at `head` matches a release reachable from `before` (by default `head`)."""
    try:
        blob = git("rev-parse", f"{head}:{path}").strip()
        tags = git("tag", "--merged", before or head, "--list", "v[0-9]*", "--sort=-v:refname").split()
    except subprocess.CalledProcessError:
        return False
    for tag in tags:
        try:
            if git("rev-parse", f"{tag}:{path}").strip() == blob:
                return True
        except subprocess.CalledProcessError:
            continue  # the release does not have the file
    return False


def check(base, head="HEAD", base_name="main", root=ROOT):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True)

    ancestor = git("merge-base", base, head).strip()
    # Disable rename detection: a new numbered path still needs checking when its contents match an old file.
    added = git("diff", "--name-only", "--diff-filter=A", "--no-renames", "-z", ancestor, head, "--", DIRECTORY).split(
        "\0"
    )
    edited = git("diff", "--name-only", "--diff-filter=M", "--no-renames", "-z", ancestor, head, "--", DIRECTORY).split(
        "\0"
    )
    # Putting a file back exactly as a release shipped it is the fix, not an edit.
    edited = [path for path in edited if path and not _as_released(git, head, path)]
    head_files = git("ls-tree", "-r", "--name-only", "-z", head, "--", DIRECTORY).split("\0")
    base_files = git("ls-tree", "-r", "--name-only", "-z", base, "--", DIRECTORY).split("\0")
    contents = {}
    for path in migrations(added):
        try:
            contents[path] = git("show", f"{head}:{path}")
        except subprocess.CalledProcessError:
            file_path = Path(root) / path
            if file_path.is_file():
                contents[path] = file_path.read_text(encoding="utf-8")
    init_source = None
    try:
        init_source = git("show", f"{head}:{DIRECTORY}/__init__.py")
    except subprocess.CalledProcessError:
        pass
    retired = []
    try:
        retired = [line.strip() for line in git("show", f"{head}:{DIRECTORY}/retired.txt").splitlines() if line.strip()]
    except subprocess.CalledProcessError:
        pass
    return errors(added, head_files, base_files, base_name, edited=edited) + content_errors(
        added, contents, init_source=init_source, head_files=head_files, retired=retired
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base", required=True, help="freshly fetched base branch ref, with full history")
    parser.add_argument("--head", default="HEAD", help="PR head commit")
    parser.add_argument("--base-name", default="main", help="base branch name for diagnostics")
    args = parser.parse_args(argv)
    try:
        found = check(args.base, args.head, args.base_name)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"::error::Cannot check migration names: {exc}")
        return 2
    for message in found:
        print(f"::error::{message}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
