"""Docs: the team's written knowledge (docs/docs.md).

Internal documents are editable and versioned. External links keep their identity and metadata;
public GitHub sources also have refreshed, read-only snapshots (backend/doc_sources.py).
Every signed-in person and bot can read and search the team collection.
"""

import asyncio
import base64
import binascii
import hashlib
import json
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from typing import TYPE_CHECKING, Annotated, Any, cast
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Query, Request
from pydantic import Field, StringConstraints

from clients import urlparts

from . import api_routing
from . import docs_import_run
from . import manual
from . import models as M
from .names import lookup
from .slugs import slugify
from .store import H, Problem, encode
from .api_contract import api_v2
from .deps import Injected, of

if TYPE_CHECKING:
    from .auth import Auth
    from .store import Store

KINDS = ("website", "google_drive", "google_doc", "notion", "github", "other")
MAX_BODY = 1_000_000
LIST_MAX = 500
PATH_MAX = 300  # characters a caller may send; clean_path may add ".md"
ID_MAX = 16  # "doc-" and 12 hex digits
# A list cursor is the last row's exact (path, id) as compact JSON in URL-safe base64: at most 4 bytes a character
# (a JSON escape of `"` or `\` is 2), the id, and the 6 bytes of `["","]`.
# The ".md" counted at 4 bytes a character leaves 9 spare bytes, enough for a `-N` of up to seven digits that free_path adds on restore.
CURSOR_MAX = 4 * -(-(4 * (PATH_MAX + 3) + ID_MAX + 6) // 3)
MIGRATED = "docs_migrated"
STOP = frozenset(
    "a an and are as at be but by do does for from how i in is it my of on or our the to us was we what "
    "when where which who why will with you your can should".split()
)


# The constitution (backend/org_rules.py ensure_constitution): its doc's id is recorded under CONSTITUTION_KEY and it is
# read by that id, never by its path. Its path is reserved: no one but Tico puts another doc there.
CONSTITUTION_PATH = "rules/constitution.md"
CONSTITUTION_KEY = "rules.constitution"


def constitution_id(c):
    """The recorded constitution's doc id, or None."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (CONSTITUTION_KEY,)).fetchone()
    return (json.loads(row[0]) or {}).get("doc") if row else None


def reserved(c, path, doc_id, actor):
    """Refuse a doc at the constitution's path unless Tico puts it there or it is the recorded constitution itself;
    before one is recorded, the path is kept for it all the same."""
    if actor == H.TICO_ACTOR or str(path).casefold() != CONSTITUTION_PATH:
        return
    recorded = constitution_id(c)
    if recorded is None or doc_id != recorded:
        raise Problem("path_taken", "That path is kept for the constitution", 409)


# ------------------------------------------------------------------ docs another module writes
# A module that keeps its own records as docs (Market's pages, backend/modules/market/market.py) adds a function here: given a doc id,
# it answers why the Docs routes may not change that doc (None when it is not theirs). The doc is still listed, read
# and searched like any other; only its module writes it, so its own permissions and history apply.
MANAGERS = []


def managed(c, doc_id):
    for manager in MANAGERS:
        why = manager(c, doc_id)
        if why:
            raise Problem("managed", why, 409)


# ------------------------------------------------------------------ list cursors
def list_cursor(row):
    """Where the next page starts: after this row in `ORDER BY path COLLATE NOCASE, id`."""
    key = json.dumps([row["path"], row["id"]], ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(key.encode()).decode()


def after_cursor(cursor):
    """The (path, id) a list cursor names, unchanged."""
    try:
        path, doc_id = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        if isinstance(path, str) and isinstance(doc_id, str):
            return path, doc_id
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        pass
    raise Problem("validation", "That cursor is not valid", 422)


# ------------------------------------------------------------------ paths, addresses, kinds
def clean_path(raw):
    """A folder path ending in .md: `sales/pricing.md`. Never absolute, never with `..`."""
    path = re.sub(r"/{2,}", "/", str(raw or "").strip().replace("\\", "/")).strip("/")
    parts = [part.strip() for part in path.split("/")]
    if (
        not path
        or len(path) > PATH_MAX
        or any(part in ("", ".", "..") for part in parts)
        or any(ord(ch) < 32 for ch in path)
    ):
        raise Problem(
            "validation", "Use a path like sales/pricing.md (folders separated by /, no .. or leading /)", 422
        )
    if not re.search(r"\.(md|markdown)$", parts[-1], re.I):
        parts[-1] += ".md"
    return "/".join(parts)


def clean_url(raw):
    url = str(raw or "").strip()
    parts = urlparts.split(url if re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I) else "https://" + url)
    try:
        host = (parts.hostname or "") if parts else ""
    except ValueError:
        host = ""
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not host
        or "." not in host
        and host != "localhost"
        or parts.username
        or parts.password
        or len(url) > 2000
        or re.search(r"\s", url)
    ):
        raise Problem("validation", "Use a web address that starts with https:// and has no password in it", 422)
    normalized = parts.geturl()
    from clients.github_scope import parse_url

    try:
        scope = parse_url(normalized)
    except ValueError:
        scope = None
    return scope['url'] if scope else normalized


OTHER_HOSTS = (
    "dropbox.com",
    "box.com",
    "sharepoint.com",
    "onedrive.live.com",
    "1drv.ms",
    "atlassian.net",
    "confluence.com",
    "figma.com",
    "airtable.com",
    "coda.io",
    "slab.com",
    "quip.com",
    "gitbook.io",
    "readme.io",
    "slite.com",
    "clickup.com",
    "monday.com",
    "asana.com",
    "lucid.app",
    "miro.com",
    "loom.com",
    "guru.com",
    "getguru.com",
    "helpjuice.com",
    "zendesk.com",
    "intercom.com",
)


def host_of(url):
    host = (urlsplit(url).hostname or "").casefold()
    return host[4:] if host.startswith("www.") else host


def detect_kind(url):
    """website | google_drive | google_doc | notion | github | other, from the address alone."""
    parts = urlsplit(url)
    host, path = host_of(url), parts.path.casefold()
    if host == "docs.google.com":
        return "google_doc" if path.startswith("/document") else "google_drive"
    if host in ("drive.google.com", "sites.google.com") or host.endswith(".drive.google.com"):
        return "google_drive" if host != "sites.google.com" else "website"
    if host in ("notion.so", "notion.site") or host.endswith((".notion.so", ".notion.site")):
        return "notion"
    if host in ("github.com", "raw.githubusercontent.com", "gist.github.com"):
        return "github"
    if any(host == h or host.endswith("." + h) for h in OTHER_HOSTS):
        return "other"
    return "website"


def default_title(url):
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    return (host_of(url) + path)[:300]


def linked_view(row, names=None):
    names = names or {}
    return {
        "id": row["id"],
        "title": row["title"],
        "url": row["url"],
        "kind": row["kind"],
        "host": host_of(row["url"]),
        "description": row["description"],
        "added_by": row["added_by"],
        "added_by_name": name_of(row["added_by"], names),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def name_of(actor, names):
    if actor == H.TICO_ACTOR:
        return "Tico"
    return names.get(actor) or (actor.split(":", 1)[-1] if actor else "")


def label_names(c, actors):
    return lookup(c, {a for a in actors if a})


# ------------------------------------------------------------------ the store
def has_fts(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE name='docs_fts'").fetchone() is not None


def parse_for_search(c, rowid, title, path, body):
    """Stores what search ranks a doc by: its manual.page_text words, title words and sections (each a span of the
    body and its words). A change to what it stores needs a migration that sets docs.search_parse to NULL: the next start parses
    every live doc again."""
    page = manual.page_text(path, body, title)
    parse = json.dumps({k: page[k] for k in ("title_words", "words", "sections")}, ensure_ascii=False)
    c.execute("UPDATE docs SET search_parse=? WHERE rowid=?", (parse, rowid))


def index(c, rowid, title, path, body):
    """A doc's search forms after a write of its title, path or body: its stored parse and its full-text row."""
    parse_for_search(c, rowid, title, path, body)
    if has_fts(c):
        c.execute("DELETE FROM docs_fts WHERE rowid=?", (rowid,))
        c.execute("INSERT INTO docs_fts(rowid,title,path,body) VALUES(?,?,?,?)", (rowid, title, path, body))


def unindex(c, rowid):
    c.execute("UPDATE docs SET search_parse=NULL WHERE rowid=?", (rowid,))  # an archived doc's is made on restore
    if has_fts(c):
        c.execute("DELETE FROM docs_fts WHERE rowid=?", (rowid,))


def ensure_schema(c, settings=None):
    """Each live doc's stored parse where it has none, the full-text index (rebuilt when it is behind the rows) and the
    one-time move of the old linked sources and approved repositories into linked docs. Safe to run at every start."""
    from .flight import begin

    done = begin(c)
    try:
        while rows := c.execute(
            "SELECT rowid,title,path,body FROM docs WHERE archived=0 AND search_parse IS NULL LIMIT 100"
        ).fetchall():
            for rowid, title, path, body in rows:
                parse_for_search(c, rowid, title, path, body)
        if has_fts(c):
            live = c.execute("SELECT COUNT(*) FROM docs WHERE archived=0").fetchone()[0]
            if live != c.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0]:
                c.execute("DELETE FROM docs_fts")
                c.execute(
                    "INSERT INTO docs_fts(rowid,title,path,body) SELECT rowid,title,path,body FROM docs WHERE archived=0"
                )
        migrate(c, settings)
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        done()


