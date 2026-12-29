"""A Markdown page's outline as GitHub reads it: front matter, code fences, headings and their anchors.

The Tico manual (backend/manual.py) and the docs gate (scripts/check_docs.py) both read pages through this, so a
link the gate passes is an anchor the manual gives. It uses the standard library only: the gate imports it without
the server's packages.
"""

import re

HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*(.*?)[ \t]*$")
FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(?:.*?\r?\n)??(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.S)
HTML_ANCHOR = re.compile(r"<a\s[^>]*\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']", re.I)


class Fences:
    """Which lines are code, fed a page's lines in order (CommonMark fenced code blocks).

    A fence is three or more backticks or tildes after at most three spaces; a backtick fence's info string has no
    backtick (so "```x```" is inline code). It closes on a line of the same character, at least as long, with nothing
    after it. A line indented four spaces is never a fence or a heading (`HEADING`)."""

    def __init__(self):
        self.fence = ""  # the open fence's marker, "" outside a fence
        self.language = ""  # the open fence's info string's first word, lower case

    def code(self, line):
        """True when `line` is a fence line or inside a fence."""
        m = FENCE.match(line)
        if self.fence:
            if m and m.group(1)[0] == self.fence[0] and len(m.group(1)) >= len(self.fence) and not m.group(2):
                self.fence = ""
            return True
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            self.fence, self.language = m.group(1), (m.group(2).split() or [""])[0].lower()
            return True
        return False


def body_start(text):
    """Where a page's Markdown starts: after its YAML front matter (`---` ... `---` at the very top), if any."""
    m = FRONTMATTER.match(text)
    return m.end() if m else 0


def _plain(markdown):
    """A heading's text outside code spans as GitHub shows it: no links, tags or emphasis marks."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", markdown)
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"(?<!\w)(_{1,2})(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", text)  # emphasis; snake_case keeps its `_`
    return text.replace("*", "")


def slug(heading):
    """The anchor GitHub gives a heading: its shown text in lower case, without punctuation but `-` and `_`, each
    space a `-`. A page's later heading with the same anchor gets `-1`, `-2` (`unique_anchor`)."""
    parts = re.split(r"(`+)(.+?)\1", heading)  # code spans keep their text as written
    text = "".join(part if i % 3 == 2 else "" if i % 3 == 1 else _plain(part) for i, part in enumerate(parts))
    return re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", text.strip().lower()))


def unique_anchor(anchor, seen):
    """`anchor`, or the first free `anchor-1`, `anchor-2`... as GitHub numbers a page's repeated headings. `seen`
    holds the page's anchors so far and is updated."""
    found = anchor
    while found in seen:
        seen[anchor] += 1
        found = f"{anchor}-{seen[anchor]}"
    seen[found] = 0
    return found


def headings(text):
    """(start, end, level, heading, anchor) for each heading of a page after its front matter, every level counted
    toward GitHub's numbering; start and end are the heading line's span of `text`."""
    at, fences, seen = body_start(text), Fences(), {}
    for raw in text[at:].splitlines(keepends=True):
        start, at = at, at + len(raw)
        line = raw.splitlines()[0]
        m = None if fences.code(line) else HEADING.match(line)
        if m:
            yield start, at, len(m.group(1)), m.group(2), unique_anchor(slug(m.group(2)), seen)


def anchors(text):
    """Every fragment a link into a page may name, lower case: its headings' anchors and its `<a id>`/`<a name>`."""
    found = {h[4] for h in headings(text)}
    fences = Fences()
    found.update(a for line in text.splitlines() if not fences.code(line) for a in HTML_ANCHOR.findall(line))
    return {a.lower() for a in found}
