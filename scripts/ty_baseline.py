#!/usr/bin/env python3
"""The ty baseline, one piece per Python file: baselines/ty/<path>.json holds that file's entries.

scripts/check_types.sh generates a temporary single baseline JSON from the pieces and passes it via --baseline, so
git tracks only the per-file pieces and concurrent checks never overwrite each other's file. Without --baseline
(a fresh checkout), a plain `uvx ty@1.0.0 check` works without error and reports every finding, baselined or not.
Two PRs that change the entries of different Python files change different pieces, and git merges them with no conflict
(GitHub's merge queue runs no merge drivers, so the layout is what keeps the merge clean).

    python3 scripts/ty_baseline.py --generate [--out PATH]  write a combined JSON baseline from baselines/ty/
    python3 scripts/ty_baseline.py --split [--in PATH]      write baselines/ty/ pieces from a combined JSON baseline

A file with no entries has no piece. A piece and the generated file use ty's JSON baseline layout: version 0, keys
sorted, a two-space indent, no empty list, and a trailing newline.
"""

import argparse
import json
import sys
from pathlib import Path

import baseline_files

ROOT = Path(__file__).resolve().parents[1]
BASELINE_NAME = ".ty/baseline.json"  # default path when --out/--in is omitted; git-ignored
LAYOUT = "baselines/ty"
BASELINE_VERSION = 0
TY_INDENT = 2


def layout_dir() -> Path:
    return ROOT / LAYOUT


def baseline_file(override: Path | None = None) -> Path:
    return override if override is not None else ROOT / BASELINE_NAME


def render(files: dict[str, list[dict[str, object]]], version: int = BASELINE_VERSION) -> str:
    """ty's JSON baseline layout for a `files` object: keys sorted, no empty lists, trailing newline."""
    kept = {rel_of(path): entries for path, entries in sorted(files.items(), key=lambda kv: rel_of(kv[0])) if entries}
    return json.dumps({"version": version, "files": kept}, indent=TY_INDENT, ensure_ascii=False) + "\n"


def parse(text: str) -> dict[str, list[dict[str, object]]]:
    """The `files` object of a baseline text: {rel_path: [entry, ...]}, entries in ty's order."""
    if not text.strip():
        return {}
    data = json.loads(text)
    raw = data.get("files", {})
    return {rel_of(path): entries for path, entries in raw.items()}


def rel_of(key: str) -> str:
    """Normalize a baseline file key to a repository-relative POSIX path."""
    path = key.replace("\\", "/")
    return path[2:] if path.startswith("./") else path


def piece_file(key: str) -> Path:
    return layout_dir() / (rel_of(key) + ".json")


def load_layout() -> dict[str, list[dict[str, object]]]:
    """{rel_path: entries} from the pieces in the working tree."""
    files: dict[str, list[dict[str, object]]] = {}
    for piece in baseline_files.pieces(layout_dir()):
        files.update(parse(piece.read_text(encoding="utf-8")))
    return files


def layout_at(ref: str) -> dict[str, list[dict[str, object]]] | None:
    """{rel_path: entries} at git ref from baselines/ty pieces, or None when the ref has no ty pieces."""
    texts = baseline_files.pieces_at(ROOT, ref, LAYOUT)
    if not texts:
        return None
    files: dict[str, list[dict[str, object]]] = {}
    for text in texts:
        files.update(parse(text))
    return files


def layout_problems() -> list[str]:
    """Pieces that are not in the layout split() writes: a piece holding other than one file, an empty piece, a piece
    at the wrong path, or text other than what render() gives. A hand edit or a bad merge shows up here."""
    problems: list[str] = []
    for piece in baseline_files.pieces(layout_dir()):
        where = piece.relative_to(ROOT).as_posix()
        text = piece.read_text(encoding="utf-8")
        try:
            data = json.loads(text)
        except ValueError as exc:
            problems.append(f"{where} is not valid JSON: {exc}")
            continue
        if not isinstance(data, dict) or data.get("version") != BASELINE_VERSION:
            problems.append(f"{where} must have version {BASELINE_VERSION}")
            continue
        files = parse(text)
        if len(files) != 1:
            problems.append(f"{where} holds {len(files)} files; a piece holds one")
            continue
        key, entries = next(iter(files.items()))
        if not entries:
            problems.append(f"{where} has no entries; delete the piece")
        elif piece != piece_file(key) or text != render({key: entries}):
            problems.append(
                f"{where} is not in the layout scripts/ty_baseline.py writes; run scripts/check_types.sh --writebaseline"
            )
    return problems


def generate(out_path: Path | None = None) -> dict[str, list[dict[str, object]]]:
    """Write the combined JSON baseline from the pieces. Refuses while git tracks .ty/baseline.json."""
    if baseline_files.tracked(ROOT, BASELINE_NAME):
        sys.exit(f"{BASELINE_NAME} must not be tracked by git; keep per-file pieces in {LAYOUT}/ instead")
    files = load_layout()
    target = baseline_file(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render(files), encoding="utf-8")
    return files


def split(in_path: Path | None = None) -> dict[str, list[dict[str, object]]]:
    """Write the pieces from the combined JSON baseline, which ty wrote, and normalize that file."""
    path = baseline_file(in_path)
    if not path.exists():
        sys.exit(f"{path} is missing: ty writes it (scripts/check_types.sh --writebaseline)")
    files = parse(path.read_text(encoding="utf-8"))
    texts = {piece_file(key): render({key: entries}) for key, entries in files.items() if entries}
    baseline_files.write_pieces(layout_dir(), texts)
    path.write_text(render(files), encoding="utf-8")
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generate", action="store_true", help=f"write combined JSON baseline from {LAYOUT}")
    mode.add_argument(
        "--split", action="store_true", help=f"write {LAYOUT} from a combined JSON baseline (after --writebaseline)"
    )
    parser.add_argument("--out", type=Path, help="output path for --generate (default: .ty/baseline.json)")
    parser.add_argument("--in", dest="in_path", type=Path, help="input path for --split (default: .ty/baseline.json)")
    args = parser.parse_args(argv)
    if args.generate:
        files = generate(args.out)
        target = args.out if args.out is not None else BASELINE_NAME
        print(f"wrote {target} from {LAYOUT}: {sum(len(e) for e in files.values())} entries in {len(files)} files")
        return 0
    files = split(args.in_path)
    print(
        f"wrote {LAYOUT}: {sum(len(e) for e in files.values())} entries in {sum(1 for e in files.values() if e)} files"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
