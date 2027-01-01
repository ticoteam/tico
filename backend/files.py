"""Files: what a bot creates, revises or delivers, listed on its page (docs/files.md).

A file is one row per (bot, scope, canonical identity). Edits add a version (bytes are immutable,
in the private blob store) and an entry in an append-only activity log; the row's last activity
orders the list. A file inherits the visibility of the place it came from: its task, its
conversation, or, once an owner promotes it, everyone who can see the bot. Every read below asks
that question, so a private chat never leaks a name, a count, a version or a byte.
"""

import asyncio
import base64
import binascii
import functools
import hashlib
import json
import logging
import html
import re
import secrets
import sqlite3
import tempfile
from collections import defaultdict, namedtuple
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import quote, unquote, urlsplit

from fastapi import FastAPI, Query, Request
from pydantic import Field

from . import api_routing
from . import models as M
from .auth import Identity
from .blobs import register
from .visuals import kit_for
from .store import H, Problem, encode, repo_url
from . import bot_home_merge
from . import file_details
from . import file_library
from . import read_cache
from . import row_clock
from . import task_privacy as privacy
from . import task_wakes
from .api_contract import api_v2, error
from .deps import Injected
from clients import bot_files as BF

if TYPE_CHECKING:
    from .auth import Auth
    from .blobs import Blobs
    from .store import Store

LOG = logging.getLogger("tico.files")
# Why Files.serve answered 404, one word each (logged, never sent: every refusal answers the same).
REFUSALS = ("no_row", "audience", "blob_fence", "scan", "file_fence", "rules_read", "no_version")


def refuse_serve(c, who, fid, number, category, version=None, message="File not found"):
    """Log which check refused a version read, then raise the caller's unchanged 404. A fence refusal also names the
    version's run and whether it is still running and readable to the caller: a run's tasks and inputs move while it
    is live, the likeliest reason a just-published page reads as missing. No page text, names or tokens are logged."""
    fields = {"category": category, "file": fid, "version": number, "actor": who.actor, "role": who.role}
    aid = version["attempt_id"] if version is not None and category in ("blob_fence", "file_fence") else None
    if aid:
        state = c.execute("SELECT state,finished_at FROM attempts WHERE id=?", (aid,)).fetchone()
        fields.update(
            attempt=aid,
            attempt_state=state["state"] if state else None,
            attempt_running=bool(state and state["state"] in ("leased", "running") and not state["finished_at"]),
            attempt_readable=privacy.attempt_readable(c, privacy.actor(who), aid),
        )
    LOG.warning("file version read refused %s", encode(fields), extra={"file_refusal": fields})
    raise Problem("not_found", message, 404)


# A video or audio file spooled to disk by publish_stream: its digest and size, hashed as it arrived.
Staged = namedtuple("Staged", "stream digest size")


def raw_name(fields, imported):
    """The file name a raw upload is published as: `name`, else the last part of its path (or its s3:// key)."""
    if fields.get("name"):
        return str(fields["name"])
    return str(fields.get("source" if imported else "path") or "").replace("\\", "/").rsplit("/", 1)[-1]


def raw_media(request, imported=False):
    """True for a bot's raw upload of a video or audio file. It streams to disk up to the server's upload limit."""
    return BF.is_media(raw_name(dict(request.query_params), imported))


def _published(imported):
    """What a bot's computer may send it (backend/request_guard.py): a file up to 25 MB as raw bytes, or a video or audio
    file streamed to disk up to the server's upload limit."""
    return api_routing.BodyLimit(
        lambda request, settings: settings.upload_max_bytes if raw_media(request, imported) else 27_000_000,
        roles=("bot", "runner"),
        streamed=lambda request: raw_media(request, imported),
    )


PUBLISHED, IMPORTED = _published(False), _published(True)


# pinned / unpinned: a page put on or taken off an agent's sidebar (backend/pins.py), with the place in its detail.
# reviewed: a verdict on one version from an answer to a review question (backend/file_reviews.py), in its detail.
ACTIONS = (
    "created",
    "modified",
    "published",
    "promoted",
    "archived",
    "link_updated",
    "pinned",
    "unpinned",
    "deleted",
    "reviewed",
)
LIST_MAX = 100
# A bot's stored pictures and videos made on a task, newest first: what the agent page shows as previews (Made
# recently). Not a page, a link (a Google Drawing), a file whose bytes never arrived, or a bot-wide file with no task.
MEDIA_SQL = (
    "SELECT f.* FROM bot_files f WHERE f.bot_id=? AND f.archived=0 AND f.kind IN ('image','video') "
    "AND f.locator='tico_blob' AND f.state='ready' AND f.current_version>0 AND f.task_id IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM pages p WHERE p.file_id=f.id) "
    "AND (f.identity NOT LIKE 'task-file:%' OR EXISTS (SELECT 1 FROM bot_file_versions o "
    "WHERE o.file_id=f.id AND o.actor='bot:' || f.bot_id)) "
    "ORDER BY f.last_activity_at DESC, f.id DESC"
)
# Made recently checks at most this many of a bot's newest pictures and videos: a reader who may see few of them gets
# fewer previews rather than a scan of every file the bot ever made.
MEDIA_SCAN = 300

MENTIONS_MAX = 60  # names one message lookup asks about
DATES_MAX = 500  # files one date correction carries (runner-rs/src/files_publish.rs DATE_BATCH)


def new_id():
    return "file-" + secrets.token_hex(12)


def same_type(mime):
    """A type as a replacement compares it: no parameters, lower case, under its common name (audio/vnd.wave is
    audio/wav)."""
    from .visuals import stored_type

    return stored_type(str(mime or "").split(";", 1)[0].strip().lower())


def task_scoped(row):
    """A stored file kept on its task, attached to it or published for it; never a link, a bot-wide file, or one
    promoted to bot-wide."""
    return bool(row["task_id"]) and row["scope"] == "task:" + row["task_id"] and row["locator"] == "tico_blob"


def list_again(c: sqlite3.Connection, fid: str, *, own: bool = False) -> None:
    """Each task a page is on through a link or a pin lists it again after an archive flag changes, once a call; `own`
    adds the task it belongs to. The page is the change's ref, as a link's is, so only readers who may see the page
    hear of it."""
    sql = (
        "SELECT substr(target,6) FROM page_links WHERE page_id=? AND target LIKE 'task:%' "
        "UNION SELECT substr(place,6) FROM pins WHERE item=? AND place LIKE 'task:%'"
    )
    args = [fid, "page:" + fid]
    if own:
        sql += " UNION SELECT task_id FROM bot_files WHERE id=? AND task_id IS NOT NULL"
        args.append(fid)
    now = H.now()
    for task in {task for (task,) in c.execute(sql, args)}:
        c.execute(
            "INSERT INTO changes(topic,kind,subject_id,ref,created_at) VALUES('tasks','files',?,?,?)", (task, fid, now)
        )


def removed_event(c, task_id, actor, fid, title, *, back=False):
    """The task's activity says which file was taken off it (or brought `back`), by its newest name."""
    row = c.execute(
        "SELECT name FROM bot_file_versions WHERE file_id=? ORDER BY version DESC LIMIT 1", (fid,)
    ).fetchone()
    provenance = file_provenance(c, fid)
    name, data = H.sourced_text(row["name"] if row else title, [provenance], provenance)
    H._task_event(c, task_id, actor, "file", *((None, name) if back else (name, None)), "", data=data)


def file_provenance(c, fid, version=None):
    """History keeps canonical page identities alongside either an old or a new display name."""
    return {
        "file": fid,
        **({"version": version} if version is not None else {}),
        "page_files": sorted(page_references(fid, c)),
    }


def is_file_id(value):
    return isinstance(value, str) and len(value) == 29 and value.startswith("file-")


def series(bot, relative):
    """The stable identity of a published path: the same report edited is the same file."""
    return "blob-series:" + hashlib.sha256((bot + "\0" + relative).encode()).hexdigest()[:20]


def once_per_content(entries):
    """A task's files as a reader sees them: two that hold the same bytes now are one file. A bot that writes its report
    into its checkout's reports/ folder (published after its turn, reports/2026-11-17-how-it-works.md) and also attaches
    it by name (`tico task attach`) has put the same bytes on the task twice. The one attached by name stays, else the
    newest. `entries` are (row, digest, item) in the order shown, digest None for one that is never folded (archived);
    the answer is the items kept, in that order."""
    kept, at = [], {}
    for row, digest, item in entries:
        if digest is None:
            kept.append((row, item))
        elif digest not in at:
            at[digest] = len(kept)
            kept.append((row, item))
        elif str(row["identity"]).startswith("task-file:") and not str(kept[at[digest]][0]["identity"]).startswith(
            "task-file:"
        ):
            kept[at[digest]] = (row, item)
    return [item for _, item in kept]


EARLIEST_CONTENT_TIME = "2000-01-01T00:00:00.000000Z"


def content_time(value, now):
    """When a published file's content last changed by its source's clock: `modified` from the bot's computer, the
    commit time of the file (or its own time when it is not committed), as epoch seconds or ISO-8601. As this server
    writes times; None when not given or not believable (before 2000, or after `now`, which it is then)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromtimestamp(float(text), timezone.utc)
    except (ValueError, OverflowError, OSError):
        stamp = H.parse_ts(text)
        if stamp is None:
            return None
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        stamp = stamp.astimezone(timezone.utc)
    out = stamp.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    if out < EARLIEST_CONTENT_TIME:
        return None
    return min(out, now)


class FileDate(M.Contract):
    path: str = Field(min_length=1, max_length=1024)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    modified: float | None = None


class FileDates(M.Contract):
    """When the content of files a bot's computer already published was written: no bytes, only times (Files.dates)."""

    bot: str = Field(default="", max_length=200)
    attempt: str = Field(default="", max_length=200)
    files: list[FileDate] = Field(max_length=DATES_MAX)


class FileEdit(M.Contract):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    task: str | None = Field(default=None, max_length=100)
    archived: bool | None = None
    promote: bool | None = None


class LinkBody(M.Contract):
    url: str | None = Field(default=None, max_length=2000)
    file: str | None = Field(default=None, max_length=100)
    title: str = Field(default="", max_length=300)
    task: str = Field(default="", max_length=100)
    scope: str = Field(default="", max_length=10)
    bot: str = Field(default="", max_length=100)


def refused(exc):
    return Problem("file_refused", str(exc), 422)


VERSIONS_SQL = "SELECT blob_id,attempt_id FROM bot_file_versions WHERE file_id=?"


# bot_home_merge.scope_home's one-room read. Seeding it by its text can only save a read: a text that no longer matches
# leaves that read to run on its own.
_MOVED = (
    "m.home_id, m.bot_id, h.closed_at, h.archived_at FROM home_merges m "
    "LEFT JOIN conversations h ON h.id=m.home_id WHERE m.conversation_id"
)
MOVED_SQL = f"SELECT {_MOVED}=?"


def _scope_rooms(rows):
    return sorted({row["scope"][13:] for row in rows if row["scope"].startswith("conversation:")} - {""})


def _prime_rooms(c, rows):
    """The rooms these files are scoped to, as _origin_readable reads them: where each moved to (scope_home), and that
    room with its root, its task and its meeting provenance."""
    cids = _scope_rooms(rows)
    if not cids:
        return
    moved = dict.fromkeys(cids)
    try:
        for part in H.chunks(cids):
            for cid, *home in c.execute(f"SELECT m.conversation_id, {_MOVED} IN ({','.join('?' * len(part))})", part):
                moved[cid] = tuple(home)
        read_cache.prime(c, MOVED_SQL, {(cid,): home for cid, home in moved.items()})
    except sqlite3.OperationalError as exc:
        _no_table(exc)  # a database from before migration 0067
    H.prime_conversations(c, cids)
    privacy.prime_rooms(c, {home[0] if home else cid for cid, home in moved.items()})


def prime_reader(c, auth, who, rows):
    """After prime_visible, what depends on who asks: whether they are a member of each room these files are read in. A
    list asks it for all its rows at once, and threads.denial still decides each room."""
    if read_cache.cache(c) is None or who.role not in ("owner", "human", "bot"):
        return
    rooms = {bot_home_merge.scope_home(c, cid) for cid in _scope_rooms(rows)}
    if not rooms:
        return
    from . import thread_views, threads

    roots = {row["root_id"] or row["id"] for row in H.conversation_rows(c, rooms).values()}
    thread_views.prime_viewer_members(c, threads.Viewer(auth, who), roots)


def prime_visible(c, rows, *, auth=None, who=None):
    """Read what file_visible checks for all of `rows` together: their tasks, versions and blobs. A Files page
    decides every active file to count the ones the caller may see, and one file at a time was thousands of
    queries; file_visible still makes each decision, from these rows. A reference check for a known reader
    can skip origins their audience check never consults."""
    privacy.snapshot(c)
    values = read_cache.cache(c)
    if values is None:
        return
    primed = values.setdefault(("visible_primed_files",), set())
    rows = [row for row in rows if row["id"] not in primed]
    if not rows:
        return
    fids = sorted({row["id"] for row in rows})
    page_audience_rows(c, fids)
    owned = owned_page_rows(c, fids)
    # Only a manager can reach a Listed page's origin check. Keep neutral and delegated batches
    # complete, and leave a skipped origin unmarked for another reader in this snapshot.
    single_human = who is not None and who.role == "human" and not who.task_actor and not who.attempt_id
    managers = {}
    inherited = []
    for row in rows:
        if page := owned.get(row["id"]):
            audience = H._json(page["audience"], {})
            if isinstance(audience, dict) and audience.get("everyone"):
                primed.add(row["id"])
                continue
            if single_human:
                from .pages import may_manage

                bot = row["bot_id"]
                if bot not in managers:
                    managers[bot] = may_manage(c, auth, who, row)
                if not managers[bot]:
                    continue
        inherited.append(row)
    if inherited:
        with privacy.priming(primed, (row["id"] for row in inherited)):
            _prime_origins(c, inherited)


def _prime_origins(c, inherited):
    H.prime_tasks(
        c,
        {row["task_id"] for row in inherited if row["task_id"]}
        | {row["scope"][5:] for row in inherited if row["scope"].startswith("task:")},
        with_tags=False,  # no visibility check reads a task's tags
    )
    _prime_rooms(c, inherited)
    versions = {row["id"]: [] for row in inherited}
    for part in H.chunks(sorted(versions)):
        for v in c.execute(
            "SELECT file_id,blob_id,attempt_id FROM bot_file_versions WHERE file_id IN (%s)"
            % ",".join("?" * len(part)),
            part,
        ):
            versions[v["file_id"]].append(read_cache.projected(v, ("blob_id", "attempt_id")))
    read_cache.prime_rows(c, VERSIONS_SQL, {(fid,): found for fid, found in versions.items()})
    privacy.prime_blobs(c, {v["blob_id"] for found in versions.values() for v in found})
    privacy.prime_attempts(c, {v["attempt_id"] for found in versions.values() for v in found})


def visible_rows(c, auth, who, sql, params, *, matches=None):
    """Read and authorize file candidates in chunks, stopping when the caller has enough rows."""
    cursor = c.execute(sql, params)
    cache = {}
    while rows := cursor.fetchmany(50):
        if matches:
            rows = list(filter(matches, rows))
        prime_visible(c, rows)
        prime_reader(c, auth, who, rows)
        yield from (row for row in rows if file_visible(c, auth, who, row, cache))


def asked_to_read(c, who, file_id, version=None, cache=None, auth=None):
    """Whether this call is the Rules Owner's run on a document's read (backend/counsel.py `run_read`: the `rule_reads` row of
    the read task it runs on) and names that read's file, and with `version` that read's version. That run reads the
    file, whichever bot's or task's it is: the person had to be able to read it when they asked. No other Rules Owner run,
    file or version gets anything from `rule_reads`, and nothing else widens the Rules Owner's view."""
    if who.role != "bot" or H.actor_id(who.actor) != H.RULES_OWNER or not who.attempt_id:
        return False
    key = ("counsel_read", who.attempt_id)
    if cache is not None and key in cache:
        read = cache[key]
    else:
        from . import counsel

        read = counsel.run_read(c, who)
        if cache is not None:
            cache[key] = read
    if not read or read["file_id"] != file_id or (version is not None and int(version) != read["version"]):
        return False
    from . import counsel

    return counsel.page_copy_readable(c, read, who, auth)


# One JSON array bound as a single parameter: a lookup is one statement however many identities a response names.
ANY_OF = "(SELECT value FROM json_each(?))"
IDENTITY_COLUMNS = ("blob_id", "poster_blob_id", "thumb_blob_id", "digest", "source_digest")
DIGEST = re.compile(r"[0-9a-f]{64}")
# Marks a snapshot's memo as holding every page (page_graph): an id it lacks names no page.
WHOLE = ("whole",)


def _memo(c, name):
    privacy.snapshot(c)
    return read_cache.value(c, (name,), dict, shared=True)


def _missing(memo, ids):
    if memo.get(WHOLE):
        return []
    return sorted({i for i in ids if isinstance(i, str) and i and i not in memo})


def _no_table(exc, *also):
    if not any(text in str(exc) for text in ("no such table", *also)):
        raise exc  # standalone hubdb and pre-pages migration databases have none


_PAGE_ACCESS_COLS = "f.id,f.bot_id,f.scope,f.task_id,f.conversation_id,f.state,f.archived,f.current_version"


def page_audience_pages(c):
    """All pages with a non-NULL `audience` (both `own_permissions=1` owned pages and legacy `own_permissions=0`
    container-bounded Listed pages), read once per snapshot."""
    privacy.snapshot(c)

    def build():
        try:
            return {
                r["id"]: dict(r)
                for r in c.execute(
                    f"SELECT {_PAGE_ACCESS_COLS},p.audience FROM pages p JOIN bot_files f ON f.id=p.file_id "
                    "WHERE p.audience IS NOT NULL"
                )
            }
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc) and "no such column: p.audience" not in str(exc):
                raise
            return {}  # standalone hubdb and pre-pages migration databases

    return read_cache.value(c, ("page_audience_pages",), build, shared=True)


def page_audience_rows(c, ids):
    """page_audience_pages for only these ids, read by primary key and kept for the rest of this snapshot."""
    values = read_cache.cache(c)
    whole = values.get(("page_audience_pages",)) if values is not None else None
    if whole is not None:
        return {i: whole[i] for i in ids if i in whole}
    memo = _memo(c, "page_audience_rows")
    if wanted := _missing(memo, ids):
        found = {}
        try:
            for r in c.execute(
                f"SELECT {_PAGE_ACCESS_COLS},p.audience FROM pages p JOIN bot_files f ON f.id=p.file_id "
                f"WHERE p.audience IS NOT NULL AND p.file_id IN {ANY_OF}",
                (json.dumps(wanted),),
            ):
                found[r["id"]] = dict(r)
        except sqlite3.OperationalError as exc:
            _no_table(exc, "no such column: p.audience")
        memo.update(dict.fromkeys(wanted))
        memo.update(found)
    return {i: memo[i] for i in ids if isinstance(i, str) and memo.get(i)}


def owned_pages(c):
    """Pages that independently own their own permissions (`own_permissions=1` and `audience IS NOT NULL`).
    Pre-migration rows (`own_permissions=0`) remain container-bounded even when `audience IS NOT NULL`."""
    privacy.snapshot(c)

    def build():
        try:
            return {
                r["id"]: dict(r)
                for r in c.execute(
                    f"SELECT {_PAGE_ACCESS_COLS},p.audience FROM pages p JOIN bot_files f ON f.id=p.file_id "
                    "WHERE p.own_permissions=1 AND p.audience IS NOT NULL"
                )
            }
        except sqlite3.OperationalError as exc:
            if (
                "no such table" not in str(exc)
                and "no such column: p.audience" not in str(exc)
                and "no such column: p.own_permissions" not in str(exc)
            ):
                raise
            return {}  # standalone hubdb and pre-migration databases

    return read_cache.value(c, ("owned_pages",), build, shared=True)


