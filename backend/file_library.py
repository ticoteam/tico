"""Library › Files: every file a viewer may see, whoever added it, with full-text search and the owner's hard delete
(docs/files.md, docs/pages.md).

One list over `bot_files`: a bot's files, task and chat attachments, people's uploads, links and imports. Each row is
decided by files.file_visible, the same check as every file read, so a file the viewer may not read never shows its
title, its text or even a count. Lists carry no totals; a list or a search scans a bounded number of rows and hands
back a cursor.

Search is SQLite FTS5 (`file_text`): the current version's text, filled when a version is published from the bytes in
hand, and by a bounded background pass for everything else (`backfill`). Markdown and text as is, HTML as its visible
text, CSV and TSV as the header and the first rows. PDF and Word (.docx) files are found by their name at once and by
their words once the background pass has read them in the document import's worker (docs_import_run.to_text), never in
the upload. Ranking follows Docs: title first, then text, with an excerpt.

Hard delete (the owner only) removes every version's bytes from wherever they are stored and keeps one row that says
the file was deleted, by whom and when, without its title or content. Bytes another file still uses stay.
"""

import asyncio
import base64
import binascii
import hashlib
import csv
import io
import json
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request

from . import api_routing
from . import file_details
from . import html_convert
from . import manual
from . import page_links
from . import names
from . import visuals
from .store import H, Problem
from .api_contract import api_v2

if TYPE_CHECKING:
    from .auth import Auth
    from .files import Files
    from .store import Store

LOG = logging.getLogger("tico.files")

LIST_MAX = 100
SEARCH_MAX = 50
LIST_BYTES = 256 * 1024  # a page of the list stops here, whatever its limit
SCAN_CHUNK = 200
SCAN_MAX = 5000  # rows one list or search looks at before it answers with a cursor
READ_MAX = 25 * 1024 * 1024  # bytes read to index one version
TEXT_MAX = 200_000  # characters kept per version
CSV_ROWS = 50
BACKFILL_BATCH = 100
PURGE_ATTEMPTS = 10
# What holds a blob apart from a message or a file (`release_message_files`): a task's attachment, one in the trash, a
# meeting's media, a scanned letter, a requirement's attached evidence.
BLOB_HOLDERS = (
    ("message_assets", "blob_id"),
    ("task_assets", "blob_id"),
    ("task_trash_assets", "blob_id"),
    ("media_assets", "blob_id"),
    ("mail_items", "blob_id"),
    ("letters", "source_blob_id"),
    ("letters", "original_blob_id"),
    ("letter_proofs", "blob_id"),
)
TEXT_TYPES = ("text/markdown", "text/plain", "application/json", "text/yaml")
TABLE_TYPES = {"text/csv": ",", "text/tab-separated-values": "\t"}
# Read by the background pass only, each in the document import's worker: the name the worker reads it as.
OFFICE_TYPES = {
    "application/pdf": "file.pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "file.docx",
}
OFFICE_BATCH = 5  # PDF and Word files one backfill call reads (a worker process each)
READ_SECONDS = 30  # the worker's time for one PDF or Word file read for search; past it, the file is found by name
PASS_SECONDS = 45  # no PDF or Word read starts this long after a pass began: newer uploads wait one pass at most
LATER = 0  # the version file_text_state holds while a file's title is indexed and its words wait for the pass
SWEPT = -1  # the same for a PDF or Word file from before words were read: read after every newer upload
SOON = 5  # seconds the pass loop rests, not its minute, while PDF or Word files still wait to be read
SWEEP_KEY = "file_library.office_sweep"  # registry_metadata: how far the pass over older PDF and Word files has come
SWEEP_BATCH = 1000  # index rows that pass looks at per call
# registry_metadata, "done" once a pass over every row found none left; every write since keeps its own file in line.
ADOPT_KEY = "file_library_adopted"  # each task attachment is a file (adopt_attachments)
RECONCILE_KEY = "file_library_reconciled"  # each file has its file_text_state row, at LATER or SWEPT while it waits

# Library kinds: the filter's words, from a file's stored kind (clients/bot_files.py KINDS); a page is its own kind.
KINDS = {
    "page": "Pages",
    "document": "Documents",
    "image": "Images",
    "data": "Data",
    "media": "Video and audio",
    "other": "Other",
}
STORED = {
    "document": ("document", "slides", "design"),
    "image": ("image",),
    "data": ("spreadsheet", "data"),
    "media": ("video", "audio"),
}


def kind_filter(kind):
    if not kind:
        return "1", []
    if kind not in KINDS:
        # A stored kind (a file's `kind`) is not a filter word; say which one is (its `library_kind`).
        hint = next(
            (f"{kind} is a stored kind; filter with {name}. " for name, group in STORED.items() if kind in group), ""
        )
        raise Problem("validation", hint + "kind is " + ", ".join(KINDS), 422)
    if kind == "page":
        return "p.file_id IS NOT NULL", []
    stored = [k for group in STORED.values() for k in group] if kind == "other" else list(STORED[kind])
    return (
        "p.file_id IS NULL AND f.kind "
        + ("NOT IN" if kind == "other" else "IN")
        + " (%s)" % ",".join("?" * len(stored))
    ), stored


def has_fts(c):
    return H._has_table(c, "file_text")


def has_pins(c):
    """Pins are another change's table (docs/pages.md); the filter and the row's places wait for it."""
    return H._has_table(c, "pins")


