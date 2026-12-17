"""The Tico manual: this release's own docs/*.md, searchable from inside every install.

A read-only collection that is kept apart from the team's docs on purpose: it lives in memory, built from the
files the server image ships, and is never written to the database, so it cannot be edited, synced, exported or
backed up as team content, and a team doc can never be mistaken for it. It is versioned with the release:
the index is rebuilt when the running version (or a file) changes, with no network. Results carry
`collection: "manual"` and the label "Tico manual", the file (`docs/<name>.md`) and a link to that page.
"""

import functools
import math
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import releases

DOCS_DIR = Path(__file__).resolve().parents[1] / "docs"
LABEL = "Tico manual"
GITHUB = "https://github.com/ticoteam/tico/blob/"
STOP = frozenset(
    "a an and are as at be but by do does for from how i in is it my of on or our the to us was we what "
    "when where which who why with you your can could should would please tell me about into new say says next long its want like help know".split()
)
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
SECTION_LEVEL = 3  # deeper headings stay in their section's text
FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(?:.*?\r?\n)??(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.S)
INDEX_PAGE = "README"  # docs/README.md is the table of contents for GitHub readers, never an answer
RACY_NS = 3_000_000_000  # a file changed this close to a snapshot may change again with the same stat (2 s FAT clocks)
_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "stat": None, "trusted": False, "pages": {}}


def manual_url(version, name, anchor=""):
    """The public page for a manual file: the GitHub file at the release's tag (the docs site's own address pattern is
    not in this repository), or `main` on a build with no release version."""
    ref = "v" + version if re.fullmatch(r"\d+\.\d+\.\d+(?:[-.][0-9A-Za-z.]+)?", str(version or "")) else "main"
    return f"{GITHUB}{ref}/docs/{name}.md" + ("#" + anchor if anchor else "")


def _plain(markdown):
    """A heading's text outside code spans as GitHub shows it: no links, tags or emphasis marks."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", markdown)
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"(?<!\w)(_{1,2})(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", text)  # emphasis; snake_case keeps its `_`
    return text.replace("*", "")


def slug(heading):
    """The anchor GitHub gives a heading: its shown text in lower case, without punctuation but `-` and `_`, each
    space a `-`. A page's later heading with the same anchor gets `-1`, `-2` (`anchors`)."""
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


def body_start(text):
    """Where a page's Markdown starts: after its YAML front matter (`---` ... `---` at the very top), if any."""
    m = FRONTMATTER.match(text)
    return m.end() if m else 0


def _words(text):
    return re.findall(r"\w+", str(text).casefold())


def _vocabulary(text):
    """The distinct words of `text`, sorted, each after a space: `_has` finds a word by its start in one string."""
    return "".join(" " + w for w in sorted(set(_words(text))))


def page_text(name, text, title=None):
    """A page's sections, each its heading, anchor, span of `text` (`section_text`) and word vocabularies. Front
    matter is in no section."""
    provided_title = title
    at = body_start(text)
    title, sections, current, in_code, seen = (
        title or name.replace("-", " ").title(),
        [],
        {"heading": "", "anchor": "", "start": at, "filled": False},
        False,
        {},
    )
    for raw in text[at:].splitlines(keepends=True):
        line, at = raw.splitlines()[0], at + len(raw)
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else HEADING.match(line)
        if m:
            anchor = unique_anchor(slug(m.group(2)), seen)  # every level counts toward GitHub's numbering
        if m and len(m.group(1)) <= SECTION_LEVEL:
            if m.group(1) == "#" and not sections and not current["filled"]:
                title, current["heading"] = provided_title or m.group(2), m.group(2)
                current.update(anchor=anchor, start=at)  # only empty lines came before
                continue
            sections.append({**current, "end": at - len(raw)})
            current = {"heading": m.group(2), "anchor": anchor, "start": at, "filled": False}
        else:
            current["filled"] = current["filled"] or bool(line)
    sections.append({**current, "end": at})
    out = []
    for s in sections:
        body = " ".join(text[s["start"] : s["end"]].split())
        if s["heading"] or body:
            out.append(
                {
                    "heading": s["heading"],
                    "anchor": s["anchor"],
                    "start": s["start"],
                    "end": s["end"],
                    "words": _vocabulary(s["heading"] + " " + body),
                    "head_words": _vocabulary(s["heading"]),
                }
            )
    title_words = _vocabulary(title + " " + name)
    return {
        "name": name,
        "title": title,
        "body": text,
        "folded": text.casefold(),
        "sections": out,
        "title_words": title_words,
        "words": _vocabulary(title_words + "".join(s["words"] for s in out)),  # the page's, for query_weights
    }