def owned_page_rows(c, ids):
    """owned_pages for only these ids, read by primary key and kept for the rest of this snapshot."""
    values = read_cache.cache(c)
    whole = values.get(("owned_pages",)) if values is not None else None
    if whole is not None:
        return {i: whole[i] for i in ids if i in whole}
    memo = _memo(c, "owned_page_rows")
    if wanted := _missing(memo, ids):
        found = {}
        try:
            for r in c.execute(
                f"SELECT {_PAGE_ACCESS_COLS},p.audience FROM pages p JOIN bot_files f ON f.id=p.file_id "
                f"WHERE p.own_permissions=1 AND p.audience IS NOT NULL AND p.file_id IN {ANY_OF}",
                (json.dumps(wanted),),
            ):
                found[r["id"]] = dict(r)
        except sqlite3.OperationalError as exc:
            _no_table(exc, "no such column: p.audience", "no such column: p.own_permissions")
        memo.update(dict.fromkeys(wanted))
        memo.update(found)
    return {i: memo[i] for i in ids if isinstance(i, str) and memo.get(i)}


def _check_owned_page_provenance(c, file_id, attempt):
    """Refuse adding a version from a narrower run to a wider owned page (`own_permissions=1`).

    Owned pages skip per-version provenance checks on read, so every write path (`POST /api/v2/pages`,
    `POST /api/v2/files/uploads`, `add_version`) must enforce provenance before storing a version.
    """
    if not attempt:
        return
    try:
        page_row = c.execute("SELECT audience,own_permissions FROM pages WHERE file_id=?", (file_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        _no_table(exc, "no such column: audience", "no such column: own_permissions")
        return
    if page_row and page_row["own_permissions"] and page_row["audience"] is not None:
        from . import page_access

        run_prov = page_access.provenance_audience(c, attempt_ids=(attempt,))
        if not run_prov.get("everyone") and page_access.is_widening_beyond_audience(c, run_prov, page_row["audience"]):
            raise Problem("privacy", "Private run output cannot be written to a wider page", 403)


def restricted_pages(c):
    """Pages with an explicit Listed audience (`everyone` is false), whether owned or legacy container-bounded."""
    privacy.snapshot(c)

    def build():
        from . import page_access

        return {
            fid: row
            for fid, row in page_audience_pages(c).items()
            if page_access.is_restricted_audience(row["audience"])
        }

    return read_cache.value(c, ("restricted_pages",), build, shared=True)


def restricted_page_rows(c, ids):
    """restricted_pages for only these ids, read by primary key and kept for the rest of this snapshot. A snapshot that
    already read the whole set answers from it."""
    values = read_cache.cache(c)
    whole = values.get(("restricted_pages",)) if values is not None else None
    if whole is not None:
        return {i: whole[i] for i in ids if i in whole}
    from . import page_access

    found = page_audience_rows(c, ids)
    return {i: row for i, row in found.items() if page_access.is_restricted_audience(row["audience"])}


def _origin_readable(c, auth, who, row, cache) -> bool:
    """Whether `who` may read `row`'s origin container and versions' provenance (private task, private DM,
    private-task run). Used both by inherited pages (`own_permissions=0`) and to ensure `pages.may_manage`
    never lets Owner/Admin/bot-manager silently bypass a private container or private-task run on an owned
    page whose explicit `audience` does not name them."""
    from . import visibility

    # All of `who` that an answer kept in `cache` depends on, and this connection's writes: a pin's write and the list
    # it answers with share one cache (pins.Ctx).
    viewer_id = (
        c.total_changes,
        who.actor,
        who.role,
        visibility.is_direct_human(who),
        *(getattr(who, k, "") for k in ("task_actor", "attempt_id", "via", "confirmed", "email", "support", "agent")),
    )
    if auth is not None:
        if tid := row["task_id"]:
            key = ("task_readable", viewer_id, tid)
            if key not in cache:
                cache[key] = privacy.task_readable(c, who, H.task_untagged(c, tid))
            if not cache[key]:
                return False
        # `cache` lives for one read: a run, and a blob from its own root, is decided once, however many files share it.
        principal = privacy.actor(who)
        for version in read_cache.rows(c, VERSIONS_SQL, (row["id"],)):
            key = ("blob_readable", viewer_id, version["blob_id"])
            if key not in cache:
                cache[key] = privacy.blob_readable(c, principal, version["blob_id"], memo=cache)
            if not cache[key]:
                return False
            if not version["attempt_id"]:
                continue
            key = ("attempt_readable", viewer_id, version["attempt_id"])
            if key not in cache:
                cache[key] = privacy.attempt_readable(c, principal, version["attempt_id"], memo=cache)
            if not cache[key]:
                return False
    if who.role == "bot" and H.actor_id(who.actor) != row["bot_id"] and not row["scope"].startswith("task:"):
        return False
    kind, _, ident = row["scope"].partition(":")
    if auth is None:
        if kind == "task" and ident:
            return privacy.task_readable(c, who, H.task_untagged(c, ident))
        if kind == "conversation" and ident:
            from . import threads

            cid = bot_home_merge.scope_home(c, ident)
            return bool(threads.readable(c, threads.viewer(None, who), cid))
        return True
    # A bot-wide file is its bot's: one cache serves files of many bots (a task's latest pages).
    key = ("bot", viewer_id, row["bot_id"]) if row["scope"] == "bot" else ("scope", viewer_id, row["scope"])
    if key not in cache:
        try:
            if kind == "task":
                auth.task(c, who, ident, tags=False)
            elif kind == "conversation":
                auth.conversation(c, who, bot_home_merge.scope_home(c, ident))
            elif not auth.bot_access(c, who, row["bot_id"])["read"]:
                raise Problem("forbidden", "private", 403)
            cache[key] = True
        except Problem:
            cache[key] = False
    return cache[key]


def _plan_above_bot(c, viewer, file_id, cache) -> bool:
    """Whether `file_id` is linked as `role='plan'` to `company:company` or an ancestor above `viewer` on the org
    chart. Only called when `audience.get('everyone')` is already true, so private or Listed plans never widen."""
    key = ("plan_above", viewer.actor, file_id)
    if key in cache:
        return cache[key]
    targets = [
        r[0]
        for r in c.execute(
            "SELECT target FROM page_links WHERE page_id=? AND role='plan' AND target NOT LIKE 'task:%'",
            (file_id,),
        )
    ]
    if not targets:
        cache[key] = False
        return False
    if "company:company" in targets:
        cache[key] = True
        return True
    try:
        from . import goals as G, views

        resolved = H.resolve_bot(c, H.actor_id(viewer.actor))
        actor = "bot:" + (resolved["id"] if resolved else H.actor_id(viewer.actor))
        above = set(G.above(actor, views.roster(c), views.entries(c), H.archived_bots(c), True))
        allowed = set(above)
        for item in above:
            if H.is_bot(item):
                b = H.resolve_bot(c, item[4:])
                if b:
                    allowed.add("bot:" + b["id"])
        ans = any(t in allowed for t in targets)
    except (sqlite3.Error, LookupError, TypeError, ValueError, AttributeError):
        ans = False
    cache[key] = ans
    return ans


def _audience_allows_viewer(c, auth, viewer, row, audience, cache) -> bool:
    """Whether `viewer` is admitted by `audience` directly, or by `pages.may_manage` when `viewer` also has
    standing in `row`'s origin container/provenance (never bypassing a private DM/task/run)."""
    from . import pages, teammate_access

    if viewer.role == "bot" and isinstance(audience, dict) and audience.get("everyone"):
        # `Everyone` on a page means every person in the company, its own bot, Rules Owner copies, bots
        # working on its task, or bots reading the Company / an ancestor's Plan — never unrelated peer bots.
        if H.actor_id(viewer.actor) == row["bot_id"]:
            if teammate_access.in_audience(c, viewer, audience, auth):
                return True
        elif asked_to_read(c, viewer, row["id"], cache=cache, auth=auth):
            return True
        elif row["scope"].startswith("task:") and teammate_access.in_audience(c, viewer, audience, auth):
            if _origin_readable(c, auth, viewer, row, cache):
                return True
        elif _plan_above_bot(c, viewer, row["id"], cache=cache):
            return True
    elif teammate_access.in_audience(c, viewer, audience, auth):
        return True
    return pages.may_manage(c, auth, viewer, row) and _origin_readable(c, auth, viewer, row, cache)


def page_audience_visible(c, auth, who, row, cache):
    """Check a page's stored audience (`Everyone` or `Listed`), with page managers allowed when they also
    have standing in the page's origin container/provenance.
    Pages with `audience IS NULL` pass here and rely on live inherited checks in `file_visible`.
    Nobody (auth.NOBODY, a run whose person may no longer sign in) sees no page at all."""
    if who.role == "none":
        return False
    privacy.snapshot(c)
    page = page_audience_rows(c, [row["id"]]).get(row["id"])
    if page:
        from . import teammate_access

        ans_cache = read_cache.value(
            c,
            (
                "page_audience_answers",
                who.actor,
                who.role,
                getattr(who, "task_actor", ""),
                getattr(who, "attempt_id", ""),
                auth is not None,
            ),
            dict,
            shared=True,
        )
        key = ("page_audience", row["id"], who.actor, getattr(who, "task_actor", ""))
        if key not in ans_cache:
            audience = H._json(page["audience"], {})
            allowed = _audience_allows_viewer(c, auth, who, row, audience, cache)
            other = getattr(who, "task_actor", "")
            if allowed and other and other != who.actor:
                viewer = teammate_access._viewer_for(c, other)
                allowed = bool(viewer) and _audience_allows_viewer(c, auth, viewer, row, audience, {})
            ans_cache[key] = allowed
        if not ans_cache[key]:
            return False
    return True


def file_visible(c, auth, who, row, cache) -> bool:
    """Whether `who` may know this file exists: never a runner's. Pages with `own_permissions=1` own their own
    permissions (`Everyone` or `Listed`) directly. Pre-migration pages (`own_permissions=0`, whether `audience IS NULL`
    or legacy container-bounded Listed) and non-page files keep live inherited container checks (plus legacy audience
    narrowing when set). Pinning a page anywhere widens nothing."""
    if who.role not in ("owner", "human", "bot"):
        return False
    from . import relationship_runs

    if who.actor == relationship_runs.ACTOR:
        bound = auth.relationship_scope(c, who)
        if not bound or not relationship_runs.page_matches(c, bound, row):
            return False
        try:
            sponsor = auth.identity_for_actor(c, bound.sponsor)
        except Problem:
            return False
        return file_visible(c, auth, sponsor, row, cache)
    # A page's own audience is read as the request sees (auth.run_viewer: a run of the shared Assistant in
    # a person's own chat as that person); inherited checks below use the run's principal.
    reader = auth.run_viewer(c, who)
    if owned_page_rows(c, [row["id"]]).get(row["id"]) is not None:
        return page_audience_visible(c, auth, reader, row, cache)
    if not page_audience_visible(c, auth, reader, row, cache):
        return False
    if asked_to_read(c, who, row["id"], cache=cache, auth=auth):
        return True
    return _origin_readable(c, auth, who, row, cache)


def page_rows(c, ids):
    """Neutral page/file rows, tombstones included, for these file ids only: read through the primary key and kept for
    the rest of this snapshot. Nothing about a reader is kept."""
    memo = _memo(c, "page_rows")
    if wanted := _missing(memo, ids):
        found = {}
        try:
            for r in c.execute(
                f"SELECT f.* FROM bot_files f JOIN pages p ON p.file_id=f.id WHERE f.id IN {ANY_OF}",
                (json.dumps(wanted),),
            ):
                found[r["id"]] = dict(r)
        except sqlite3.OperationalError as exc:
            _no_table(exc)
        memo.update(dict.fromkeys(wanted))
        memo.update(found)
    return {i: memo[i] for i in ids if isinstance(i, str) and memo.get(i)}


def _context(row):
    return ("task", row["task_id"]) if row["task_id"] else (row["bot_id"], row["scope"], row["conversation_id"])


def _identities(c, wanted=None):
    """{identity: page file ids}: a page's own id, any version's blob, poster, thumb, digest or source digest, and the
    aliases a purge kept (page_identities). With `wanted`, only those identities, each through an index; without it,
    every page (page_graph)."""
    found = {identity: set() for identity in wanted or ()}

    def where(column):
        return f"{column} IN {ANY_OF}"

    try:
        if wanted is None:
            # CROSS JOIN keeps pages outermost: a file that is no page's, or its versions, is never read.
            rows = {
                r["id"]: dict(r)
                for r in c.execute(
                    "SELECT f.id,f.state,f.task_id,f.bot_id,f.scope,f.conversation_id "
                    "FROM pages p CROSS JOIN bot_files f ON f.id=p.file_id"
                )
            }
            found.update((fid, {fid}) for fid in rows if fid)
            columns = ",".join(f"v.{key}" for key in IDENTITY_COLUMNS)
            for fid, *values in c.execute(
                f"SELECT v.file_id,{columns} FROM pages p CROSS JOIN bot_file_versions v ON v.file_id=p.file_id"
            ):
                for identity in filter(None, values):
                    found.setdefault(identity, set()).add(fid)
            for identity, fid in c.execute(
                "SELECT identity,file_id FROM page_identities WHERE identity IS NOT NULL AND identity<>''"
            ):
                found.setdefault(identity, set()).add(fid)
        else:
            arg = (json.dumps(wanted),)
            parts = [
                f"SELECT f.id,f.id FROM bot_files f JOIN pages p ON p.file_id=f.id WHERE {where('f.id')}",
                *(
                    f"SELECT v.{key},v.file_id FROM bot_file_versions v JOIN pages p ON p.file_id=v.file_id "
                    f"WHERE {where('v.' + key)}"
                    for key in IDENTITY_COLUMNS
                ),
                f"SELECT identity,file_id FROM page_identities WHERE {where('identity')}",
            ]
            for r in c.execute(" UNION ALL ".join(parts), arg * len(parts)):
                found.setdefault(r[0], set()).add(r[1])
            rows = page_rows(c, {fid for ids in found.values() for fid in ids})
        # A digest describes bytes, not a deleted identity. A live file in the same context wins.
        digests = [
            identity
            for identity, ids in found.items()
            if DIGEST.fullmatch(identity) and any(rows.get(fid, {}).get("state") == "deleted" for fid in ids)
        ]
        if digests:
            live, arg = {}, json.dumps(digests)
            for r in c.execute(
                " UNION ".join(
                    "SELECT f.task_id,f.bot_id,f.scope,f.conversation_id,v.digest,v.source_digest "
                    f"FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id "
                    f"WHERE f.state<>'deleted' AND v.{key} IN {ANY_OF}"
                    for key in ("digest", "source_digest")
                ),
                (arg, arg),
            ):
                for key in ("digest", "source_digest"):
                    if r[key]:
                        live.setdefault(r[key], set()).add(_context(r))
            for identity in digests:
                for fid in list(found[identity]):
                    row = rows.get(fid)
                    if row and row["state"] == "deleted" and _context(row) in live.get(identity, ()):
                        found[identity].discard(fid)
    except sqlite3.OperationalError as exc:
        _no_table(exc)
        return {identity: set() for identity in wanted or ()}
    return found


def _build_page_identities(c):
    return MappingProxyType({identity: frozenset(ids) for identity, ids in _identities(c).items() if ids})


def all_page_identities(c):
    """The compact {identity: frozenset(file_ids)} map for every page, shared across requests via row_clock
    until pages, versions, files or aliases change."""
    return row_clock.page_identities(c, _build_page_identities)


def page_identities(c, identities):
    """The page file ids each identity names, including purged versions' aliases, for only these identities.
    Backed by row_clock's shared compact map across requests. A connection that is writing shares no map it builds, so
    where none is shared at its count (its own write to a page moved it) it looks up these identities alone, through
    their indexes: the whole map was every page in the database, read again under the write lock at each call."""
    wanted = [i for i in dict.fromkeys(identities) if isinstance(i, str) and i]
    if not wanted:
        return {}
    if row_clock._written(c):
        found = row_clock.page_identities(c, lambda _c: None)
        if found is None:
            found = _memo(c, "page_identities")
            if missing := _missing(found, wanted):
                found.update((i, frozenset(ids)) for i, ids in _identities(c, missing).items())
    else:
        found = all_page_identities(c)
    return {i: found[i] for i in wanted if found.get(i)}


def page_graph(c):
    """Every page's rows, identities and tombstones, once in this snapshot, for a caller that checks rows one at a time
    across a whole table (the SQL tool's per-row privacy functions), so its statements do not grow with the rows. A
    read of one response uses the lookups above instead."""
    rows, identities, deleted = _memo(c, "page_rows"), _memo(c, "page_identities"), _memo(c, "deleted_page_refs")
    if identities.get(WHOLE):
        return
    page_audience_pages(c)
    owned_pages(c)
    restricted_pages(c)  # so page_audience_rows, owned_page_rows and restricted_page_rows answer from the whole set too
    try:
        rows.update({r["id"]: dict(r) for r in c.execute("SELECT f.* FROM bot_files f JOIN pages p ON p.file_id=f.id")})
    except sqlite3.OperationalError as exc:
        _no_table(exc)
    rows[WHOLE] = True
    identities.clear()
    identities.update(all_page_identities(c))
    identities[WHOLE] = True
    try:
        deleted.update(
            dict.fromkeys(
                (
                    r[0]
                    for r in c.execute(
                        "SELECT file_id FROM pages WHERE deleted_at IS NOT NULL "
                        "UNION SELECT id FROM bot_files WHERE state='deleted' AND lower(mime) LIKE 'text/html%'"
                    )
                ),
                True,
            )
        )
        deleted[WHOLE] = True
    except sqlite3.OperationalError as exc:
        _no_table(exc, "no such column")


def page_blobs(c, bid):
    """The pages whose bytes or previews this blob holds, including deleted provenance."""
    ids = page_references(bid, c)
    rows = page_rows(c, ids)
    return [rows[fid] for fid in ids if fid in rows]


def page_blob_visible(c, auth, who, bid, cache=None):
    """Whether `who` may see every page this blob's bytes belong to. `cache` is file_visible's, for one read by `who`."""
    cache = {} if cache is None else cache
    return all(file_visible(c, auth, who, row, cache) for row in page_blobs(c, bid))


def stored_version(c, fid, number):
    """One stored version of a file, with its blob's digest and content type, or None."""
    return c.execute(
        "SELECT v.*,b.digest AS blob_digest,b.content_type FROM bot_file_versions v "
        "JOIN blobs b ON b.id=v.blob_id WHERE v.file_id=? AND v.version=?",
        (fid, number),
    ).fetchone()


def version_refusal(c, auth, who, row, number, v, cache=None):
    """The check that refuses `who` version `number` of the file `row` (`v`, its `stored_version`, None when there is
    none), or None when they may read its bytes: the one read check Files.serve makes, for every caller that hands
    those bytes on. Checks run in serve's order and the first refusal is named. `cache` is file_visible's, for one
    read by `who`: a page of messages checks many files of the same chats and tasks."""
    from . import relationship_runs

    cache = {} if cache is None else cache

    relationship = who.actor == relationship_runs.ACTOR
    if relationship:
        if not file_visible(c, auth, who, row, cache):
            return "file_fence"
    elif not page_audience_visible(c, auth, auth.run_viewer(c, who), row, cache):  # as file_visible reads it
        return "audience"
    if v and not page_blob_visible(c, auth, who, v["blob_id"], cache):
        return "blob_fence"
    from . import channel_hooks

    scan = channel_hooks.mail().scan_access(c, auth, who, v["blob_id"]) if v else None
    if scan is not None:
        if not scan or not privacy.blob_readable(c, privacy.actor(who), v["blob_id"]):
            return "scan"
    else:
        if not relationship and not file_visible(c, auth, who, row, cache):
            return "file_fence"
        if asked_to_read(c, who, row["id"]) and not asked_to_read(c, who, row["id"], number):
            return "rules_read"  # the Rules Owner's read names one version of it
    if not v or row["locator"] != "tico_blob":
        return "no_version"
    return None


def page_refs_readable(c, auth, who, refs):
    """Whether `who` may read every file `refs` name, each at the version named (else its current one), through the
    read check the file's own route makes (version_refusal): a page's audience, the task, chat or bot it lives on, its
    blob and the run that made it. A page ref that names no stored version is refused. page_ref_denials is the cheap
    check for a page that reads as the task naming it does; this one is for a page a task shows that may live
    elsewhere (an OK's page from an earlier stage, what Flow's opinion reads)."""
    if page_ref_denials(c, auth, who, refs):
        return False
    at = {}
    for ref in refs:
        if isinstance(ref, str) and ref.startswith("page:"):
            file_id, _, version = ref[len("page:") :].partition("@")
            at[file_id] = int(version) if version.isdigit() else None
    for file_id in page_references(refs, c) - set(at):
        at[file_id] = None
    for file_id, version in at.items():
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (file_id,)).fetchone()
        if row is None:
            return False
        number = row["current_version"] if version is None else version
        if version_refusal(c, auth, who, row, number, stored_version(c, file_id, number)):
            return False
    return True


TITLED = "file.titled"  # event: a page took its own heading as its title (adopt_title); detail {"title"}
HEADING_BYTES = 256 * 1024  # where a page's <title> and first <h1> are looked for


def page_heading(data):
    """A page's own name in its bytes: its <title>, else its first <h1>, on one line and at most 300 characters, or
    "". Read from the bytes being published, never later."""
    head = bytes(data[:HEADING_BYTES])
    for pattern in (rb"<title[^>]*>(.*?)</title>", rb"<h1[^>]*>(.*?)</h1>"):
        found = re.search(pattern, head, re.I | re.S)
        text = re.sub(rb"<[^>]+>", b" ", found.group(1)).decode("utf-8", errors="replace") if found else ""
        if said := " ".join(html.unescape(text).split())[:300]:
            return said
    return ""


def adopt_title(c, row, data, actor):
    """A page version published with no title: the file takes that version's own heading (page_heading) while nobody
    has named it, that is while its title is still one of its versions' file names or the heading it last took (a
    TITLED event). A title given at publish or a rename is never overwritten. The row as it is now."""
    heading = page_heading(data)
    if not heading or heading == row["title"]:
        return row
    names = {r[0] for r in c.execute("SELECT name FROM bot_file_versions WHERE file_id=?", (row["id"],))}
    last = c.execute(
        "SELECT json_extract(detail,'$.title') FROM events WHERE action=? AND target=? ORDER BY created_at DESC LIMIT 1",
        (TITLED, row["id"]),
    ).fetchone()
    if row["title"] not in names and not (last and last[0] == row["title"]):
        return row
    c.execute("UPDATE bot_files SET title=? WHERE id=?", (heading, row["id"]))
    file_library.retitle(c, row["id"], heading)
    H.event(c, actor, TITLED, row["id"], {"title": heading})
    return c.execute("SELECT * FROM bot_files WHERE id=?", (row["id"],)).fetchone()


def readable_titles(c, auth, who, pinned):
    """{(file id, version): the file's title} of the pinned page versions in `pinned` that `who` may read, each through
    the check page_refs_readable makes (page_ref_denials, then version_refusal), with the files, their versions and
    what file_visible reads loaded together (prime_visible) rather than once a page."""
    pinned = sorted({(str(f), int(v)) for f, v in pinned})
    if not pinned:
        return {}
    rows = {
        r["id"]: r
        for r in c.execute(f"SELECT * FROM bot_files WHERE id IN {ANY_OF}", (json.dumps([f for f, _ in pinned]),))
    }
    prime_visible(c, list(rows.values()))  # first: page_ref_denials asks file_visible of a restricted page
    denied = page_ref_denials(c, auth, who, [f"page:{f}@{v}" for f, v in pinned])
    stored = {
        (r["file_id"], r["version"]): r
        for r in c.execute(
            "SELECT v.*,b.digest AS blob_digest,b.content_type FROM bot_file_versions v JOIN blobs b ON b.id=v.blob_id "
            f"WHERE v.file_id IN {ANY_OF}",
            (json.dumps([f for f, _ in pinned]),),
        )
    }
    # What page_blob_visible reads of each version's blob: the pages it holds, and their rows.
    held = page_identities(c, sorted({stored[k]["blob_id"] for k in pinned if k in stored}))
    page_rows(c, sorted({fid for found in held.values() for fid in found}))
    # A title that is only a file name, this version's or an older one's ("draft-1.html"), names nothing: left out.
    names = defaultdict(set)
    for (fid, _), r in stored.items():
        names[fid].add(r["name"])

    def readable(f, v):
        return (f, v) in stored and version_refusal(c, auth, who, rows[f], v, stored[(f, v)]) is None

    # The title is the file's now: shown for an older version only to a reader of the current one too, whose newer
    # name it may be.
    return {
        (f, v): rows[f]["title"]
        for f, v in pinned
        if f in rows
        and f not in denied
        and rows[f]["title"] not in names[f]
        and readable(f, v)
        and (v == rows[f]["current_version"] or readable(f, rows[f]["current_version"]))
    }


def readable_earlier(c, auth, who, entry):
    """A `to_leave` entry with the page it shows from an earlier stage (task_calls.earlier_page) taken out unless
    `who` may read it in full (page_refs_readable): a reader who may not open it gets no reference to it, and the OK
    shows the task's text. The entry is changed in place and returned."""
    earlier = (entry or {}).get("earlier") if isinstance(entry, dict) else None
    if earlier and not page_refs_readable(c, auth, who, earlier["source"]):
        del entry["earlier"]
    return entry


def page_event_readable(c, auth, who, target, detail):
    data = H._json(detail, {}) if isinstance(detail, str) else detail
    if page_ref_denials(c, auth, who, [target, data]):
        return False
    names_audience = isinstance(data, dict) and (
        any(k in data for k in ("before", "after", "requester")) or isinstance(data.get("added"), dict)
    )
    # Audience-change details remain restricted to managers, including on tombstones.
    row = c.execute(
        "SELECT f.* FROM bot_files f LEFT JOIN pages p ON p.file_id=f.id WHERE f.id=? AND (p.file_id IS NOT NULL OR ?)",
        (target, int(names_audience)),
    ).fetchone()
    cache = {}
    if row and not (
        file_visible(c, auth, who, row, cache) if auth else page_audience_visible(c, auth, who, row, cache)
    ):
        return False
    if row and names_audience:
        from . import pages

        return pages.may_manage(c, auth, who, row)
    return True


def page_reference(value):
    """One file identity, versioned attachment, pin, page route or absolute app page URL."""
    if not isinstance(value, str):
        return None
    # Every form holds "file-", or an escape that unquotes to it, or a tab, CR or LF that urlsplit drops from it.
    if "file-" not in value and "%" not in value and "\t" not in value and "\r" not in value and "\n" not in value:
        return None
    try:
        value = unquote(value)
        url = urlsplit(value)
        if url.scheme in ("http", "https"):
            value = "#" + url.fragment if url.fragment else url.path
        match = re.fullmatch(
            r"(?:page:|#/page/|/(?:api/(?:v2/)?)?(?:pages|files)/)?"
            r"(file-[^/?#@\s]{24})(?:@\d+|/(?:versions(?:/\d+)?|meta|thumb|poster|activity))?(?:[?][^#]*)?",
            value,
        )
        return match[1] if match else None
    except ValueError:
        return None


def _plain_name(part):
    """The candidate identity `_names` reads from `part` when it can be told without parsing (perf P08), else None.
    Most text in an answer is an id, a time, an actor or a sentence: with no "/", escape, page id, JSON or web scheme
    in it, unquote, urlsplit and the path prefixes change nothing, so the candidate is the text up to its first "?" or
    "@", after a page:, file: or blob: prefix. Anything else takes the full parse."""
    if "/" in part or "%" in part or "file-" in part or part.startswith(("{", "[")):
        return None
    if ":" in part:
        # urlsplit strips leading controls and spaces and drops tabs and newlines before it reads a scheme.
        if part[0] <= " " or "\t" in part or "\r" in part or "\n" in part:
            return None
        if part.partition(":")[0].lower() in ("http", "https"):
            return None
        if part.startswith(("page:", "file:", "blob:")):
            part = part[5:]
    return part.partition("?")[0].partition("@")[0]


# A string's scan is a pure function of its text, so it is kept across reads: one read primes and checks the same
# ids, actors and refs many times (a long task: about 9,000 strings, under 500 distinct). Long strings are scanned
# each time, so the cache holds at most CACHED_SCANS short ones. Nothing about a reader or a snapshot belongs in it.
CACHED_SCANS, CACHED_LENGTH = 8192, 512


@functools.lru_cache(maxsize=CACHED_SCANS)
def _cached_string_names(part):
    return _string_names(part)


def _string_names(part):
    """(the file ids `part` names outright, ((candidate identity, file ids or None), ...)) for one string, JSON text
    inside it included. None stands for the file ids of the structure around the string."""
    plain = _plain_name(part)
    if plain is not None:
        return frozenset(), ((plain, None),)
    found, names = set(), []
    fid = page_reference(part)
    if fid:
        found.add(fid)
    candidate = unquote(part)
    try:
        url = urlsplit(candidate)
        if url.scheme in ("http", "https"):
            candidate = url.path
        candidate = re.sub(r"^/(?:api/(?:v2/)?)?files/", "", candidate)
        candidate = re.sub(r"^(?:page|file|blob):", "", candidate)
        names.append((re.split(r"[/?@]", candidate, maxsplit=1)[0], None))
    except ValueError:
        pass
    if part.startswith(("{", "[")):
        _collect(H._json(part, None), None, found, names)
    return frozenset(found), tuple(names)


def _collect(part, explicit, found, names):
    if isinstance(part, str):
        named, candidates = (_cached_string_names if len(part) <= CACHED_LENGTH else _string_names)(part)
        if named:
            found.update(named)
        for candidate, ids in candidates:
            names.append((candidate, explicit if ids is None else ids))
    elif isinstance(part, dict):
        if part.get("file") or part.get("file_id") or part.get("page") or part.get("page_id"):
            ids = (page_reference(part.get(key)) for key in ("file", "file_id", "page", "page_id"))
            explicit = frozenset(fid for fid in ids if fid) or explicit
        for child in part.values():
            if child is not None:
                _collect(child, explicit, found, names)
    elif isinstance(part, (list, tuple)):
        for child in part:
            _collect(child, explicit, found, names)


def _names(value, file_ids=None):
    """The file ids `value` names outright, and every (candidate identity, the file ids its structure names) in it."""
    found, names = set(), []
    _collect(value, file_ids, found, names)
    return found, names


def page_references(value, c=None, *, file_ids=None, seen=None):
    """Resolve file, version, blob and digest identities through one recognizer on every transport. Every candidate in
    `value` is gathered first and looked up in one batch, so a response naming many pages costs no more statements.
    The candidates are added to the set `seen`, for a caller that needs them too."""
    if c is not None and _primed_names_none(c, value):
        return set()
    found, names = _names(value, file_ids)
    if c is None or not names:
        return found
    candidates = {candidate for candidate, _ in names}
    if seen is not None:
        seen |= candidates
    aliases = page_identities(c, candidates)
    if not aliases:
        return found

    # A structured live version identifies its own bytes; matching digests on unrelated pages do not.
    def narrowed(candidate, explicit):
        resolved = aliases.get(candidate, ())
        return bool(resolved and explicit and not set(resolved).issubset(explicit) and DIGEST.fullmatch(candidate))

    asked = {(fid, candidate) for candidate, explicit in names if narrowed(candidate, explicit) for fid in explicit}
    live = set()
    if asked:
        for r in c.execute(
            "SELECT v.file_id,v.digest,v.source_digest FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id "
            f"WHERE f.state<>'deleted' AND v.file_id IN {ANY_OF}",
            (json.dumps(sorted({fid for fid, _ in asked})),),
        ):
            live.update({(r[0], r[1]), (r[0], r[2])} & asked)
    for candidate, explicit in names:
        resolved = aliases.get(candidate, ())
        if narrowed(candidate, explicit):
            mine = {fid for fid in explicit if (fid, candidate) in live}
            if mine:
                resolved = set(resolved) & mine
        found.update(resolved)
    return found


def deleted_page_refs(c, ids):
    """Which of these ids are retained page tombstones, which deny every saved reference, even for managers. Read by
    primary key for only these ids, and kept for the rest of this snapshot."""
    memo = _memo(c, "deleted_page_refs")
    if wanted := _missing(memo, ids):
        arg, found = json.dumps(wanted), set()
        try:
            for r in c.execute(
                f"SELECT file_id FROM pages WHERE deleted_at IS NOT NULL AND file_id IN {ANY_OF} "
                f"UNION SELECT id FROM bot_files WHERE state='deleted' AND lower(mime) LIKE 'text/html%' "
                f"AND id IN {ANY_OF}",
                (arg, arg),
            ):
                found.add(r[0])
        except sqlite3.OperationalError as exc:
            _no_table(exc, "no such column")
        # Only a finished read says "not a tombstone": a failed one leaves these ids to be read again.
        memo.update(dict.fromkeys(wanted, False))
        memo.update(dict.fromkeys(found, True))
    return {i for i in ids if isinstance(i, str) and memo.get(i)}


def prime_page_references(c, values):
    """Look up together every identity these values name, and the tombstones and audiences of the pages they find, so
    checking each value afterwards (page_references, page_ref_denials, readable_page_refs) reads nothing more: a list
    of messages, comments or events costs one lookup, not one per item."""
    # Only the candidates and the ids named outright matter here, not which structure named them: each distinct
    # string is scanned once, however many of these values repeat it.
    found, candidates, strings = set(), set(), set()
    stack: list[Iterable[object]] = [list(values)]
    while stack:
        for child in stack.pop():
            if isinstance(child, str):
                strings.add(child)
            elif isinstance(child, dict):
                stack.append(child.values())
            elif isinstance(child, (list, tuple)):
                stack.append(child)
    # One read primes the same messages several times (task_privacy.prime_messages per page of a long task): a string
    # this snapshot primed already is skipped, so each is scanned and looked up once per read. Each primed string
    # records whether it names a page, which lets page_references answer a value naming none without its scan.
    primed = _memo(c, "primed_page_strings")
    fresh = {}
    for text in strings - primed.keys():
        named, names = (_cached_string_names if len(text) <= CACHED_LENGTH else _string_names)(text)
        fresh[text] = (named, [candidate for candidate, _ in names])
        found.update(named)
        candidates.update(fresh[text][1])
    if not fresh:
        return
    aliases = page_identities(c, candidates) if candidates else {}
    found.update(fid for ids in aliases.values() for fid in ids)
    if found:
        deleted_page_refs(c, found)
        restricted_page_rows(c, found)
        prime_visible(c, list(page_rows(c, found).values()))  # page_ref_denials checks every page with file_visible
    for text, (named, names) in fresh.items():
        primed[text] = bool(named) or any(candidate in aliases for candidate in names)


def _primed_names_none(c, value):
    """Whether every string in `value` was primed in this snapshot and none of them names a page."""
    primed = _memo(c, "primed_page_strings")
    if not primed:
        return False
    stack: list[Iterable[object]] = [[value]]
    while stack:
        for child in stack.pop():
            if isinstance(child, str):
                if primed.get(child) is not False:
                    return False
            elif isinstance(child, dict):
                stack.append(child.values())
            elif isinstance(child, (list, tuple)):
                stack.append(child)
    return True


def page_ref_denials(c, auth, who, refs, cache=None):
    """{page id: its placeholder label} for each page `refs` name that `who` may not open. `cache` is file_visible's, for
    one read by `who` (a page of messages)."""
    return _denied_pages(c, auth, who, page_references(refs, c), cache)


def _denied_pages(c, auth, who, ids, cache):
    if not ids:
        return {}
    from . import relationship_runs, teammate_access

    relationship = who.actor == relationship_runs.ACTOR
    # Every page, not only one with an audience of its own: a page whose privacy is inherited from where it was written
    # (a chat, a task) can be named in a thread its readers cannot open it from (thread_api.shared_files).
    pages = page_rows(c, ids)
    if auth:
        prime_visible(c, list(pages.values()), auth=auth, who=who)
    cache = {} if cache is None else cache
    bound = relationship_runs.scope(c, who.attempt_id) if relationship and not auth else None
    sponsor = teammate_access._viewer_for(c, bound.sponsor) if bound else None

    def visible(row):
        if auth:
            return file_visible(c, auth, who, row, cache)
        if relationship:
            return (
                sponsor is not None
                and relationship_runs.page_matches(c, bound, row)
                and page_audience_visible(c, None, sponsor, row, cache)
            )
        return page_audience_visible(c, None, who, row, cache)

    deleted = deleted_page_refs(c, ids)
    return {
        fid: "A deleted page" if fid in deleted else "A page you can't open"
        for fid in ids
        if fid in deleted or (fid in pages and not visible(pages[fid]))
    }


REMOVED_LABELS = ("A page you can't open", "A deleted page")


def _marked(value):
    """Whether `value` holds a removed page's placeholder, or an ask's answers or options whose labels may name a page
    (an option with no source or file): then readable_page_refs cleans it even when it names no denied page. One walk
    without recursion, as most answers hold neither."""
    stack = [value]
    while stack:
        part = stack.pop()
        if isinstance(part, dict):
            if (
                part.get("removed") is True
                and part.get("label") in REMOVED_LABELS
                or isinstance(part.get("answers"), dict)
                or (options := part.get("options"))
                and any(
                    not option.get("source") and not option.get("file")
                    for option in options
                    if isinstance(option, dict)
                )
            ):
                return True
            part = part.values()
        elif not isinstance(part, list):
            continue
        for child in part:
            if isinstance(child, (dict, list)):
                stack.append(child)
    return False


def _may_change(value, denied, denied_names):
    """Whether readable_page_refs' `clean` could change `value`, one item of a list: it names a denied page, or holds
    what `clean` reads by more than the names in it (a placeholder, labels that may be a hidden page's title, and
    stored JSON, spaces before it included). False only when `clean` would give an equal copy."""
    stack = [value]
    while stack:
        part = stack.pop()
        if isinstance(part, str):
            if part.startswith(("{", "[", " ", "\t", "\n", "\r")):
                return True
            if not denied:
                continue
            named, names = (_cached_string_names if len(part) <= CACHED_LENGTH else _string_names)(part)
            if not denied.keys().isdisjoint(named) or any(candidate in denied_names for candidate, _ in names):
                return True
        elif isinstance(part, dict):
            if part.get("removed") is True or part.get("options") or part.get("recommend"):
                return True
            if isinstance(part.get("answers"), dict):  # an empty one too: `clean` reads the `not` beside it
                return True
            stack.extend(part.values())
        elif isinstance(part, (list, tuple)):
            stack.extend(part)
    return False


def _removed_page(value):
    if isinstance(value, dict):
        return (
            value.get("removed") is True
            and value.get("label") in REMOVED_LABELS
            or any(_removed_page(v) for v in value.values())
        )
    return isinstance(value, list) and any(_removed_page(v) for v in value)


def readable_page_refs(c, auth, who, refs, *, task_id=None, cache=None):
    """Remove the entire metadata object of a denied page, even on undecorated message transports. `cache` is
    file_visible's, for one read by `who`."""
    original = refs
    refs = H._json(refs, {}) if isinstance(refs, str) else refs
    seen = set()
    denied = _denied_pages(c, auth, who, page_references(refs, c, seen=seen), cache)

    if not denied and not _marked(refs):
        return original

    def hidden_titles(tid):
        if not isinstance(tid, str) or not tid:
            return set()

        def build():
            try:
                rows = {
                    r["id"]: dict(r)
                    for r in c.execute(
                        "SELECT f.* FROM bot_files f JOIN pages p ON p.file_id=f.id WHERE f.task_id=? "
                        # Every file's bot is a bots row (a foreign key; bots are never deleted), so the scope is
                        # found through the (bot_id, scope, identity) key rather than by reading every file.
                        "UNION SELECT f.* FROM bot_files f JOIN pages p ON p.file_id=f.id "
                        "WHERE f.bot_id IN (SELECT id FROM bots) AND f.scope=?",
                        (tid, "task:" + tid),
                    )
                }
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                return set()
            attached = {
                r[0]
                for r in c.execute(
                    "SELECT v.file_id FROM task_assets a JOIN bot_file_versions v "
                    "ON v.blob_id=a.blob_id WHERE a.task_id=?",
                    (tid,),
                )
            }
            if file_library.has_pins(c):
                attached.update(
                    r[0]
                    for r in c.execute(
                        "SELECT substr(item,6) FROM pins WHERE place=? AND item LIKE 'page:%'", ("task:" + tid,)
                    )
                )
            rows.update(page_rows(c, attached - rows.keys()))
            shown = [row for row in rows.values() if row["state"] != "deleted"]
            # One batch for all of the task's pages; each check below then reads what it found.
            page_identities(c, {row["id"] for row in shown})
            deleted_page_refs(c, {row["id"] for row in shown})
            return {row["title"] for row in shown if page_ref_denials(c, auth, who, row["id"])}

        return read_cache.value(
            c, ("hidden_page_titles", who.actor, who.role, getattr(who, "task_actor", ""), tid, auth is not None), build
        )

    # Every identity in `refs` that names a denied page, looked up once: `clean` checks each string of a task list (tens
    # of thousands), and only a value holding one of these needs page_references to say which page it names.
    aliases = page_identities(c, seen) if denied else {}
    denied_names = {candidate for candidate, ids in aliases.items() if ids & denied.keys()}

    def denied_in(value, file_ids=None):
        """The denied pages `value` names: page_references(value) & denied, without its lookup when there are none."""
        if not denied:
            return set()
        found, names = _names(value, file_ids)
        if denied.keys().isdisjoint(found) and denied_names.isdisjoint(candidate for candidate, _ in names):
            return set()
        return page_references(value, c, file_ids=file_ids) & denied.keys()

    def rejected(value):
        return _removed_page(value) or bool(denied_in(value))

    # It is handed itself: a function that names itself is a cycle, and would keep this read's rows until the cyclic
    # collector ran.
    def clean(clean, value, parent="", tid=task_id, context=None):
        if isinstance(value, dict):
            carried = H._json(value.get("refs"), {}) or {}
            carried = carried if isinstance(carried, dict) else {}
            tid = H.refs_task_id(carried) or H.refs_task_id(value) or value.get("task_id") or tid
            if "owner_id" in value and "title" in value:
                tid = value.get("id") or tid
            context = {
                fid for key in ("file", "file_id", "page", "page_id") if (fid := page_reference(value.get(key)))
            } or context
            if (
                rejected(value.get("source"))
                or parent == "options"
                and not value.get("source")
                and not value.get("file")
                and value.get("label") in hidden_titles(tid)
                or parent == "recommend"
                and not value.get("source")
                and value.get("do") in hidden_titles(tid)
            ):
                return None if parent == "recommend" else {"removed": True, "label": "A page you can't open"}
            plain = {k: v for k, v in value.items() if isinstance(v, str) and not v.startswith(("{", "["))}
            if direct := denied_in(plain, context):
                return {"removed": True, "label": denied[sorted(direct)[0]]}
            # The plain strings were all checked just above, in this same context.
            shown = {k: v if k in plain else clean(clean, v, k, tid, context) for k, v in value.items()}
            if isinstance(value.get("label_sources"), dict):
                shown["label_sources"] = {
                    qid: {label: source for label, source in sources.items() if not rejected(source)}
                    for qid, sources in value["label_sources"].items()
                }
            if isinstance(value.get("answers"), dict):
                sources = value.get("label_sources", {})
                for key in ("answers", "not"):
                    if isinstance(value.get(key), dict):
                        shown[key] = {
                            qid: [
                                label
                                for label in picks
                                if not (
                                    rejected(sources.get(qid, {}).get(label))
                                    or label not in sources.get(qid, {})
                                    and label in hidden_titles(tid)
                                )
                            ]
                            for qid, picks in value[key].items()
                        }
            answer = carried.get("answer", {})
            shown_refs = H._json(shown.get("refs"), {}) or {}
            shown_answer = shown_refs.get("answer", {}) if isinstance(shown_refs, dict) else {}
            # Looked up in full, not by denied_in: JSON after leading spaces is read here but not by the scan behind it.
            carried_sources = carried.get("body_sources")
            if (
                rejected(value.get("body_sources"))
                or carried_sources
                and (_removed_page(carried_sources) or page_references(carried_sources, c) & denied.keys())
                or answer.get("answers") != shown_answer.get("answers")
                or answer.get("not") != shown_answer.get("not")
            ):
                for key in ("body", "text", "note", "old", "new", "title", "name", "recommend", "other"):
                    if key in shown:
                        shown[key] = "A page you can't open"
            return shown
        if isinstance(value, list):
            return [clean(clean, v, parent, tid, context) for v in value]
        if isinstance(value, str) and value.startswith(("{", "[")):
            return readable_page_refs(c, auth, who, value, task_id=tid, cache=cache)
        if isinstance(value, str) and (direct := denied_in(value, context)):
            return {"removed": True, "label": denied[sorted(direct)[0]]}
        return value

    if isinstance(refs, list):  # an item `clean` would only copy is returned as it is
        shown = [clean(clean, v) if _may_change(v, denied, denied_names) else v for v in refs]
    else:
        shown = clean(clean, refs)
    return encode(shown) if isinstance(original, str) else shown


def retain_page_label_sources(c, row, task_ids=None):
    """Before deletion erases a title, or an unlink drops the legacy pin that lists the page on a task, link legacy
    exact-title labels on this page's tasks (or on `task_ids` alone) to its identity, so redaction still finds them."""
    if task_ids is None:
        task_ids = {
            r[0]
            for r in c.execute(
                "SELECT a.task_id FROM task_assets a JOIN bot_file_versions v ON v.blob_id=a.blob_id WHERE v.file_id=?",
                (row["id"],),
            )
        }
        if file_library.has_pins(c):
            task_ids.update(
                r[0]
                for r in c.execute(
                    "SELECT substr(place,6) FROM pins WHERE item=? AND place LIKE 'task:%'", ("page:" + row["id"],)
                )
            )
        if row["task_id"]:
            task_ids.add(row["task_id"])
    if not task_ids:
        return
    source = {"file": row["id"]}

    def annotate(value):
        changed = False
        if isinstance(value, dict):
            if value.get("do") == row["title"] and not value.get("source"):
                value["source"] = source
                changed = True
            for option in value.get("options") or []:
                if isinstance(option, dict) and option.get("label") == row["title"] and not option.get("source"):
                    option["source"] = source
                    changed = True
            if isinstance(value.get("answers"), dict):
                for qid, picks in value["answers"].items():
                    if row["title"] in picks or row["title"] in value.get("not", {}).get(qid, []):
                        value.setdefault("label_sources", {}).setdefault(qid, {})[row["title"]] = source
                        changed = True
            for child in list(value.values()):
                changed = annotate(child) or changed
        elif isinstance(value, list):
            for child in value:
                changed = annotate(child) or changed
        return changed

    for message in c.execute(
        "SELECT id,refs FROM messages WHERE conversation_id IN "
        "(SELECT conversation_id FROM tasks WHERE id IN (SELECT value FROM json_each(?))) "
        "OR json_extract(refs,'$.task') IN (SELECT value FROM json_each(?))",
        (encode(sorted(task_ids)), encode(sorted(task_ids))),
    ).fetchall():
        refs = H._json(message["refs"], {}) or {}
        if annotate(refs):
            if refs.get("answer"):
                _, refs = H.sourced_text(None, [source], refs)
            c.execute("UPDATE messages SET refs=? WHERE id=?", (encode(refs), message["id"]))


# ----------------------------------------------------------------------------- a task's file versions
def file_version(c, task_id, fid, number, *, auth=None, who=None):
    """One version of a file on a task, or 404. With `who`, only one the caller may open."""
    if who is not None:
        file = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        if (file and not file_visible(c, auth, who, file, {})) or (
            not file and not page_blob_visible(c, auth, who, fid)
        ):
            raise Problem("not_found", "File version not found on this task", 404)
    row = c.execute(
        "SELECT v.* FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id "
        "WHERE f.task_id=? AND v.file_id=? AND v.version=?",
        (task_id, fid, number),
    ).fetchone()
    if row:
        return dict(row)
    # A plain attachment is version 1.
    if number == 1:
        row = c.execute(
            "SELECT b.* FROM blobs b JOIN task_assets a ON a.blob_id=b.id WHERE a.task_id=? AND b.id=?", (task_id, fid)
        ).fetchone()
        if row:
            return {**dict(row), "actor": row["owner"], "mime": row["content_type"], "version": 1}
    raise Problem("not_found", "File version not found on this task", 404)


def comment_file(c, auth, files, who, task_id, fid, number):
    """The (file id, version) a comment attaches. A person may also attach a chat file they can open (`<id>@1`):
    the task gets its own copy of the same bytes through the task-file service, so the task's readers open it
    through the task, and the chat file's own access and lifetime stay as they were."""
    try:
        return fid, file_version(c, task_id, fid, number, auth=auth, who=who)
    except Problem:
        # A person's own chat upload is also a versioned file in that chat (backend/visuals.py); any other file's
        # bytes are shared by that file's id, never by its blob's.
        if (
            number != 1
            or who.role not in ("owner", "human")
            or c.execute(
                "SELECT 1 FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id WHERE v.blob_id=? "
                "AND f.identity NOT LIKE 'chat-file:%'",
                (fid,),
            ).fetchone()
        ):
            raise
    from .media import blob_for

    try:
        source = blob_for(c, auth, who, fid)
    except Problem:
        raise Problem("not_found", "File version not found on this task", 404) from None
    # Sharing the same file again points at the copy already on the task.
    same = c.execute(
        "SELECT v.file_id,v.version FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id "
        "WHERE f.task_id=? AND f.archived=0 AND v.digest=? AND v.name=? ORDER BY v.version DESC LIMIT 1",
        (task_id, source["digest"], source["name"]),
    ).fetchone()
    if same:
        return same["file_id"], file_version(c, task_id, same["file_id"], same["version"], auth=auth, who=who)
    item = register(c, who, source["digest"], source["size"], source["name"], source["content_type"])
    copy = files.publish_task_deliverable(c, who, task_id, item, source["digest"])
    c.execute("INSERT INTO task_assets VALUES(?,?)", (task_id, item["id"]))
    current = c.execute("SELECT current_version FROM bot_files WHERE id=?", (copy,)).fetchone()[0]
    file_added(c, who, task_id, item, current)
    return copy, file_version(c, task_id, copy, current)


def file_added(c, who, task_id, item, number, poster=None, *, document=None):
    """What a file added to a task records, uploaded or shared from a chat: the task's own "file" activity line (a
    "document" line naming it for a task's document), the task.file audit event and the preview worker's row. The
    caller wakes the media worker once it commits."""
    provenance = {"file": item["id"], "version": number}
    if pages := page_references(item["id"], c):
        provenance["page_files"] = sorted(pages)
    name, data = H.sourced_text(document or item["name"], [provenance], provenance)
    note = "" if number == 1 else f"version {number}"
    H._task_event(c, task_id, who.actor, "document" if document else "file", None, name, note, data=data)
    H.event(c, who.actor, "task.file", task_id, {**data, "name": name, "size": item["size"]})
    c.execute("INSERT OR IGNORE INTO blob_media(blob_id,poster_blob_id) VALUES(?,?)", (item["id"], poster))


def _review_view(c, actor, note, comment_id):
    if comment_id and not privacy.message_readable(c, actor, H.message(c, comment_id)):
        note = comment_id = None
    return {"note": note, "comment_id": comment_id}


def version_review(c, fid, number, *, actor):
    """A file version's note and the comment it came with, as far as `actor` may read them."""
    row = c.execute("SELECT * FROM task_file_reviews WHERE file_id=? AND version=?", (fid, number)).fetchone()
    return _review_view(c, actor, row["note"], row["comment_id"]) if row else {"note": None, "comment_id": None}


TASK_UPLOAD_SERIES_SQL = (
    "SELECT f.*,p.file_id IS NOT NULL AS is_page FROM bot_files f JOIN bot_file_versions v "
    "ON v.file_id=f.id AND v.version=f.current_version LEFT JOIN pages p ON p.file_id=f.id "
    "WHERE f.task_id=? AND f.archived=0 AND v.name=? AND NOT EXISTS "
    "(SELECT 1 FROM page_links l WHERE l.page_id=f.id AND l.target=? AND l.role NOT IN ('writer','related')) "
    "ORDER BY f.last_activity_at DESC"
)

# The file on this task an upload names as the one it replaces.
TASK_REPLACE_SQL = (
    "SELECT f.*,p.file_id IS NOT NULL AS is_page FROM bot_files f LEFT JOIN pages p ON p.file_id=f.id "
    "WHERE f.id=? AND f.task_id=? AND f.state<>'deleted'"
)

# A stored file kept on its task (task_scoped below), by its id or the blob id of one of its versions: what a task
# participant archives and restores.
TASK_SCOPED_SQL = (
    "SELECT * FROM bot_files WHERE task_id IS NOT NULL AND state<>'deleted' AND locator='tico_blob' "
    "AND scope='task:'||task_id AND (id=? OR id IN (SELECT file_id FROM bot_file_versions WHERE blob_id=?)) "
    "ORDER BY id=? DESC,last_activity_at DESC LIMIT 1"
)

TASK_VERSIONS_SQL = (
    "SELECT v.*,r.note,r.comment_id FROM json_each(?) ids JOIN bot_file_versions v ON v.file_id=ids.value "
    "AND v.version>=CASE WHEN ? > 0 THEN coalesce((SELECT older.version FROM bot_file_versions older "
    "WHERE older.file_id=ids.value ORDER BY older.version DESC LIMIT 1 OFFSET ?),0) ELSE 0 END "
    "LEFT JOIN task_file_reviews r ON r.file_id=v.file_id AND r.version=v.version ORDER BY v.file_id,v.version DESC"
)


# Each file's current version alone (its newest when the current one has no row, as task_listing falls back), with its
# review: a task's listing that leaves the versions before it to the file.
TASK_CURRENT_VERSIONS_SQL = (
    "SELECT v.*,r.note,r.comment_id FROM json_each(?) ids JOIN bot_files f ON f.id=ids.value "
    "JOIN bot_file_versions v ON v.file_id=f.id AND v.version=coalesce((SELECT o.version FROM bot_file_versions o "
    "WHERE o.file_id=f.id AND o.version=f.current_version),(SELECT max(o.version) FROM bot_file_versions o "
    "WHERE o.file_id=f.id)) "
    "LEFT JOIN task_file_reviews r ON r.file_id=v.file_id AND r.version=v.version ORDER BY v.file_id"
)


def task_file_versions(c, actor, file_ids, *, limit, current_only=False):
    """Batch the latest version rows and their reviews for a task's visible files. `current_only`: each file's
    current version alone."""
    if not file_ids:
        return {}
    ids = json.dumps(sorted(set(file_ids)))
    if current_only:
        rows = c.execute(TASK_CURRENT_VERSIONS_SQL, (ids,)).fetchall()
    else:
        rows = c.execute(TASK_VERSIONS_SQL, (ids, limit, max(0, limit - 1))).fetchall()
    H.prime_messages(c, {v["comment_id"] for v in rows if v["comment_id"]})
    out = defaultdict(list)
    for v in rows:
        out[v["file_id"]].append({**dict(v), **_review_view(c, actor, v["note"], v["comment_id"])})
    return out


def task_listing_query(task_id, all_pages, file_id=None):
    from . import page_links

    membership, params = "f.task_id=?", (task_id,)
    if all_pages:
        membership = "f.id IN (" + page_links.TASK_FILE_IDS + ")"
        params += ("task:" + task_id,) * 2
    if file_id is not None:
        membership += " AND f.id=?"
        params += (file_id,)
    return (
        "SELECT f.*,p.file_id AS page_id,p.archived AS page_archived FROM bot_files f "
        "LEFT JOIN pages p ON p.file_id=f.id AND p.deleted_at IS NULL "
        "WHERE f.locator='tico_blob' AND f.current_version>0 AND "
        + membership
        + " ORDER BY f.last_activity_at DESC,f.id DESC",
        params,
    )


def edit_file_version(c, auth, who, task_id, fid, number, body):
    """Whoever added a file version changes its note. A question about it is an ask on the task (`tico task ask`)."""
    auth.task(c, who, task_id, tags=False)
    H._writer(c, who.actor, task_id=task_id)
    version = file_version(c, task_id, fid, number, auth=auth, who=who)
    if version["actor"] != who.actor:
        raise Problem("forbidden", "Only whoever added this version may edit its note", 403)
    c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task_id))
    c.execute("INSERT OR IGNORE INTO task_file_reviews(file_id,version) VALUES(?,?)", (fid, number))
    if "note" in body.model_fields_set:
        c.execute("UPDATE task_file_reviews SET note=? WHERE file_id=? AND version=?", (body.note, fid, number))
    return version_review(c, fid, number, actor=privacy.actor(who))


