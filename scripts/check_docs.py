#!/usr/bin/env python3
"""The docs drift gate: what a docs page says that the product or the other pages make wrong.

    python3 scripts/check_docs.py              the repository's docs/*.md and README.md
    python3 scripts/check_docs.py --root DIR   another checkout (the tests' fixtures)

It reads files only, in well under a second. It checks:
- links: a relative link to a .md file in docs/*.md or README.md names a file that exists;
- anchors: a link's #fragment is a heading's anchor in the page it names, as GitHub makes them (backend/manual.py
  and this read pages through backend/markdown_outline.py), or an `<a id="...">` / `<a name="...">` there;
- index: docs/README.md links every docs/*.md page;
- wording: docs/*.md names no retired screen or command (`BANNED`), outside code, also where a name wraps onto the
  next line; `hub <command>` in code is one, but not in a fence of another language than a shell's, nor where the
  line says what it became.
Each problem is one `path:line: rule: detail` line; the exit status is 1 when there is one, else 0.
"""

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # backend/markdown_outline.py, standard library only

from backend.markdown_outline import Fences, anchors

INDEX = "docs/README.md"
CODE_SPAN = re.compile(r"(`+)(.+?)\1")
INLINE_LINK = re.compile(r"\]\(\s*<?([^)\s>]*)>?(?:\s+[\"'(][^)]*)?\)")
REFERENCE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?([^\s>]+)>?")
SCHEME = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.I)
# Between two parts of a screen's path: bold marks, a line break and a quoted line's own > may stand there too.
ARROW = r"[\s*]*(?:>|→|›|&gt;)[\s*>]*"
SETTINGS = rf"(?<!System )\bSettings{ARROW}"  # System Settings is macOS's own app
END = "\0"  # stands where a paragraph ends, so no name is read across it
BANNED = (
    (re.compile(r"\bBot\s?Ops\b"), "Agent Ops is the built-in's name (BotOps is retired)"),
    (re.compile(rf"{SETTINGS}Bots\b"), "Settings > Bots is now Settings > Agents"),
    (
        re.compile(rf"{SETTINGS}(?:General{ARROW})?Health\b"),
        "Settings > Health is now Settings > Status > Health",
    ),
    (re.compile(rf"{SETTINGS}History\b"), "Settings > History is now Settings > Status > History"),
    (re.compile(rf"{SETTINGS}(?:Models|AI)\b"), "Settings > Models is now Settings > Providers"),
    (re.compile(rf"{SETTINGS}(?:Humans|Users)\b"), "Settings > Humans is now Settings > People"),
    (re.compile(rf"{SETTINGS}Repositories\b"), "Settings > Repositories is now Settings > General > Repositories"),
    (re.compile(rf"{SETTINGS}Slack\b"), "Settings has no Slack page: docs/slack.md has the commands"),
    (re.compile(rf"{SETTINGS}Tasks\b"), "Settings has no Tasks page: a pipeline's settings and Tasks > Tags have it"),
    (re.compile(rf"{SETTINGS}Screen\b"), "Settings has no Screen page: it is a computer's or an agent's Screen tab"),
    (
        re.compile(rf"\bTools{ARROW}(?:Settings|Keys|Credentials|Add|Email|Slack)\b"),
        "the Tools page is now Library > Apps (Add tool, and More > Email settings)",
    ),
)  # the screens' names are web/src/features/settings/sections.ts
HUB_COMMAND = re.compile(r"^\s*(?:\$\s+)?hub\s+[a-z]")
RENAMED = re.compile(r"^\W{0,2}\s*(?:became|was renamed to|was replaced by|is now|previously)\b", re.I)
SHELLS = frozenset(("", "sh", "bash", "zsh", "shell", "console", "text"))  # fences whose lines may be commands


def lines(text):
    """(line number, line, in code, the fence's language) for each line; a fence line counts as code."""
    fences = Fences()
    return [(number, line, fences.code(line), fences.language) for number, line in enumerate(text.splitlines(), 1)]


def links(text):
    """(line number, target) for each Markdown link outside code."""
    out = []
    for number, line, code, _ in lines(text):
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
    """Retired screen and command names in one page, in line order; a name that wraps is on the line it starts on."""
    found, prose, name = [], [], page.relative_to(root).as_posix()
    for number, line, code, language in lines(text):
        if code:
            if language in SHELLS and HUB_COMMAND.match(line):
                found.append((number, f"`{line.strip()}` (the command is `tico`)"))
            prose.append(END)
            continue
        for span in CODE_SPAN.finditer(line):
            if HUB_COMMAND.match(span.group(2)) and not RENAMED.match(line[span.end() :]):  # a rename note names it
                found.append((number, f"`{span.group(2)}` (the command is `tico`)"))
        prose.append(CODE_SPAN.sub("", line) if line.strip() else END)
    joined = "\n".join(prose)
    for pattern, why in BANNED:
        starts = {joined.count("\n", 0, match.start()) + 1 for match in pattern.finditer(joined)}
        found += [(number, why) for number in starts]
    return [f"{name}:{number}: wording: {why}" for number, why in sorted(found, key=lambda problem: problem[0])]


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