def source_url(source):
    """The address a linked repository source stands for: its folder on the branch when it has one."""
    repo = str(source.get("repo") or "").strip()
    ssh = re.fullmatch(r"git@([A-Za-z0-9.-]+):([\w./-]+)", repo)
    if ssh:
        repo = "https://" + ssh.group(1) + "/" + ssh.group(2)
    elif re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        repo = "https://github.com/" + repo
    repo = repo.rstrip("/").removesuffix(".git")
    folder = str(source.get("folder") or "").strip("/")
    if host_of(repo) == "github.com" and folder and folder != ".":
        return repo + "/tree/" + (source.get("branch") or "HEAD") + "/" + quote(folder)
    return repo


def migrate(c, settings=None):
    """Once: each linked documentation source and each approved documentation repository of the old
    mirror becomes a linked doc. The old tables are left as they are."""
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (MIGRATED,)).fetchone():
        return 0
    found = []
    row = c.execute("SELECT value FROM registry_metadata WHERE key='document_sources'").fetchone()
    try:
        sources = json.loads(row[0]) if row else []
    except ValueError:
        sources = []
    for source in sources if isinstance(sources, list) else []:
        if isinstance(source, dict) and source.get("repo"):
            folder = str(source.get("folder") or "").strip("/")
            name = re.sub(r"^https?://[^/]+/", "", source_url({"repo": source["repo"]})) or source["repo"]
            found.append(
                (
                    source_url(source),
                    name + (" / " + folder if folder not in ("", ".") else ""),
                    "Linked from the old documentation sources",
                )
            )
    if settings is not None:
        try:
            approved = json.loads((settings.registry_dir / "company-docs.json").read_text()).get("proposal_repos")
        except (OSError, ValueError, AttributeError):
            approved = None
        for repo in sorted(approved) if isinstance(approved, dict) else []:
            found.append(("https://github.com/" + str(repo), str(repo), "An approved documentation repository"))
    added = 0
    for url, title, description in found:
        try:
            url = clean_url(url)
        except Problem:
            continue
        if c.execute("SELECT 1 FROM linked_docs WHERE archived=0 AND url=?", (url,)).fetchone():
            continue
        now = H.now()
        c.execute(
            "INSERT INTO linked_docs(id,title,url,kind,description,added_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            ("link-" + secrets.token_hex(6), title[:300], url, detect_kind(url), description, H.TICO_ACTOR, now, now),
        )
        added += 1
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (MIGRATED, encode({"at": H.now(), "linked": added})))
    return added


def refresh_generated_wording(c):
    """Repair generated how-to prose from installs that already completed earlier repairs."""
    marker = "librarian_wording35"
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (marker,)).fetchone():
        return
    docs = Docs(None, None, None, None)
    rows = c.execute(
        "SELECT rowid AS rid,* FROM docs WHERE archived=0 "
        "AND (path GLOB '_librarian/*' OR path='FAQ.md') "
        "AND (updated_by_id='bot:librarian' OR (updated_by_id='keeper' AND (created_by_id='bot:librarian' OR id IN "
        "(SELECT doc_id FROM doc_versions WHERE actor='bot:librarian' "
        "OR note='Updated generated Tico wording'))))"
    ).fetchall()
    for row in rows:
        text = H.librarian_text(row["body"])
        if text == row["body"]:
            continue
        c.execute(
            "UPDATE docs SET body=?,version=version+1,updated_by_id='keeper',updated_at=? WHERE id=?",
            (text, H.now(), row["id"]),
        )
        fresh = docs.get_row(c, row["id"])
        docs.snapshot(c, fresh, H.TICO_ACTOR, "Updated generated Tico wording")
        index(c, row["rid"], row["title"], row["path"], text)
        H.event(c, H.TICO_ACTOR, "docs.updated", row["id"], {"path": row["path"], "version": fresh["version"]})
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (marker, encode({"at": H.now()})))


def redo_generated_wording(c):
    """Redo the 0.2.35 wording repair from the text before it: that repair also changed every "company" and
    "machine", so a washing machine became a washing Computer."""
    marker = "librarian_wording36"
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (marker,)).fetchone():
        return
    docs = Docs(None, None, None, None)
    rows = c.execute(
        "SELECT d.rowid AS rid,d.*,p.body AS before FROM docs d "
        "JOIN doc_versions v ON v.doc_id=d.id AND v.version=d.version AND v.note='Updated generated Tico wording' "
        "JOIN doc_versions p ON p.doc_id=d.id AND p.version=d.version-1 WHERE d.archived=0"
    ).fetchall()
    for row in rows:
        text = H.librarian_text(row["before"])
        if text == row["body"]:
            continue
        c.execute(
            "UPDATE docs SET body=?,version=version+1,updated_by_id='keeper',updated_at=? WHERE id=?",
            (text, H.now(), row["id"]),
        )
        fresh = docs.get_row(c, row["id"])
        docs.snapshot(c, fresh, H.TICO_ACTOR, "Redid generated Tico wording")
        index(c, row["rid"], row["title"], row["path"], text)
        H.event(c, H.TICO_ACTOR, "docs.updated", row["id"], {"path": row["path"], "version": fresh["version"]})
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (marker, encode({"at": H.now()})))