class Files:
    def __init__(self, app, store, auth, blobs, mutate):
        self.app, self.store, self.auth, self.blobs, self.mutate = app, store, auth, blobs, mutate

    # ------------------------------------------------------------------ who and where
    def actor_of(self, who, bot):
        return "bot:" + bot if who.role == "runner" else who.actor

    def writer_bot(self, c, who, given=""):
        """The bot a write is for: the authenticated bot, or the bot a runner ran a turn for."""
        if who.via == "assistant" and who.attempt_id:
            return self.store.settings.assistant_bot
        if who.role == "bot":
            return H.actor_id(who.actor)
        if who.role == "runner":
            given = (H.resolve_bot(c, given) or {}).get("id", given)
            if not given or not H.bot(c, given):
                raise Problem("not_found", "Bot not found", 404)
            return H.actor_id(given)
        raise Problem("forbidden", "Only a bot, or the computer running it, publishes files", 403)

    def turn_context(self, c, who, bot, attempt_id):
        """(conversation id, task id) the turn ran in; a runner may only name an attempt it ran."""
        if who.role == "bot":
            attempt_id = attempt_id if who.agent else who.attempt_id
        if not attempt_id:
            return None, None
        row = c.execute(
            "SELECT a.runner_id,m.id AS mid,m.conversation_id FROM attempts a "
            "JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
            "WHERE a.id=? AND a.bot_id=?",
            (attempt_id, bot),
        ).fetchone()
        if not row or (who.role == "runner" and row["runner_id"] != who.runner_id):
            raise Problem("forbidden", "That turn is not this computer's", 403)
        message, conversation = H.message(c, row["mid"]), H.conversation(c, row["conversation_id"])
        if not privacy.attempt_readable(c, "bot:" + bot, attempt_id):
            raise Problem("privacy", "This bot can no longer read the task for this turn", 403)
        return row["conversation_id"], H.message_task_id(message, conversation)

    def write_turn(self, c, who, bot, fields):
        """Validate the publishing turn before using its provenance, even when the file already exists."""
        attempt = who.attempt_id if who.role == "bot" and not who.agent else str(fields.get("attempt") or "")
        if attempt:
            request = c.execute(
                "SELECT m.refs FROM attempts a JOIN jobs j ON j.id=a.job_id "
                "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
                (attempt,),
            ).fetchone()
            if request and "make_page" in (H._json(request["refs"], {}) or {}):
                raise Problem("forbidden", "Make page publishes as the person who asked", 403)
        conversation, turn_task = self.turn_context(c, who, bot, attempt)
        H._writer(c, self.actor_of(who, bot), task_id=turn_task, attempt_id=attempt)
        return conversation, turn_task, attempt

    def target(self, c, who, bot, fields):
        """(scope, task id, conversation id, attempt id) for a write. Never chosen by a parameter alone:
        a task must be one this bot may see, and bot-wide is refused from inside a chat."""
        if who.via == "assistant":
            from .assistant import make_page_task

            task = str(fields.get("task") or "").strip()
            message = make_page_task(c, self.auth, who, task)
            if fields.get("scope") not in (None, "", "task"):
                raise Problem("validation", "Make page is filed on its task", 422)
            return "task:" + task, task, message["conversation_id"], who.attempt_id
        conversation, turn_task, attempt = self.write_turn(c, who, bot, fields)
        task = str(fields.get("task") or "").strip()
        wanted = str(fields.get("scope") or "").strip()
        if wanted not in ("", "task", "bot"):
            raise Problem("validation", "scope is task or bot", 422)
        if who.role == "runner":
            task, wanted = "", ""  # what the runner publishes stays where the turn ran
        if task:
            acting = (
                who if who.role == "bot" else Identity("bot:" + bot, "bot", runner_id=who.runner_id, attempt_id=attempt)
            )
            self.auth.task(c, acting, task, tags=False)
            H._writer(c, self.actor_of(who, bot), task_id=task, attempt_id=attempt)
        if wanted == "bot":
            if (
                (task or turn_task)
                and H.task_private(c, H.task_untagged(c, task or turn_task))
                or attempt
                and privacy.private_tasks(c, privacy.attempt_tasks(c, attempt))
            ):
                raise Problem("privacy", "Private task files stay on their task", 403)
            if conversation and not turn_task and not task:
                raise Problem("forbidden", "A bot cannot make a chat's file bot-wide; an owner promotes it", 403)
            return "bot", task or turn_task, None, attempt
        task = task or turn_task
        if task:
            return "task:" + task, task, conversation, attempt
        if conversation:
            return "conversation:" + conversation, None, conversation, attempt
        raise Problem("validation", "Say which task this is for (task) or publish it bot-wide (scope=bot)", 422)

    # ------------------------------------------------------------------ writes
    def find(self, c, bot, scope, identity):
        return c.execute(
            "SELECT * FROM bot_files WHERE bot_id=? AND scope=? AND identity=?", (bot, scope, identity)
        ).fetchone()

    def activity(
        self, c, fid, actor, action, *, attempt="", task=None, version=None, digest=None, detail=None, now=None
    ):
        c.execute(
            "INSERT INTO bot_file_activity(file_id,actor,action,attempt_id,task_id,version,digest,created_at,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (fid, actor, action, attempt or None, task, version, digest, now or H.now(), encode(detail or {})),
        )
        if task:
            c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now or H.now(), task))

    def open_row(
        self,
        c,
        *,
        bot,
        scope,
        identity,
        title,
        kind,
        mime,
        locator,
        url=None,
        provider=None,
        task,
        conversation,
        now,
        fid=None,
    ):
        row = self.find(c, bot, scope, identity)
        if row:
            return row, False
        fid = fid or new_id()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,url,provider,current_version,state,"
            "task_id,conversation_id,first_activity_at,last_activity_at) VALUES(?,?,?,?,?,?,?,?,?,?,0,'ready',?,?,?,?)",
            (fid, bot, scope, identity, title[:300], kind, mime, locator, url, provider, task, conversation, now, now),
        )
        # Found by its name at once; the background pass reads the words of a version whose caller does not index it.
        file_library.index(c, fid, 0, title[:300], "", later=True)
        return c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone(), True

    def add_version(
        self,
        c,
        *,
        bot,
        actor,
        scope,
        task,
        conversation,
        attempt,
        identity,
        title,
        name,
        mime,
        blob_id,
        digest,
        size,
        source_digest=None,
        commit="",
        repo_path="",
        explicit_title=False,
        fid=None,
        modified=None,
        existing_row=None,
        version_actor=None,
        version_time=None,
        app: str | bool | None = False,
    ):
        """One publish of bytes already in the blob store: a new file, a new version, or a no-op touch. `fid` names a new
        file's id (for a caller that writes the file's id somewhere before the file exists). `existing_row` continues
        a page by its authorized id, independently of its storage bot and filename. `modified` is when the
        content last changed at its source (content_time): the file's activity time when it is new or changed, so a
        repository published for the first time lists by when each file was written, not by when it was copied. An
        unchanged publish is no activity: it leaves the time alone, except that it may move a time that only says when
        Tico copied the current version back to when that content was written. `app` is a page publish's app
        declaration (backend/page_apps.py, None for none): a change of it is a new version, whatever the bytes; False
        (any other publish) leaves it out of the check and off the version."""
        now = H.now()
        when = version_time or content_time(modified, now) or now
        row, created = (
            (existing_row, False)
            if existing_row is not None
            else self.open_row(
                c,
                bot=bot,
                scope=scope,
                identity=identity,
                title=title or name,
                kind=BF.kind_of(name),
                mime=mime,
                locator="tico_blob",
                task=task,
                conversation=conversation,
                now=when,
                fid=fid,
            )
        )
        if not created and attempt:
            _check_owned_page_provenance(c, row["id"], attempt)
        last = c.execute(
            "SELECT * FROM bot_file_versions WHERE file_id=? AND version=?", (row["id"], row["current_version"])
        ).fetchone()
        # Bytes stored as given are compared as stored: a page published again after it was once stored cleaned
        # (before pages ran as written) is a new version, though its source is the same.
        as_given = source_digest is None or source_digest == digest
        changed = (
            created
            or last is None
            or (digest != last["digest"] if as_given else source_digest != (last["source_digest"] or last["digest"]))
            or bool(version_actor and version_actor != last["actor"])
            or bool(version_time and version_time != last["created_at"])
            or (app is not False and app != last["app"])
        )
        version = row["current_version"]
        if changed:
            version += 1
            c.execute(
                "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,source_digest,size,name,mime,commit_sha,repo_path,attempt_id,actor,created_at,media_state,page_kit,app) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
                (
                    row["id"],
                    version,
                    blob_id,
                    digest,
                    source_digest,
                    size,
                    name,
                    mime,
                    commit or None,
                    repo_path or None,
                    attempt or None,
                    version_actor or actor,
                    version_time or now,
                    kit_for(mime),
                    app or None,
                ),
            )
        action = "created" if created else "modified" if changed else "published"
        self.activity(
            c,
            row["id"],
            actor,
            action,
            attempt=attempt,
            task=task,
            version=version,
            digest=source_digest or digest,
            now=now,
        )
        fields = {"current_version": version, "state": "ready", "mime": mime, "kind": BF.kind_of(name)}
        if changed:
            fields["archived"] = 0  # new work brings a removed file back
        if explicit_title and title:
            fields["title"] = title[:300]
        if task and not row["task_id"]:
            fields["task_id"] = task
        if changed and not created:
            fields["last_activity_at"] = max(when, row["last_activity_at"])
        elif not changed and last is not None:
            fields.update(self.redated(c, row, last, when))
        c.execute(
            "UPDATE bot_files SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?", (*fields.values(), row["id"])
        )
        if changed and row["archived"]:
            list_again(c, row["id"])
        return c.execute("SELECT * FROM bot_files WHERE id=?", (row["id"],)).fetchone(), created, changed

    @staticmethod
    def redated(c, row, current, when):
        """The times that move a stored file back to when its current content was written (`when`, content_time), or {}.
        Only a time that says when Tico copied the current version moves, so only when nothing has happened since that
        copy (the last activity is the version's own time); never forward, and never before the version it replaced."""
        if not when or when >= row["last_activity_at"] or row["last_activity_at"] != current["created_at"]:
            return {}
        prior = c.execute(
            "SELECT MAX(created_at) FROM bot_file_versions WHERE file_id=? AND version<?",
            (row["id"], current["version"]),
        ).fetchone()[0]
        back = max(when, prior or "")
        if back >= row["last_activity_at"]:
            return {}
        return {"last_activity_at": back, "first_activity_at": min(row["first_activity_at"], back)}

    def dates(self, request, body):
        """A bot's computer says when the content of files it holds was written, with each file's digest and no bytes
        (POST /api/v2/files/dates): every file of that bot from that path whose current version has that digest moves
        back to that time, as an unchanged upload would move it (redated). The answer names the paths whose current
        version has the digest, which the computer then need not upload; any other path it uploads as before."""
        who = request.state.identity
        if who.via == "assistant" or who.role not in ("bot", "runner"):
            raise Problem("forbidden", "Only a bot, or the computer running it, dates its files", 403)
        with self.store.read() as c:
            bot = self.writer_bot(c, who, body.bot)
        payload = body.model_dump()

        def work(c):
            # A computer dates only for a turn it ran of this bot (turn_context refuses another computer's turn).
            attempt = who.attempt_id if who.role == "bot" and not who.agent else body.attempt
            if who.role == "runner" and not attempt:
                raise Problem("validation", "Say the turn (attempt) these files come from", 422)
            self.turn_context(c, who, bot, attempt)
            now, known, moved = H.now(), [], 0
            for item in body.files:
                relative = item.path.replace("\\", "/").strip("/")
                if not relative or ".." in relative.split("/"):
                    continue
                rows = c.execute(
                    "SELECT f.*,v.version,v.created_at AS version_at FROM bot_files f JOIN bot_file_versions v "
                    "ON v.file_id=f.id AND v.version=f.current_version "
                    "WHERE f.bot_id=? AND f.identity=? AND f.locator='tico_blob' AND v.digest=?",
                    (bot, series(bot, relative), item.digest),
                ).fetchall()
                if not rows:
                    continue
                known.append(item.path)
                when = content_time(item.modified, now)
                for row in rows:
                    times = self.redated(c, row, {"created_at": row["version_at"], "version": row["version"]}, when)
                    if times:
                        c.execute(
                            "UPDATE bot_files SET last_activity_at=?,first_activity_at=? WHERE id=?",
                            (times["last_activity_at"], times["first_activity_at"], row["id"]),
                        )
                        moved += 1
            return {"bot": bot, "known": known, "dated": moved}

        return self.write(request, who, payload, work)

    def publish_task_deliverable(self, c, who, task_id, item, digest):
        """Compatibility hook for attachment upload paths, including streaming uploads."""
        from .views import default_bot

        task = H.task_untagged(c, task_id)
        actors = (who.actor, task["owner_id"], task["requester_id"])
        bot = next((H.actor_id(a) for a in actors if H.is_bot(a)), None) or default_bot(c, self.store.settings)
        if who.role == "bot":
            try:
                BF.check_name(item["name"])
            except BF.Refused as exc:
                raise refused(exc) from exc
        fid, _ = self.attach_task(c, who, task_id, item, digest, bot)
        return fid

    def attach_task(self, c, who, task_id, item, digest, bot, *, file=None, series=True, replaces=None):
        """Continue a writable series on this task unless it is linked here as a document.
        A named document is passed as `file` after cleaning. With `series` off and no `file`, start a new series.
        `replaces` names the file to continue whatever the new name (an unversioned attachment is adopted as its v1);
        an archived one comes back with the new version."""
        row, legacy = file, None
        if replaces:
            row, legacy = self.replaced(c, who, task_id, replaces, item["content_type"])
            if row is not None and row["archived"]:
                c.execute("UPDATE bot_files SET archived=0 WHERE id=?", (row["id"],))
                self.relink(c, task_id, row["id"])
        if row is None and legacy is None and series:
            from . import page_links

            rows = c.execute(TASK_UPLOAD_SERIES_SQL, (task_id, item["name"], "task:" + task_id)).fetchall()
            row = next(
                (
                    r
                    for r in rows
                    if self.visible(c, who, r, {}) and (not r["is_page"] or page_links.may_write(c, self.auth, who, r))
                ),
                None,
            )
            if row is None:
                legacy = self.legacy_attachment(c, who, task_id, "b.name=? AND b.id<>?", (item["name"], item["id"]))
        created = row is None
        if not created and getattr(who, "attempt_id", ""):
            _check_owned_page_provenance(c, row["id"], who.attempt_id)
        if row is None:
            source = legacy or {"name": item["name"], "content_type": item["content_type"]}
            row = self.task_file_row(c, task_id, bot, source["name"], source["content_type"], legacy)
        number = row["current_version"] + 1
        self.insert_task_version(
            c,
            row["id"],
            number,
            item["id"],
            digest,
            item["size"],
            item["name"],
            item["content_type"],
            who.actor,
            H.now(),
        )
        c.execute(
            "UPDATE bot_files SET current_version=?,mime=?,last_activity_at=? WHERE id=?",
            (number, item["content_type"], H.now(), row["id"]),
        )
        # Found by its name at once, and the old version's words gone; the background pass reads the new ones.
        title = c.execute("SELECT title FROM bot_files WHERE id=?", (row["id"],)).fetchone()["title"]
        file_library.index(c, row["id"], number, title, "", later=True)
        self.activity(
            c, row["id"], who.actor, "created" if created else "modified", task=task_id, version=number, digest=digest
        )
        return row["id"], number

    def replaced(self, c, who, task_id, fid, mime):
        """The stored file kept on this task an upload replaces, or the attachment from before versioned files it
        adopts. A page takes its versions from page publish, a bot-wide file or a link is its own, a replacement keeps
        the file's type, and an attachment another task links stays as it is."""
        row = c.execute(TASK_REPLACE_SQL, (fid, task_id)).fetchone()
        legacy = None
        if row is None:
            legacy = self.legacy_attachment(c, who, task_id, "b.id=?", (fid,))
        elif not self.visible(c, who, row, {}):
            row = None
        if legacy is not None:
            current = same_type(legacy["content_type"])
        elif row is not None:
            if row["is_page"]:
                raise Problem("validation", "A page takes its new version from tico page publish, not replaces", 422)
            if not task_scoped(row) or not row["current_version"]:
                raise Problem(
                    "validation", "Only a file kept on this task is replaced; attach the new one by name", 422
                )
            current = same_type(row["mime"])
        else:
            raise Problem("not_found", "No file on this task to replace by that id", 404)
        # An attachment from before versioned files keeps its blob id, adopted or not: another task may still link it.
        if c.execute("SELECT 1 FROM task_assets WHERE blob_id=? AND task_id<>?", (fid, task_id)).fetchone():
            raise Problem("validation", "This attachment is on more than one task; attach the new one by name", 422)
        if current != same_type(mime):
            raise Problem(
                "validation", f"A replacement keeps the file's type ({current}); attach a {mime} by name", 422
            )
        return row, legacy

    @staticmethod
    def relink(c, task_id, fid):
        """Each version's attachment back on the task, so its older versions open again."""
        c.execute(
            "INSERT OR IGNORE INTO task_assets(task_id,blob_id) SELECT ?,blob_id FROM bot_file_versions WHERE file_id=?",
            (task_id, fid),
        )

    def legacy_attachment(self, c, who, task_id, where, params):
        """The newest attachment on this task from before versioned files, matching `where`, that `who` may read."""
        found = c.execute(
            "SELECT b.* FROM blobs b JOIN task_assets a ON a.blob_id=b.id WHERE a.task_id=? AND "
            + where
            + " AND NOT EXISTS (SELECT 1 FROM bot_file_versions v WHERE v.blob_id=b.id) ORDER BY b.created_at DESC",
            (task_id, *params),
        ).fetchall()
        return next(
            (
                b
                for b in found
                if not page_ref_denials(c, self.auth, who, b["id"])
                and privacy.blob_readable(c, privacy.actor(who), b["id"])
            ),
            None,
        )

    def task_file_row(self, c, task_id, bot, name, mime, legacy=None):
        """A new task file; an attachment from before versioned files (`legacy`, its blob) keeps its id as its v1."""
        fid, stamp = (legacy["id"] if legacy else new_id()), H.now()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,task_id,"
            "first_activity_at,last_activity_at) VALUES(?,?,?,?,?,?,?,'tico_blob',?,?,?)",
            (fid, bot, "task:" + task_id, "task-file:" + fid, name, BF.kind_of(name), mime, task_id, stamp, stamp),
        )
        if legacy:
            self.insert_task_version(
                c,
                fid,
                1,
                legacy["id"],
                legacy["digest"],
                legacy["size"],
                legacy["name"],
                legacy["content_type"],
                legacy["owner"],
                legacy["created_at"],
                pending=False,
            )
            c.execute("UPDATE bot_files SET current_version=1 WHERE id=?", (fid,))
        return c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()

    def task_bot(self, c, who, task):
        """The bot a task file is kept under: the writer, else the task's owner or requester, else the default bot."""
        from .views import default_bot

        actor = next((a for a in (who.actor, task["owner_id"], task["requester_id"]) if H.is_bot(a)), None)
        return H.actor_id(actor) if actor else default_bot(c, self.store.settings)

    @staticmethod
    def participant(c, who, task):
        """Who archives and restores a task's files: its owner or requester, or a person who may move tasks."""
        return who.actor in (task["owner_id"], task["requester_id"]) or (
            who.role == "owner" or who.role == "human" and H.can_move(c, who.actor)
        )

    def may_archive(self, c, who, task):
        if not self.participant(c, who, task):
            raise Problem(
                "forbidden", "Only a task participant or someone who can move it archives its attachments", 403
            )

    def page_rights(self, c, who, row, is_page=None):
        """Whether `who` may archive this file as far as its page goes: a page's managers and writers, or no page.
        `is_page`, when the caller's read already joined the page, saves looking it up."""
        from . import page_links
        from .pages import may_manage

        if is_page is None:
            is_page = c.execute("SELECT 1 FROM pages WHERE file_id=? AND deleted_at IS NULL", (row["id"],)).fetchone()
        if not is_page:
            return True
        return may_manage(c, self.auth, who, row) or page_links.may_write(c, self.auth, who, row)

    def can_restore(self, c, who, row, memo):
        """Whether `who` may bring back an archived file on a task listing (rows joined to their page): each flag that
        archived it under its own rule, a page's (page managers and writers), a task file's (participants with page
        rights), else a file's (its managers). `memo` keeps each task's and the managers' answer for one listing."""
        if (row["page_archived"] or task_scoped(row)) and not self.page_rights(c, who, row, bool(row["page_id"])):
            return False
        if not row["archived"]:
            return True
        key = row["task_id"] if task_scoped(row) else ""
        if key not in memo:
            memo[key] = (
                self.participant(c, who, H.task_untagged(c, key))
                if key
                else who.role in ("owner", "human") and bool(self.auth.bot_admin(who))
            )
        return memo[key]

    def archive_task_file(self, c, who, stored, archived):
        """Take a task file off its task, or bring it back. Its versions stay either way."""
        from . import task_pages

        fid, task_id = stored["id"], stored["task_id"]
        if not self.visible(c, who, stored, {}):
            raise Problem("not_found", "File not found", 404)
        task = self.auth.task(c, who, task_id, tags=False)
        H._writer(c, who.actor, task_id=task["id"])
        self.may_archive(c, who, task)
        if not self.page_rights(c, who, stored):
            raise Problem("forbidden", "Only the page's managers and writers archive or restore it", 403)
        c.execute("UPDATE bot_files SET archived=?,last_activity_at=? WHERE id=?", (int(archived), H.now(), fid))
        if archived:
            c.execute(
                "DELETE FROM task_assets WHERE task_id=? AND blob_id IN "
                "(SELECT blob_id FROM bot_file_versions WHERE file_id=?)",
                (task_id, fid),
            )
        else:
            self.relink(c, task_id, fid)
        self.activity(c, fid, who.actor, "archived" if archived else "restored", task=task_id)
        removed_event(c, task_id, who.actor, fid, stored["title"], back=not archived)
        task_pages.submit_linked(c, fid, None, who.actor)
        list_again(c, fid)
        H.event(c, who.actor, "task.file_archived" if archived else "task.file_restored", task_id, {"file": fid})
        return {"file": {"id": fid, "archived": archived}}

    @staticmethod
    def insert_task_version(c, fid, number, blob, digest, size, name, mime, actor, created, *, pending=True):
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at,media_state,page_kit) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                fid,
                number,
                blob,
                digest,
                size,
                name,
                mime,
                actor,
                created,
                "pending" if pending else "none",
                kit_for(mime),
            ),
        )
        if not pending:
            from .file_metadata import FIELDS

            media = c.execute("SELECT * FROM blob_media WHERE blob_id=?", (blob,)).fetchone()
            if media:
                c.execute(
                    "UPDATE bot_file_versions SET "
                    + ",".join(key + "=?" for key in FIELDS)
                    + " WHERE file_id=? AND version=?",
                    (*[media[key] for key in FIELDS], fid, number),
                )

    def task_listing(self, c, who, task_id, *, all_pages=False, latest=False, file_id=None):
        """`latest`: each file with its current version alone, for a task's first read. `file_id`: that one file of the
        task's alone, as an open file reads its versions."""
        self.auth.task(c, who, task_id, tags=False)
        from . import page_links

        limit = 200
        sql, params = task_listing_query(task_id, all_pages, file_id)
        candidates = visible_rows(c, self.auth, who, sql, params)
        rows = list(islice(candidates, limit) if all_pages else candidates)
        actor = privacy.actor(who)
        histories = task_file_versions(
            c, actor, [r["id"] for r in rows], limit=50 if all_pages else 0, current_only=latest
        )
        from .file_signings import signed_versions

        signed = signed_versions(c, [r["id"] for r in rows if r["mime"] == "application/pdf"])
        # Each page's details, or whether an archived one may come back (can_restore), read its links.
        page_links.prime(c, [r for r in rows if r["page_id"] and (all_pages or r["archived"] or r["page_archived"])])
        listed, restorers = [], {}
        for row in rows:
            fid = row["id"]
            history = histories.get(fid, [])
            if not history:
                continue
            current = next((v for v in history if v["version"] == row["current_version"]), history[0])
            is_page = bool(row["page_id"])
            archived = bool(row["archived"] or row["page_archived"])
            details = {}
            if all_pages and is_page:
                details = {
                    "title": row["title"],
                    "page_archived": bool(row["page_archived"]),
                    "file_archived": bool(row["archived"]),
                    "links": page_links.links_of(c, self.auth, who, fid),
                    "writers": page_links.writers_of(c, fid),
                }
            listed.append(
                (
                    row,
                    None if archived or is_page else current["digest"],
                    {
                        "id": fid,
                        **details,
                        "name": current["name"],
                        "mime": row["mime"],
                        "current_version": row["current_version"],
                        "archived": archived,
                        **({"can_restore": self.can_restore(c, who, row, restorers)} if archived else {}),
                        "versions": [
                            {
                                "n": v["version"],
                                "name": v["name"],
                                "size": v["size"],
                                "mime": v["mime"],
                                "sha256": v["digest"],
                                "created_at": v["created_at"],
                                "by": v["actor"],
                                **{
                                    k: v[k]
                                    for k in ("note", "comment_id", "width", "height", "duration_ms", "media_state")
                                },
                                "poster_url": f"/api/v2/files/{fid}/poster?v={v['version']}"
                                if v["poster_blob_id"]
                                else None,
                                "thumb_url": f"/api/v2/files/{fid}/thumb?v={v['version']}"
                                if v["thumb_blob_id"]
                                else None,
                                "url": f"/api/v2/files/{fid}?v={v['version']}",
                                "signed": signed.get((fid, v["version"])),
                            }
                            for v in history
                        ],
                    },
                )
            )
        out = once_per_content(listed)
        # A full page of files reads no attachments; else each chunk's checks (their links and the pages they may
        # hold) are read together before the chunk is decided.
        assets = (
            []
            if all_pages and len(out) >= limit
            else c.execute(
                "SELECT b.*,m.width,m.height,m.duration_ms,m.media_state,m.poster_blob_id,m.thumb_blob_id,r.note,"
                "r.comment_id FROM task_assets a JOIN blobs b ON a.blob_id=b.id LEFT JOIN blob_media m ON m.blob_id=b.id "
                "LEFT JOIN task_file_reviews r ON r.file_id=b.id AND r.version=1 WHERE a.task_id=? "
                "AND NOT EXISTS(SELECT 1 FROM bot_file_versions v WHERE v.blob_id=b.id)",
                (task_id,),
            ).fetchall()
        )
        for k, b in enumerate(assets):
            if all_pages and len(out) >= limit:
                break
            if k % 100 == 0:
                chunk = [a["id"] for a in assets[k : k + 100]]
                privacy.prime_blobs(c, chunk)
                prime_page_references(c, chunk)
            if not page_blob_visible(c, self.auth, who, b["id"]) or not privacy.blob_readable(c, actor, b["id"]):
                continue
            out.append(
                {
                    "id": b["id"],
                    "name": b["name"],
                    "mime": b["content_type"],
                    "current_version": 1,
                    "archived": False,
                    "versions": [
                        {
                            "n": 1,
                            "name": b["name"],
                            "size": b["size"],
                            "mime": b["content_type"],
                            "sha256": b["digest"],
                            "created_at": b["created_at"],
                            "by": b["owner"],
                            **_review_view(c, actor, b["note"], b["comment_id"]),
                            **{k: b[k] for k in ("width", "height", "duration_ms", "media_state")},
                            "poster_url": f"/api/v2/files/{b['id']}/poster?v=1" if b["poster_blob_id"] else None,
                            "thumb_url": f"/api/v2/files/{b['id']}/thumb?v=1" if b["thumb_blob_id"] else None,
                            "url": f"/api/v2/files/{b['id']}?v=1",
                        }
                    ],
                }
            )
        return {"files": out}

    def read_input(self, content_type, raw, query):
        if content_type.startswith("application/json"):
            try:
                fields = json.loads(raw or b"{}")
            except ValueError as exc:
                raise Problem("validation", "The body is not valid JSON", 422) from exc
            if not isinstance(fields, dict):
                raise Problem("validation", "The body is a JSON object", 422)
            text, packed = fields.pop("text", None), fields.pop("content_base64", None)
            if text is not None:
                data = str(text).encode("utf-8")
            elif packed is not None:
                try:
                    data = base64.b64decode(str(packed), validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise Problem("validation", "content_base64 is not valid base64", 422) from exc
            else:
                data = b""
            return fields, data
        return dict(query), raw

    def page_task(self, c, who, task, role):
        if not task:
            if role:
                raise Problem("validation", "as requires a task", 422)
            return ""
        task_id = self.auth.resolve_task(c, who, task)
        if role:
            from .task_reads import page_rights

            page_rights(c, self.auth, who, task_id)
        else:
            self.auth.task(c, who, task_id, tags=False)
        return task_id

    def page_for_role(self, c, who, task, role):
        candidates = c.execute(
            "SELECT f.* FROM page_links l JOIN pages p ON p.file_id=l.page_id "
            "JOIN bot_files f ON f.id=p.file_id WHERE l.target=? AND l.role=? AND f.state<>'deleted'",
            ("task:" + task, role),
        ).fetchall()
        visible = [r for r in candidates if self.visible(c, who, r, {})]
        if len(visible) > 1:
            raise Problem(
                "ambiguous", "Choose which page to update", 409, extra={"pages": sorted(r["id"] for r in visible)}
            )
        return visible[0] if visible else None

    def require_page_writer(self, c, who, row):
        from . import page_links

        if not row or row["state"] == "deleted" or not self.visible(c, who, row, {}):
            raise Problem("not_found", "Page not found", 404)
        if not page_links.may_write(c, self.auth, who, row):
            raise Problem("forbidden", "Only page writers may write a version", 403)

    def publish(
        self,
        request,
        who,
        fields,
        data,
        *,
        imported=False,
        extra=None,
        extra_body=None,
        page_publish=False,
        task_role="",
    ):
        """Bytes into the blob store, then one idempotent transaction that lists them. `extra` adds a page's row,
        links and response to the same write. `extra_body` is what a retry must repeat."""
        fields = {k: (v if isinstance(v, (str, int, bool)) else "") for k, v in fields.items()}
        failed = str(fields.get("sync") or "") == "failed"
        staged = isinstance(data, Staged)
        size = data.size if staged else len(data)
        human_page = page_publish and who.role in ("human", "owner") and who.via != "assistant"
        requested_task = str(fields.get("task") or "").strip()
        with self.store.read() as c:
            if human_page:
                from . import assistant

                linked_task = self.page_task(c, who, requested_task, task_role)
                existing = None
                if fields.get("page"):
                    existing = c.execute(
                        "SELECT f.* FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id=?",
                        (str(fields["page"]),),
                    ).fetchone()
                    self.require_page_writer(c, who, existing)
                elif task_role:
                    existing = self.page_for_role(c, who, linked_task, task_role)
                if existing is not None:
                    bot = existing["bot_id"]
                else:
                    info = assistant.availability(c, self.store.settings, who)
                    if not info["available"]:
                        raise Problem("assistant_off", "The " + info["name"] + " is off", 409)
                    self.auth.require_write(c, who, info["bot"])
                    bot = info["bot"]
            else:
                bot = self.writer_bot(c, who, str(fields.get("bot") or ""))
            if who.via == "assistant":
                self.target(c, who, bot, fields)
                if extra is None:
                    raise Problem("forbidden", "Make page uses the page publish API", 403)
        source = str(fields.get("source") or "")
        relative = str(fields.get("path") or "").replace("\\", "/").strip("/")
        if relative and (".." in relative.split("/") or relative.startswith("/")):
            raise Problem("file_refused", "That path is outside the bot's checkout", 422)
        try:
            if imported:
                s3_bucket, s3_key = BF.parse_s3(source)
                name = str(fields.get("name") or s3_key.rsplit("/", 1)[-1])
                identity, relative = f"s3:{s3_bucket}/{s3_key}", ""
            else:
                name = str(fields.get("name") or relative.rsplit("/", 1)[-1])
                identity = series(bot, relative or name)
                if who.via == "assistant" or page_publish and who.role in ("human", "owner"):
                    # A filename must not overwrite another person’s page from the shared Assistant.
                    identity += ":person:" + who.actor
            name, mime = BF.check_name(name)
            # A streamed video or audio file was checked against the server's limit and its first bytes when it was
            # spooled. An agent's file is never a program (clients/bot_files.py check_program); a person's is not looked at.
            if not failed and not staged:
                BF.check_size(len(data), name)
                if who.role in ("bot", "runner"):
                    BF.check_program(name, data[:16])
        except BF.Refused as exc:
            raise refused(exc) from exc
        digest = None
        if not failed:
            digest = data.digest if staged else hashlib.sha256(data).hexdigest()
            if staged:
                self.blobs.put_staged(data.stream, digest, size, mime)
            else:
                self.blobs.put(data, mime)
        body = {
            **{k: fields.get(k, "") for k in ("bot", "path", "title", "task", "scope", "attempt", "commit", "source")},
            # Only when given, so a retry sent before `from` existed still matches its stored request.
            **({"from": str(fields["from"])} if fields.get("from") else {}),
            "name": name,
            "digest": digest,
            "identity": identity,
            "etag": str(fields.get("etag") or ""),
            "sync": "failed" if failed else "",
            **(extra_body or {}),
        }

        # The words a search finds, read before the write: a large page takes seconds, and nobody should wait for the
        # lock behind it. Video and audio have none (their bytes are never read back here), PDF and Word are read by the
        # background pass.
        text = "" if failed or staged or file_library.reads_later(mime) else file_library.extract(mime, data)

        def work(c):
            existing_page = None
            page_who, linked_task = who, ""
            if page_publish and who.role == "runner":
                run = str(fields.get("attempt") or "")
                if not run:
                    raise Problem("forbidden", "A computer publishes a page for one of its turns", 403)
                self.turn_context(c, who, bot, run)
                page_who = Identity("bot:" + bot, "bot", runner_id=who.runner_id, attempt_id=run)
            if page_publish:
                linked_task = self.page_task(c, page_who, requested_task, task_role)
                fid = str(fields.get("page") or "")
                if fid:
                    existing_page = c.execute(
                        "SELECT f.* FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id=?", (fid,)
                    ).fetchone()
                    self.require_page_writer(c, page_who, existing_page)
                elif task_role:
                    existing_page = self.page_for_role(c, page_who, linked_task, task_role)
                    if existing_page is not None:
                        self.require_page_writer(c, page_who, existing_page)
            if existing_page is not None:
                # Preserve the original file's privacy scope even when this version is written through another task.
                scope, task, conversation = (
                    existing_page["scope"],
                    existing_page["task_id"],
                    existing_page["conversation_id"],
                )
                attempt = who.attempt_id
                if who.role in ("bot", "runner"):
                    _, _, attempt = self.write_turn(c, who, bot, fields)
            elif human_page:
                task = linked_task or None
                scope, conversation, attempt = ("task:" + task if task else "bot"), None, ""
            else:
                scope, task, conversation, attempt = self.target(
                    c, who, bot, {**fields, "task": linked_task} if page_publish else fields
                )
            file_identity = identity
            if page_publish and task_role and existing_page is None:
                # A role without a readable page starts its own series, even when the filename is already in use.
                file_identity = "document:" + new_id()
            existing = existing_page if existing_page is not None else self.find(c, bot, scope, file_identity)
            if existing and page_publish and existing_page is None:
                if c.execute("SELECT 1 FROM pages WHERE file_id=?", (existing["id"],)).fetchone():
                    self.require_page_writer(c, page_who, existing)
                elif who.via == "assistant" and not self.visible(c, who, existing, {}):
                    raise Problem("not_found", "Page not found", 404)
            if existing and attempt:
                _check_owned_page_provenance(c, existing["id"], attempt)
            stored_task = existing["task_id"] if existing else None
            H._writer(c, self.actor_of(who, bot), task_id=stored_task, attempt_id=attempt)
            with H.refusal_task(task or stored_task):
                return write_file(
                    c, scope, task, conversation, attempt, existing_page, file_identity, page_who, linked_task
                )

        def write_file(c, scope, task, conversation, attempt, existing_page, file_identity, page_who, linked_task):
            actor = self.actor_of(who, bot)
            if failed:
                row, created = self.open_row(
                    c,
                    bot=bot,
                    scope=scope,
                    identity=file_identity,
                    title=str(fields.get("title") or name),
                    kind=BF.kind_of(name),
                    mime=mime,
                    locator="tico_blob",
                    task=task,
                    conversation=conversation,
                    now=H.now(),
                )
                c.execute("UPDATE bot_files SET state='not_synced' WHERE id=?", (row["id"],))
                return {"file": self.brief(c, row), "created": created, "synced": False}
            item = register(c, Identity("bot:" + bot, "bot"), digest, size, name, mime)
            row, created, changed = self.add_version(
                c,
                bot=bot,
                actor=actor,
                scope=scope,
                task=task,
                conversation=conversation,
                attempt=attempt,
                identity=file_identity,
                title=str(fields.get("title") or ""),
                name=name,
                mime=mime,
                blob_id=item["id"],
                digest=digest,
                size=size,
                source_digest=str(fields.get("etag") or "") or None,
                commit=str(fields.get("commit") or "")[:64]
                if re.fullmatch(r"[0-9a-f]{7,64}", str(fields.get("commit") or ""))
                else "",
                repo_path=relative,
                explicit_title=bool(fields.get("title")),
                modified=fields.get("modified"),
                existing_row=existing_page,
                version_actor=str(fields.get("written_by") or "") if page_publish else None,
                version_time=str(fields.get("written_at") or "") if page_publish else None,
                app=(str(fields["app"]) if fields.get("app") else None) if page_publish else False,
            )
            H.event(c, actor, "file.publish", row["id"], {"bot": bot, "version": row["current_version"], "size": size})
            if fields.get("from"):
                reader = page_who if page_who.role != "runner" else Identity("bot:" + bot, "bot", attempt_id=attempt)
                file_details.set_parent(c, self.auth, reader, row, str(fields["from"]))
            if page_publish and changed and not fields.get("title"):
                row = adopt_title(c, row, data, actor)  # before it is indexed and returned
            if changed:
                file_library.index(
                    c,
                    row["id"],
                    row["current_version"],
                    row["title"],
                    text,
                    later=file_library.reads_later(mime),  # PDF and Word: the words in the background, never here
                )
            elif fields.get("title"):
                file_library.retitle(c, row["id"], row["title"])
            result = {"file": self.brief(c, row), "created": created, "changed": changed, "synced": True}
            if extra:
                result.update(extra(c, row, changed, page_who, linked_task) or {})
            return result

        return self.write(request, who, body, work)

    async def publish_stream(self, request, who, fields, *, imported=False):
        """A video or audio file (raw body) streamed to a private spool and hashed as it arrives, then published the same
        way as bytes. Never held in memory; the first bytes must be the container its name says. The spool leaves
        with the request."""
        if imported and not fields.get("source"):
            raise Problem("validation", "Say the s3:// source", 422)
        name = raw_name(fields, imported)
        try:
            BF.check_name(name)
        except BF.Refused as exc:
            raise refused(exc) from exc
        limit = self.store.settings.upload_max_bytes
        directory = self.blobs.directory
        try:
            await asyncio.to_thread(directory.mkdir, parents=True, mode=0o700, exist_ok=True)
        except OSError:
            raise Problem(
                "blob_storage", "Upload staging is unavailable; check disk space and permissions", 503, True
            ) from None

        def spool(stream, digest, chunk):
            stream.write(chunk)
            digest.update(chunk)

        with ExitStack() as stack:
            try:
                stream = stack.enter_context(tempfile.TemporaryFile(dir=directory))
            except OSError:
                raise Problem("blob_storage", "Upload staging failed; free disk space and retry", 503, True) from None
            digest, size, head = hashlib.sha256(), 0, b""
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise Problem("too_large", f"Upload exceeds the file limit of {limit} bytes", 413)
                    if len(head) < 16:
                        head = (head + chunk)[:16]
                    await asyncio.to_thread(spool, stream, digest, chunk)
            except OSError:
                raise Problem("blob_storage", "Upload staging failed; free disk space and retry", 503, True) from None
            if size == 0:
                raise refused(BF.Refused("An empty file is not published"))
            if who.role in ("bot", "runner"):
                try:
                    BF.check_program(name, head)
                except BF.Refused as exc:
                    raise refused(exc) from exc
            if not BF.media_matches(name, head):
                raise refused(BF.Refused(f"{name} is not that kind of file: its first bytes do not match"))
            stream.seek(0)
            staged = Staged(stream, digest.hexdigest(), size)
            return await asyncio.to_thread(self.publish, request, who, fields, staged, imported=imported)

    def write(self, request, who, body, work):
        # File mutations use their own wrapper, so repeat the current fence under Store's lock too.
        if request is None:
            # A server-side publish (backend/review_pages.py) has no request, so no retry key and no credential to check.
            # The server writes for the bot that owns the file; the write fence runs in the same transaction.
            def fenced(c):
                privacy.guard_write(c, who, "/server/files", self.auth)
                return work(c)

            return self.store.write(who, fenced, validate=False)
        source, path = getattr(request.state, "privacy_source", who), request.url.path
        result = self.store.mutate(
            who,
            path,
            request.headers.get("idempotency-key"),
            body,
            work,
            check=lambda c: privacy.guard_write(c, source, path, self.auth),
        )
        if isinstance(result, dict) and "_refusal" in result:
            refusal = result["_refusal"]
            raise Problem(refusal["code"], refusal["detail"], refusal["status"])
        return result

    def link(self, request, body):
        who = request.state.identity
        if who.role == "runner":
            raise Problem("forbidden", "A computer publishes the files it copies, not links", 403)

        def work(c):
            managing = who.role in ("owner", "human")
            if managing:
                bot = (H.resolve_bot(c, body.bot) or {}).get("id", H.actor_id(body.bot))
                if not H.bot(c, bot) or not self.auth.visible_bot(c, who, bot):
                    raise Problem("not_found", "Bot not found", 404)
                self.require_manager(who)
                scope, task, conversation, attempt = "bot", None, None, ""
                if body.task:
                    self.auth.task(c, who, body.task, tags=False)
                    task = body.task
            else:
                bot = self.writer_bot(c, who, body.bot)
                scope, task, conversation, attempt = self.target(c, who, bot, {"task": body.task, "scope": body.scope})
            actor = self.actor_of(who, bot)
            now = H.now()
            if body.file and not body.url:
                row = c.execute("SELECT * FROM bot_files WHERE id=?", (body.file,)).fetchone()
                if (
                    not row
                    or row["bot_id"] != bot
                    or row["locator"] != "remote_link"
                    or row["state"] == "deleted"
                    or not self.visible(c, who, row, {})
                ):
                    raise Problem("not_found", "That link is not one of yours", 404)
                scope, task, conversation = row["scope"], row["task_id"], row["conversation_id"]
                identity, url, kind, provider = row["identity"], row["url"], row["kind"], row["provider"]
            else:
                try:
                    url, identity, kind, provider, _ = BF.normalize_link(body.url)
                except BF.Refused as exc:
                    raise refused(exc) from exc
            H._writer(c, actor, task_id=task, attempt_id=attempt)
            row, created = self.open_row(
                c,
                bot=bot,
                scope=scope,
                identity=identity,
                title=body.title or url,
                kind=kind,
                mime="",
                locator="remote_link",
                url=url,
                provider=provider,
                task=task,
                conversation=conversation,
                now=now,
            )
            H._writer(c, actor, task_id=row["task_id"], attempt_id=attempt)
            fields = {"last_activity_at": now, "url": url, "state": "ready"}
            if body.title:
                fields["title"] = body.title[:300]
            if task and not row["task_id"]:
                fields["task_id"] = task
            if not created:
                fields["archived"] = 0
            c.execute(
                "UPDATE bot_files SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
                (*fields.values(), row["id"]),
            )
            file_library.index(c, row["id"], 0, fields.get("title") or row["title"], url)
            self.activity(
                c, row["id"], actor, "created" if created else "link_updated", attempt=attempt, task=task, now=now
            )
            H.event(c, actor, "file.link", row["id"], {"bot": bot})
            return {
                "file": self.brief(c, c.execute("SELECT * FROM bot_files WHERE id=?", (row["id"],)).fetchone()),
                "created": created,
            }

        result = self.write(request, who, {**body.model_dump(), "actor": who.actor}, work)
        return result

    @staticmethod
    def private_source(c, fid, tasks):
        """Whether the file is on a private task (its task now, or the one an edit moves it to) or any of its versions
        was written by a run that worked on one: such a file stays on its task and is never made bot-wide."""
        found = {task for task in tasks if task}
        sql = (
            "SELECT DISTINCT v.attempt_id,a.task_id FROM bot_file_versions v LEFT JOIN attempts a ON a.id=v.attempt_id "
            "WHERE v.file_id=? AND v.attempt_id IS NOT NULL"
        )
        runs = {v["attempt_id"]: v["task_id"] for v in c.execute(sql, (fid,))}
        with privacy.bounded_task_reads(c, found.union(filter(None, runs.values()))) as by_id:
            if by_id:
                privacy.prime_attempts(c, runs)  # every run's messages together, not a task lookup per run
            for attempt in runs:
                found |= privacy.attempt_tasks(c, attempt)
            return bool(privacy.private_tasks(c, found))

    def require_manager(self, who):
        if not (who.role in ("owner", "human") and self.auth.bot_admin(who)):
            raise Problem("forbidden", "Only the owner or a bot administrator manages a bot's files", 403)

    def edit(self, request, fid, body):
        from . import task_pages

        who = request.state.identity

        def work(c):
            nonlocal fid
            stored = c.execute(TASK_SCOPED_SQL, (fid, fid, fid)).fetchone()
            asked = body.model_dump(exclude_none=True)
            if "archived" in asked and len(asked) > 1:
                raise Problem("validation", "Change archived on its own", 422)
            if stored and set(asked) == {"archived"}:
                return self.archive_task_file(c, who, stored, body.archived)
            legacy = not is_file_id(fid) and not stored
            series = legacy and c.execute("SELECT file_id FROM bot_file_versions WHERE blob_id=?", (fid,)).fetchone()
            if series:
                # A version of a file kept elsewhere (a bot-wide one a same-name upload continued) is that file's.
                fid, legacy = series["file_id"], False
            if legacy:
                if asked != {"archived": True}:
                    raise Problem("validation", "Task attachments support archive only", 422)
                linked = c.execute("SELECT task_id FROM task_assets WHERE blob_id=?", (fid,)).fetchall()
                if not linked:
                    raise Problem("not_found", "File not found", 404)
                tasks = [self.auth.task(c, who, task["task_id"], tags=False) for task in linked]
                for row in tasks:
                    H._writer(c, who.actor, task_id=row["id"])
                    self.may_archive(c, who, row)
                blob = c.execute("SELECT * FROM blobs WHERE id=?", (fid,)).fetchone()
                # On one task, it becomes that task's file under its own id, archived, so it can be restored.
                if len(tasks) == 1 and blob is not None:
                    row = self.task_file_row(
                        c, tasks[0]["id"], self.task_bot(c, who, tasks[0]), blob["name"], blob["content_type"], blob
                    )
                    file_library.index(c, row["id"], 1, row["title"], "", later=True)  # found again once restored
                    return self.archive_task_file(c, who, row, True)
                c.execute("DELETE FROM task_assets WHERE blob_id=?", (fid,))
                for task in linked:
                    provenance = file_provenance(c, fid)
                    name, data = H.sourced_text(blob["name"] if blob else fid, [provenance], provenance)
                    H._task_event(c, task["task_id"], who.actor, "file", name, None, "", data=data)
                    c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task["task_id"]))
                    H.event(c, who.actor, "task.file_archived", task["task_id"], {"file": fid})
                return {"file": {"id": fid, "archived": True}}
            row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
            if not row or row["state"] == "deleted" or not self.visible(c, who, row, {}):
                raise Problem("not_found", "File not found", 404)
            actor, now = who.actor, H.now()
            H._writer(c, actor, task_id=row["task_id"])
            if who.role == "bot":
                if H.actor_id(who.actor) != row["bot_id"]:
                    raise Problem("not_found", "File not found", 404)
                if body.archived is not None or body.promote:
                    raise Problem("forbidden", "A bot cannot remove or promote files; an owner does", 403)
            else:
                self.require_manager(who)
            fields = {}
            if body.title is not None:
                fields["title"] = body.title
            # The file's scope names the task it is kept on, whatever its task column says now.
            kind, _, scope_task = str(row["scope"]).partition(":")
            kept_private = kind == "task" and bool(scope_task) and H.task_private(c, H.task_untagged(c, scope_task))
            if kept_private and (body.task is not None or body.promote):
                raise Problem("privacy", "Private task files stay on their task", 403)
            if body.task is not None:
                if body.task:
                    self.auth.task(c, who, body.task, tags=False)
                    H._writer(c, actor, task_id=body.task)
                fields["task_id"] = body.task or None
            if body.promote:
                if self.private_source(c, fid, [row["task_id"], fields.get("task_id")]):
                    raise Problem("privacy", "Private task files stay on their task", 403)
                if row["scope"] == "bot":
                    raise Problem("conflict", "This file is already bot-wide", 409)
                if self.find(c, row["bot_id"], "bot", row["identity"]):
                    raise Problem("conflict", "A bot-wide file with the same identity already exists", 409)
                fields["scope"] = "bot"
            if body.archived is not None:
                fields["archived"] = int(body.archived)
            if not fields:
                return {"file": self.brief(c, row)}
            fields["last_activity_at"] = now
            c.execute(
                "UPDATE bot_files SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?", (*fields.values(), fid)
            )
            if "archived" in fields and fields["archived"] != row["archived"]:
                task_pages.submit_linked(c, fid, None, actor)
                list_again(c, fid)
            if "title" in fields:
                file_library.retitle(c, fid, fields["title"])
            if body.promote:
                self.activity(c, fid, actor, "promoted", task=row["task_id"], now=now, detail={"from": row["scope"]})
            elif body.archived is not None:
                self.activity(c, fid, actor, "archived" if body.archived else "restored", now=now)
            else:
                self.activity(
                    c,
                    fid,
                    actor,
                    "modified",
                    version=row["current_version"] or None,
                    now=now,
                    detail={"edited": sorted(k for k in fields if k != "last_activity_at")},
                )
            H.event(c, actor, "file.edit", fid, {"fields": sorted(fields)})
            return {"file": self.brief(c, c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone())}

        return self.write(request, who, {"id": fid, **body.model_dump()}, work)

    # ------------------------------------------------------------------ reads
    def visible(self, c, who, row, cache):
        return file_visible(c, self.auth, who, row, cache)

    def bot_row(self, c, who, bot):
        """The bot's files page: a bot the caller may see. What is listed is only what they may read:
        its own files need Read, the files of a task or chat they are part of they always see."""
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        self.auth.require_see(c, who, bot)

    def brief(self, c, row):
        return {
            "id": row["id"],
            "title": row["title"],
            "state": row["state"],
            "version": row["current_version"],
            "scope": row["scope"].partition(":")[0],
            "locator": row["locator"],
        }

    def task_info(self, c, who, task_id, cache):
        if not task_id:
            return None
        if task_id not in cache:
            try:
                task = self.auth.task(c, who, task_id, tags=False)
                # Being worked on: open, with a live run of its owner's (a bot's).
                working = task["status"] == "open" and task_wakes.live_run(c, dict(task), task["owner_id"])
                cache[task_id] = {"title": task["title"], "status": task["status"], "working": working}
            except Problem:
                cache[task_id] = None
        return cache[task_id]

    def view(self, c, who, row, caches, page=None, ahead: tuple[sqlite3.Row | None, sqlite3.Row | None] | None = None):
        """One file as the Files rail lists it; `page` when the caller already knows whether it is a page, and `ahead`
        its current version and last activity rows (each None when it has none) when the caller read them ahead."""
        if ahead is None:
            version = c.execute(
                "SELECT * FROM bot_file_versions WHERE file_id=? AND version=?", (row["id"], row["current_version"])
            ).fetchone()
            last = c.execute(
                "SELECT actor,action,created_at FROM bot_file_activity WHERE file_id=? ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
        else:
            version, last = ahead
        link = row["locator"] == "remote_link"
        synced = row["state"] == "ready" and (link or version is not None)
        provider = row["provider"] or ""
        _, label = BF.provider_of(urlsplit(row["url"] or "").hostname or "") if link else ("", "")
        task = self.task_info(c, who, row["task_id"], caches["task"])
        value = {
            **(
                {
                    k: version[k]
                    for k in ("width", "height", "duration_ms", "poster_blob_id", "thumb_blob_id", "media_state")
                }
                if version
                else {}
            ),
            "id": row["id"],
            "bot": row["bot_id"],
            "title": row["title"],
            "kind": row["kind"],
            "library_kind": file_library.library_kind(row["kind"], self.is_page(c, row) if page is None else page),
            "mime": row["mime"],
            "locator": row["locator"],
            "scope": row["scope"].partition(":")[0],
            "version": row["current_version"],
            "state": row["state"],
            "synced": synced,
            "size": version["size"] if version else None,
            "name": version["name"] if version else None,
            "open": (
                {"type": "external", "url": row["url"]}
                if link
                else {
                    "type": "tico",
                    "url": "/api/v2/files/"
                    + row["id"]
                    + ("" if is_file_id(row["id"]) else f"?v={row['current_version']}"),
                }
                if version and synced
                else None
            ),
            "provider": provider,
            "provider_label": label if link else "",
            "note": f"Link opens in {label} (requires access)"
            if link and provider != "web"
            else f"Link opens on {label} (requires access)"
            if link
            else "",
            "source": "s3" if row["identity"].startswith("s3:") else "",
            "task_id": row["task_id"] if task else None,
            "task_title": task["title"] if task else None,
            "working": bool(task and task["working"]),
            "github_url": self.github_url(c, row["bot_id"], version, caches),
            "actor": last["actor"] if last else None,
            "action": last["action"] if last else None,
            "first_activity_at": row["first_activity_at"],
            "last_activity_at": row["last_activity_at"],
            "archived": bool(row["archived"]),
        }
        return value

    @staticmethod
    def is_page(c, row):
        """Whether the file is a page, as the `kind=page` filter reads it (a pages row), from the listing's join when
        it has one."""
        if "is_page" in row.keys():
            return bool(row["is_page"])
        return c.execute("SELECT 1 FROM pages WHERE file_id=?", (row["id"],)).fetchone() is not None

    def github_url(self, c, bot, version, caches):
        if not version or not version["commit_sha"] or not version["repo_path"]:
            return None
        if bot not in caches["repo"]:
            row = c.execute("SELECT repo FROM bot_config WHERE bot=?", (bot,)).fetchone()
            caches["repo"][bot] = repo_url(row["repo"] if row else "", self.store.settings.github_owner)
        base = caches["repo"][bot]
        if not base.startswith("https://github.com/"):
            return None
        return f"{base.removesuffix('.git')}/blob/{version['commit_sha']}/{quote(version['repo_path'])}"

    def _matcher(self, c, bot, q, kind_sql, kind_args):
        """Resolve Library text hits once, then match the path and title as each batch arrives."""
        from . import manual

        words = [w.casefold() for w in str(q).split() if w.strip()]
        tokens = manual.query_words(q)
        found = (
            {r["id"] for r in file_library.Library.candidates(c, tokens, kind_sql, kind_args, bot=bot, every=True)}
            if tokens
            else set()
        )

        def matches(row):
            where = (str(row["repo_path"] or "") + " " + str(row["title"] or "")).casefold()
            return row["id"] in found or all(w in where for w in words)

        return matches

    @staticmethod
    def _view_ahead(c, rows):
        """Batch-load current version and latest activity rows for `rows` so `view` avoids per-file queries."""
        ids = list(dict.fromkeys(r["id"] for r in rows))
        if not ids:
            return {}, {}
        versions, last = {}, {}
        for part in H.chunks(ids):
            marks = ",".join("?" * len(part))
            for v in c.execute(
                "SELECT v.* FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id "
                f"AND v.version=f.current_version WHERE f.id IN ({marks})",
                part,
            ):
                versions[v["file_id"]] = v
            for a in c.execute(
                "SELECT file_id,actor,action,created_at FROM bot_file_activity WHERE id IN (SELECT MAX(id) "
                f"FROM bot_file_activity WHERE file_id IN ({marks}) GROUP BY file_id)",
                part,
            ):
                last[a["file_id"]] = a
        return versions, last

    def made_recently(self, who, bot, limit):
        """The agent page's Made recently: the bot's newest `limit` stored pictures and videos on tasks the caller may
        read (MEDIA_SQL), through the same checks as its whole list. It reads newest first in chunks and stops as soon
        as it has `limit`, never deciding one more, and checks no more than the newest MEDIA_SCAN: past them it shows
        fewer. It counts nothing (total is None), pages no further and never says there are more (has_more is False).
        One snapshot: the rows it checks and the versions and activity it shows them with are read at the same moment."""
        with self.store.read_transaction() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            self.bot_row(c, who, bot)
            caches, out = {"task": {}, "repo": {}}, []
            rows = visible_rows(c, self.auth, who, MEDIA_SQL + " LIMIT ?", (bot, MEDIA_SCAN))
            while len(out) < limit and (batch := list(islice(rows, limit - len(out)))):
                versions, last = self._view_ahead(c, batch)
                for row in batch:
                    item = self.view(c, who, row, caches, False, (versions.get(row["id"]), last.get(row["id"])))
                    if item["task_id"]:  # its task, which the caller may read, is a click away
                        out.append(item)
            return {
                "bot_id": bot,
                "files": out,
                "total": None,
                "next_cursor": None,
                "has_more": False,
                "can_manage": who.role in ("owner", "human") and self.auth.bot_admin(who),
            }

    def listing(self, who, bot, limit, cursor, q="", kind="", *, include_total=True):
        """The bot's files the caller sees, newest activity first, a page at a time. `kind` is a Library kind
        (file_library.KINDS); `q` keeps the files whose name, text (Library search, file_library) or path in the bot's
        checkout holds every word. Each narrows the same list, so the order, the cursor and the total stay its own."""
        kind_sql, kind_args = file_library.kind_filter(kind)
        with self.store.read_transaction() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            self.bot_row(c, who, bot)
            caches = {"task": {}, "repo": {}}
            after = None
            if cursor:
                try:
                    stamp, _, ident = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
                except (ValueError, binascii.Error, UnicodeError) as exc:
                    raise Problem("validation", "That cursor is not valid", 422) from exc
                after = (stamp, ident)
            matches = self._matcher(c, bot, q, kind_sql, kind_args) if q.strip() else None
            sql = (
                "SELECT f.*,v.repo_path AS repo_path,p.file_id IS NOT NULL AS is_page FROM bot_files f "
                "LEFT JOIN pages p ON p.file_id=f.id "
                "LEFT JOIN bot_file_versions v ON v.file_id=f.id AND v.version=f.current_version "
                "WHERE f.bot_id=? AND f.archived=0 AND (" + kind_sql + ") "
                "AND (f.identity NOT LIKE 'task-file:%' OR EXISTS (SELECT 1 FROM bot_file_versions o "
                "WHERE o.file_id=f.id AND o.actor='bot:' || f.bot_id)) "
            )
            params = (bot, *kind_args)
            if after and not include_total:
                sql += "AND (f.last_activity_at, f.id) < (?, ?) "
                params += after
            sql += "ORDER BY f.last_activity_at DESC, f.id DESC"
            if include_total:
                # The default count includes visible rows before the cursor, even if access has changed.
                rows = c.execute(sql, params).fetchall()
                if matches:
                    rows = list(filter(matches, rows))
                prime_visible(c, rows)
                prime_reader(c, self.auth, who, rows)
                cache = {}
                rows = [r for r in rows if self.visible(c, who, r, cache)]
                total = len(rows)
                candidates = (r for r in rows if not after or (r["last_activity_at"], r["id"]) < after)
            else:
                total = None
                candidates = visible_rows(c, self.auth, who, sql, params, matches=matches)
            page = list(islice(candidates, limit))
            more = next(candidates, None) is not None
            nxt = (
                base64.urlsafe_b64encode(f"{page[-1]['last_activity_at']}|{page[-1]['id']}".encode()).decode()
                if more and page
                else None
            )
            versions, last = self._view_ahead(c, page)
            return {
                "bot_id": bot,
                "files": [self.view(c, who, r, caches, ahead=(versions.get(r["id"]), last.get(r["id"]))) for r in page],
                "total": total,
                "next_cursor": nxt,
                "has_more": more,
                "can_manage": who.role in ("owner", "human") and self.auth.bot_admin(who),
            }

    def mentions(self, who, bot, said):
        """The bot's files its messages name, for the links a message draws (docs/files.md, Files named in messages):
        {what was said: the file as the rail lists it}. A path matches the file published from that path in the bot's
        checkout (or the one path it ends with); a bare name the one file with that name. Two candidates are no answer,
        never a guess; what matches nothing the caller sees is left out."""
        said = list(dict.fromkeys(str(t).strip() for t in said if str(t).strip()))[:MENTIONS_MAX]
        wanted = {}
        for text in said:
            path = text.replace("\\", "/").removeprefix("./")
            name = path.rsplit("/", 1)[-1]
            if name and len(path) <= 300:
                wanted[text] = (path, name)
        with self.store.read_transaction() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            self.bot_row(c, who, bot)
            out = {}
            if not wanted:
                return {"bot": bot, "files": out}
            rows = c.execute(
                "SELECT f.*,v.repo_path AS repo_path,v.name AS version_name,p.file_id IS NOT NULL AS is_page "
                "FROM bot_files f LEFT JOIN pages p ON p.file_id=f.id "
                "JOIN bot_file_versions v ON v.file_id=f.id AND v.version=f.current_version "
                "WHERE f.bot_id=? AND f.archived=0 AND f.locator='tico_blob' "
                "AND v.name IN (SELECT value FROM json_each(?))",
                (bot, json.dumps(sorted({name for _, name in wanted.values()}))),
            ).fetchall()
            prime_visible(c, rows)
            prime_reader(c, self.auth, who, rows)
            cache, caches = {}, {"task": {}, "repo": {}}
            rows = [r for r in rows if self.visible(c, who, r, cache)]
            matched = []
            for text, (path, name) in wanted.items():
                named = [r for r in rows if r["version_name"] == name]
                if "/" in path:
                    exact = [r for r in named if r["repo_path"] == path]
                    named = exact or [
                        r
                        for r in named
                        if r["repo_path"]
                        and (r["repo_path"].endswith("/" + path) or path.endswith("/" + r["repo_path"]))
                    ]
                if len(named) == 1:
                    matched.append((text, named[0]))
            versions, last = self._view_ahead(c, [row for _, row in matched])
            for text, row in matched:
                out[text] = self.view(c, who, row, caches, ahead=(versions.get(row["id"]), last.get(row["id"])))
            return {"bot": bot, "files": out}

    def visible_file(self, c, who, fid):
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        if not row or not self.visible(c, who, row, {}):
            raise Problem("not_found", "File not found", 404)
        return row

    def info(self, who, fid):
        """One file as the Files rail lists it, for a view opened from a link (the review view, docs/files.md). A page
        also has `visual_src`, the address its current version shows live from (visuals.view_for, the reader checked as
        for a message's page); null where this install can't show it inline."""
        from . import visuals

        later, seen = [], None
        with self.store.read() as c:
            row = self.visible_file(c, who, fid)
            shown = self.view(c, who, row, {"task": {}, "repo": {}})
            shown.update(file_details.details(c, self.auth, who, row))
            page = shown["size"] is not None and visuals.kind_of(row["mime"], shown["size"]) == "page"
            if page and not row["archived"] and row["locator"] == "tico_blob":
                seen = visuals.view_for(
                    self.app, self.store.settings, c, who, fid, int(row["current_version"] or 0), "page", later
                )
        for settle in later:  # Tico file hosting's check asks its bucket: never while holding a connection
            settle()
        if page:
            shown["visual_src"] = seen.get("src") if seen else None
            if seen and seen.get("app"):
                shown["visual_app"] = True
        return {"file": shown}

    def versions(self, who, fid):
        with self.store.read() as c:
            row = self.visible_file(c, who, fid)
            caches = {"repo": {}}
            out = []
            from .file_signings import signed_versions

            signed = signed_versions(c, [fid])
            for v in c.execute("SELECT * FROM bot_file_versions WHERE file_id=? ORDER BY version DESC", (fid,)):
                out.append(
                    {
                        "version": v["version"],
                        "current": v["version"] == row["current_version"],
                        "signed": signed.get((fid, v["version"])),
                        "name": v["name"],
                        "size": v["size"],
                        "mime": v["mime"],
                        "digest": v["source_digest"] or v["digest"],
                        "actor": v["actor"],
                        "created_at": v["created_at"],
                        "url": f"/api/v2/files/{fid}/versions/{v['version']}",
                        "github_url": self.github_url(c, row["bot_id"], v, caches),
                        **{
                            k: v[k]
                            for k in (
                                "width",
                                "height",
                                "duration_ms",
                                "poster_blob_id",
                                "thumb_blob_id",
                                "media_state",
                            )
                        },
                    }
                )
            return {"file": fid, "versions": out}

    def activity_log(self, who, fid):
        with self.store.read_transaction() as c:
            file_row = self.visible_file(c, who, fid)
            from . import pages as pages_mod

            manager = pages_mod.may_manage(c, self.auth, who, file_row)
            manager_only = {"page.access_changed", "page.converted", "page.shared", "page.access_requested"}
            raw_rows = list(
                c.execute("SELECT * FROM bot_file_activity WHERE file_id=? ORDER BY id DESC LIMIT 500", (fid,))
            )
            H.prime_tasks(c, {r["task_id"] for r in raw_rows}, with_tags=False)  # who may read each, which no tag says
            ref_cache = {}
            rows = []
            for r in raw_rows:
                if r["action"] in manager_only and not manager:
                    continue
                if r["task_id"] and not privacy.task_readable(c, who, H.task_untagged(c, r["task_id"])):
                    continue
                data = H._json(r["detail"], {}) if isinstance(r["detail"], str) else r["detail"]
                if isinstance(data, dict) and (
                    any(k in data for k in ("before", "after", "requester")) or isinstance(data.get("added"), dict)
                ):
                    if not manager:
                        continue
                if data and page_ref_denials(c, self.auth, who, [data], ref_cache):
                    continue
                rows.append(
                    {
                        "id": r["id"],
                        "actor": r["actor"],
                        "action": r["action"],
                        "task_id": r["task_id"],
                        "version": r["version"],
                        "digest": r["digest"],
                        "created_at": r["created_at"],
                    }
                )
            return {"file": fid, "activity": rows}

    def readable_version(self, c, who, fid, version=None):
        """The stored version (`stored_version`) `who` may read the bytes of: version `version` of the file, else its
        current one. Refused as its download is (version_refusal), each refusal logged (refuse_serve). For every caller
        that serves or hands on those bytes: the download, an email draft's attachment."""
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        if not row:
            refuse_serve(c, who, fid, version, "no_row")
        # Adopted legacy blob IDs keep their original bytes at an unversioned URL.
        number = (row["current_version"] if is_file_id(fid) else 1) if version is None else version
        v = stored_version(c, fid, number)
        refused = version_refusal(c, self.auth, who, row, number, v)
        if refused == "audience":
            refuse_serve(c, who, fid, version, refused)
        elif refused == "no_version":
            message = "This file has no stored copy to open" if not v else "File not found"
            refuse_serve(c, who, fid, number, refused, message=message)
        elif refused:
            refuse_serve(c, who, fid, number, refused, v if refused in ("blob_fence", "file_fence") else None)
        return v

    def serve(self, who, fid, version=None, meta=False, request=None, derivative=None):
        """The bytes of one version through Tico, never a storage address. Each refusal logs its check (refuse_serve)."""
        with self.store.read() as c:
            v = self.readable_version(c, who, fid, version)
            if meta:
                return {
                    "id": fid,
                    "name": v["name"],
                    "size": v["size"],
                    "content_type": v["mime"],
                    **{
                        k: v[k]
                        for k in ("width", "height", "duration_ms", "poster_blob_id", "thumb_blob_id", "media_state")
                    },
                }
            if derivative:
                bid = v[derivative + "_blob_id"]
                found = c.execute("SELECT * FROM blobs WHERE id=?", (bid,)).fetchone() if bid else None
                if not found:
                    from .file_metadata import preview_missing

                    raise preview_missing(derivative, v)
                v = found
                blob = dict(v)
            else:
                blob = {"digest": v["blob_digest"], "size": v["size"], "name": v["name"], "content_type": v["mime"]}
        from .file_delivery import serve

        return serve(request, self.blobs, blob, version is not None)


MENTIONS_DESCRIPTION = (
    "Turns the file paths and names a bot wrote (in a message, a page, a report) into its files, for links. "
    "A value with a folder (`reports/pack.docx`, `/home/bot/checkout/reports/pack.docx`) matches the file published "
    "from that path in the bot's checkout, else the one file whose path it ends with or that ends with it. A bare name "
    "(`pack.docx`) matches only when exactly one of the bot's files has that name. Only the files the caller may see "
    "count, by each file's current version; archived files and links never match. A value that is not exactly one "
    "file is absent from `files`: none, two or more (never a guess), or one the caller may not read all look the same. "
    "Tico's web app also tries a bare name inside a folder named earlier in the same paragraph; this route does not, "
    "so send the joined path yourself. A caller who may see the bot but none of its files gets 200 with `files` "
    "empty, as does a request with no m. Errors: 401 not signed in, 404 no such bot or one the caller may not see, "
    "422 more than 60 m values."
)


@dataclass(frozen=True)
class Services:
    """What this app's file routes use, set by `wire` (media.wire calls it in create_app)."""

    files: "Files"


def wire(app: FastAPI, store: "Store", auth: "Auth", blobs: "Blobs", mutate: Callable[..., Any]) -> "Files":
    """The app's Files, and the library, pages, page apps and signings made with it, in that order. create_app
    includes their routes: `router` (PATCH /api/v2/files/{fid}, before the library's DELETE), the library's,
    file_details', the pages', the page apps', then `late_router` and the signings'."""
    from . import file_reviews

    file_reviews.AUTH = auth  # an OK's giver is checked against the file at the OK, its use and its verdict
    files = Files(app, store, auth, blobs, mutate)
    app.state.files = files
    app.state.files_services = Services(files=files)
    file_library.wire(app, store, auth, files)
    from . import file_signings, page_apps, pages

    pages.wire(app, store=store, auth=auth, files=files)
    page_apps.wire(app, store=store, auth=auth, files=files, pages=app.state.pages)
    file_signings.wire(app, blobs, files)
    return files


def _files(request: Request) -> "Files":
    services: Services = request.app.state.files_services
    return services.files


router = api_routing.router()
# The files' routes after the library's, file_details', the pages' and the page apps' (create_app includes them).
late_router = api_routing.router()


# Before the library's DELETE /api/v2/files/{fid}: the API document lists a path's methods in this order.
@router.patch(
    "/api/v2/files/{fid}",
    **api_v2(
        "Files",
        "editBotFile",
        "Change a file's title or task, remove it from the list (archive) or promote it bot-wide (owner and bot administrators)",
        "BotFileResult",
    ),
)
def edit(request: Request, fid: str, body: FileEdit):
    return _files(request).edit(request, fid, body)


upload_doc = {
    "requestBody": {
        "required": True,
        "content": {
            "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "text": {"type": "string"},
                        "content_base64": {"type": "string"},
                        "title": {"type": "string"},
                        "task": {"type": "string"},
                        "scope": {"enum": ["task", "bot"]},
                        "from": {"type": "string", "description": "The file this one was made from"},
                    },
                }
            },
        },
    }
}