# ---------------------------------------------------------------------------------------------- cursors and scans
def cursor_cipher(key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM(hashlib.sha256(b"tico.file-cursor.v1\0" + key).digest())


def encode_cursor(stamp, ident, key):
    # Only a random nonce is public: both the row identity and its timestamp are authenticated ciphertext.
    nonce = secrets.token_bytes(12)
    sealed = cursor_cipher(key).encrypt(nonce, json.dumps([stamp, ident]).encode(), b"file-cursor-v1")
    return base64.urlsafe_b64encode(nonce + sealed).decode()


def decode_cursor(cursor, key):
    from cryptography.exceptions import InvalidTag

    try:
        sealed = base64.urlsafe_b64decode(cursor.encode())
        stamp, ident = json.loads(cursor_cipher(key).decrypt(sealed[:12], sealed[12:], b"file-cursor-v1"))
        if not isinstance(stamp, str) or not isinstance(ident, str) or not stamp or not ident:
            raise ValueError()
        return stamp, ident
    except (InvalidTag, ValueError, TypeError, binascii.Error, UnicodeError) as exc:
        raise Problem("validation", "That cursor is not valid", 422) from exc


def scan(c, select, where, params, limit, cursor, keep, *, cursor_key, prime=None):
    """(rows, next cursor): the newest `bot_files` rows (aliased `f`) matching `where` that `keep` accepts, at most
    `limit`, looked at in chunks. After SCAN_MAX rows it answers with what it has and a cursor where it stopped, so a
    list of files the viewer mostly may not see stays bounded and still pages on. `prime` is given each chunk before
    `keep` decides its rows, to read what every one of those checks needs together."""
    from .files import prime_visible

    out, last, scanned = [], None, 0
    position = decode_cursor(cursor, cursor_key) if cursor else None
    # Start with a small first chunk so page 1 does not prime visibility for 200 rows when limit is small; grow if
    # rows are filtered out and more chunks are needed, never fetching past SCAN_MAX in one call.
    chunk = min(SCAN_CHUNK, max(limit * 2, 40))
    while True:
        fetch = min(chunk, SCAN_MAX - scanned)
        clauses = list(where)
        args = list(params)
        if position:
            # A row value seeks the ordered index (bot_files_recent, bot_files_active_recent) to the cursor; the OR form
            # stepped through every newer row first. Both columns are NOT NULL, so the two say the same.
            clauses.append("(f.last_activity_at, f.id) < (?, ?)")
            args += [position[0], position[1]]
        sql = (
            select
            + (" WHERE " + " AND ".join(clauses) if clauses else "")
            + " ORDER BY f.last_activity_at DESC, f.id DESC LIMIT ?"
        )
        batch = c.execute(sql, (*args, fetch)).fetchall()
        prime_visible(c, batch)
        if prime:
            prime(batch)
        for r in batch:
            if keep(r):
                if len(out) == limit:
                    return out, encode_cursor(out[-1]["last_activity_at"], out[-1]["id"], cursor_key)
                out.append(r)
            last = r
        scanned += len(batch)
        if len(batch) < fetch:
            return out, None
        if scanned >= SCAN_MAX:
            return out, encode_cursor(last["last_activity_at"], last["id"], cursor_key)
        position = (last["last_activity_at"], last["id"])
        chunk = min(SCAN_CHUNK, chunk * 2)


# ---------------------------------------------------------------------------------------------- text
def extract(mime, data, full=False):
    """The searchable text of one version's bytes, or "" for a type it does not read here (PDF and Word are read by the
    background pass, `office_text`; other office files not at all).
    `full`: the whole text the bytes hold (up to READ_MAX bytes), with no cut for the search index (the Rules Owner reads it)."""
    mime = (mime or "").split(";", 1)[0].strip().lower()
    data = data[:READ_MAX]
    if mime in TEXT_TYPES:
        text = data.decode("utf-8", errors="replace")
    elif mime == "text/html":
        words, title = html_convert.to_text(data.decode("utf-8", errors="replace"))
        text = " ".join((title + " " + words).split())
    elif mime in TABLE_TYPES:
        reader = csv.reader(io.StringIO(data.decode("utf-8", errors="replace")), delimiter=TABLE_TYPES[mime])
        rows = []
        try:
            for i, row in enumerate(reader):
                if i > CSV_ROWS and not full:
                    break
                rows.append(" ".join(cell.strip() for cell in row))
        except csv.Error:
            pass
        text = "\n".join(rows)
    else:
        text = ""
    return text if full else text[:TEXT_MAX]


def reads_later(mime):
    """Whether a version of this type is indexed by its title now and by its words in the background pass."""
    return (mime or "").split(";", 1)[0].strip().lower() in OFFICE_TYPES


def index(c, fid, version, title, text, *, later=False):
    """Hold `text` as file `fid`'s searchable text at `version` (its title too). `later`: the words are read by the
    background pass, which takes it up because the version held (LATER) is not the file's."""
    now = H.now()
    version = LATER if later else version
    row = c.execute("SELECT doc FROM file_text_state WHERE file_id=?", (fid,)).fetchone()
    if row:
        c.execute("UPDATE file_text_state SET version=?,indexed_at=? WHERE file_id=?", (version, now, fid))
        doc = row["doc"]
    else:
        doc = c.execute(
            "INSERT INTO file_text_state(file_id,version,indexed_at) VALUES(?,?,?)", (fid, version, now)
        ).lastrowid
    if has_fts(c):
        c.execute("DELETE FROM file_text WHERE rowid=?", (doc,))
        c.execute("INSERT INTO file_text(rowid,title,text) VALUES(?,?,?)", (doc, title or "", text or ""))


def retitle(c, fid, title):
    """A renamed file is found by its new name at once."""
    row = c.execute("SELECT doc FROM file_text_state WHERE file_id=?", (fid,)).fetchone()
    if row and has_fts(c):
        c.execute("UPDATE file_text SET title=? WHERE rowid=?", (title or "", row["doc"]))


def unindex(c, fid):
    row = c.execute("SELECT doc FROM file_text_state WHERE file_id=?", (fid,)).fetchone()
    if row:
        if has_fts(c):
            c.execute("DELETE FROM file_text WHERE rowid=?", (row["doc"],))
        c.execute("DELETE FROM file_text_state WHERE file_id=?", (fid,))


def _unadopted(c, limit, task_id=None):
    """The attachments adopt_attachments takes: no file and no file's version is made of them."""
    return c.execute(
        "SELECT a.task_id,b.* FROM task_assets a JOIN blobs b ON b.id=a.blob_id "
        "WHERE NOT EXISTS (SELECT 1 FROM bot_file_versions v WHERE v.blob_id=b.id) "
        "AND NOT EXISTS (SELECT 1 FROM bot_files f WHERE f.id=b.id) "
        + ("AND a.task_id=? " if task_id is not None else "")
        + "LIMIT ?",
        (task_id, limit) if task_id is not None else (limit,),
    ).fetchall()


def adopt_attachments(c, settings, limit=BACKFILL_BATCH, task_id=None):
    """Task attachments people added when they made a task (`task_assets`) become files of the task, as a later
    attachment with the same name makes them (files.attach_task), so the Library lists them and search finds them by
    name at once; the pass reads their words. Only `task_id`'s when given (the upload that makes the task). How
    many."""
    from .files import Files
    from .views import default_bot
    from clients import bot_files as BF

    rows = _unadopted(c, limit, task_id)
    for b in rows:
        task = H.task_untagged(c, b["task_id"])
        if not task:
            continue
        bot = next(
            (
                H.actor_id(a)
                for a in (b["owner"], task["owner_id"], task["requester_id"])
                if H.is_bot(a) and H.bot(c, H.actor_id(a))
            ),
            None,
        ) or default_bot(c, settings)
        if not H.bot(c, bot):
            # No agent to keep it under yet: a later pass looks again.
            c.execute("DELETE FROM registry_metadata WHERE key=?", (ADOPT_KEY,))
            continue
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,task_id,current_version,"
            "first_activity_at,last_activity_at) VALUES(?,?,?,?,?,?,?,'tico_blob',?,1,?,?)",
            (
                b["id"],
                bot,
                "task:" + b["task_id"],
                "task-file:" + b["id"],
                b["name"],
                BF.kind_of(b["name"]),
                b["content_type"],
                b["task_id"],
                b["created_at"],
                b["created_at"],
            ),
        )
        Files.insert_task_version(
            c,
            b["id"],
            1,
            b["id"],
            b["digest"],
            b["size"],
            b["name"],
            b["content_type"],
            b["owner"],
            b["created_at"],
            pending=False,
        )
        index(c, b["id"], 1, b["name"], "", later=True)
    return len(rows)