def refresh_generated_docs(c):
    """Repair older Librarian caches once, then queue source reconciliation on its next run."""
    redo_generated_wording(c)
    refresh_generated_wording(c)
    marker = "librarian_fix33"
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (marker,)).fetchone():
        return
    titles = {
        "_librarian/missing.md": {"Missing and outdated company information": "Docs gaps"},
        "_librarian/faq-log.md": {"Questions and answers": "Question log"},
        "_librarian/glossary.md": {"Company glossary": "Team glossary", "Glossary": "Team glossary"},
        "_librarian/index.md": {"Document index": "Docs index"},
    }
    docs = Docs(None, None, None, None)
    for row in c.execute(
        "SELECT rowid AS rid,* FROM docs WHERE archived=0 AND (path GLOB '_librarian/*' OR path='FAQ.md')"
    ).fetchall():
        if row["id"] == constitution_id(c):
            continue  # the constitution is people's, wherever a person moved it
        title = titles.get(row["path"], {}).get(row["title"], row["title"])
        text = H.librarian_text(row["body"]) if row["updated_by_id"] == "bot:librarian" else row["body"]
        if (title, text) == (row["title"], row["body"]):
            continue
        c.execute(
            "UPDATE docs SET title=?,body=?,version=version+1,updated_by_id='keeper',updated_at=? WHERE id=?",
            (title, text, H.now(), row["id"]),
        )
        fresh = docs.get_row(c, row["id"])
        docs.snapshot(c, fresh, H.TICO_ACTOR, "Updated generated Tico wording")
        index(c, row["rid"], title, row["path"], text)
        H.event(c, H.TICO_ACTOR, "docs.updated", row["id"], {"path": row["path"], "version": fresh["version"]})
    for source in c.execute("SELECT * FROM docs WHERE archived=1").fetchall():
        docs.remove_index_source(c, source, H.TICO_ACTOR)
    bot = H.bot(c, "librarian")
    if bot and bot["state"] in ("active", "planned"):
        pending = c.execute(
            "SELECT 1 FROM tasks WHERE requester_id=? AND owner_id='bot:librarian' "
            "AND title='Refresh the map' AND status='open'",
            (H.TICO_ACTOR,),
        ).fetchone()
        if not pending:
            H.task_create(
                c,
                H.TICO_ACTOR,
                "Refresh the map",
                "Follow playbooks/refresh-the-map.md. Reconcile every cached source against the full live "
                "doc and link lists, including archived sources and recorded unreadable links. Update "
                "Sources I could not read from existing map failures even when no fetch is due. "
                "Use docs/glossary.md for generated wording and preserve source facts.",
                "bot:librarian",
                allow_planned=True,
                lint=False,
                deduplicate=False,
            )
    else:
        return  # Keep an inactive Librarian off; queue the refresh after it is enabled.
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (marker, encode({"at": H.now()})))


# ------------------------------------------------------------------ request bodies
# A doc's body is kept exactly as sent: models.Contract trims every other text field, which would drop a
# final newline or the indentation of a code block on line 1. Titles, paths and notes still trim.
Body = Annotated[str, StringConstraints(strip_whitespace=False)]


class DocCreate(M.Contract):
    path: str | None = Field(default=None, max_length=300)
    title: str = Field(min_length=1, max_length=300)
    body: Body = Field(default="", max_length=MAX_BODY)
    note: str = Field(default="", max_length=300)


class DocEdit(M.Contract):
    version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    body: Body | None = Field(default=None, max_length=MAX_BODY)
    path: str | None = Field(default=None, max_length=300)
    locked: bool | None = None
    starred: bool | None = None
    archived: bool | None = None
    note: str = Field(default="", max_length=300)
    # A bot's write without the version it read (`tico doc write` without --base-version): it may replace only its
    # own latest version, never one someone else saved (docs/docs.md).
    own_version_only: bool = False
    # Write `body` as the text under this heading only (section_text), or add it at the end of the doc or of that
    # section (`append`). Either one lands on a version newer than `version` when its target is unchanged there.
    section: str | None = Field(default=None, min_length=1, max_length=300)
    append: bool = False


class DocRestore(M.Contract):
    version: int = Field(ge=1)


class DocImport(M.Contract):
    filename: str = Field(max_length=300)
    sha256: str = Field(max_length=64)
    path: str = Field(default="", max_length=300)
    title: str = Field(default="", max_length=300)


class LinkCreate(M.Contract):
    url: str = Field(min_length=1, max_length=2000)
    title: str = Field(default="", max_length=300)
    description: str = Field(default="", max_length=300)


class LinkEdit(M.Contract):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=300)
    url: str | None = Field(default=None, min_length=1, max_length=2000)
    archived: bool | None = None


# A bot's write refused so that it never replaces a version it did not read; each is recorded (docs.write_refused).
REFUSED_WRITES = ("version_conflict", "base_version_required", "path_taken", "section_not_found", "section_ambiguous")


def bot_write(who, body, refused):
    """What a bot's text write records for the Docs measures: whether it sent the version it read, how it wrote and
    whether it was refused. Empty for a person's write or a change that sends no text."""
    if not H.is_bot(who.actor) or getattr(body, "body", None) is None:
        return {}
    # Only today's tool sends own_version_only, and sends it on every edit (False when it carries the version read). A
    # write without it (a create, or an older client sending the version current at write time) did not send a base.
    sent = "own_version_only" in getattr(body, "model_fields_set", ()) and not getattr(body, "own_version_only", True)
    mode = "append" if getattr(body, "append", False) else "section" if getattr(body, "section", None) else "whole"
    return {"base_version": sent, "mode": mode, "refused": refused}


# A Markdown `#` heading (ATX; underlined headings are not sections) and a fenced code block's opening line.
HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def headings(text):
    """Each heading outside fenced code blocks: (level, text, where its line starts, where its line ends)."""
    found, fence, at = [], None, 0
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        opens = FENCE.match(bare)
        if fence:
            if (
                opens
                and opens.group(1)[0] == fence[0]
                and len(opens.group(1)) >= len(fence)
                and not bare[opens.end() :].strip()
            ):
                fence = None
        elif opens:
            fence = opens.group(1)
        elif heading := HEADING.match(bare):
            found.append((len(heading.group(1)), (heading.group(2) or "").strip(), at, at + len(line)))
        at += len(line)
    return found


def section_span(text, name):
    """Where the text under heading `name` starts and ends (up to the next heading of the same or a higher level),
    and whether a heading follows. Refused when no heading or more than one has that text (case and spaces ignored)."""
    found = headings(text)
    want = name.strip().casefold()
    hits = [i for i, h in enumerate(found) if h[1].casefold() == want]
    if len(hits) != 1:
        listed = ", ".join(h[1] for h in found) or "none"
        raise Problem(
            "section_ambiguous" if hits else "section_not_found",
            (f'{len(hits)} headings "{name.strip()}"' if hits else f'No heading "{name.strip()}"')
            + f" in this doc. Headings: {listed}",
            422,
            extra={"headings": [h[1] for h in found]},
        )
    level, _name, _start, end = found[hits[0]]
    after = next((h[2] for h in found[hits[0] + 1 :] if h[0] <= level), None)
    return end, len(text) if after is None else after, after is not None


def written_text(text, body):
    """The doc `text` with the edit's `body` written as a section replace or an append; the rest stays byte for byte."""
    new = body.body.strip("\r\n")
    if not body.section:
        if not text.strip():
            return new + "\n"
        ending = len(text) - len(text.rstrip("\n"))
        return text + "\n" * max(0, 2 - ending) + new + "\n"
    start, end, followed = section_span(text, body.section)
    head = text[:start] if text[:start].endswith("\n") else text[:start] + "\n"
    old = text[start:end]
    middle = old.strip("\r\n")
    if middle:
        lead, trail = old[: len(old) - len(old.lstrip("\r\n"))], old[len(old.rstrip("\r\n")) :] or "\n"
    else:
        lead, trail = "\n", "\n\n" if followed else "\n"
    if body.append and middle:
        new = middle + "\n\n" + new if new else middle
    if not new:
        return head + ("\n" if followed else "") + text[end:]
    return head + lead + new + trail + text[end:]