@late_router.post(
    "/api/v2/files/uploads",
    **api_v2(
        "Files",
        "uploadBotFile",
        "A bot (or its computer) publishes a file: raw bytes with the fields in the query, or JSON text/content_base64",
        "BotFileResult",
        openapi_extra=upload_doc,
    ),
)
@api_routing.guarded(body_limit=PUBLISHED)
async def upload(request: Request):
    """A bot (or the computer running its turn) publishes a file. Raw bytes with the fields in
    the query, or JSON with text or content_base64. Up to 25 MB raw, 2 MB as JSON. Video and audio
    streams up to the server's upload limit (features.file_media_stream)."""
    if raw_media(request):
        return await _files(request).publish_stream(request, request.state.identity, dict(request.query_params))
    fields, data = _files(request).read_input(
        request.headers.get("content-type", ""), await request.body(), request.query_params
    )
    return await asyncio.to_thread(_files(request).publish, request, request.state.identity, fields, data)


@late_router.post(
    "/api/v2/files/imports",
    **api_v2(
        "Files",
        "importFile",
        "Bytes the bot's computer copied from an S3 object; a changed etag is a new version",
        "BotFileResult",
        openapi_extra=upload_doc,
    ),
)
@api_routing.guarded(body_limit=IMPORTED)
async def imported(request: Request):
    """Bytes the bot's computer copied from an S3 object (`tico file import`), with its `source`
    (s3://bucket/key) and `etag`. A changed etag is a new version. Video and audio stream, as uploads do."""
    if raw_media(request, imported=True):
        return await _files(request).publish_stream(
            request, request.state.identity, dict(request.query_params), imported=True
        )
    fields, data = _files(request).read_input(
        request.headers.get("content-type", ""), await request.body(), request.query_params
    )
    if not fields.get("source"):
        raise Problem("validation", "Say the s3:// source", 422)
    return await asyncio.to_thread(
        _files(request).publish, request, request.state.identity, fields, data, imported=True
    )