def _progress(c, key):
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row else "0"


def _set_progress(c, key, value):
    c.execute(
        "INSERT INTO registry_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def sweep_office(c, limit=SWEEP_BATCH):
    """Once per database, in resumable steps: PDF and Word files indexed before their words were read (with no text)
    go back in line for the background pass. registry_metadata keeps the last index row looked at, then "done". How
    many it put back in line."""
    after = _progress(c, SWEEP_KEY)
    if after == "done":
        return 0
    if not has_fts(c):
        rows, queued = [], []
    else:
        rows = c.execute(
            "SELECT s.doc,s.file_id,s.version=f.current_version AND t.text='' AND lower(v.mime) IN (?,?) AS queue "
            "FROM file_text_state s JOIN bot_files f ON f.id=s.file_id "
            "LEFT JOIN bot_file_versions v ON v.file_id=f.id AND v.version=f.current_version "
            "LEFT JOIN file_text t ON t.rowid=s.doc WHERE s.doc>? ORDER BY s.doc LIMIT ?",
            (*OFFICE_TYPES, int(after), limit),
        ).fetchall()
        queued = [r["file_id"] for r in rows if r["queue"]]
        c.executemany("UPDATE file_text_state SET version=? WHERE file_id=?", [(SWEPT, fid) for fid in queued])
    _set_progress(c, SWEEP_KEY, "done" if len(rows) < limit else str(rows[-1]["doc"]))
    return len(queued)


def clock():
    """Seconds on a monotonic clock (tests set it)."""
    return time.monotonic()


def office_text(mime, data):
    """A PDF or Word file's words, read in the document import's worker; "" when it has none to give (a scan, a
    password, a broken or unsafe file). docs_import_run.Busy when a person's imports hold every worker."""
    from . import docs_import_run

    try:
        return docs_import_run.to_text(OFFICE_TYPES[mime], data, max_chars=TEXT_MAX, time_limit=READ_SECONDS)
    except ValueError as exc:
        LOG.info("a %s is found by its name only: %s", OFFICE_TYPES[mime].rsplit(".", 1)[1].upper(), exc)
        return ""


def _write(store, found):
    with store.transaction() as c:
        for fid, version, text in found:
            # The title as it is now: a rename while the bytes were read had no index row to retitle yet.
            now = c.execute("SELECT current_version,state,title FROM bot_files WHERE id=?", (fid,)).fetchone()
            if now and now["current_version"] == version and now["state"] != "deleted":
                index(c, fid, version, now["title"], text)


def backfill(store, blobs, limit=BACKFILL_BATCH, deadline=None, waiting=None):
    """One bounded pass: adopt task attachments, then index files whose current version the index does not hold yet,
    oldest upload first, so a newer upload never holds an older one back, and files from before words were read
    (SWEPT) last. At most OFFICE_BATCH of them PDF or Word, none started after `deadline` (clock(); PASS_SECONDS from
    now when not given), each saved as soon as it is read; the ids of those left for a later call go in `waiting`.
    Bytes are read with no transaction open. How many files it indexed."""
    from . import docs_import_run

    if deadline is None:
        deadline = clock() + PASS_SECONDS

    # Finding that no attachment is waiting reads every one of them, so it is noted, in the write that found it: an
    # attachment left waiting meanwhile (adopt_attachments clears the note) is never noted as taken in.
    with store.read() as c:
        adopted = _progress(c, ADOPT_KEY) == "done"
        owed = not adopted or _progress(c, SWEEP_KEY) != "done"
    if owed:
        with store.transaction() as c:
            if not adopted and not adopt_attachments(c, store.settings, limit):
                _set_progress(c, ADOPT_KEY, "done")
            sweep_office(c)
    with store.read() as c:
        reconciled = _progress(c, RECONCILE_KEY) == "done"
        todo = c.execute(
            "SELECT f.id,f.locator,f.url,f.current_version,v.mime,v.size,v.digest FROM "
            + (
                "file_text_state s JOIN bot_files f ON f.id=s.file_id "
                if reconciled
                else "bot_files f LEFT JOIN file_text_state s ON s.file_id=f.id "
            )
            + "LEFT JOIN bot_file_versions v ON v.file_id=f.id AND v.version=f.current_version "
            "WHERE f.state<>'deleted' AND "
            + (
                "s.version<=0 AND s.version<>f.current_version "
                if reconciled
                else "(s.file_id IS NULL OR s.version<>f.current_version) "
            )
            + "ORDER BY COALESCE(s.version=?,0),f.last_activity_at LIMIT ?",
            (SWEPT, limit),
        ).fetchall()
    if not todo and not reconciled:
        with store.transaction() as c:
            _set_progress(c, RECONCILE_KEY, "done")
    found, office, read = [], 0, 0
    for r in todo:
        text = ""
        if r["locator"] == "remote_link":
            text = r["url"] or ""
        elif r["digest"] and (r["size"] or 0) <= READ_MAX:
            mime = (r["mime"] or "").split(";", 1)[0].strip().lower()
            if mime in OFFICE_TYPES:
                if office >= OFFICE_BATCH or clock() >= deadline:
                    if waiting is not None:
                        waiting.append(r["id"])
                    continue  # the next call reads it
                office += 1
                try:
                    text = office_text(mime, blobs.get(r["digest"]))
                except docs_import_run.Busy:
                    office = OFFICE_BATCH  # people's imports first: the next pass tries again
                    if waiting is not None:
                        waiting.append(r["id"])
                    continue
                except (OSError, Problem):  # its bytes are not where they should be: found by its name
                    LOG.warning("file %s: its text could not be read for search", r["id"], exc_info=True)
                _write(store, [(r["id"], r["current_version"], text)])  # searchable now, not after the batch
                read += 1
                continue
            elif mime in TEXT_TYPES or mime in TABLE_TYPES or mime == "text/html":
                try:
                    text = extract(mime, blobs.get(r["digest"]))
                except Exception:
                    LOG.warning("file %s: its text could not be read for search", r["id"], exc_info=True)
        found.append((r["id"], r["current_version"], text))
    if found:
        _write(store, found)
    return len(found) + read


# ---------------------------------------------------------------------------------------------- the library
class Library:
    def __init__(self, app, store, auth, files):
        self.app, self.store, self.auth, self.files = app, store, auth, files

    def _team_where(self, c, who, gid):
        """A team's files: its bots' (the group and the groups under it, as team pages count them) and any file on a
        task one of its bots or people owns."""
        from . import groups as G
        from . import people as P

        roster = G._roster(c)
        if gid not in (roster.get("org_groups") or {}):
            raise Problem("not_found", "Team not found", 404)
        below, configs = P.group_and_below(gid, roster), G._configs(c)
        team = {"bot:" + s for s in configs if P.team_of(s, configs, roster) in below}
        team |= {"human:" + p["id"] for p in P.visible_people(roster) if p.get("team") in below}
        actors = sorted(team)
        bots = [a[4:] for a in actors if a.startswith("bot:")]
        return (
            "(f.bot_id IN (SELECT value FROM json_each(?)) OR f.task_id IN "
            "(SELECT id FROM tasks WHERE owner_id IN (SELECT value FROM json_each(?))))"
        ), [json.dumps(bots), json.dumps(actors)]

    def _readable_pin_places(self, c, who):
        """Agent sidebar places (`bot:<slug>`) with page pins that exist and the caller may read (pins.pinned_places)."""
        from . import relationship_runs

        if not has_pins(c) or who.actor == relationship_runs.ACTOR or who.role not in ("owner", "human", "bot"):
            return frozenset()
        resolved: dict[str, str] = {}
        for (place,) in c.execute("SELECT DISTINCT place FROM pins WHERE place LIKE 'bot:%' AND item LIKE 'page:%'"):
            raw = str(place)[4:].strip()
            if not raw:
                continue
            ident = (H.resolve_bot(c, raw) or {}).get("id", raw)
            if H.bot(c, ident):
                resolved[str(place)] = ident
        if not resolved:
            return frozenset()
        access = self.auth.bot_accesses(c, who, list(set(resolved.values())))
        return frozenset(place for place, bid in resolved.items() if (access.get(bid) or {}).get("read"))

    @staticmethod
    def _pins(c, fid, readable_places=None):
        """The readable agent sidebars a file is pinned to (backend/pins.py): private sidebars stay hidden."""
        if not has_pins(c) or (readable_places is not None and not readable_places):
            return []
        places = [
            str(r["place"])
            for r in c.execute(
                "SELECT DISTINCT place FROM pins WHERE item=? AND place LIKE 'bot:%' ORDER BY place", ("page:" + fid,)
            )
        ]
        return [p for p in places if p in readable_places] if readable_places is not None else places

    @staticmethod
    def _pins_map(c, fids, readable_places=None):
        """{file_id: readable agent sidebar places} in one query per chunk (backend/pins.py)."""
        if not fids or not has_pins(c) or (readable_places is not None and not readable_places):
            return {}
        out: dict[str, list[str]] = {}
        for part in H.chunks(list(dict.fromkeys(fids))):
            items = ["page:" + fid for fid in part]
            marks = ",".join("?" * len(items))
            for r in c.execute(
                f"SELECT DISTINCT item, place FROM pins WHERE item IN ({marks}) AND place LIKE 'bot:%' "
                "ORDER BY item, place",
                items,
            ):
                place = str(r["place"])
                if readable_places is not None and place not in readable_places:
                    continue
                out.setdefault(str(r["item"])[5:], []).append(place)
        return out

    def row_view(self, c, who, r, caches, known, tags, *, ahead=None, pins=None):
        page = r["page_cadence"] is not None
        value = self.files.view(c, who, r, caches, page=page, ahead=ahead)
        if pins is None:
            pin_places = caches.get("pin_places")
            if pin_places is None:
                pin_places = self._readable_pin_places(c, who)
                caches["pin_places"] = pin_places
            pins = self._pins(c, r["id"], pin_places)
        value.update(
            kind_label=KINDS[library_kind(r["kind"], page)],
            library_kind=library_kind(r["kind"], page),
            bot_name=known.get("bot:" + r["bot_id"], r["bot_id"]),
            actor_name=known.get(value.get("actor") or "", ""),
            page={"cadence": r["page_cadence"], "archived": bool(r["page_archived"])} if page else None,
            archived=bool(r["archived"] or (page and r["page_archived"])),
            pins=pins,
            tags=tags,
        )
        value.update(self.page_info(c, who, r), may_write=page_links.may_write(c, self.auth, who, r))
        for key in ("poster_blob_id", "thumb_blob_id"):
            value.pop(key, None)
        return value

    def page_info(self, c, who, row):
        links = page_links.links_of(c, self.auth, who, row["id"])
        return {
            "links": links[:5],
            "links_more": max(0, len(links) - 5),
            "writers": page_links.writers_of(c, row["id"]),
        }

    def listing(
        self,
        who,
        *,
        kind="",
        bot="",
        team="",
        task="",
        linked="",
        role="",
        writer="",
        tag="",
        since="",
        until="",
        pinned=False,
        archived=False,
        stale=False,
        limit=50,
        cursor="",
    ):
        if who.role not in ("owner", "human", "bot"):
            raise Problem("forbidden", "People and bots list files", 403)
        where = ["f.state<>'deleted'", "(f.locator<>'tico_blob' OR f.current_version>0)"]
        params = []
        where.append("(f.archived=1 OR p.archived=1)" if archived else "f.archived=0 AND COALESCE(p.archived,0)=0")
        if stale:
            if kind and kind != "page":
                raise Problem("validation", "Staleness filters pages", 422)
            kind = "page"
        if kind:
            sql, args = kind_filter(kind)
            where.append(sql)
            params += args
        if task:
            where.append("f.task_id=?")
            params.append(task)
        if since:
            where.append("f.last_activity_at>=?")
            params.append(since)
        if until:
            where.append("f.last_activity_at<?")
            params.append(until)
        with self.store.read_transaction() as c:
            if bot:
                bot = (H.resolve_bot(c, bot) or {}).get("id", H.actor_id(bot))
                where.append("f.bot_id=?")
                params.append(bot)
            if tag:
                where.append(TAG_SQL)
                params.append(file_details.tag_id(c, who, tag) or "")
            if team:
                sql, args = self._team_where(c, who, team)
                where.append(sql)
                params += args
            pin_places = None
            if pinned:
                pin_places = self._readable_pin_places(c, who)
                if pin_places:
                    where.append(
                        "EXISTS (SELECT 1 FROM pins WHERE item='page:' || f.id "
                        "AND place IN (SELECT value FROM json_each(?)))"
                    )
                    params.append(json.dumps(sorted(pin_places)))
                else:
                    where.append("0")
            cache, caches = {}, {"task": {}, "repo": {}, "pin_places": pin_places}
            cursor_key = visuals.key_for(self.app, self.store.settings)

            with page_links.visible_filters(c, self.auth, who, linked, role, writer) as (sql, args):
                page_sql, page_args = [], []
                if stale:
                    from .pages import page_list_filters

                    page_sql, page_args = page_list_filters(c, stale=True)
                from .files import prime_reader

                rows, nxt = scan(
                    c,
                    "SELECT f.*,p.cadence AS page_cadence,p.archived AS page_archived FROM bot_files f "
                    "LEFT JOIN pages p ON p.file_id=f.id",
                    [*where, *sql, *page_sql],
                    [*params, *args, *page_args],
                    limit,
                    cursor,
                    lambda r: self.files.visible(c, who, r, cache),
                    cursor_key=cursor_key,
                    prime=lambda batch: prime_reader(c, self.auth, who, batch),
                )
            tags_by_file = file_details.tags_of(c, who, [r["id"] for r in rows])
            # About what each row costs on the wire, the tags this reader sees included: the page ends before the row
            # that would pass the cap, and always holds one, so its cursor moves on.
            spent = 0
            for n, r in enumerate(rows):
                spent += 900 + len(r["title"] or "") * 2 + len(json.dumps(tags_by_file[r["id"]]))
                if n and spent > LIST_BYTES:
                    rows = rows[:n]
                    nxt = encode_cursor(rows[-1]["last_activity_at"], rows[-1]["id"], cursor_key)
                    break
            page_links.prime(c, rows)
            known = names.lookup(c, {"bot:" + r["bot_id"] for r in rows})
            if rows and pin_places is None:
                pin_places = self._readable_pin_places(c, who)
                caches["pin_places"] = pin_places
            versions, last = self.files._view_ahead(c, rows)
            pins_by_file = self._pins_map(c, [r["id"] for r in rows], pin_places)
            files = [
                self.row_view(
                    c,
                    who,
                    r,
                    caches,
                    known,
                    tags=tags_by_file.get(r["id"], []),
                    ahead=(versions.get(r["id"]), last.get(r["id"])),
                    pins=pins_by_file.get(r["id"], []),
                )
                for r in rows
            ]
            known.update(names.lookup(c, {f["actor"] for f in files if f.get("actor")}))
            for f in files:
                f["actor_name"] = known.get(f.get("actor") or "", "")
        return {"files": files, "has_more": nxt is not None, "next_cursor": nxt}

    def search(self, who, q, limit=20, *, kind="", linked="", role="", writer="", tag="", page_kind="", stale=False):
        """Files `who` may read whose title or text matches, best first, each with an excerpt. Archived and deleted
        files are left out, as Docs leaves out archived docs. With `tag`, only files carrying it; a tag alone lists
        them, newest first."""
        if who.role not in ("owner", "human", "bot"):
            raise Problem("forbidden", "People and bots search files", 403)
        if page_kind or stale:
            if kind and kind != "page":
                raise Problem("validation", "Page kind and staleness filter pages", 422)
            kind = "page"
        kind_sql, kind_args = kind_filter(kind)
        tokens = manual.query_words(q)
        if not tokens and not tag:
            raise Problem("query", "Search needs at least one word", 422)
        with self.store.read_transaction() as c:
            if tag:
                kind_sql, kind_args = (
                    f"({kind_sql}) AND {TAG_SQL}",
                    [*kind_args, file_details.tag_id(c, who, tag) or ""],
                )
            with page_links.visible_filters(c, self.auth, who, linked, role, writer) as (sql, args):
                from .pages import page_list_filters

                page_sql, page_args = page_list_filters(c, kind=page_kind, stale=stale)
                where = " AND ".join([f"({kind_sql})", *sql, *page_sql])
                where_args = [*kind_args, *args, *page_args]
                candidates = (
                    self._candidates(c, tokens, where, where_args) if tokens else self.tagged(c, where, where_args)
                )
            from .files import prime_reader, prime_visible

            cache, out, texts = {}, [], {}
            want = limit * 4
            for start in range(0, len(candidates), SCAN_CHUNK):
                chunk = candidates[start : start + SCAN_CHUNK]
                prime_visible(c, chunk)
                prime_reader(c, self.auth, who, chunk)
                shown = [r for r in chunk if self.files.visible(c, who, r, cache)]
                if not tokens:  # a tag alone keeps the newest first
                    out.extend((0, r) for r in shown[:limit])
                    if len(out) >= limit:
                        break
                    continue
                pos = 0
                while pos < len(shown) and len(out) < want:
                    need = want - len(out)
                    batch = shown[pos : pos + max(limit, need)]
                    pos += len(batch)
                    out.extend(_search_batch(c, batch, tokens, texts))
                if len(out) >= want:
                    # The final chunk still contributes to ranking. A later title can rule out its body only
                    # when even five hits per token cannot beat the last result (ties keep the earlier row).
                    if pos < len(shown) and limit:
                        cutoff = sorted(map(_search_rank, out))[limit - 1]
                        contenders = [
                            r for r in shown[pos:] if _search_rank((_search_score(r, tokens, None), r)) < cutoff
                        ]
                        for i in range(0, len(contenders), want):
                            out.extend(_search_batch(c, contenders[i : i + want], tokens, texts))
                    break
            if tokens:
                out.sort(key=_search_rank)
            out = out[:limit]
            page_links.prime(c, [r for _, r in out])
            tags_by_file = file_details.tags_of(c, who, [r["id"] for _, r in out])
            known = names.lookup(c, {"bot:" + r["bot_id"] for _, r in out})
            from .pages import list_marks

            page_marks = list_marks(c, who, [r for _, r in out]) if kind == "page" else {}
            return {
                "results": [
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "kind": r["kind"],
                        "library_kind": library_kind(r["kind"], r["page_cadence"] is not None),
                        "bot": r["bot_id"],
                        "bot_name": known.get("bot:" + r["bot_id"], r["bot_id"]),
                        "version": r["current_version"],
                        "updated_at": r["last_activity_at"],
                        "url": r["url"] if r["locator"] == "remote_link" else None,
                        "page": r["page_cadence"] is not None,
                        "excerpt": excerpt(texts.get(r["id"], ""), tokens),
                        "score": round(score, 3),
                        "tags": tags_by_file.get(r["id"], []),
                        "may_write": page_links.may_write(c, self.auth, who, r),
                        **({"page_marks": page_marks[r["id"]]} if r["id"] in page_marks else {}),
                        **(self.page_info(c, who, r) if r["page_cadence"] is not None else {}),
                    }
                    for score, r in out
                ]
            }

    def _candidates(self, c, tokens, kind_sql="1", kind_args=()):
        return self.candidates(c, tokens, kind_sql, kind_args)

    @staticmethod
    def tagged(c, where, args):
        """The files a tag filter (in `where`) keeps when no words are asked for, newest first, at most SCAN_MAX."""
        return c.execute(
            "SELECT f.*,p.cadence AS page_cadence,'' AS text FROM bot_files f LEFT JOIN pages p ON p.file_id=f.id "
            "WHERE f.state<>'deleted' AND f.archived=0 AND COALESCE(p.archived,0)=0 AND (" + where + ") "
            "ORDER BY f.last_activity_at DESC, f.id DESC LIMIT ?",
            (*args, SCAN_MAX),
        ).fetchall()

    @staticmethod
    def candidates(c, tokens, kind_sql="1", kind_args=(), *, bot="", every=False):
        """Rows whose title or text match, best match first, at most SCAN_MAX: FTS5 when the build has it, else
        titles alone. `bot` keeps one bot's files; `every` wants every word (a list narrowed as it is typed, the bot's
        Files), never the looser any-word match a question in a sentence falls back to. Each row's `text` is '': the
        ranking sort would otherwise carry every match's whole document, so a caller reads the few it needs with
        file_texts."""
        if bot:
            kind_sql, kind_args = "(" + kind_sql + ") AND f.bot_id=?", (*kind_args, bot)
        select = (
            "SELECT f.*,p.cadence AS page_cadence,{text} AS text FROM {source} "
            "WHERE f.state<>'deleted' AND f.archived=0 "
            "AND COALESCE(p.archived,0)=0 AND (" + kind_sql + ") {match} LIMIT ?"
        )
        if has_fts(c):
            from .docs import Docs

            query = select.format(
                text="''",
                # FTS drives the search: otherwise an IN filter may put a complete MATCH inside every file lookup.
                source="file_text CROSS JOIN file_text_state s ON s.doc=file_text.rowid "
                "CROSS JOIN bot_files f ON f.id=s.file_id LEFT JOIN pages p ON p.file_id=f.id",
                match="AND file_text MATCH ? ORDER BY bm25(file_text, 10.0, 1.0)",
            )
            seen, rows = set(), []
            stemmed = [manual._stem(t) for t in tokens]
            for n, expression in enumerate(Docs.expressions(stemmed)):
                if every and n:
                    break
                try:
                    found = c.execute(query, (*kind_args, expression, SCAN_MAX)).fetchall()
                except sqlite3.OperationalError:
                    continue
                rows += [r for r in found if r["id"] not in seen]
                seen |= {r["id"] for r in found}
                if rows:
                    break
            return rows
        like = " AND ".join("f.title LIKE ?" for _ in tokens)
        return c.execute(
            select.format(
                text="''",
                source="bot_files f LEFT JOIN pages p ON p.file_id=f.id",
                match="AND " + like + " ORDER BY f.last_activity_at DESC",
            ),
            (*kind_args, *["%" + t + "%" for t in tokens], SCAN_MAX),
        ).fetchall()

    # ------------------------------------------------------------------ hard delete
    def delete(self, request, fid):
        """The owner removes a file for good: every version's bytes, from every place they are stored. The file
        keeps one row that says it was deleted, by whom and when."""
        who = request.state.identity
        if who.role != "owner":
            raise Problem("forbidden", "Only the owner deletes a file for good", 403)

        def work(c):
            row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
            if not row or row["state"] == "deleted" or not self.files.visible(c, who, row, {}):
                raise Problem("not_found", "File not found", 404)
            return purge_rows(c, who.actor, row)

        result = self.files.write(request, who, {"id": fid, "delete": True}, work)
        drain(self.store, self.files.blobs)
        return result