def section_text(text, name):
    start, end, _followed = section_span(text, name)
    return text[start:end]


def link_row(c, link_id):
    row = c.execute("SELECT * FROM linked_docs WHERE id=?", (link_id,)).fetchone()
    if not row:
        raise Problem("not_found", "Linked doc not found", 404)
    return row


def add_link(c, actor, body):
    """One new linked doc (also what the Getting started card adds). A repeat address is a 409."""
    url = clean_url(body.url)
    dupe = c.execute(
        "SELECT l.* FROM linked_docs l LEFT JOIN doc_sources s ON s.source_id=l.id "
        "WHERE l.archived=0 AND (l.url=? OR s.url=?)",
        (url, url),
    ).fetchone()
    if dupe:
        raise Problem("already_linked", "That address is already linked", 409, extra={"linked": linked_view(dupe)})
    if c.execute("SELECT COUNT(*) FROM linked_docs WHERE archived=0").fetchone()[0] >= 500:
        raise Problem("limit", "At most 500 linked docs", 422)
    now, link_id = H.now(), "link-" + secrets.token_hex(6)
    c.execute(
        "INSERT INTO linked_docs(id,title,url,kind,description,added_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (link_id, body.title or default_title(url), url, detect_kind(url), body.description, actor, now, now),
    )
    H.event(c, actor, "docs.linked", link_id, {"url": url})
    from .doc_sources import sync_link

    sync_link(c, link_id)
    return linked_view(link_row(c, link_id), label_names(c, [actor]))


# ------------------------------------------------------------------ the service
def merge_ranked(groups, limit, tokens):
    # Database and Python relevance scores have different scales; positions are comparable.
    def weight(row):
        if row.get('type') == 'linked':
            return 0.005
        if row.get('type') != 'internal' or not row.get('path', '').startswith('_librarian/'):
            return 1
        title = [t for t in manual.query_words(row['title']) if t not in ('team', 'docs', 'doc')]
        named = bool(title) and all(t in tokens for t in title)
        named = named or all(t in tokens for t in manual._words(row['path']))
        return 1 if named else 0.2

    out = [
        {**row, "score": round(weight(row) * 100 / (60 + rank), 6)}
        for group in groups
        for rank, row in enumerate(group, 1)
    ]
    return sorted(out, key=lambda row: -row["score"])[:limit]