def section_text(page, section):
    """A section's text from its page's body, each run of whitespace one space."""
    return " ".join(page["body"][section["start"] : section["end"]].split())


def _stat(files):
    out = []
    for f in files:
        st = f.stat()
        out.append((f.stem, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino))
    return tuple(out)


def pages():
    """{name: page} for the running release; rebuilt when the version or a file changes.

    Files are read again only when their stat changed, or when the last read was racy: a file changed within
    `RACY_NS` of it may change again with the same stat on a coarse clock. A write always sets ctime (a tool that
    keeps mtime cannot keep it), so an edit after a trusted read changes the stat."""
    version = releases.version()
    files = sorted(f for f in DOCS_DIR.glob("*.md") if f.stem != INDEX_PAGE) if DOCS_DIR.is_dir() else []
    with _lock:
        now = time.time_ns()
        stat = (version, str(DOCS_DIR), _stat(files))
        if _cache["trusted"] and _cache["stat"] == stat:
            return _cache["pages"]
        sources = tuple((f.stem, f.read_text(encoding="utf-8", errors="replace")) for f in files)
        key = (version, str(DOCS_DIR), sources)
        if _cache["key"] != key:
            _cache.update(key=key, pages={name: page_text(name, text) for name, text in sources})
        newest = max((max(s[2], s[3]) for s in stat[2]), default=0)
        _cache.update(stat=stat, trusted=newest < now - RACY_NS)
        return _cache["pages"]


def _stem(token):
    return token[:-1] if len(token) > 4 and token.endswith("s") else token


def _hits(words, token):
    stem = _stem(token)
    return token in words or any(w.startswith(stem) for w in words)


def _has(vocabulary, token):
    """`_hits` on a `_vocabulary` string: some word starts with the stem (the token itself starts with it)."""
    return " " + _stem(token) in vocabulary