@late_router.post(
    "/api/v2/files/links",
    **api_v2(
        "Files",
        "addFileLink",
        "Register or touch an https document (Google, Notion, Figma, any site); Tico keeps the address only",
        "BotFileResult",
    ),
)
def links(request: Request, body: LinkBody):
    """Register or touch an https document (Google, Notion, Figma, anything). Tico stores the
    address only: it never fetches the document or holds a provider token."""
    return _files(request).link(request, body)


@late_router.post("/api/v2/files/dates")
def file_dates(request: Request, body: FileDates):
    """When files the bot's computer already published were written, by digest and without their bytes."""
    return _files(request).dates(request, body)


@late_router.get(
    "/api/v2/bots/{bot}/files",
    **api_v2(
        "Files",
        "listBotFiles",
        "A bot's files the caller may see, newest activity first, with the visible total by default (include_total=false skips the count and returns null); limit and cursor page; q (every word, in the name, text or path), kind (a Library kind: page, document, image, data, media, other; each file's library_kind, not its stored kind) narrow the same list. media=1 is the agent page's Made recently instead: its newest limit stored images and videos on tasks the caller may read, uncounted (total null), unpaged and has_more false",
        "BotFileList",
    ),
)
def bot_files(
    request: Request,
    bot: str,
    limit: int = 20,
    cursor: str = "",
    q: Annotated[str, Query(max_length=200)] = "",
    kind: str = "",
    media: bool = False,
    include_total: bool = True,
):
    if media:
        return _files(request).made_recently(request.state.identity, bot, max(1, min(limit, LIST_MAX)))
    return _files(request).listing(
        request.state.identity, bot, max(1, min(limit, LIST_MAX)), cursor, q=q, kind=kind, include_total=include_total
    )