def _search_batch(c, batch, tokens, texts):
    texts.update(file_texts(c, [r["id"] for r in batch]))
    for r in batch:
        score = _search_score(r, tokens, texts.get(r["id"], ""))
        if score:
            yield score, r


def _search_rank(pair):
    return -pair[0], pair[1]["title"].casefold()


def _search_score(row, tokens, text):
    """A missing body (None) gives the upper bound, as if every token occurred at least five times."""
    words = set(manual._words(row["title"] or ""))
    body = text.casefold() if text is not None else None
    score, matches = 0.0, 0
    for token in tokens:
        title_hit = manual._hits(words, token)
        count = 5 if body is None else min(body.count(manual._stem(token)), 5)
        if title_hit or count:
            score += 10 + 15 * title_hit + count
            matches += 1
    return score * 2 if matches == len(tokens) else score


def file_texts(c, ids):
    """{file id: its indexed text} for `ids`, read by row id; a file without indexed text is left out."""
    if not ids or not has_fts(c):
        return {}
    from .hubdb import chunks

    found = {}
    for part in chunks(ids):
        found.update(
            c.execute(
                "SELECT s.file_id,file_text.text FROM file_text_state s CROSS JOIN file_text "
                "ON file_text.rowid=s.doc WHERE s.file_id IN (" + ",".join("?" * len(part)) + ")",
                part,
            ).fetchall()
        )
    return found


