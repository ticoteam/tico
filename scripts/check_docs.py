#!/usr/bin/env python3
"""The docs drift gate: what a docs page says that the product or the other pages make wrong.

    python3 scripts/check_docs.py              the repository's docs/*.md and README.md
    python3 scripts/check_docs.py --root DIR   another checkout (the tests' fixtures)

It reads files only, in well under a second. It checks:
- links: a relative link to a .md file in docs/*.md or README.md names a file that exists;
- anchors: a link's #fragment is a heading's anchor in the page it names, as GitHub makes them (backend/manual.py
  `slug`, repeated headings numbered -1, -2), or an `<a id="...">` / `<a name="...">` there;
- index: docs/README.md links every docs/*.md page;
- wording: docs/*.md names no retired screen or command (`BANNED`), outside code; `hub <command>` in code is one.
Each problem is one `path:line: rule: detail` line; the exit status is 1 when there is one, else 0.
"""

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
INDEX = "docs/README.md"
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
CODE_SPAN = re.compile(r"(`+)(.+?)\1")
INLINE_LINK = re.compile(r"\]\(\s*<?([^)\s>]*)>?(?:\s+[\"'(][^)]*)?\)")
REFERENCE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?([^\s>]+)>?")
HTML_ANCHOR = re.compile(r"<a\s[^>]*\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']", re.I)
SCHEME = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.I)
ARROW = r"\s*(?:>|→|&gt;)\s*"
BANNED = (
    (re.compile(r"\bBot\s?Ops\b"), "Agent Ops is the built-in's name (BotOps is retired)"),
    (re.compile(rf"\bSettings{ARROW}Bots\b"), "Settings > Bots is now Settings > Agents"),
    (
        re.compile(rf"\bSettings{ARROW}(?:General{ARROW})?Health\b"),
        "Settings > Health is now Settings > Status > Health",
    ),
    (re.compile(rf"\bSettings{ARROW}History\b"), "Settings > History is now Settings > Status > History"),
)  # the screens' names are web/src/features/settings/sections.ts
HUB_COMMAND = re.compile(r"^\s*(?:\$\s+)?hub\s+[a-z]")


def _plain(markdown):
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", markdown)
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"(?<!\w)(_{1,2})(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", text)
    return text.replace("*", "")


def slug(heading):
    """The anchor GitHub gives a heading; backend/manual.py `slug` is the same and a test holds them together."""
    parts = re.split(r"(`+)(.+?)\1", heading)
    text = "".join(part if i % 3 == 2 else "" if i % 3 == 1 else _plain(part) for i, part in enumerate(parts))
    return re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", text.strip().lower()))


def lines(text):
    """(line number, line, in code) for each line; a fence line counts as code."""
    out, fence = [], None
    for number, line in enumerate(text.splitlines(), 1):
        m = FENCE.match(line)
        if m and (fence is None or m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence)):
            fence = m.group(1) if fence is None else None
            out.append((number, line, True))
        else:
            out.append((number, line, fence is not None))
    return out


def front_matter_end(text):
    """The number of lines of YAML front matter at the top of a page (0 when there is none)."""
    rows = text.splitlines()
    if not rows or rows[0].strip() != "---":
        return 0
    return next((i + 1 for i in range(1, len(rows)) if rows[i].strip() in ("---", "...")), 0)


def anchors(text):
    """Every fragment a link into this page may name: its headings' anchors and its HTML anchors."""
    found, seen, skip = set(), {}, front_matter_end(text)
    for number, line, code in lines(text):
        if code or number <= skip:
            continue
        m = HEADING.match(line)
        if m:
            base = slug(m.group(2))
            anchor = base
            while anchor in seen:
                seen[base] += 1
                anchor = f"{base}-{seen[base]}"
            seen[anchor] = 0
            found.add(anchor)
        found.update(HTML_ANCHOR.findall(line))
    return {a.lower() for a in found}


def links(text):
    """(line number, target) for each Markdown link outside code."""
    out = []
    for number, line, code in lines(text):
        if code:
            continue
        line = CODE_SPAN.sub("", line)
        targets = INLINE_LINK.findall(line)
        ref = REFERENCE.match(line)
        out.extend((number, t) for t in targets + ([ref.group(1)] if ref else []) if t)
    return out


def _resolve(root, page, path):
    return (root / path.lstrip("/")) if path.startswith("/") else (page.parent / path)


def check_links(root, page, text, anchor_cache):
    """Broken .md links and fragments from one page."""
    problems, name = [], page.relative_to(root).as_posix()
    for number, target in links(text):
        if SCHEME.match(target):
            continue
        path, _, fragment = target.partition("#")
        path, fragment = unquote(path), unquote(fragment)
        if path and not path.endswith(".md"):
            continue
        dest = _resolve(root, page, path).resolve() if path else page.resolve()
        if not dest.is_file():
            problems.append(f"{name}:{number}: link: {target} names no file")
            continue
        if not fragment:
            continue
        if dest not in anchor_cache:
            anchor_cache[dest] = anchors(dest.read_text(encoding="utf-8", errors="replace"))
        if fragment.lower() not in anchor_cache[dest]:
            problems.append(f"{name}:{number}: anchor: {target} names no heading or <a id> in {path or name}")
    return problems


def check_index(root):
    """Each docs/*.md page docs/README.md does not link."""
    index = root / INDEX
    if not index.is_file():
        return [f"{INDEX}:1: index: missing"]
    linked = set()
    for _, target in links(index.read_text(encoding="utf-8", errors="replace")):
        path = unquote(target.partition("#")[0])
        if path and not SCHEME.match(target):
            linked.add(_resolve(root, index, path).resolve())
    return [
        f"{INDEX}:1: index: docs/{page.name} is not linked"
        for page in sorted((root / "docs").glob("*.md"))
        if page.name != "README.md" and page.resolve() not in linked
    ]


def check_wording(root, page, text):
    """Retired screen and command names in one page."""
    problems, name = [], page.relative_to(root).as_posix()
    for number, line, code in lines(text):
        if code:
            if HUB_COMMAND.match(line):
                problems.append(f"{name}:{number}: wording: `{line.strip()}` (the command is `tico`)")
            continue
        for span in CODE_SPAN.finditer(line):
            if HUB_COMMAND.match(span.group(2)):
                problems.append(f"{name}:{number}: wording: `{span.group(2)}` (the command is `tico`)")
        prose = CODE_SPAN.sub("", line)
        problems += [f"{name}:{number}: wording: {why}" for pattern, why in BANNED if pattern.search(prose)]
    return problems


def check(root):
    """Every problem in the docs under `root`, in file order."""
    root = root.resolve()
    pages = sorted((root / "docs").glob("*.md"))
    readme = root / "README.md"
    problems, anchor_cache = [], {}
    for page in pages + ([readme] if readme.is_file() else []):
        text = page.read_text(encoding="utf-8", errors="replace")
        problems += check_links(root, page, text, anchor_cache)
        if page != readme:
            problems += check_wording(root, page, text)
    return problems + check_index(root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=ROOT, help="the checkout to check (default: this one)")
    args = parser.parse_args(argv)
    problems = check(args.root)
    for line in problems:
        print(line)
    rules = {}
    for line in problems:
        rule = line.split(": ", 2)[1]
        rules[rule] = rules.get(rule, 0) + 1
    detail = ", ".join(f"{rule} {count}" for rule, count in sorted(rules.items()))
    print(f"check_docs: {len(problems)} problem(s)" + (f" ({detail})" if detail else ""), file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