@late_router.get(
    "/api/v2/bots/{bot}/files/mentions",
    **api_v2(
        "Files",
        "resolveBotFileMentions",
        "The bot's files that the paths and names it wrote name (m, up to 60): each name that is exactly one file the caller may see, keyed by the name as sent; any other name is absent",
        "BotFileMentions",
        description=MENTIONS_DESCRIPTION,
        parameters={
            "m": "A path or file name as the bot wrote it; repeat for each (m=a&m=b), at most 60. Values are "
            "trimmed, a repeat counts once, and one over 300 characters is ignored. Before matching, "
            "\\ becomes / and a leading ./ is dropped; the answer keeps the value as sent (trimmed)"
        },
        responses={"404": error("not_found: no such bot, or one the caller may not see")},
    ),
)
def bot_file_mentions(
    request: Request, bot: str, m: Annotated[list[str] | None, Query(max_length=MENTIONS_MAX)] = None
):
    return _files(request).mentions(request.state.identity, bot, m or [])


@late_router.patch(
    "/api/v2/files/{fid}/versions/{number}",
    **api_v2("Files", "editFileVersion", "Edit a version's note or question as its author", "VersionReview"),
)
def edit_version(request: Request, fid: str, number: int, body: M.FileVersionEdit, deps: Injected):
    store, auth, mutate = deps.store, deps.auth, deps.mutate
    who = request.state.identity

    def current_task(c):
        row = c.execute("SELECT task_id FROM bot_files WHERE id=?", (fid,)).fetchone()
        if not row:
            row = c.execute("SELECT task_id FROM task_assets WHERE blob_id=?", (fid,)).fetchone()
        if not row or not row["task_id"]:
            raise Problem("not_found", "Task file not found", 404)
        auth.task(c, who, row["task_id"], tags=False)
        return row["task_id"]

    mutate(
        request,
        body,
        lambda c: edit_file_version(c, auth, who, current_task(c), fid, number, body),
        check=current_task,
    )
    # A retry preserves the edit but reads current message provenance, including projected answers.
    with store.read() as c:
        current_task(c)
        return version_review(c, fid, number, actor=privacy.actor(who))