@functools.lru_cache(maxsize=8)
def _glossary_rules(glossary):
    """The glossary's old-word -> new-word rules, compiled, longest first."""
    mappings = re.findall(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$", glossary, re.M)
    return tuple(
        (re.compile(r"\b" + re.escape(old.casefold()) + r"\b"), new.casefold())
        for old, new in sorted(mappings, key=lambda pair: -len(pair[0]))
        if old.casefold() not in ("instead of", "---")
    )


@functools.lru_cache(maxsize=2048)
def _query_words(q, glossary):
    text = q.casefold()
    for pattern, new in _glossary_rules(glossary):
        text = pattern.sub(new, text)
    tokens = _words(text)
    return tuple(dict.fromkeys(t for t in tokens if t not in STOP)) or tuple(tokens)


def query_words(q, glossary=None):
    if glossary is None:
        glossary = pages().get("glossary", {}).get("body", "")
    return list(_query_words(str(q), glossary))


def query_weights(wanted):
    corpus = [page["words"] for page in pages().values()]
    return {term: 1 + math.log((len(corpus) + 1) / (1 + sum(_has(words, term) for words in corpus))) for term in wanted}


def best_section(page, wanted, weights=None):
    weights = weights or query_weights(wanted)
    best = None
    terms = [(t, " " + _stem(t), _stem(t)) for t in wanted]  # `_has` of each term is `key in` a vocabulary
    terms = [term for term in terms if term[1] in page["words"]]  # one no word of the page has can match no section
    titled = {t: key in page["title_words"] for t, key, _ in terms}
    folded = page["folded"]
    spans = len(folded) == len(page["body"])  # casefold kept each character one character, so the spans fit it
    for section in page["sections"]:
        words, head = section["words"], section["head_words"]
        have = [term for term in terms if titled[term[0]] or term[1] in words]
        if not have:
            continue
        at, to = section["start"], section["end"]
        if not spans:
            folded, at, to = page["body"][at:to].casefold(), 0, None
        score = sum(
            weights[t] * (10 + 5 * titled[t] + 15 * (key in head) + min(folded.count(stem, at, to), 5))
            for t, key, stem in have
        )
        if best is None or score > best[0]:
            best = (score, section)
    return best


def _excerpt(body, tokens):
    low = body.casefold()
    at = min((i for i in (low.find(_stem(t)) for t in tokens) if i >= 0), default=0)
    if len(body) <= 1200:
        return body.strip()
    begin = max(0, at - 160)
    if begin:
        begin = body.find(" ", begin) + 1
    end = body.rfind(" ", begin, begin + 1200)
    return body[begin : end if end > begin else begin + 1200].strip()


def result(page, section, version, score):
    heading = section["heading"] if section["heading"] and section["heading"] != page["title"] else ""
    return {
        "type": "manual",
        "collection": "manual",
        "label": LABEL,
        "id": "manual:" + page["name"],
        "path": f"docs/{page['name']}.md",
        "title": page["title"] + (" > " + heading if heading else ""),
        "excerpt": "",
        "url": manual_url(version, page["name"], section["anchor"] if heading else ""),
        "version": version,
        "score": round(score, 3),
    }


def search(q, limit=20):
    """The best section of each page that answers the words, best first (a question in a sentence works: small words
    are ignored, and sections are ranked by their matching topic words)."""
    wanted = query_words(q)
    if not wanted:
        return []
    version, found = releases.version(), []
    weights = query_weights(wanted)
    for page in pages().values():
        best = best_section(page, wanted, weights)
        if best:
            row = result(page, best[1], version, best[0])
            row["section"], row["excerpt"] = best[1]["heading"], (page, best[1])  # made an excerpt once kept, below
            found.append(row)
    found.sort(key=lambda r: (-r["score"], r["path"]))
    for row in found[:limit]:
        row["excerpt"] = _excerpt(section_text(*row["excerpt"]), wanted)
    return found[:limit]


def _name(ref):
    ref = str(ref or "").strip()
    if ref.lower().startswith("manual:"):
        ref = ref[7:]
    ref = ref.removeprefix("docs/").strip("/")
    return re.sub(r"\.md$", "", ref, flags=re.I)


def listing():
    version = releases.version()
    return [
        {
            "id": "manual:" + p["name"],
            "path": f"docs/{p['name']}.md",
            "title": p["title"],
            "collection": "manual",
            "label": LABEL,
            "url": manual_url(version, p["name"]),
            "version": version,
        }
        for p in pages().values()
    ]


def _section(body, section):
    """(start, end, anchor) of the heading named `section` (its anchor, or its text in any case) and what is under it,
    deeper headings included, up to the next heading of its level or higher; None when there is no such heading."""
    want = str(section).strip().removeprefix("#")
    at, in_code, seen, found = body_start(body), False, {}, None
    for raw in body[at:].splitlines(keepends=True):
        line, start, at = raw.splitlines()[0], at, at + len(raw)
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else HEADING.match(line)
        if not m:
            continue
        if found and len(m.group(1)) <= found[1]:
            return found[0], start, found[2]
        anchor = unique_anchor(slug(m.group(2)), seen)
        if not found and want.casefold() in (m.group(2).strip().casefold(), anchor):
            found = (start, len(m.group(1)), anchor)
    return (found[0], len(body), found[2]) if found else None


def read(ref, section=None):
    """One manual page in full, or None. With `section` (a heading or its anchor), only that heading and what is
    under it, its `url` at the heading; None when the page has no such heading."""
    page = pages().get(_name(ref))
    if not page:
        return None
    version = releases.version()
    body, anchor = page["body"], ""
    if section:
        found = _section(body, section)
        if not found:
            return None
        body, anchor = body[found[0] : found[1]], found[2]
    return {
        "id": "manual:" + page["name"],
        "path": f"docs/{page['name']}.md",
        "title": page["title"],
        "body": body,
        "collection": "manual",
        "label": LABEL,
        "read_only": True,
        "version": version,
        "url": manual_url(version, page["name"], anchor),
    }