class Docs:
    def __init__(self, app, store, auth, mutate):
        self.app, self.store, self.auth, self.mutate = app, store, auth, mutate

    # -------------------------------------------------------------- who
    def reader(self, who):
        self.auth.domain(who)
        if who.role not in ("owner", "human", "bot"):
            raise Problem("forbidden", "Docs are for people and bots", 403)

    def admin(self, who):
        return who.role in ("owner", "human") and self.auth.bot_admin(who)

    def locker(self, who):
        """Who locks a doc, or changes or restores a locked one: an owner or bot administrator by their own hand. Their
        Assistant or Agent Ops acting for them unconfirmed is an agent, and a locked doc (the constitution) is people's."""
        acting = who.via in ("assistant", "botops") and not who.confirmed
        return self.admin(who) and not acting

    # -------------------------------------------------------------- views
    def doc_view(self, c, row, body=True, names=None):
        names = names if names is not None else label_names(c, [row["created_by_id"], row["updated_by_id"]])
        out = {
            "id": row["id"],
            "path": row["path"],
            "title": row["title"],
            "updated_at": row["updated_at"],
            "updated_by_id": row["updated_by_id"],
            "updated_by_name": name_of(row["updated_by_id"], names),
            "locked": bool(row["locked"]),
            "starred": bool(row["starred"]) if "starred" in row.keys() else False,
            "version": row["version"],
        }
        if body:
            out.update(
                body=row["body"],
                created_by_id=row["created_by_id"],
                created_at=row["created_at"],
                created_by_name=name_of(row["created_by_id"], names),
                archived=bool(row["archived"]),
            )
        return out

    def get_row(self, c, ref):
        row = c.execute("SELECT * FROM docs WHERE id=?", (ref,)).fetchone()
        if not row:
            raise Problem("not_found", "Doc not found", 404)
        return row

    # -------------------------------------------------------------- internal docs
    def listing(self, who, prefix, limit, cursor, archived=False):
        self.reader(who)
        marks, args = ["archived=?"], [int(archived)]
        if prefix:
            marks.append("substr(path,1,?) = ? COLLATE NOCASE")
            args += [len(prefix), prefix]
        if cursor:
            path, doc_id = after_cursor(cursor)
            marks.append("(path COLLATE NOCASE > ? OR (path COLLATE NOCASE = ? AND id > ?))")
            args += [path, path, doc_id]
        with self.store.read() as c:
            rows = c.execute(
                "SELECT id,path,title,updated_at,updated_by_id,locked,starred,version FROM docs WHERE "
                + " AND ".join(marks)
                + " ORDER BY path COLLATE NOCASE, id LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
            page = rows[:limit]
            names = label_names(c, [r["updated_by_id"] for r in page])
            more = len(rows) > limit
            return {
                "docs": [self.doc_view(c, r, body=False, names=names) for r in page],
                "next_cursor": list_cursor(page[-1]) if more and page else None,
            }

    def read(self, who, doc_id):
        self.reader(who)
        with self.store.read() as c:
            return {"doc": self.doc_view(c, self.get_row(c, doc_id))}

    def free_path(self, c, want, own=None, unique=False):
        """`want` itself, or (for a path nobody chose) the next free `name-2.md`."""
        stem, dot, ext = want.rpartition(".")
        path, n = want, 2
        while True:
            taken = c.execute("SELECT id FROM docs WHERE archived=0 AND path=? COLLATE NOCASE", (path,)).fetchone()
            if not taken or taken["id"] == own:
                return path
            if not unique:
                raise Problem(
                    "path_taken", "Another doc already has the path " + path, 409, extra={"doc_id": taken["id"]}
                )
            path, n = f"{stem}-{n}.{ext}", n + 1

    def snapshot(self, c, row, actor, note):
        c.execute(
            "INSERT INTO doc_versions(doc_id,version,title,path,body,actor,created_at,note) VALUES(?,?,?,?,?,?,?,?)",
            (row["id"], row["version"], row["title"], row["path"], row["body"], actor, row["updated_at"], note),
        )

    def insert(self, c, actor, title, body, path=None, note="", event="docs.created", detail=None):
        """One new doc at version 1: the row, its first version, its index entry and the audit event."""
        path = (
            self.free_path(c, clean_path(path))
            if path
            else self.free_path(c, slugify(str(title).casefold(), limit=80, fallback="untitled") + ".md", unique=True)
        )
        reserved(c, path, None, actor)
        if actor == "bot:librarian":
            body = H.librarian_text(body)
        now, doc_id = H.now(), "doc-" + secrets.token_hex(6)
        c.execute(
            "INSERT INTO docs(id,path,title,body,version,created_by_id,created_at,updated_by_id,updated_at) "
            "VALUES(?,?,?,?,1,?,?,?,?)",
            (doc_id, path, title, body, actor, now, actor, now),
        )
        row = self.get_row(c, doc_id)
        self.snapshot(c, row, actor, note or "Created")
        index(c, c.execute("SELECT rowid FROM docs WHERE id=?", (doc_id,)).fetchone()[0], title, path, body)
        H.event(c, actor, event, doc_id, {"path": path, "title": title, **(detail or {})})
        return row

    def create(self, request, body, imported=None):
        who = request.state.identity
        self.reader(who)

        def work(c):
            row = self.insert(
                c,
                who.actor,
                body.title,
                body.body,
                body.path,
                note=body.note or ("Imported from " + imported if imported else ""),
                event="docs.imported" if imported else "docs.created",
                detail={"file": imported} if imported else None,
            )
            return {"doc": self.doc_view(c, row)}

        return work

    def edit(self, request, doc_id, body):
        who = request.state.identity
        self.reader(who)

        def work(c):
            row = self.get_row(c, doc_id)
            managed(c, row["id"])
            locking = body.locked is not None and bool(body.locked) != bool(row["locked"])
            if locking and not self.locker(who):
                raise Problem("forbidden", "Only an owner or bot administrator can lock or unlock a doc", 403)
            if (row["locked"] or row["id"] == constitution_id(c)) and not self.locker(who):
                # the constitution is people's even if someone unlocked it: by its recorded id, not only its lock
                raise Problem("locked", "This doc is locked: only an owner or bot administrator can change it", 403)
            mine_only = body.own_version_only and row["updated_by_id"] != who.actor
            partial = body.body is not None and (body.section is not None or body.append)
            version = body.version
            # Only a body-only write to a live doc, read at an older version, may land on the newer one: a rename,
            # move, archive or lock sent with it would overwrite what the newer version set without anyone reading it.
            body_only = (
                body.title is None
                and body.path is None
                and body.archived is None
                and body.locked is None
                and body.starred is None
            )
            if (
                partial
                and body_only
                and not row["archived"]
                and not mine_only
                and version < row["version"]
                and self.target_unchanged(c, row, body)
            ):
                version = row["version"]  # its target is the same in the newer version: it lands there (docs/docs.md)
            if version != row["version"] or mine_only:
                names = label_names(c, [row["updated_by_id"]])
                raise Problem(
                    "base_version_required" if version == row["version"] else "version_conflict",
                    "Someone else saved the latest version of this doc. Read it and send the version you read."
                    if version == row["version"]
                    else "Someone changed this doc after you opened it. Reload to see their "
                    "version, then apply your change to it.",
                    409,
                    extra={
                        "version": row["version"],
                        "updated_at": row["updated_at"],
                        "updated_by_id": row["updated_by_id"],
                        "updated_by_name": name_of(row["updated_by_id"], names),
                    },
                )
            title = body.title if body.title is not None else row["title"]
            text = body.body if body.body is not None else row["body"]
            if partial:
                text = written_text(row["body"], body)
            if who.actor == "bot:librarian" and body.body is not None:
                text = H.librarian_text(text)
            archived = int(body.archived) if body.archived is not None else row["archived"]
            path = clean_path(body.path) if body.path is not None else row["path"]
            if not archived:  # a doc that stays or becomes active at the reserved path is checked, moved or not
                reserved(c, path, row["id"], who.actor)
            if not archived and (path.casefold() != row["path"].casefold() or row["archived"]):
                path = self.free_path(c, path, own=row["id"])
            changed = (title, text, path, archived) != (row["title"], row["body"], row["path"], row["archived"])
            now = H.now()
            starring = body.starred is not None and bool(body.starred) != bool(row["starred"])
            if locking:
                c.execute("UPDATE docs SET locked=? WHERE id=?", (int(body.locked), row["id"]))
                H.event(
                    c, who.actor, "docs.locked" if body.locked else "docs.unlocked", row["id"], {"path": row["path"]}
                )
            if starring:
                c.execute("UPDATE docs SET starred=? WHERE id=?", (int(body.starred), row["id"]))
                H.event(
                    c,
                    who.actor,
                    "docs.starred" if body.starred else "docs.unstarred",
                    row["id"],
                    {"path": row["path"]},
                )
            if changed:
                c.execute(
                    "UPDATE docs SET title=?,body=?,path=?,archived=?,version=version+1,updated_by_id=?,updated_at=? WHERE id=?",
                    (title, text, path, archived, who.actor, now, row["id"]),
                )
                fresh = self.get_row(c, row["id"])
                note = body.note or (
                    "Archived"
                    if archived and not row["archived"]
                    else "Unarchived"
                    if row["archived"] and not archived
                    else ""
                )
                self.snapshot(c, fresh, who.actor, note)
                rowid = c.execute("SELECT rowid FROM docs WHERE id=?", (row["id"],)).fetchone()[0]
                unindex(c, rowid) if archived else index(c, rowid, title, path, text)
                H.event(
                    c,
                    who.actor,
                    "docs.archived" if archived and not row["archived"] else "docs.updated",
                    row["id"],
                    {"path": path, "version": fresh["version"], **bot_write(who, body, refused=False)},
                )
                if archived and not row["archived"]:
                    self.remove_index_source(c, row, who.actor)
            return {"doc": self.doc_view(c, self.get_row(c, row["id"]))}

        return work

    def target_unchanged(self, c, row, body):
        """A section or append write sent on an older version: whether what it writes to is the same now. An append
        always is, to the doc or to a section (a missing heading is still refused when it applies); a section is when its text is the same in the version read and the latest."""
        if body.append or body.section is None:
            return True
        now = section_text(row["body"], body.section)  # a missing or repeated heading is refused with its own error
        then = c.execute(
            "SELECT body FROM doc_versions WHERE doc_id=? AND version=?", (row["id"], body.version)
        ).fetchone()
        try:
            return then is not None and section_text(then["body"], body.section) == now
        except Problem:
            return False

    def remove_index_source(self, c, source, actor):
        """An archived source leaves the cached index in the same transaction."""
        row = c.execute("SELECT rowid AS rid,* FROM docs WHERE path='_librarian/index.md' AND archived=0").fetchone()
        if not row or row["id"] in (source["id"], constitution_id(c)):
            return  # the constitution is people's, wherever a person moved it
        reused = c.execute(
            "SELECT 1 FROM docs WHERE path=? COLLATE NOCASE AND archived=0 AND id!=?", (source["path"], source["id"])
        ).fetchone()
        patterns = [r"\]\(doc:" + re.escape(source["id"]) + r"\)"]
        if not reused:
            patterns.append(r"(?<![\w/.-])" + re.escape(source["path"]) + r"(?![\w/.-])")
        refs = re.compile("|".join(patterns))
        text = "".join(line for line in row["body"].splitlines(keepends=True) if not refs.search(line))
        if text == row["body"]:
            return
        c.execute(
            "UPDATE docs SET body=?,version=version+1,updated_by_id=?,updated_at=? WHERE id=?",
            (text, actor, H.now(), row["id"]),
        )
        fresh = self.get_row(c, row["id"])
        self.snapshot(c, fresh, actor, "Removed archived source " + source["path"])
        index(c, row["rid"], fresh["title"], fresh["path"], text)
        H.event(c, actor, "docs.updated", row["id"], {"path": row["path"], "version": fresh["version"]})

    def versions(self, who, doc_id):
        self.reader(who)
        with self.store.read() as c:
            row = self.get_row(c, doc_id)
            found = c.execute(
                "SELECT version,title,path,actor,created_at,note,length(body) AS size FROM doc_versions "
                "WHERE doc_id=? ORDER BY version DESC",
                (doc_id,),
            ).fetchall()
            names = label_names(c, [v["actor"] for v in found])
            return {
                "doc": doc_id,
                "versions": [
                    {
                        "version": v["version"],
                        "current": v["version"] == row["version"],
                        "title": v["title"],
                        "path": v["path"],
                        "actor": v["actor"],
                        "actor_name": name_of(v["actor"], names),
                        "created_at": v["created_at"],
                        "note": v["note"],
                        "size": v["size"],
                    }
                    for v in found
                ],
            }

    def version(self, who, doc_id, number):
        self.reader(who)
        with self.store.read() as c:
            self.get_row(c, doc_id)
            v = c.execute("SELECT * FROM doc_versions WHERE doc_id=? AND version=?", (doc_id, number)).fetchone()
            if not v:
                raise Problem("not_found", "Version not found", 404)
            names = label_names(c, [v["actor"]])
            return {
                "version": {
                    "version": v["version"],
                    "title": v["title"],
                    "path": v["path"],
                    "body": v["body"],
                    "actor": v["actor"],
                    "actor_name": name_of(v["actor"], names),
                    "created_at": v["created_at"],
                    "note": v["note"],
                }
            }

    def restore(self, request, doc_id, body):
        who = request.state.identity
        self.reader(who)

        def work(c):
            row = self.get_row(c, doc_id)
            managed(c, row["id"])
            if (row["locked"] or row["id"] == constitution_id(c)) and not self.locker(who):
                raise Problem("locked", "This doc is locked: only an owner or bot administrator can change it", 403)
            old = c.execute(
                "SELECT * FROM doc_versions WHERE doc_id=? AND version=?", (doc_id, body.version)
            ).fetchone()
            if not old:
                raise Problem("not_found", "Version not found", 404)
            path = old["path"]
            if c.execute(
                "SELECT 1 FROM docs WHERE archived=0 AND id!=? AND path=? COLLATE NOCASE", (doc_id, path)
            ).fetchone():
                path = row["path"]
            if row["archived"]:  # restoring an archived doc: its path may have been taken since
                path = self.free_path(c, path, own=doc_id, unique=True)
            reserved(c, path, doc_id, who.actor)  # a restore leaves it active where it lands
            if (old["title"], old["body"], path, 0) == (row["title"], row["body"], row["path"], row["archived"]):
                return {"doc": self.doc_view(c, row)}
            c.execute(
                "UPDATE docs SET title=?,body=?,path=?,archived=0,version=version+1,updated_by_id=?,updated_at=? WHERE id=?",
                (old["title"], old["body"], path, who.actor, H.now(), doc_id),
            )
            fresh = self.get_row(c, doc_id)
            self.snapshot(c, fresh, who.actor, f"Restored version {body.version}")
            index(
                c,
                c.execute("SELECT rowid FROM docs WHERE id=?", (doc_id,)).fetchone()[0],
                fresh["title"],
                path,
                fresh["body"],
            )
            H.event(c, who.actor, "docs.restored", doc_id, {"from": body.version, "version": fresh["version"]})
            return {"doc": self.doc_view(c, fresh)}

        return work

    # -------------------------------------------------------------- linked docs
    def links(self, who):
        self.reader(who)
        with self.store.read() as c:
            rows = c.execute("SELECT * FROM linked_docs WHERE archived=0 ORDER BY created_at, id").fetchall()
            names = label_names(c, [r["added_by"] for r in rows])
            return {"linked": [linked_view(r, names) for r in rows]}

    def link_add(self, request, body):
        who = request.state.identity
        self.reader(who)
        return lambda c: {"linked": add_link(c, who.actor, body)}

    def link_edit(self, request, link_id, body):
        who = request.state.identity
        self.reader(who)

        def work(c):
            row = link_row(c, link_id)
            if row["added_by"] != who.actor and not self.admin(who):
                raise Problem(
                    "forbidden", "Only who added a linked doc, an owner or a bot administrator can change it", 403
                )
            url = clean_url(body.url) if body.url is not None else row["url"]
            if (
                url != row["url"]
                and c.execute(
                    "SELECT 1 FROM linked_docs l LEFT JOIN doc_sources s ON s.source_id=l.id "
                    "WHERE l.archived=0 AND (l.url=? OR s.url=?) AND l.id!=?",
                    (url, url, link_id),
                ).fetchone()
            ):
                raise Problem("already_linked", "That address is already linked", 409)
            title = body.title if body.title is not None else row["title"]
            description = body.description if body.description is not None else row["description"]
            archived = int(body.archived) if body.archived is not None else row["archived"]
            c.execute(
                "UPDATE linked_docs SET title=?,description=?,url=?,kind=?,archived=?,updated_at=? WHERE id=?",
                (title, description, url, detect_kind(url), archived, H.now(), link_id),
            )
            H.event(
                c,
                who.actor,
                "docs.link_removed" if archived and not row["archived"] else "docs.link_updated",
                link_id,
                {"url": url},
            )
            from .doc_sources import sync_link

            sync_link(c, link_id)
            names = label_names(c, [row["added_by"]])
            return {"linked": linked_view(link_row(c, link_id), names)}

        return work

    # -------------------------------------------------------------- search
    def search(self, who, q, limit, source_id="", starred=False, only=""):
        self.reader(who)
        with self.store.read_transaction() as c:  # one snapshot: internal, external and linked results
            return {"results": self.find(c, q, limit, source_id, starred=starred, only=only)}

    def find(self, c, q, limit=20, source_id="", skip=frozenset(), starred=False, only=""):
        """Internal and external sections, followed by linked metadata, each with its `type`. `skip` names internal
        docs left out before ranking (a caller that lists them another way). `only` keeps one side before the limit:
        `internal` (the team's docs; `starred` narrows them to starred ones) or `external` (outside and linked docs)."""
        tokens = manual.query_words(q)
        if not tokens:
            raise Problem("query", "Search needs at least one word", 422)
        if starred and (source_id or only == "external"):
            raise Problem("validation", "Only the team's own docs carry a star", 422)
        if starred or only == "internal":
            return self.find_internal(c, tokens, limit, skip, starred=starred)
        external = self.app.state.doc_sources.find(c, tokens, limit, source_id) if self.app else []
        if source_id:
            return external
        internal = [] if only == "external" else self.find_internal(c, tokens, limit, skip)
        linked = self.find_linked(c, tokens)
        if external:
            contents = merge_ranked([internal, external], limit, tokens)
            metadata = [
                {**row, 'score': 0.5 / (60 + i)} for i, row in enumerate(sorted(linked, key=lambda r: -r['score']), 1)
            ]
            return (contents + metadata)[:limit]
        results = internal + linked
        results.sort(key=lambda r: (-r["score"], r["type"] != "internal", r["title"].casefold()))
        return results[:limit]

    def find_internal(self, c, tokens, limit, skip=frozenset(), starred=False):
        out = []
        weights = manual.query_weights(tokens)
        # All candidate titles use one glossary snapshot, rather than restatting every manual file per row.
        glossary = manual.pages().get('glossary', {}).get('body', '')
        sql, params = (
            "SELECT id,path,title,body,search_parse FROM docs WHERE archived=0 AND search_parse IS NOT NULL"
            + (" AND starred=1" if starred else ""),
            (),
        )
        if has_fts(c):
            expression = " OR ".join('"' + manual._stem(token) + '"*' for token in tokens)
            sql += " AND rowid IN (SELECT rowid FROM docs_fts WHERE docs_fts MATCH ?)"
            params = (expression,)
        for row in c.execute(sql, params):
            if row["id"] in skip:
                continue
            page = {**json.loads(row["search_parse"]), "body": row["body"], "folded": row["body"].casefold()}
            best = manual.best_section(page, tokens, weights)
            if not best:
                continue
            score, section = best
            title_tokens = [t for t in manual.query_words(row["title"], glossary) if t not in ("team", "docs", "doc")]
            named = bool(title_tokens) and all(t in tokens for t in title_tokens)
            named = named or all(t in tokens for t in manual._words(row["path"]))
            if named:
                score += 100 * sum(weights[t] for t in tokens if manual._has(page["title_words"], t))
            elif row["path"].startswith("_librarian/"):
                score *= 0.2
            out.append(
                {
                    "type": "internal",
                    "id": row["id"],
                    "path": row["path"],
                    "title": row["title"],
                    "section": section["heading"],
                    "anchor": section["anchor"],
                    "excerpt": row["body"][section["start"] : section["end"]],  # made an excerpt once kept, below
                    "score": round(score, 3),
                }
            )
        out = sorted(out, key=lambda r: -r["score"])[:limit]
        return [{**r, "excerpt": manual._excerpt(" ".join(r["excerpt"].split()), tokens)} for r in out]

    @staticmethod
    def expressions(tokens):
        """Every word with the last one a prefix, then (when that finds nothing) any of the
        meaningful words, so a question in a sentence still reaches the docs that answer it."""
        quoted = ['"' + t + '"' for t in tokens]
        yield " AND ".join(quoted[:-1] + [quoted[-1] + "*"])
        wanted = [t for t in tokens if t not in STOP] or tokens
        if len(wanted) > 1:
            yield " OR ".join('"' + t + '"' for t in wanted)

    def find_linked(self, c, tokens):
        out = []
        weights = manual.query_weights(tokens)
        for r in c.execute("SELECT * FROM linked_docs WHERE archived=0"):
            fields = [set(manual._words(r[key])) for key in ("title", "description", "url")]
            hits = [(t, [manual._hits(field, t) for field in fields]) for t in tokens]
            score = sum(weights[t] * (2.0 * h[0] + h[1] + 0.5 * h[2]) for t, h in hits)
            if not score:
                continue
            out.append(
                {
                    "type": "linked",
                    "id": r["id"],
                    "title": r["title"],
                    "url": r["url"],
                    "kind": r["kind"],
                    "description": r["description"],
                    "score": score,
                }
            )
        return out

    # -------------------------------------------------------------- import
    @staticmethod
    def upload(content_type, raw):
        """(filename, bytes, fields) from a multipart body with one `file` part."""
        if not content_type.lower().startswith("multipart/form-data"):
            raise Problem("validation", "Send the file as multipart/form-data in a `file` field", 422)
        message = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + raw)
        if not message.is_multipart() or message.defects:
            raise Problem("validation", "That upload is malformed", 422)
        fields, upload = {}, None
        for index_, part in enumerate(message.iter_parts()):
            if index_ >= 10 or part.is_multipart():
                raise Problem("validation", "That upload is malformed", 422)
            name = part.get_param("name", header="content-disposition")
            data = part.get_payload(decode=True) or b""
            if part.get_filename() is not None:
                if name != "file" or upload:
                    raise Problem("validation", "Send exactly one file, in a `file` field", 422)
                upload = (part.get_filename(), data)
            elif name:
                fields[name] = data.decode("utf-8", "replace")
        if not upload:
            raise Problem("validation", "Send a file in a `file` field", 422)
        return upload[0], upload[1], fields

    def convert(self, filename, data, fields, cancel=None):
        """The DocImport body and the Markdown the file becomes, before any write. The conversion runs in a worker
        with its time and memory budgets; a cancelled one raises docs_import_run.Cancelled and writes nothing."""
        try:
            text, guess = docs_import_run.to_markdown(filename, data, max_chars=MAX_BODY, cancel=cancel)
        except docs_import_run.Busy as exc:
            raise Problem("imports_busy", str(exc), 503, retryable=True) from exc
        except docs_import_run.Cancelled as exc:
            raise Problem("import_cancelled", "The import was cancelled before it was saved.", 409) from exc
        except ValueError as exc:
            raise Problem("import_failed", str(exc), 422) from exc
        stem = re.sub(r"\.[A-Za-z0-9]+$", "", filename.replace("\\", "/").rsplit("/", 1)[-1]).strip()
        heading = re.match(r"#\s+(.+)", text)
        title = (
            (fields.get("title") or "").strip()
            or (heading.group(1).strip() if heading else "")
            or guess
            or stem
            or "Imported doc"
        )
        return (
            DocImport(
                filename=filename[:300],
                sha256=hashlib.sha256(data).hexdigest(),
                path=(fields.get("path") or "").strip(),
                title=title[:300],
            ),
            text,
        )