@late_router.get("/api/v2/file-approvals")
def file_approved(
    request: Request,
    deps: Injected,
    file: str = "",
    version: int | None = None,
    path: str = "",
    digest: str = "",
    by: str = "human",
):
    """Whether this exact file version is approved (`tico file approved`): by file id and version (the current one
    without), or by a path in the bot's checkout and the SHA-256 of its bytes now; `by` whose verdicts count."""
    from . import file_reviews

    if version is not None and version < 1 or digest and not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise Problem("validation", "version is 1 or more and digest is a SHA-256 in hex", 422)
    with deps.store.read() as c:
        return file_reviews.approved(
            c,
            deps.auth,
            request.state.identity,
            fid=file or None,
            version=version,
            path=path.replace("\\", "/").strip("/") or None,
            digest=digest or None,
            by=by,
        )


@late_router.post("/api/v2/file-reviews")
def file_review(request: Request, body: M.FileReview, deps: Injected):
    """A verdict given directly (`tico file review`): a bot reviewing another bot's file, or a person."""
    from . import file_reviews

    who = request.state.identity
    path = (body.path or "").replace("\\", "/").strip("/") or None
    return deps.mutate(
        request,
        body,
        lambda c: file_reviews.review(
            c,
            deps.auth,
            who,
            fid=body.file,
            version=body.version,
            path=path,
            digest=body.digest,
            task=body.task,
            verdict=body.verdict,
            note=body.note.strip(),
        ),
    )