# The Library's `tag=` filter: files carrying one tag (its id; an unknown tag's '' keeps none).
TAG_SQL = "f.id IN (SELECT file_id FROM file_tags WHERE tag_id=?)"


def library_kind(stored, page=False):
    if page:
        return "page"
    for name, kinds in STORED.items():
        if stored in kinds:
            return name
    return "other"


def excerpt(text, tokens, width=240):
    """A short piece of the text around the first word asked for."""
    text = " ".join(text.split())
    if len(text) <= width:
        return text
    low = text.casefold()
    at = min((i for i in (low.find(manual._stem(t)) for t in tokens) if i >= 0), default=0)
    begin = max(0, at - width // 3)
    if begin:
        begin = text.find(" ", begin) + 1 or begin
    piece = text[begin : begin + width]
    cut = piece.rfind(" ")
    return ("… " if begin else "") + (piece[:cut] if cut > width // 2 else piece) + " …"


def still_used(c, digest):
    """Whether any stored row still needs these bytes: another blob row (another file, a meeting, a message), the
    team icon (which keeps a digest of its own), or a pending org rule hold whose uploaded bytes are not registered
    in `blobs` yet."""
    if c.execute("SELECT 1 FROM blobs WHERE digest=? LIMIT 1", (digest,)).fetchone():
        return True
    icon = c.execute("SELECT value FROM registry_metadata WHERE key='team_icon'").fetchone()
    if icon:
        try:
            value = json.loads(icon[0])
        except ValueError:
            value = {}
        if digest in (value.get("digest"), value.get("retired_digest")):
            return True
    if (
        H._has_table(c, "org_rule_holds")
        and c.execute(
            "SELECT 1 FROM org_rule_holds WHERE state='held' AND instr(payload, ?) > 0 LIMIT 1", (digest,)
        ).fetchone()
    ):
        return True
    return False


def purge_rows(c, actor, row):
    """In one write: the deletion record, every version row, the blob rows only this file used and their links, the
    file's search text; file and page rows retain authorization tombstones. Bytes no row needs any more are queued."""
    fid, now = row["id"], H.now()
    versions = c.execute("SELECT * FROM bot_file_versions WHERE file_id=?", (fid,)).fetchall()
    c.execute(
        "INSERT INTO file_deletions(file_id,actor,versions,created_at) VALUES(?,?,?,?)",
        (fid, actor, len(versions), now),
    )
    blob_ids = {
        b
        for v in versions
        for b in (v["blob_id"], v["poster_blob_id"], v["thumb_blob_id"], v["preview_html_blob_id"])
        if b
    }
    if c.execute("SELECT 1 FROM pages WHERE file_id=?", (fid,)).fetchone():
        from .files import retain_page_label_sources

        retain_page_label_sources(c, row)
        for v in versions:
            for key in ("blob_id", "poster_blob_id", "thumb_blob_id", "digest", "source_digest"):
                if v[key]:
                    c.execute("INSERT OR IGNORE INTO page_identities(identity,file_id) VALUES(?,?)", (v[key], fid))
        c.execute("UPDATE pages SET deleted_at=?,archived=1,as_of=NULL,replaced_by_id=NULL WHERE file_id=?", (now, fid))
        c.execute("DELETE FROM page_app_rows WHERE page_id=?", (fid,))  # an app's data goes with its page
    c.execute("DELETE FROM bot_file_versions WHERE file_id=?", (fid,))
    c.execute(
        "UPDATE bot_files SET title='Deleted file',state='deleted',archived=1,url=NULL,current_version=0,"
        "identity=?,last_activity_at=? WHERE id=?",
        ("deleted:" + fid, now, fid),
    )
    # Its tasks' document approvals drop it and list it again while its links and pins still name them; a requirement
    # it was attached to stops waiting on it (page_verdicts.WAITING_SQL).
    from . import task_pages
    from .files import list_again

    task_pages.submit_linked(c, fid, None, actor)
    list_again(c, fid, own=True)
    c.execute(
        "UPDATE requirement_pages SET replaced_at=? WHERE file_id=? AND replaced_at IS NULL "
        "AND visit_id IN (SELECT id FROM visits WHERE left_at IS NULL)",
        (now, fid),
    )
    release_blobs(c, blob_ids, now)
    unindex(c, fid)
    file_details.purge(c, fid)
    c.execute("UPDATE pages SET replaced_by_id=NULL WHERE replaced_by_id=?", (fid,))
    # Its links to Contacts entities and node plans go, freeing their single-slot indexes for another page.
    c.execute(
        "DELETE FROM page_links WHERE page_id=? AND (target LIKE 'entity:%' OR (role='plan' AND target NOT LIKE 'task:%'))",
        (fid,),
    )
    from . import counsel

    counsel.revoke_page_copies(c, None, fid)
    if has_pins(c):
        c.execute("DELETE FROM pins WHERE item=?", ("page:" + fid,))
    c.execute(
        "INSERT INTO bot_file_activity(file_id,actor,action,task_id,created_at,detail) VALUES(?,?,?,?,?,?)",
        (fid, actor, "deleted", row["task_id"], now, json.dumps({"versions": len(versions)})),
    )
    H.event(c, actor, "file.delete", fid, {"versions": len(versions)})
    return {"deleted": fid, "versions": len(versions)}


def release_blobs(c, blob_ids, now):
    """The blob rows here, with their previews, that no file, meeting or other blob uses, and their links. Bytes no row
    needs any more are queued, and `drain` removes them from storage after the write commits."""
    from . import visuals

    blob_ids = set(blob_ids)
    derived = set()
    for bid in blob_ids:
        media = c.execute(
            "SELECT poster_blob_id,thumb_blob_id,preview_html_blob_id FROM blob_media WHERE blob_id=?", (bid,)
        ).fetchone()
        if media:
            derived |= {b for b in media if b}
    digests = {}
    # Sources first, previews after, whichever were asked for: a preview stays while its source's blob_media row still
    # names it, so one released before its source would be kept for good.
    for bid in [*sorted(blob_ids - derived), *sorted(derived)]:
        shared = c.execute(
            "SELECT 1 FROM bot_file_versions WHERE blob_id=? OR poster_blob_id=? OR thumb_blob_id=? "
            "OR preview_html_blob_id=? UNION ALL SELECT 1 FROM media_assets WHERE blob_id=? "
            "UNION ALL SELECT 1 FROM blob_media WHERE blob_id<>? AND (poster_blob_id=? OR thumb_blob_id=? "
            "OR preview_html_blob_id=?) LIMIT 1",
            (bid, bid, bid, bid, bid, bid, bid, bid, bid),
        ).fetchone()
        blob = c.execute("SELECT digest,size,content_type FROM blobs WHERE id=?", (bid,)).fetchone()
        if shared or not blob:
            continue
        for table in ("task_assets", "message_assets", "blob_media_retries", "blob_media"):
            c.execute(f"DELETE FROM {table} WHERE blob_id=?", (bid,))
        c.execute("DELETE FROM blobs WHERE id=?", (bid,))
        mime = (blob["content_type"] or "").split(";", 1)[0].strip().lower()
        digests[blob["digest"]] = visuals.kind_of(mime, blob["size"]) if mime else ""
    for digest, kind in digests.items():
        queue_purge(c, digest, kind, now)


def queue_purge(c, digest, kind, now):
    """Queue `digest`'s bytes for `drain` when no row needs them; `kind` names a page or SVG's hosted copy."""
    if not still_used(c, digest):
        c.execute(
            "INSERT INTO blob_purges(digest,kind,queued_at) VALUES(?,?,?) ON CONFLICT(digest) DO UPDATE SET "
            "queued_at=excluded.queued_at,attempts=0,error='',"
            # a page or SVG kind, once known, is kept: its hosted copy goes with the bytes
            "kind=CASE WHEN excluded.kind<>'' THEN excluded.kind ELSE blob_purges.kind END",
            (digest, kind if kind in ("page", "svg") else "", now),
        )


def _kept_elsewhere(c, bid):
    """Whether something besides its messages still holds this blob. A file in a conversation made for this one
    attachment (`chat-file:`, one version) is its copy, and goes with it; any other file is someone's own."""
    for table, column in BLOB_HOLDERS:
        if H._has_table(c, table) and c.execute(f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (bid,)).fetchone():
            return True
    return (
        c.execute(
            "SELECT 1 FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id WHERE (v.blob_id=? OR v.poster_blob_id=? "
            "OR v.thumb_blob_id=? OR v.preview_html_blob_id=?) AND (f.identity<>? OR "
            "(SELECT COUNT(*) FROM bot_file_versions o WHERE o.file_id=f.id)>1) LIMIT 1",
            (bid, bid, bid, bid, "chat-file:" + bid),
        ).fetchone()
        is not None
    )


def release_message_files(c, actor, message_id):
    """A message's files, when it is removed for good: each one nothing else holds goes the way a file's delete takes it
    (`purge_rows`, or `release_blobs` for an attachment with no file row). Returns how many went."""
    blob_ids = [r[0] for r in c.execute("SELECT blob_id FROM message_assets WHERE message_id=?", (message_id,))]
    c.execute("DELETE FROM message_assets WHERE message_id=?", (message_id,))
    gone = 0
    for bid in blob_ids:
        if _kept_elsewhere(c, bid):
            continue
        for row in c.execute(
            "SELECT f.* FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id WHERE v.blob_id=?", (bid,)
        ).fetchall():
            purge_rows(c, actor, row)
        release_blobs(c, {bid}, H.now())
        gone += 1
    return gone


def drain(store, blobs, limit=50):
    """Remove queued bytes from storage, each checked again first: bytes a row needs again stay, and bytes this server
    wrote in the last few minutes (blobs.FRESH_SECONDS: a write whose row is still to come, or a copy landing) wait
    for a later pass. A place that fails is tried again on the next pass, up to PURGE_ATTEMPTS times. How many were
    removed."""
    with store.read() as c:
        queued = c.execute(
            "SELECT * FROM blob_purges WHERE attempts<? ORDER BY queued_at LIMIT ?", (PURGE_ATTEMPTS, limit)
        ).fetchall()
    removed = 0
    for q in queued:
        error = ""
        # Held while checking and removing, so a write of the same bytes either marks them first or comes after
        # (and stores them again).
        with blobs.purging(q["digest"]) as fresh:
            if fresh:
                continue
            with store.read() as c:
                needed = still_used(c, q["digest"])
            if not needed:
                try:
                    blobs.purge(q["digest"], q["kind"] or None)
                except Exception as exc:  # an unreachable place: the next pass tries again
                    error = str(exc)[:500]
                    LOG.warning("A deleted file's bytes could not be removed everywhere yet: %s", error)
        # Only the request this pass read: one queued again meanwhile (its bytes written again) waits for the next.
        mine = (q["digest"], q["queued_at"])
        with store.transaction() as c:
            if error:
                c.execute(
                    "UPDATE blob_purges SET attempts=attempts+1,error=? WHERE digest=? AND queued_at=?", (error, *mine)
                )
            elif c.execute("DELETE FROM blob_purges WHERE digest=? AND queued_at=?", mine).rowcount:
                if not needed:
                    c.execute("DELETE FROM blob_locations WHERE digest=?", (q["digest"],))
                    removed += 1
    return removed


def backfill_live(store, blobs, after="", limit=20):
    """Fill in the live mark on older pages, reading their HTML outside the write transaction."""
    from .live_blocks import has_live

    with store.read() as c:
        rows = c.execute(
            "SELECT f.id,f.current_version,v.digest FROM pages p JOIN bot_files f ON f.id=p.file_id "
            "JOIN bot_file_versions v ON v.file_id=f.id AND v.version=f.current_version "
            "WHERE (p.live IS NULL OR p.live_version IS NOT f.current_version) "
            "AND p.file_id>? AND f.state<>'deleted' ORDER BY p.file_id LIMIT ?",
            (after, limit),
        ).fetchall()
    pending = []
    for row in rows:
        try:
            live = has_live(blobs.get(row["digest"]).decode("utf-8", errors="replace"))
        except (OSError, Problem):
            LOG.warning("Could not read the HTML to classify page %s", row["id"], exc_info=True)
            continue
        pending.append((int(live), row["current_version"], row["id"], row["current_version"]))
    if pending:
        with store.transaction() as c:
            c.executemany(
                "UPDATE pages SET live=?,live_version=? WHERE file_id=? "
                "AND (SELECT current_version FROM bot_files WHERE id=pages.file_id)=?",
                pending,
            )
    return rows[-1]["id"] if len(rows) == limit else ""


FIRST_WAIT = 5  # seconds from the start to the first pass


def periodic(store, blobs, stop, interval=60):
    """Index and purge in bounded passes beside the server (backend/loops.py): the first FIRST_WAIT seconds after the
    start, then every `interval`; a failed pass is logged and the next one tries again. `stop` (set on the lifespan's
    way out) ends the indexing part way."""
    from .loops import Periodic

    passes = Passes(store, blobs, stop, interval)
    return Periodic("file_library", passes.one_pass, every=passes.rest, first_wait=FIRST_WAIT, on_error=_failed)


class Passes:
    """One pass of Library files, the page-live cursor it leaves the next, and how long to rest before it."""

    def __init__(self, store, blobs, stop, interval=60):
        self.store, self.blobs, self.stop, self.interval = store, blobs, stop, interval
        self.live_after = ""
        self.waiting = False  # the last pass left PDF or Word files to read

    def rest(self):
        """Seconds until the next pass: SOON while PDF or Word files wait, so a queue of slow ones is not read one
        minute-long pass at a time; the interval otherwise."""
        return SOON if self.waiting else self.interval

    def one_pass(self):
        store, blobs, stop = self.store, self.blobs, self.stop
        deadline = clock() + PASS_SECONDS  # slow PDF and Word reads leave the live marks and purges their turn
        for _ in range(20):  # at most 2,000 files a minute
            waiting = []
            if stop.is_set() or not backfill(store, blobs, deadline=deadline, waiting=waiting):
                break
        self.waiting = bool(waiting)
        for _ in range(5):
            if stop.is_set():
                break
            self.live_after = backfill_live(store, blobs, self.live_after)
            if not self.live_after:
                break
        drain(store, blobs)


def _failed(exc):
    LOG.warning("Library files pass failed; trying again", exc_info=exc)


@dataclass(frozen=True)
class Services:
    """What this app's library routes use, set by `wire` (files.wire calls it)."""

    library: Library


def wire(app: FastAPI, store: "Store", auth: "Auth", files: "Files") -> Library:
    """The app's Library, made after the app's Files (files.wire). create_app includes `router` before media.py's
    GET /api/v2/files/{bid}, which would otherwise take /api/v2/files and /api/v2/files/search."""
    library = Library(app, store, auth, files)
    app.state.library = library
    app.state.file_library_services = Services(library=library)
    return library


def _library(request: Request) -> Library:
    services: Services = request.app.state.file_library_services
    return services.library


router = api_routing.router()


@router.get(
    "/api/v2/files",
    **api_v2(
        "Files",
        "listFiles",
        "Library › Files: every file the caller may see, newest activity first, filtered by kind, bot, team, task, tag, date, pinned or archived; paged and byte-capped, no totals",
        "FileLibrary",
    ),
)
def listing(
    request: Request,
    kind: str = "",
    bot: str = "",
    team: str = "",
    task: str = "",
    linked: str = "",
    role: str = "",
    writer: str = "",
    tag: str = "",
    since: str = "",
    until: str = "",
    pinned: bool = False,
    archived: bool = False,
    stale: bool = False,
    limit: int = 50,
    cursor: str = "",
):
    """Library › Files: every file the caller may see, newest activity first. Paged and byte-capped; no totals."""
    return _library(request).listing(
        request.state.identity,
        kind=kind,
        bot=bot,
        team=team,
        task=task,
        linked=linked,
        role=role,
        writer=writer,
        tag=tag[:200],
        since=since,
        until=until,
        pinned=pinned,
        archived=archived,
        stale=stale,
        limit=max(1, min(limit, LIST_MAX)),
        cursor=cursor,
    )


@router.get(
    "/api/v2/files/search",
    **api_v2(
        "Files",
        "searchFiles",
        "Search the files the caller may read by title and text, filtered by kind or tag, best first with an excerpt; a tag alone lists its files",
        "FileSearch",
    ),
)
def search(
    request: Request,
    q: str = "",
    limit: int = 20,
    kind: str = "",
    linked: str = "",
    role: str = "",
    writer: str = "",
    tag: str = "",
    page_kind: str = "",
    stale: bool = False,
):
    """Search the files the caller may read by title and text, filtered by kind or tag, best first with an excerpt;
    a tag alone lists its files, newest first."""
    return _library(request).search(
        request.state.identity,
        q[:500],
        max(1, min(limit, SEARCH_MAX)),
        kind=kind,
        linked=linked,
        role=role,
        writer=writer,
        tag=tag[:200],
        page_kind=page_kind,
        stale=stale,
    )


@router.delete(
    "/api/v2/files/{fid}",
    **api_v2(
        "Files",
        "deleteFile",
        "The owner deletes a file for good: every version's bytes leave storage; activity keeps who and when",
        "FileDeleted",
    ),
)
async def delete(request: Request, fid: str):
    """The owner deletes a file for good: every version's bytes leave storage. Its activity keeps that it was
    deleted, by whom and when."""
    return await asyncio.to_thread(_library(request).delete, request, fid)