@dataclass(frozen=True)
class Services:
    """The app's Docs, made where the old install stood (also app.state.docs)."""

    docs: Docs


def wire(app: FastAPI, store: Store, auth: Auth, mutate: Callable[..., Any]) -> None:
    """The app's Docs, then the linked-doc sources' routes, which come before the docs' own (create_app includes
    `router` next)."""
    docs = Docs(app, store, auth, mutate)
    app.state.docs = docs
    app.state.docs_services = Services(docs=docs)
    from . import doc_sources

    doc_sources.wire(app, docs)
    api_routing.include(app, doc_sources.router)


def _services(request: Request) -> Services:
    services: Services = request.app.state.docs_services
    return services


router = api_routing.router()


def _create_body(item, text):
    return DocCreate(path=item.path or None, title=item.title, body=text)


def _read_only(doc_id):
    if str(doc_id).startswith("manual:"):
        raise Problem("read_only", "The Tico manual is read-only; it ships with each release", 405)


@router.get(
    "/api/v2/docs",
    **api_v2(
        "Docs",
        "listInternalDocs",
        "Internal docs by path, without their text; path_prefix narrows to a folder, limit and cursor page",
        "InternalDocList",
    ),
)
def list_docs(
    request: Request,
    path_prefix: str = Query(default="", max_length=300),
    limit: int = Query(default=200, ge=1, le=LIST_MAX),
    cursor: str = Query(default="", max_length=CURSOR_MAX),
    archived: bool = False,
):
    docs = _services(request).docs
    return docs.listing(request.state.identity, path_prefix.strip().lstrip("/"), limit, cursor, archived)