@late_router.get(
    "/api/v2/files/{fid}/activity",
    **api_v2("Files", "listFileActivity", "A file's append-only activity, newest first", "FileActivity"),
)
def activity(request: Request, fid: str):
    return _files(request).activity_log(request.state.identity, fid)


@late_router.get(
    "/api/v2/files/{fid}/info",
    **api_v2(
        "Files",
        "getBotFile",
        "One file as its bot's Files list shows it (404 when the viewer cannot see it)",
        "BotFileShown",
    ),
)
def info(request: Request, fid: str):
    return _files(request).info(request.state.identity, fid)


@late_router.get(
    "/api/v2/files/{fid}/versions",
    **api_v2("Files", "listFileVersions", "A file's versions, newest first", "FileVersions"),
)
def versions(request: Request, fid: str):
    return _files(request).versions(request.state.identity, fid)


@late_router.head("/api/v2/files/{fid}/versions/{number}", include_in_schema=False)
@late_router.get(
    "/api/v2/files/{fid}/versions/{number}",
    **api_v2(
        "Files",
        "getFileVersion",
        "The bytes of one version (a download, never a storage address)",
        answer={
            "description": "The file's bytes (application/octet-stream, sent as an attachment)",
            "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
        },
    ),
)
def version_bytes(request: Request, fid: str, number: int):
    return _files(request).serve(request.state.identity, fid, number, request=request)