def _refusals_recorded(request: Request, body, target, write):
    """`write`, with a bot's refusal recorded after its transaction rolled back (bot_write)."""
    store = of(request).store
    try:
        return write()
    except Problem as exc:
        who = request.state.identity
        detail = bot_write(who, body, refused=True)
        if detail and exc.code in REFUSED_WRITES:
            path = getattr(body, "path", None) or ""
            with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
                H.event(c, who.actor, "docs.write_refused", target, {"code": exc.code, "path": path, **detail})
        raise


@router.post(
    "/api/v2/docs",
    **api_v2(
        "Docs",
        "createInternalDoc",
        "Write a new internal doc (Markdown). The path defaults to a slug of the title; a chosen path that is taken is a 409",
        "InternalDocResult",
    ),
)
def create_doc(request: Request, body: DocCreate, deps: Injected):
    mutate = deps.mutate
    docs = _services(request).docs
    return _refusals_recorded(
        request, body, (body.path or "").strip(), lambda: mutate(request, body, docs.create(request, body))
    )


@router.get(
    "/api/v2/docs/search",
    **api_v2(
        "Docs",
        "searchInternalAndLinkedDocs",
        "Search team and manual sections by relevance, with excerpts, and linked docs by title, note and address; each result has a type",
        "DocsSearchResults",
    ),
)
def search_docs(
    request: Request,
    q: str = Query(min_length=1, max_length=4000),
    limit: int = Query(default=20, ge=1, le=50),
    collection: str = Query(default="company", pattern="^(team|company|manual|all)$"),
    source_id: str = Query(default="", max_length=100),
    starred: bool = False,
    only: str = Query(default="", pattern="^(internal|external)?$"),
):
    """`team` (`company` is the legacy default alias) is the team's docs; `manual` is the read-only Tico manual (backend/manual.py);
    `all` ranks team and manual sections together, each labelled with its collection. `only` keeps the team's own docs
    (`internal`) or the outside and linked ones (`external`), and `starred` the team's starred docs, before the limit."""
    docs = _services(request).docs
    who = request.state.identity
    docs.reader(who)
    if source_id or starred or only:
        return docs.search(who, q, limit, source_id, starred=starred, only=only)
    if collection == "manual":
        return {"results": manual.search(q, limit)}
    found = docs.search(who, q, limit, source_id)["results"]
    if collection == "all":
        team = [{**r, "collection": "company"} for r in found]
        if any(r["type"] == "external" for r in found):
            return {"results": merge_ranked([team, manual.search(q, limit)], limit, manual.query_words(q))}
        found = team + manual.search(q, limit)
        found.sort(key=lambda row: (-row["score"], row["type"] == "linked", row["title"].casefold()))
        found = found[:limit]
    return {"results": found}


@router.get("/api/v2/docs/manual")
def manual_list(request: Request):
    docs = _services(request).docs
    docs.reader(request.state.identity)
    return {"pages": manual.listing()}


@router.get("/api/v2/docs/manual/{name}")
def manual_page(request: Request, name: str):
    docs = _services(request).docs
    docs.reader(request.state.identity)
    page = manual.read(name)
    if not page:
        raise Problem("not_found", "No such page in the Tico manual", 404)
    return {"doc": page}


_UPLOAD_DOC = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {
                            "type": "string",
                            "format": "binary",
                            "description": ".md .markdown .txt .html .htm .docx or .pdf, at most 20 MB",
                        },
                        "title": {
                            "type": "string",
                            "description": "Defaults to the first # heading, else the file name",
                        },
                        "path": {"type": "string", "description": "Defaults to a slug of the title"},
                    },
                }
            }
        },
    }
}


@router.post(
    "/api/v2/docs/import",
    **api_v2(
        "Docs",
        "importInternalDoc",
        "A file (.md .markdown .txt .html .htm .docx .pdf, up to 20 MB) converted to Markdown and saved as a new internal doc",
        "InternalDocResult",
        openapi_extra=_UPLOAD_DOC,
    ),
)
@api_routing.guarded(body_limit=api_routing.IMPORT)
async def import_doc(request: Request, deps: Injected):
    """A file (.md .markdown .txt .html .htm .docx .pdf, up to 20 MB) becomes an internal doc."""
    mutate = deps.mutate
    docs = _services(request).docs
    who = request.state.identity
    docs.reader(who)
    # Parsing up to 20 MB and the write both block: off the event loop, like the conversion.
    filename, data, fields = await asyncio.to_thread(
        docs.upload, request.headers.get("content-type", ""), await request.body()
    )
    # A person who drops the request stops the conversion at its next check; nothing is written for it.
    cancel = threading.Event()

    async def stop_when_dropped():
        # Starlette has no event for a dropped request, so it is asked twice a second.
        while not await request.is_disconnected():  # noqa: ASYNC110
            await asyncio.sleep(0.5)
        cancel.set()

    watcher = asyncio.create_task(stop_when_dropped())
    try:
        item, text = await asyncio.to_thread(docs.convert, filename, data, fields, cancel)
    except asyncio.CancelledError:
        cancel.set()
        raise
    finally:
        watcher.cancel()
    return await asyncio.to_thread(
        lambda: mutate(request, item, docs.create(request, _create_body(item, text), imported=item.filename))
    )


@router.get(
    "/api/v2/docs/{doc_id}",
    **api_v2("Docs", "getInternalDoc", "One internal doc with its text and version", "InternalDocResult"),
)
def get_doc(request: Request, doc_id: str):
    docs = _services(request).docs
    return docs.read(request.state.identity, doc_id)


@router.patch(
    "/api/v2/docs/{doc_id}",
    **api_v2(
        "Docs",
        "updateInternalDoc",
        "Change a doc's title, text or path, archive it, or lock it (owner and bot administrators). `version` must be the current one or the answer is 409 version_conflict; a locked doc answers 403 locked to everyone else",
        "InternalDocResult",
    ),
)
def edit_doc(request: Request, doc_id: str, body: DocEdit, deps: Injected):
    mutate = deps.mutate
    docs = _services(request).docs
    _read_only(doc_id)
    # A retry of an edit sent before `starred` existed hashed the body without it.
    legacy = body.model_dump(exclude={"starred"}) if body.starred is None else None
    return _refusals_recorded(
        request,
        body,
        doc_id,
        lambda: mutate(request, body, docs.edit(request, doc_id, body), retry_body=lambda _c, _result: legacy),
    )


@router.get(
    "/api/v2/docs/{doc_id}/versions",
    **api_v2(
        "Docs",
        "listInternalDocVersions",
        "A doc's versions, newest first, without their text",
        "InternalDocVersions",
    ),
)
def doc_versions(request: Request, doc_id: str):
    docs = _services(request).docs
    return docs.versions(request.state.identity, doc_id)


@router.get(
    "/api/v2/docs/{doc_id}/versions/{number}",
    **api_v2("Docs", "getInternalDocVersion", "One version with its text", "InternalDocVersionResult"),
)
def doc_version(request: Request, doc_id: str, number: int):
    docs = _services(request).docs
    return docs.version(request.state.identity, doc_id, number)


@router.post(
    "/api/v2/docs/{doc_id}/restore",
    **api_v2(
        "Docs",
        "restoreInternalDoc",
        "Save an earlier version as a new version (the history is never rewritten)",
        "InternalDocResult",
    ),
)
def restore_doc(request: Request, doc_id: str, body: DocRestore, deps: Injected):
    mutate = deps.mutate
    docs = _services(request).docs
    _read_only(doc_id)
    return mutate(request, body, docs.restore(request, doc_id, body))


@router.get(
    "/api/v2/linked-docs",
    **api_v2(
        "Docs",
        "listLinkedDocs",
        "External link identities and metadata; public GitHub content is indexed separately",
        "LinkedDocList",
    ),
)
def list_links(request: Request):
    docs = _services(request).docs
    return docs.links(request.state.identity)


@router.post(
    "/api/v2/linked-docs",
    **api_v2(
        "Docs",
        "addLinkedDoc",
        "Link a doc by its address; the kind is detected and the title defaults to the host and path. Anyone may add one",
        "LinkedDocResult",
    ),
)
def add_linked(request: Request, body: LinkCreate, deps: Injected):
    mutate = deps.mutate
    docs = _services(request).docs
    return mutate(request, body, docs.link_add(request, body))


@router.patch(
    "/api/v2/linked-docs/{link_id}",
    **api_v2(
        "Docs",
        "updateLinkedDoc",
        "Change or remove (archived) a linked doc: whoever added it, owners and bot administrators",
        "LinkedDocResult",
    ),
)
def edit_link(request: Request, link_id: str, body: LinkEdit, deps: Injected):
    mutate = deps.mutate
    docs = _services(request).docs
    return mutate(request, body, docs.link_edit(request, link_id, body))
