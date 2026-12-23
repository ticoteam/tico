"""Pages: versioned HTML shared by people and bots (docs/pages.md).

A page is a bot file (backend/files.py) with a `pages` row beside it: how often the bot means to update it, the date
its data is from, the page that replaced it and whether it is archived. Versions, visibility and storage are the
file's; the bytes are stored as written and run as a visual page does (backend/visuals.py `policy`), from a host
apart from the app's. The status line (updated, by, version, cadence, data date, stale or replaced) is drawn by the
app from these fields, outside the page, so a page cannot fake it.
"""

import asyncio
import hashlib
import json
import re
from datetime import date
from typing import TYPE_CHECKING

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import auth as auth_mod
from . import pins
from . import models as M
from . import names
from . import page_access
from . import read_cache
from . import page_apps
from . import page_links
from . import visuals
from .store import H, Problem
from . import visual_specs
from .api_contract import api_v2
from .api_answers.pages import (
    PageAccessRequested,
    PageConverted,
    PageList,
    PagePublished,
    PageShared,
    PageShown,
    PageUnlinked,
)
from .live_blocks import has_live
from clients import bot_files as BF

if TYPE_CHECKING:
    from .files import Files

CADENCES = {"none": 0, "daily": 1, "weekly": 7, "monthly": 30}
# A page is stale once 1.5x its cadence has passed without a new version.
STALE_FACTOR = 1.5
LIST_MAX = 50
IDS_MAX = 50
AS_OF = re.compile(r"\d{4}-\d{2}-\d{2}")


class PageLink(M.Contract):
    target: str = Field(min_length=1, max_length=200)
    role: str = Field(default="related", min_length=1, max_length=40)


class PageDuplicate(M.Contract):
    title: str = Field(default="", max_length=200)


class PageEdit(M.Contract):
    cadence: str | None = Field(default=None, max_length=10)
    as_of: str | None = Field(default=None, max_length=10)
    replaced_by: str | None = Field(default=None, max_length=100)
    archived: bool | None = None
    audience: M.AccessAudience | None = None


class PageShare(M.Contract):
    target: str = Field(min_length=1, max_length=200)


class PageAccessRequest(M.Contract):
    target: str = Field(default="", max_length=200)
    why: str = Field(default="", max_length=300)


def check_cadence(value):
    value = str(value or "").strip().lower()
    if value not in CADENCES:
        raise Problem("validation", "cadence is none, daily, weekly or monthly", 422)
    return value


def check_as_of(value):
    """A YYYY-MM-DD date (a longer timestamp is cut to its date), or None."""
    value = str(value or "").strip()[:10]
    if not value:
        return None
    try:
        if not AS_OF.fullmatch(value):
            raise ValueError
        date.fromisoformat(value)
    except ValueError as exc:
        raise Problem("validation", "as_of is a date: YYYY-MM-DD", 422) from exc
    return value


def stale_days(updated, cadence, now=None):
    """Whole days since `updated_at` once 1.5x the cadence has passed, else None."""
    period = CADENCES.get(cadence or "none", 0)
    when = H.parse_ts(updated)
    if not period or when is None:
        return None
    now = now or H.parse_ts(H.now())  # the hub's clock, which the scenarios freeze
    days = (now - when).total_seconds() / 86400
    return int(days) if days > period * STALE_FACTOR else None


def page_list_filters(c, *, kind="", stale=False):
    """Predicates shared by the page list and the existing Files text search."""
    where, args = [], []
    if kind:
        if kind not in ("app", "live", "static"):
            raise Problem("validation", "Page kind is app, live or static", 422)
        app = "(SELECT v.app IS NOT NULL FROM bot_file_versions v WHERE v.file_id=f.id AND v.version=f.current_version)"
        where.append(
            {
                "app": app,
                "live": "p.live=1 AND p.live_version=f.current_version",
                "static": f"p.live=0 AND p.live_version=f.current_version AND NOT COALESCE({app},0)",
            }[kind]
        )
    if stale:
        periods = [(cadence, days * STALE_FACTOR) for cadence, days in CADENCES.items() if days]
        cutoff = "CASE p.cadence" + " WHEN ? THEN ?" * len(periods) + " END"
        where.append(
            "(SELECT julianday(v.created_at) FROM bot_file_versions v WHERE v.file_id=f.id AND v.version=f.current_version) "
            "< julianday(?) - " + cutoff
        )
        args.extend([H.now(), *(value for period in periods for value in period)])
    return where, args


def _primed_versions(c, rows):
    """list_marks's version rows from the ones prime_views kept in this snapshot, or None when any is not there. A file
    with no version row is left out, as the join in list_marks's own query leaves it out."""
    primed, found = read_cache.cache(c) or {}, {}
    for r in rows:
        if not r["current_version"]:
            continue
        key = ("one", VIEW_VERSION_SQL, (r["id"], r["current_version"]))
        if key not in primed or not {"cadence", "live", "live_version"}.issubset(r.keys()):
            return None
        if (v := primed[key]) is not None:
            live = r["live_version"] == v["version"] and r["live"]
            marks = {"cadence": r["cadence"], "live": live, "has_app": v["app"] is not None}
            found[r["id"]] = {**dict(v), "file_id": r["id"], **marks}
    return found


def list_marks(c, who, rows):
    """Version marks for rows the caller already may read."""
    from . import file_reviews

    current = sorted({r["id"] for r in rows if r["current_version"]})
    if not current:
        return {}
    primed = _primed_versions(c, rows)
    version_data = primed or {}
    for part in H.chunks(current if primed is None else []):
        marks = ",".join("?" * len(part))
        version_data.update(
            (v["file_id"], v)
            for v in c.execute(
                "SELECT v.file_id,v.version,COALESCE(v.source_digest,v.digest) AS digest,v.created_at,p.cadence,"
                "CASE WHEN p.live_version=v.version THEN p.live END AS live,"
                "v.app IS NOT NULL AS has_app FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id AND f.current_version=v.version "
                f"JOIN pages p ON p.file_id=f.id WHERE v.file_id IN ({marks})",
                part,
            )
        )
    approved = file_reviews.approved_current(
        c, who, [(v["file_id"], v["version"], v["digest"]) for v in version_data.values()]
    )
    return {
        fid: {
            "has_app": bool(v["has_app"]),
            "live": bool(v["live"]),
            "approved": fid in approved,
            "stale_days": stale_days(v["created_at"], v["cadence"]),
        }
        for fid, v in version_data.items()
    }


VIEW_VERSION_SQL = (
    "SELECT version,actor,created_at,app,COALESCE(source_digest,digest) AS digest "
    "FROM bot_file_versions WHERE file_id=? AND version=?"
)
REPLACED_FILE_COLUMNS = (
    "id,bot_id,scope,identity,title,kind,locator,current_version,state,task_id,conversation_id,archived"
)
REPLACED_FILE_SQL = f"SELECT {REPLACED_FILE_COLUMNS} FROM bot_files WHERE id=?"


def prime_views(c, rows):
    """Read the current version and replacement row of each file in `rows` (bot_files rows), one query a chunk, and
    seed what Pages.view reads for each, so a page list takes no per-row version or replacement statement."""
    if read_cache.cache(c) is None or not rows:
        return
    page_links.prime(c, rows)
    page_access.prime_containers(c, rows)
    current = {row["id"]: row["current_version"] for row in rows}
    found = {}
    cols = ("version", "actor", "created_at", "app", "digest")
    for part in H.chunks(sorted(current)):
        marks = ",".join("?" * len(part))
        for v in c.execute(
            "SELECT v.file_id,v.version,v.actor,v.created_at,v.app,COALESCE(v.source_digest,v.digest) AS digest "
            "FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id AND f.current_version=v.version "
            "WHERE v.file_id IN (%s)" % marks,
            part,
        ):
            found[v["file_id"]] = read_cache.projected(v, cols)
    # The query joins each file to its current version only, so a file's row is its current_version's, or none.
    read_cache.prime(c, VIEW_VERSION_SQL, {(fid, ver): found.get(fid) for fid, ver in current.items()})
    replaced_ids = sorted({r["replaced_by_id"] for r in rows if "replaced_by_id" in r.keys() and r["replaced_by_id"]})
    if replaced_ids:
        from .files import prime_visible

        replaced_rows = {}
        for part in H.chunks(replaced_ids):
            marks = ",".join("?" * len(part))
            for other in c.execute(f"SELECT {REPLACED_FILE_COLUMNS} FROM bot_files WHERE id IN ({marks})", part):
                replaced_rows[other["id"]] = other
        read_cache.prime(c, REPLACED_FILE_SQL, {(fid,): replaced_rows.get(fid) for fid in replaced_ids})
        if replaced_rows:
            prime_visible(c, list(replaced_rows.values()))


def may_manage(c, auth, who, row):
    """The maintainer bot and the people who may manage the page, shared with file visibility."""
    if who.role == "bot":
        bot = H.bot(c, H.actor_id(who.actor))
        return bool(bot and bot.get("state") != "archived" and bot["id"] == row["bot_id"])
    if who.role == "owner":
        return True
    if who.role != "human":
        return False
    if auth is None:
        from . import people, teammate_access, views

        archived = H.archived_bots(c)
        return teammate_access.is_admin(c, who) or people.manages(
            H.actor_id(who.actor), "bot", row["bot_id"], views.roster(c), views.entries(c), archived, True
        )
    return auth.bot_admin(who) or auth.manages(c, who, "bot", row["bot_id"])


def checked_audience(c, value):
    if value is None:
        return None
    from . import teammate_access

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise Problem("validation", "audience is an access audience or null", 422) from exc
    if value is None:
        return None
    level = teammate_access.parse_audience(c, value)
    return json.dumps(level, sort_keys=True, separators=(",", ":"))


def access_reset(c):
    """Group changes can revoke a page just as an edit to its audience can."""
    c.execute("INSERT INTO changes(topic,kind,ref,created_at) VALUES('tasks','bulk','page_access',?)", (H.now(),))


def apply_audience(c, auth, who, row, value, *, files_svc=None, settle=True, attempt_ids=(), preserve_own=False):
    """Canonical page-audience write: enforces in-person tap, bot anti-widening, and entity-memory guards; updates
    pages.audience + own_permissions; revokes copied page counsel copies synchronously; logs page.access_changed;
    touches linked task; resets access cache; and settles matching open page access requests when `settle` is True."""
    if auth_mod.not_in_person(who, tap=True):
        raise Problem("forbidden", "Changing page access requires confirmation", 403)
    stored = c.execute("SELECT audience,own_permissions FROM pages WHERE file_id=?", (row["id"],)).fetchone()
    before, before_own = stored["audience"], int(stored["own_permissions"])
    if who.role == "bot":
        all_attempts = {*(str(a) for a in attempt_ids if a)}
        if getattr(who, "attempt_id", ""):
            all_attempts.add(str(who.attempt_id))
        if value is None and before is not None:
            before_aud = page_access.parse_stored_audience(before)
            # Clearing `audience` to NULL persists only `audience=NULL, own_permissions=0` (never the
            # editing run's unstored attempt), so predict readers from persisted container + stored versions only.
            container_aud = page_access.effective_container_audience(c, row, include_versions=True)
            if before_aud is not None and page_access.is_widening_beyond_audience(c, before_aud, container_aud):
                raise Problem("forbidden", "A bot cannot widen a private page by resetting its access", 403)
        if page_access.is_widening_beyond_container(c, row, value, attempt_ids=all_attempts, include_versions=True):
            raise Problem("forbidden", "A bot cannot widen a private page beyond its container", 403)
    if preserve_own:
        next_own = 0 if value is None else before_own
    else:
        next_own = 0 if value is None else (1 if who.role in ("owner", "human") else before_own)
    if before == value and before_own == next_own:
        return
    if (
        page_access.is_restricted_audience(value)
        and c.execute(
            "SELECT 1 FROM page_links WHERE page_id=? AND role='memory' AND target LIKE 'entity:%' LIMIT 1",
            (row["id"],),
        ).fetchone()
    ):
        raise Problem("conflict", "It's an entity's memory page, read by everyone who sees it; unlink it first", 409)
    now = H.now()
    c.execute(
        "UPDATE pages SET audience=?,own_permissions=?,updated_at=? WHERE file_id=?",
        (value, next_own, now, row["id"]),
    )
    from . import counsel

    counsel.revoke_page_copies(c, auth, row["id"])
    detail = {"before": H._json(before, None), "after": H._json(value, None)}
    if files_svc is not None:
        files_svc.activity(c, row["id"], who.actor, "page.access_changed", now=now, detail=detail)
    H.event(c, who.actor, "page.access_changed", row["id"], detail)
    # Task readers receive refreshed files; all open surfaces receive the existing reset invalidation.
    if row["task_id"]:
        c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, row["task_id"]))
    access_reset(c)
    if settle:
        from . import access_requests

        access_requests.settled(c, who, resource_type="page", resource_id=row["id"], auth=auth)


def group_access_changed(c):
    from . import files, counsel

    if any(H._json(row["audience"], {}).get("teams") for row in files.restricted_pages(c).values()):
        counsel.revoke_page_copies(c, None)
        access_reset(c)
        from . import access_requests

        access_requests.settled(c, resource_type="page")


def forget_audience_member(c, actor, field, ident):
    """Deletion never leaves a grant for a later teammate or group that reuses this identifier."""
    from . import audit_log, counsel, files

    changed = False
    for row in list(files.restricted_pages(c).values()):
        before = H._json(row["audience"], {})
        if ident not in before.get(field, []):
            continue
        after = {**before, field: [v for v in before[field] if v != ident]}
        c.execute("UPDATE pages SET audience=?,updated_at=? WHERE file_id=?", (json.dumps(after), H.now(), row["id"]))
        audit_log.write(c, actor, "page:" + row["id"] + ":access", before, after, "teammate-removed")
        changed = True
    if changed:
        counsel.revoke_page_copies(c, None)
        access_reset(c)
    from . import api_tools

    api_tools.forget_audience_member(c, actor, field, ident)  # tools' Who can see it, the same audience shape


def drop_task_pin(c, fid, place):
    """Take the page's pin at a task (from before a task was no place) off with its related link: the pin lists the page
    in the task's files (page_links.TASK_FILE_IDS). Old exact-title labels on the task found the page through it, so they
    are tied to the page first (files.retain_page_label_sources) and stay hidden from whoever may not read it."""
    from .file_library import has_pins
    from .files import retain_page_label_sources

    item = "page:" + fid
    if not has_pins(c) or not c.execute("SELECT 1 FROM pins WHERE place=? AND item=?", (place, item)).fetchone():
        return False
    row = c.execute("SELECT id,title,task_id,state FROM bot_files WHERE id=?", (fid,)).fetchone()
    if row and row["state"] != "deleted":  # deletion tied them already, before it erased the title
        retain_page_label_sources(c, row, {place.partition(":")[2]})
    c.execute("DELETE FROM pins WHERE place=? AND item=?", (place, item))
    return True


class Pages:
    def __init__(self, app, store, auth, files):
        self.app, self.store, self.auth, self.files = app, store, auth, files

    # ------------------------------------------------------------------ reads
    def src(self, c, who, row, version):
        """A fresh visual address for this version, as a message's visual gets one (visuals.src_for: a visual
        address, or Tico file hosting), or None when this install can't show pages inline: the page is then an Open
        card."""
        if row["archived"] or row["locator"] != "tico_blob":
            return None
        return visuals.src_for(self.app, self.store.settings, c, who, row["id"], version)

    def view(self, c, who, row, page, cache, names_=None, *, include_audience=False):
        """The contract's page read: what the status line and a card need."""
        v = read_cache.one(c, VIEW_VERSION_SQL, (row["id"], row["current_version"]))
        updated = v["created_at"] if v else row["last_activity_at"]
        replaced, replaced_title = page["replaced_by_id"], None
        if replaced:
            other = read_cache.one(c, REPLACED_FILE_SQL, (replaced,))
            if other and other["state"] != "deleted" and self.files.visible(c, who, other, cache):
                replaced_title = other["title"]
            else:
                replaced = None  # a replacement the reader may not see is not named
        by = v["actor"] if v else None
        manager = self.may_manage(c, who, row)
        own_perm = bool(page["own_permissions"]) if "own_permissions" in page.keys() else True
        mode = page_access.audience_mode(page["audience"], own_perm)
        names_ = names_ if names_ is not None else names.lookup(c, {"bot:" + row["bot_id"], *([by] if by else [])})
        bot_name = names_.get("bot:" + row["bot_id"], row["bot_id"])
        return {
            "links": page_links.links_of(c, self.auth, who, row["id"]),
            "writers": page_links.writers_of(c, row["id"]),
            "may_write": page_links.may_write(c, self.auth, who, row),
            "file_id": row["id"],
            "title": row["title"],
            "bot_id": row["bot_id"],
            "bot_name": bot_name,
            "version": row["current_version"],
            "updated_at": updated,
            "updated_by": by,
            "updated_by_name": names_.get(by, "") if by else "",
            "cadence": page["cadence"],
            "as_of": page["as_of"],
            "stale_days": stale_days(updated, page["cadence"]),
            "replaced_by_id": replaced,
            "replaced_by_title": replaced_title,
            "archived": bool(page["archived"] or row["archived"]),
            "task_id": row["task_id"]
            if row["task_id"] and self.files.task_info(c, who, row["task_id"], cache)
            else None,
            "src": self.src(c, who, row, row["current_version"]) if v else None,
            "audience_mode": mode,
            **(
                {"audience_container": page_access.container_info(c, row, bot_name=bot_name)}
                if mode == "inherit"
                else {}
            ),
            **({"app": page_apps.declared(v["app"])} if v and v["app"] else {}),
            **({"restricted": page_access.is_restricted_audience(page["audience"])} if manager else {}),
            **({"audience": H._json(page["audience"], None)} if manager and include_audience else {}),
        }

    def rows(self, c, ids):
        found = {}
        for part in H.chunks(ids):
            marks = ",".join("?" * len(part))
            for r in c.execute(
                f"SELECT f.*,p.cadence,p.as_of,p.replaced_by_id,p.audience,p.own_permissions,p.archived AS page_archived "
                f"FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id IN ({marks}) "
                f"AND f.state<>'deleted'",
                part,
            ):
                found[r["id"]] = r
        return found

    @staticmethod
    def page_of(r):
        return {
            "cadence": r["cadence"],
            "as_of": r["as_of"],
            "replaced_by_id": r["replaced_by_id"],
            "archived": r["page_archived"],
            "audience": r["audience"],
            "own_permissions": bool(r["own_permissions"]),
        }

    def read(self, who, fid):
        with self.store.read_transaction() as c:
            r = self.rows(c, [fid]).get(fid)
            if not r or not self.files.visible(c, who, r, {}):
                raise Problem("not_found", "Page not found", 404)
            # What the full view offers this reader: Archive for its managers, Delete for the owner.
            mode = page_access.audience_mode(r["audience"], r["own_permissions"])
            can_share = page_access.can_human_share(c, self.auth, who, r)
            return {
                "page": self.view(c, who, r, self.page_of(r), {}, include_audience=True),
                "can_manage": self.may_manage(c, who, r),
                "can_delete": who.role == "owner",
                "can_share": can_share,
                "can_convert": can_share and mode == "inherit",
                "can_request_access": not can_share and page_access.is_restricted_audience(r["audience"]),
                "pinned": pins.pinned_places(pins.Ctx(c, self.auth, who, self.store.settings), fid),
            }

    def many(self, who, ids):
        """Up to 50 pages at once, in the order asked, leaving out the ones `who` may not read."""
        wanted = list(dict.fromkeys(i for i in ids if i))[:IDS_MAX]
        with self.store.read_transaction() as c:
            found = self.rows(c, wanted)
            from .files import prime_visible

            prime_visible(c, list(found.values()))
            cache = {}
            shown = [found[i] for i in wanted if i in found and self.files.visible(c, who, found[i], cache)]
            prime_views(c, shown)
            known = names.lookup(c, {"bot:" + r["bot_id"] for r in shown} | self._authors(c, shown))
            return {"pages": [self.view(c, who, r, self.page_of(r), cache, known) for r in shown]}

    @staticmethod
    def _authors(c, rows):
        out = set()
        for r in rows:
            v = read_cache.one(c, VIEW_VERSION_SQL, (r["id"], r["current_version"]))
            if v:
                out.add(v["actor"])
        return out

    def listing(
        self,
        who,
        *,
        bot="",
        task="",
        linked="",
        role="",
        writer="",
        stale=False,
        page_kind="",
        tag="",
        archived=False,
        limit=20,
        cursor="",
    ):
        """Pages `who` may read, newest first; archived ones only when asked, only stale ones with `stale`. Paged; no
        totals, so a count never says what the reader may not see. Each row also says whether it has live blocks and
        whether a person approved its current version (the Pages list's marks)."""
        from . import file_details
        from .file_library import TAG_SQL, scan

        where = [
            "f.state<>'deleted'",
            "(p.archived=1 OR f.archived=1)" if archived else "p.archived=0 AND f.archived=0",
        ]
        params = []
        with self.store.read_transaction() as c:
            if bot:
                bot = (H.resolve_bot(c, H.actor_id(bot)) or {}).get("id", H.actor_id(bot))
                where.append(
                    "f.id IN (SELECT id FROM bot_files WHERE bot_id=? "
                    "UNION SELECT page_id FROM page_links WHERE target=?)"
                )
                params += [bot, "bot:" + bot]
            if task:
                task = self.auth.resolve_task(c, who, task)
                self.auth.task(c, who, task, tags=False)
                where.append("f.id IN (" + page_links.TASK_FILE_IDS + ")")
                params += [task, "task:" + task, "task:" + task]
            cache = {}
            predicates, values = page_list_filters(c, kind=page_kind, stale=stale)
            where.extend(predicates)
            params.extend(values)
            if tag:
                where.append(TAG_SQL)
                params.append(file_details.tag_id(c, who, tag) or "")
            with page_links.visible_filters(c, self.auth, who, linked, role, writer) as (sql, args):
                found, nxt = scan(
                    c,
                    "SELECT f.*,p.cadence,p.as_of,p.replaced_by_id,p.audience,p.own_permissions,p.archived AS page_archived,"
                    "p.live,p.live_version FROM pages p JOIN bot_files f ON f.id=p.file_id",
                    [*where, *sql],
                    [*params, *args],
                    limit,
                    cursor,
                    lambda r: self.files.visible(c, who, r, cache),
                    cursor_key=visuals.key_for(self.app, self.store.settings),
                )
            prime_views(c, found)
            known = names.lookup(c, {"bot:" + r["bot_id"] for r in found} | self._authors(c, found))
            marks = list_marks(c, who, found)
            return {
                "pages": [
                    {
                        **self.view(c, who, r, self.page_of(r), cache, known),
                        **marks.get(r["id"], {}),
                    }
                    for r in found
                ],
                "has_more": nxt is not None,
                "next_cursor": nxt,
            }

    # ------------------------------------------------------------------ writes
    def publish(self, request, who, fields, data):
        """Publish HTML and links atomically; a page id continues its versions across writers."""
        importing = any(k in fields for k in ("written_by", "written_at"))
        if importing and who.role != "owner":
            raise Problem("forbidden", "Only the owner may import writer or time", 403)
        written_by = str(fields.get("written_by") or "")
        written_at = str(fields.get("written_at") or "")
        if written_by and (not written_by.startswith(("human:", "bot:")) or not written_by.partition(":")[2]):
            raise Problem("validation", "written_by is a bot or person actor", 422)
        if written_at and H.parse_ts(written_at) is None:
            raise Problem("validation", "written_at is an ISO timestamp", 422)
        audience_set, audience = "audience" in fields, fields.get("audience")
        if who.via == "assistant":
            audience_set = False  # a Make page turn keeps the page's default audience; only managers set it
        fields = {k: (v if isinstance(v, (str, int, bool)) else "") for k, v in fields.items() if k != "audience"}
        name = str(
            fields.get("name")
            or str(fields.get("path") or "").rsplit("/", 1)[-1]
            or ("page.html" if fields.get("page") or fields.get("as") else "")
        )
        if not name.lower().endswith((".html", ".htm")):
            raise Problem("file_refused", "A page is an .html file", 422)
        try:
            BF.check_name(name)
        except BF.Refused as exc:
            raise Problem("file_refused", str(exc), 422) from exc
        cadence = check_cadence(fields["cadence"]) if fields.get("cadence") else None
        as_of = check_as_of(fields.get("as_of"))
        replaces = str(fields.get("replaces") or "").strip()
        task = str(fields.get("task") or "").strip()
        spec = str(fields.get("spec") or "").lower() in ("1", "true", "yes")
        role = str(fields.get("as") or ("Spec" if spec else ""))
        task_role = page_links.role_name(role) if role else ""
        if spec:
            # A spec is a page on a task in a Product pipeline; its styles are inlined so the stored page reads the same anywhere.
            with self.store.read() as c:
                visual_specs.check_publish(c, task)
            data = visual_specs.inline_styles(data)
        if len(data) > visuals.LIMITS["page"]:
            raise Problem("file_refused", "A page is at most 10 MB", 422)
        # The original's digest stands for the version, so publishing the same page again is no new version. An app's
        # declaration is part of it: the same bytes with other access are a new version, approved on their own.
        app = page_apps.parse(fields.get("app"))
        etag = hashlib.sha256(data + (b"\0app:" + app.encode() if app else b"")).hexdigest()
        fields = {**fields, "name": name, "etag": etag, "app": app or ""}
        live = int(has_live(data.decode("utf-8", errors="replace")))

        def extra(c, row, changed, editor, linked_task):
            now = H.now()
            was = c.execute(
                "SELECT archived,audience,own_permissions FROM pages WHERE file_id=?", (row["id"],)
            ).fetchone()
            ver = c.execute(
                "SELECT attempt_id FROM bot_file_versions WHERE file_id=? AND version=?",
                (row["id"], row["current_version"]),
            ).fetchone()
            attempt_id = str(ver["attempt_id"] or "") if ver else ""
            default_audience = None
            default_own = 0
            if was is None:
                default_audience = json.dumps(
                    page_access.effective_container_audience(
                        c, row, attempt_ids=(attempt_id,) if attempt_id else (), include_versions=True
                    ),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                default_own = 1
            c.execute(
                "INSERT INTO pages(file_id,cadence,as_of,audience,own_permissions,created_at,updated_at,spec,live,live_version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(file_id) DO UPDATE SET cadence=COALESCE(?,cadence),as_of=?,updated_at=?,"
                "spec=COALESCE(?,spec),archived=CASE WHEN ? THEN 0 ELSE archived END,live=excluded.live,"
                "live_version=excluded.live_version",
                (
                    row["id"],
                    cadence or "none",
                    as_of,
                    default_audience,
                    default_own,
                    now,
                    now,
                    visual_specs.CARD if spec else None,
                    live,
                    row["current_version"],
                    cadence,
                    as_of,
                    now,
                    visual_specs.CARD if spec else None,
                    int(bool(changed)),
                ),
            )
            if changed and was and was[0]:
                from .files import list_again

                list_again(c, row["id"])  # its new version brings the archived page back on each task it is on
            from . import issue_sync

            # A Counsel read of this file is a page copy now (counsel.page_copies): its sync ends in this transaction.
            issue_sync.page_published(c, row["id"], editor.actor)
            actor = editor.actor
            page_links.link(c, row["id"], actor, "writer", actor)
            if importing:
                from . import audit_log

                imported = dict(
                    c.execute(
                        "SELECT actor,created_at FROM bot_file_versions WHERE file_id=? AND version=?",
                        (row["id"], row["current_version"]),
                    ).fetchone()
                )
                page_links.link(c, row["id"], imported["actor"], "writer", actor)
                audit_log.write(
                    c, who.actor, "page:" + row["id"] + ":import", None, {**imported, "version": row["current_version"]}
                )
            if linked_task:
                page_links.link(c, row["id"], "task:" + linked_task, task_role or "related", actor)
            from . import task_pages

            task_pages.submit_linked(c, row["id"], row["current_version"], actor)
            if audience_set:
                self.set_audience(
                    c,
                    editor,
                    row,
                    checked_audience(c, audience),
                    attempt_ids=(attempt_id,) if attempt_id else (),
                )
            if replaces:
                old = c.execute(
                    "SELECT f.* FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id=?", (replaces,)
                ).fetchone()
                if (
                    not old
                    or old["state"] == "deleted"
                    or who.via == "assistant"
                    and old["task_id"] != row["task_id"]
                    or not self.files.visible(c, editor, old, {})
                ):
                    raise Problem("not_found", "replaces names a page of this bot's", 404)
                if not page_links.may_write(c, self.auth, editor, old):
                    raise Problem("forbidden", "Only page writers replace a page", 403)
                if old["id"] == row["id"]:
                    raise Problem("validation", "A page cannot replace itself", 422)
                H._writer(c, editor.actor, task_id=old["task_id"])
                c.execute("UPDATE pages SET replaced_by_id=?,updated_at=? WHERE file_id=?", (row["id"], now, old["id"]))
                self.files.activity(c, old["id"], editor.actor, "modified", now=now, detail={"replaced_by": row["id"]})
            shown = self.view(
                c,
                editor,
                row,
                c.execute("SELECT * FROM pages WHERE file_id=?", (row["id"],)).fetchone(),
                {},
                include_audience=True,
            )
            return {"page": shown, "links": shown["links"], "unembedded": []}

        return self.files.publish(
            request,
            who,
            fields,
            data,
            extra=extra,
            page_publish=True,
            task_role=task_role,
            extra_body={
                "cadence": cadence or "",
                "as_of": as_of or "",
                "replaces": replaces,
                **{k: fields.get(k, "") for k in ("page", "as", "written_by", "written_at", "app")},
                **({"audience": audience} if audience_set else {}),
            },
        )

    def duplicate(self, request, fid, title=""):
        """Copy the source's current version in its own scope, keeping that version's provenance and audience."""
        from . import file_details, file_library, task_privacy
        from .auth import Identity
        from .blobs import register
        from .files import stored_version, version_refusal

        who = request.state.identity
        if who.via == "assistant" or who.role not in ("owner", "human", "bot"):
            raise Problem("forbidden", "People and agents duplicate pages", 403)

        def work(c):
            source = self.rows(c, [fid]).get(fid)
            original = stored_version(c, fid, source["current_version"]) if source else None
            if (
                not source
                or not original
                or version_refusal(c, self.auth, who, source, source["current_version"], original)
            ):
                raise Problem("not_found", "Page not found", 404)
            if not page_links.may_write(c, self.auth, who, source):
                raise Problem("forbidden", "Only page writers duplicate this page", 403)
            bot = H.bot(c, source["bot_id"])
            if not bot or bot["state"] == "archived":
                raise Problem("conflict", "This page's agent is archived", 409)
            if source["own_permissions"] and source["audience"] is not None:
                copy_aud = page_access.parse_stored_audience(source["audience"]) or dict(
                    page_access.EMPTY_LISTED_AUDIENCE
                )
                src_aud = source["audience"]
            else:
                copy_aud = page_access.effective_container_audience(
                    c,
                    source,
                    attempt_ids=(str(original["attempt_id"]),) if original["attempt_id"] else (),
                    include_versions=True,
                )
                if source["audience"] is not None:
                    legacy = page_access.parse_stored_audience(source["audience"])
                    if legacy is not None:
                        copy_aud = page_access.intersect_audiences(c, copy_aud, legacy)
                src_aud = json.dumps(copy_aud, sort_keys=True, separators=(",", ":"))
            if who.attempt_id:
                dup_prov = page_access.provenance_audience(c, attempt_ids=(who.attempt_id,))
                if not dup_prov.get("everyone") and page_access.is_widening_beyond_audience(c, dup_prov, copy_aud):
                    msg = (
                        "Private task files stay on their task"
                        if task_privacy.private_tasks(c, task_privacy.attempt_tasks(c, who.attempt_id))
                        else "Private run files stay within their provenance"
                    )
                    raise Problem("privacy", msg, 403)
            H._writer(c, who.actor, task_id=source["task_id"], attempt_id=who.attempt_id)
            # A separate blob row lets the source and the copy keep their own access, while storage shares the bytes.
            blob = register(
                c,
                Identity("bot:" + source["bot_id"], "bot"),
                original["digest"],
                original["size"],
                original["name"],
                original["mime"],
            )
            # Only the original author can carry forward the access they declared for this HTML.
            app = {"app": original["app"]} if original["app"] and original["actor"] == who.actor else {}
            row, created, _ = self.files.add_version(
                c,
                bot=source["bot_id"],
                actor=who.actor,
                scope=source["scope"],
                task=source["task_id"],
                conversation=source["conversation_id"],
                attempt=original["attempt_id"],  # the copied bytes keep the source run's privacy fence
                identity="page-copy:" + H.new_id(),
                title=(title.strip() or "Copy of " + source["title"])[:200],
                name=original["name"],
                mime=original["mime"],
                blob_id=blob["id"],
                digest=original["digest"],
                source_digest=original["source_digest"],
                size=original["size"],
                **app,
            )
            now = H.now()
            c.execute(
                "INSERT INTO pages(file_id,cadence,as_of,created_at,updated_at,audience,own_permissions,live,live_version)"
                " SELECT ?,cadence,as_of,?,?,?,1,live,CASE WHEN live_version=? THEN 1 END FROM pages WHERE file_id=?",
                (row["id"], now, now, src_aud, original["version"], fid),
            )
            file_details.set_parent(c, self.auth, who, row, fid)
            page_links.link(c, row["id"], who.actor, "writer", who.actor)
            if not self.files.visible(c, who, row, {}):
                raise Problem("forbidden", "You cannot create a page where this one is filed", 403)
            if file_library.has_fts(c):
                before = c.execute(
                    "SELECT t.text FROM file_text_state s JOIN file_text t ON t.rowid=s.doc WHERE s.file_id=? AND s.version=?",
                    (fid, original["version"]),
                ).fetchone()
                if before:
                    file_library.index(c, row["id"], 1, row["title"], before[0])
            H.event(
                c, who.actor, "file.publish", row["id"], {"bot": row["bot_id"], "version": 1, "size": original["size"]}
            )
            return {"file_id": row["id"], "created": created}

        result = self.files.write(request, who, {"id": fid, "title": title}, work)
        with self.store.read_transaction() as c:
            copy_id = result["file_id"]
            row = self.rows(c, [copy_id]).get(copy_id)
            if not row or not self.files.visible(c, who, row, {}):
                raise Problem("not_found", "Page not found", 404)
            return {
                "page": self.view(c, who, row, self.page_of(row), {}, include_audience=True),
                "unembedded": [],
                "created": result["created"],
            }

    def _require_plan_editor(self, c, who, selected):
        """Who may set or clear a node's plan link: owner/admin for Company, the bot or a bot writer for a bot,
        and the person, an admin/owner, or a manager above them on the org chart for a person."""
        kind, _, ident = selected.partition(":")
        if kind == "company":
            if who.role == "owner" or (who.role == "human" and self.auth.company_role(who) in ("owner", "admin")):
                return
            raise Problem("forbidden", "Only the owner or an admin may change the company plan", 403)
        if kind == "bot":
            if who.actor == selected or who.role == "owner" or self.auth.bot_access(c, who, ident)["write"]:
                return
            raise Problem("forbidden", "You do not have write access to change this bot's plan", 403)
        if kind == "human":
            if who.actor == selected or who.role == "owner":
                return
            if who.role == "human" and self.auth.company_role(who) in ("owner", "admin"):
                return
            from . import goal_routes

            if goal_routes.stands_above(c, who, selected):
                return
            raise Problem("forbidden", "Only this person, their manager, or an admin may change their plan", 403)

    def change_link(self, request, fid, target, role, *, remove=False):
        who = request.state.identity

        def work(c):
            row = self.rows(c, [fid]).get(fid)
            if remove and target.partition(":")[0] == "task" and (not row or not self.files.visible(c, who, row, {})):
                return self.unlink_unread(c, who, fid, target, role)
            if not row or not self.files.visible(c, who, row, {}):
                raise Problem("not_found", "Page not found", 404)
            if not page_links.may_write(c, self.auth, who, row):
                raise Problem("forbidden", "Only page writers change its links", 403)
            H._writer(c, who.actor, task_id=row["task_id"])
            selected = target
            kind, _, ident = selected.partition(":")
            chosen_role = page_links.role_name(role, target)
            if kind == "task":
                ident = self.auth.resolve_task(c, who, ident)
                if not remove:
                    self.auth.task(c, who, ident, tags=False)
                selected = "task:" + ident
                if not remove and chosen_role not in ("writer", "related"):
                    from .task_reads import page_rights

                    page_rights(c, self.auth, who, ident)
            elif kind == "entity":
                # Link and unlink resolve alike (page_links.entity_target).
                selected = page_links.entity_target(c, self.auth, who, ident)
                if remove and not page_links.unlink(c, fid, selected, chosen_role, who.actor):
                    raise Problem("not_found", "No such link on this page", 404)
                if not remove and chosen_role == "memory":
                    self.shared_memory(c, row)
            elif kind == "bot" and (not remove or chosen_role == "plan"):
                bot = H.resolve_bot(c, ident)
                if not bot or not self.auth.bot_access(c, who, bot["id"])["see"]:
                    raise Problem("not_found", "Bot not found", 404)
                selected = "bot:" + bot["id"]
            elif not remove:
                if kind == "human":
                    if not c.execute("SELECT 1 FROM humans WHERE id=?", (ident,)).fetchone():
                        raise Problem("not_found", "Person not found", 404)
                elif kind == "goal":
                    if not c.execute("SELECT 1 FROM goals WHERE id=?", (ident,)).fetchone():
                        raise Problem("not_found", "Goal not found", 404)
                elif kind == "page":
                    other = self.rows(c, [ident]).get(ident)
                    if not other or not self.files.visible(c, who, other, {}):
                        raise Problem("not_found", "Page not found", 404)
            if chosen_role == "plan" and kind != "task":
                page_links._target(selected, chosen_role)
                self._require_plan_editor(c, who, selected)
            if remove and kind == "entity":
                changed = True  # taken off above
            elif remove:
                changed = page_links.unlink(c, fid, selected, chosen_role, who.actor)
                if kind == "task" and chosen_role == "related":
                    changed = drop_task_pin(c, fid, selected) or changed
            else:
                changed = page_links.link(c, fid, selected, chosen_role, who.actor)
            if changed and kind == "task" and chosen_role != "writer":
                from . import task_pages

                task_pages.submit(c, ident, chosen_role, fid, None, who.actor)
            H.event(
                c, who.actor, "page.unlink" if remove else "page.link", fid, {"target": selected, "role": chosen_role}
            )
            if not remove and chosen_role == "writer" and kind == "bot":
                from . import access_requests

                access_requests.settled(c, who, subject=selected, resource_type="page", resource_id=fid, auth=self.auth)
            can_share = page_access.can_human_share(c, self.auth, who, row)
            mode = page_access.audience_mode(row["audience"], row["own_permissions"])
            return {
                "page": self.view(c, who, row, self.page_of(row), {}, include_audience=True),
                "can_manage": self.may_manage(c, who, row),
                "can_share": can_share,
                "can_convert": can_share and mode == "inherit",
                "can_request_access": not can_share and page_access.is_restricted_audience(row["audience"]),
                "selected": selected,
                "role": chosen_role,
            }

        result = self.files.write(request, who, {"id": fid, "target": target, "role": role}, work)
        if not result.get("page"):
            return result
        # The page as it is now, as the caller may see it now: a replayed answer never shows a stale link or offer.
        with self.store.read() as c:
            row = self.rows(c, [fid]).get(fid)
            if not row or not self.files.visible(c, who, row, {}):
                raise Problem("not_found", "Page not found", 404)
            can_share = page_access.can_human_share(c, self.auth, who, row)
            mode = page_access.audience_mode(row["audience"], row["own_permissions"])
            share_offer = None
            selected = str(result.get("selected") or "")
            chosen_role = str(result.get("role") or "")
            if (
                not remove
                and selected.startswith("task:")
                and page_access.is_restricted_audience(row["audience"])
                and c.execute(
                    "SELECT 1 FROM page_links WHERE page_id=? AND target=? AND role=?",
                    (fid, selected, chosen_role),
                ).fetchone()
            ):
                try:
                    aud = page_access.parse_stored_audience(row["audience"]) or {}
                    canonical, participants = page_access.target_participants(c, self.auth, who, selected)
                    missing = page_access.missing_participants(c, self.auth, row, aud, participants)
                    missing_count = len(missing["people"]) + len(missing["teams"]) + len(missing["bots"])
                    if missing_count > 0:
                        share_offer = {
                            "target": canonical,
                            "missing_count": missing_count,
                            "can_share": can_share,
                            "can_request_access": not can_share,
                        }
                except Problem as exc:
                    if exc.status not in (403, 404):
                        raise
            return {
                "page": self.view(c, who, row, self.page_of(row), {}, include_audience=True),
                "can_manage": self.may_manage(c, who, row),
                "can_share": can_share,
                "can_convert": can_share and mode == "inherit",
                "can_request_access": not can_share and page_access.is_restricted_audience(row["audience"]),
                **({"share_offer": share_offer} if share_offer is not None else {}),
            }

    @staticmethod
    def memory_of(c, fid):
        """Whether the page is an entity's memory page (page_links_memory)."""
        return bool(
            c.execute(
                "SELECT 1 FROM page_links WHERE page_id=? AND role='memory' AND target LIKE 'entity:%'", (fid,)
            ).fetchone()
        )

    @staticmethod
    def shared_memory(c, row):
        """An entity's one memory page is read by everyone who sees the entity: no narrowed audience, not a chat's file
        and not on a private task. A page that fewer may read would hold the entity's one memory slot unseen."""
        from .files import Files, restricted_page_rows

        kind, _, scope_task = str(row["scope"]).partition(":")
        tasks = [row["task_id"], scope_task if kind == "task" else None]
        if (
            kind == "conversation"
            or restricted_page_rows(c, [row["id"]]).get(row["id"])
            or Files.private_source(c, row["id"], tasks)
        ):
            raise Problem(
                "validation",
                "An entity's memory page is read by everyone who sees the entity: share it company-wide first",
                422,
            )

    def unlink_unread(self, c, who, fid, target, role):
        """Take a page the caller may not read off a task whose pages they write (task_reads.page_rights): a page bound
        to a stage's approval that only its maker reads otherwise stays bound, and nobody can answer the approval
        (answers._page_version reads every bound page). Only that task's link in that role goes, never a writer link,
        and the answer names nothing of the page. With no such link, or no right on the task, the page is not found."""
        from .task_reads import page_rights

        chosen_role = page_links.role_name(role)
        missing = Problem("not_found", "Page not found", 404)
        if chosen_role == "writer":
            raise missing
        try:
            ident = self.auth.resolve_task(c, who, target.partition(":")[2])
            page_rights(c, self.auth, who, ident)
        except Problem as exc:
            if exc.status not in (403, 404, 409):
                raise
            raise missing from None
        selected = "task:" + ident
        removed = page_links.unlink(c, fid, selected, chosen_role, who.actor)
        if chosen_role == "related":
            removed = drop_task_pin(c, fid, selected) or removed
        if not removed:
            raise missing
        from . import task_pages

        task_pages.submit(c, ident, chosen_role, fid, None, who.actor)
        H.event(c, who.actor, "page.unlink", fid, {"target": selected, "role": chosen_role, "unread": True})
        return {"page": None}

    def may_manage(self, c, who, row):
        return may_manage(c, self.auth, who, row)

    def set_audience(self, c, who, row, value, *, attempt_ids=(), settle=True):
        if not self.may_manage(c, who, row):
            raise Problem("forbidden", "Only page managers change access", 403)
        apply_audience(c, self.auth, who, row, value, files_svc=self.files, settle=settle, attempt_ids=attempt_ids)

    def convert(self, request, fid):
        """One-click Convert for a pre-migration inherited page (`own_permissions=0`): snapshots the
        container's current readers (and stored versions' private provenance, intersected with any
        legacy Listed audience) into independent `Everyone` or `Listed [...]` permissions."""
        who = request.state.identity

        def work(c):
            r = self.rows(c, [fid]).get(fid)
            if not r or not self.files.visible(c, who, r, {}):
                raise Problem("not_found", "Page not found", 404)
            if who.role not in ("owner", "human") or auth_mod.not_in_person(who, tap=True):
                raise Problem("forbidden", "Converting page access requires confirmation by a human maintainer", 403)
            if not self.may_manage(c, who, r):
                raise Problem("forbidden", "Only page maintainers can convert access", 403)
            H._writer(c, who.actor, task_id=r["task_id"])
            if page_access.audience_mode(r["audience"], r["own_permissions"]) != "inherit":
                return {
                    "page": self.view(c, who, r, self.page_of(r), {}, include_audience=True),
                    "converted": False,
                    "can_manage": True,
                    "can_share": True,
                    "can_convert": False,
                    "can_request_access": False,
                }
            container = page_access.container_info(c, r)
            snapshot = page_access.effective_container_audience(c, r, include_versions=True)
            if r["audience"] is not None:
                legacy = page_access.parse_stored_audience(r["audience"])
                if legacy is not None:
                    snapshot = page_access.intersect_audiences(c, snapshot, legacy)
            self.set_audience(c, who, r, checked_audience(c, snapshot))
            H.event(c, who.actor, "page.converted", fid, {"container": container, "after": snapshot})
            r = self.rows(c, [fid])[fid]
            return {
                "page": self.view(c, who, r, self.page_of(r), {}, include_audience=True),
                "converted": True,
                "can_manage": True,
                "can_share": True,
                "can_convert": False,
                "can_request_access": False,
            }

        return self.files.write(request, who, {"id": fid, "action": "convert"}, work)

    def share(self, request, fid, body):
        """Maintainer-only 1-click Share with participants: rechecks maintainer authority inside the
        write transaction and adds the target container's current participants to the page's Listed audience."""
        who = request.state.identity

        def work(c):
            r = self.rows(c, [fid]).get(fid)
            if not r or not self.files.visible(c, who, r, {}):
                raise Problem("not_found", "Page not found", 404)
            if who.role not in ("owner", "human") or auth_mod.not_in_person(who, tap=True):
                raise Problem(
                    "forbidden",
                    "Sharing a page with participants requires confirmation by a human page maintainer",
                    403,
                )
            if not self.may_manage(c, who, r):
                raise Problem(
                    "forbidden",
                    "Only page maintainers can share with participants",
                    403,
                    extra={"can_share": False, "can_request_access": True},
                )
            H._writer(c, who.actor, task_id=r["task_id"])
            canonical, participants = page_access.target_participants(c, self.auth, who, body.target)
            mode = page_access.audience_mode(r["audience"], r["own_permissions"])
            if mode == "inherit":
                base = page_access.effective_container_audience(c, r, include_versions=True)
                if r["audience"] is not None:
                    legacy = page_access.parse_stored_audience(r["audience"])
                    if legacy is not None:
                        base = page_access.intersect_audiences(c, base, legacy)
            else:
                base = page_access.parse_stored_audience(r["audience"]) or dict(page_access.EVERYONE_AUDIENCE)
            updated, added = page_access.merge_audience(base, participants)
            self.set_audience(c, who, r, checked_audience(c, updated))
            now = H.now()
            detail = {"target": canonical, "added": added}
            self.files.activity(c, fid, who.actor, "page.shared", now=now, detail=detail)
            H.event(c, who.actor, "page.shared", fid, detail)
            r = self.rows(c, [fid])[fid]
            return {
                "page": self.view(c, who, r, self.page_of(r), {}, include_audience=True),
                "target": canonical,
                "added": added,
                "can_manage": True,
                "can_share": True,
                "can_convert": False,
                "can_request_access": False,
            }

        return self.files.write(request, who, {"id": fid, "target": body.target}, work)

    def request_access(self, request, fid, body):
        """Non-maintainer access request for a private page; never confirms unseen page existence."""
        who = request.state.identity
        if who.role not in ("owner", "human", "bot"):
            raise Problem("forbidden", "Sign in to request access", 403)

        def work(c):
            r = self.rows(c, [fid]).get(fid)
            if not r:
                raise Problem("not_found", "Page not found", 404)
            readable = self.files.visible(c, who, r, {})
            canonical = ""
            if body.target:
                found = page_access.target_references_page(c, self.auth, who, body.target, fid)
                if found:
                    canonical = found
            if not readable and not canonical:
                raise Problem("not_found", "Page not found", 404)
            H._writer(c, who.actor, task_id=r["task_id"])
            now = H.now()
            detail = {"requester": who.actor, "target": canonical, "why": body.why.strip()[:300]}
            self.files.activity(c, fid, who.actor, "page.access_requested", now=now, detail=detail)
            H.event(c, who.actor, "page.access_requested", fid, detail)
            return {"requested": True, "can_share": False, "can_request_access": True}

        return self.files.write(request, who, {"id": fid, "target": body.target, "why": body.why}, work)

    def edit(self, request, fid, body):
        who = request.state.identity

        def work(c):
            r = self.rows(c, [fid]).get(fid)
            if not r or not self.files.visible(c, who, r, {}):
                raise Problem("not_found", "Page not found", 404)
            archive_only = body.model_fields_set <= {"archived"}
            if not self.may_manage(c, who, r) and not (archive_only and page_links.may_write(c, self.auth, who, r)):
                raise Problem("forbidden", "Only page managers change page settings; writers may archive", 403)
            H._writer(c, who.actor, task_id=r["task_id"])
            audience_changed = False
            if "audience" in body.model_fields_set:
                value = body.audience.model_dump() if body.audience is not None else None
                self.set_audience(c, who, r, checked_audience(c, value), settle=False)
                audience_changed = True
            fields = {}
            if body.cadence is not None:
                fields["cadence"] = check_cadence(body.cadence)
            if body.as_of is not None:
                fields["as_of"] = check_as_of(body.as_of)
            if body.replaced_by is not None:
                target = body.replaced_by.strip()
                if target:
                    other = self.rows(c, [target]).get(target)
                    if not other or other["id"] == fid or not self.files.visible(c, who, other, {}):
                        raise Problem("not_found", "replaced_by names a page you can see", 404)
                fields["replaced_by_id"] = target or None
            if body.archived is not None:
                fields["archived"] = int(body.archived)
            if fields:
                now = H.now()
                c.execute(
                    "UPDATE pages SET " + ",".join(k + "=?" for k in fields) + ",updated_at=? WHERE file_id=?",
                    (*fields.values(), now, fid),
                )
                action = "archived" if fields.get("archived") == 1 else "modified"
                self.files.activity(
                    c,
                    fid,
                    who.actor,
                    action,
                    now=now,
                    detail={"page": sorted(fields), **({"restored": True} if fields.get("archived") == 0 else {})},
                )
                H.event(c, who.actor, "page.edit", fid, {"fields": sorted(fields)})
                if "archived" in fields and fields["archived"] != r["page_archived"]:
                    from . import task_pages

                    from .files import list_again

                    task_pages.submit_linked(c, fid, None, who.actor)
                    list_again(c, fid, own=True)
                    if fields["archived"] == 1:
                        from . import access_requests

                        access_requests.settled(c, who, resource_type="page", resource_id=fid, auth=self.auth)
            is_archived_after = fields.get("archived") == 1 or (fields.get("archived") is None and r["page_archived"])
            if audience_changed and not is_archived_after:
                from . import access_requests

                access_requests.settled(c, who, resource_type="page", resource_id=fid, auth=self.auth)
            r = self.rows(c, [fid])[fid]
            return {"page": self.view(c, who, r, self.page_of(r), {}, include_audience=True)}

        return self.files.write(request, who, {"id": fid, **body.model_dump(exclude_unset=True)}, work)


def wire(app, *, store, auth, files):
    pages = Pages(app, store, auth, files)
    app.state.pages = pages
    visual_specs.bind(files, auth.settings.public_url)


PUBLISH_DOC = {
    "requestBody": {
        "required": True,
        "content": {
            "text/html": {"schema": {"type": "string"}},
            "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "text": {"type": "string"},
                        "content_base64": {"type": "string"},
                        "title": {"type": "string"},
                        "cadence": {"enum": list(CADENCES)},
                        "as_of": {"type": "string"},
                        "task": {"type": "string"},
                        "page": {"type": "string"},
                        "as": {"type": "string"},
                        "written_by": {"type": "string"},
                        "written_at": {"type": "string", "format": "date-time"},
                        "replaces": {"type": "string"},
                        "path": {"type": "string"},
                        "scope": {"enum": ["task", "bot"]},
                        "spec": {"type": "boolean"},
                        "from": {"type": "string", "description": "The file this page was made from"},
                        "app": {"type": "string"},
                        "audience": {"anyOf": [{"$ref": "#/components/schemas/AccessAudience"}, {"type": "null"}]},
                    },
                }
            },
        },
    }
}


router = api_routing.router()


@router.post(
    "/api/v2/pages",
    **api_v2(
        "Pages",
        "publishPage",
        "Publish an HTML page or a new version by page id (raw or JSON); it is stored and runs as written",
        PagePublished,
        openapi_extra=PUBLISH_DOC,
    ),
)
async def publish(request: Request):
    """A person, bot or its computer publishes a page: an .html file, raw with its fields in the
    query, or JSON with text or content_base64. It is stored and runs as written (`unembedded` is always empty).
    Up to 10 MB."""
    pages: Pages = request.app.state.pages
    files: Files = request.app.state.files
    fields, data = files.read_input(request.headers.get("content-type", ""), await request.body(), request.query_params)
    return await asyncio.to_thread(pages.publish, request, request.state.identity, fields, data)


@router.get(
    "/api/v2/pages",
    **api_v2(
        "Pages",
        "listPages",
        "Pages the caller may read: `ids` (up to 50) in that order, leaving out the unreadable; else newest first by bot or task (filed on or pinned to it), link, writer or staleness, with live and approved marks",
        PageList,
    ),
)
def listing(
    request: Request,
    ids: str = "",
    bot: str = "",
    task: str = "",
    linked: str = "",
    role: str = "",
    writer: str = "",
    stale: bool = False,
    page_kind: str = "",
    tag: str = "",
    archived: bool = False,
    limit: int = 20,
    cursor: str = "",
):
    """Pages the caller may read. `ids` (up to 50, comma-separated) reads those pages in that order and leaves out
    the unreadable; otherwise the newest first, filtered by bot or task (filed or pinned there), link, writer or
    staleness, each with its `live` and `approved` marks."""
    pages: Pages = request.app.state.pages
    who = request.state.identity
    if ids:
        return pages.many(who, [i.strip() for i in ids.split(",")])
    return pages.listing(
        who,
        bot=bot,
        task=task,
        linked=linked,
        role=role,
        writer=writer,
        stale=stale,
        page_kind=page_kind,
        tag=tag,
        archived=archived,
        limit=max(1, min(limit, LIST_MAX)),
        cursor=cursor,
    )


@router.get(
    "/api/v2/pages/{fid}",
    **api_v2("Pages", "getPage", "One page and its status line; 404 when the caller may not read it", PageShown),
)
def read(request: Request, fid: str):
    pages: Pages = request.app.state.pages
    return pages.read(request.state.identity, fid)


@router.post(
    "/api/v2/pages/{fid}/links",
    **api_v2(
        "Pages",
        "linkPage",
        "Link a page to a task, bot, person, goal, page or Contacts entity (role memory: its one memory page)",
        PageShown,
    ),
)
def link_page(request: Request, fid: str, body: PageLink):
    pages: Pages = request.app.state.pages
    return pages.change_link(request, fid, body.target, body.role)


@router.delete(
    "/api/v2/pages/{fid}/links",
    **api_v2("Pages", "unlinkPage", "Remove a page link, keeping at least one writer", PageUnlinked),
)
def unlink_page(request: Request, fid: str, target: str, role: str = "related"):
    pages: Pages = request.app.state.pages
    return pages.change_link(request, fid, target, role, remove=True)


@router.post(
    "/api/v2/pages/{fid}/duplicate",
    **api_v2(
        "Pages",
        "duplicatePage",
        "Copy a page's current version in its own scope, with the source as Made from and an empty data store",
        PagePublished,
    ),
)
async def duplicate(request: Request, fid: str, body: PageDuplicate):
    """A copy of the current version, filed where the source is and with its audience. Give it a `title` or use
    "Copy of" followed by the page's title."""
    pages: Pages = request.app.state.pages
    return await asyncio.to_thread(pages.duplicate, request, fid, body.title)


@router.patch(
    "/api/v2/pages/{fid}",
    **api_v2(
        "Pages",
        "editPage",
        "Change a page's audience, cadence, data date or replacement, or archive or restore it (the bot, owner and bot managers)",
        PageShown,
    ),
)
def edit(request: Request, fid: str, body: PageEdit):
    """Change a page's cadence, data date or replacement, or archive (`archived: true`) or restore it."""
    pages: Pages = request.app.state.pages
    return pages.edit(request, fid, body)


@router.post(
    "/api/v2/pages/{fid}/convert",
    **api_v2(
        "Pages",
        "convertPage",
        "Convert a pre-migration inherited page (Same as container) into explicit Everyone or Listed permissions",
        PageConverted,
    ),
)
def convert(request: Request, fid: str):
    pages: Pages = request.app.state.pages
    return pages.convert(request, fid)


@router.post(
    "/api/v2/pages/{fid}/share",
    **api_v2(
        "Pages",
        "sharePage",
        "Add a task, thread or meeting's current participants to a page's Listed audience (human page maintainers only)",
        PageShared,
    ),
)
def share(request: Request, fid: str, body: PageShare):
    pages: Pages = request.app.state.pages
    return pages.share(request, fid, body)


@router.post(
    "/api/v2/pages/{fid}/request-access",
    **api_v2(
        "Pages",
        "requestPageAccess",
        "Request access to a private page from its maintainers",
        PageAccessRequested,
    ),
)
def request_access(request: Request, fid: str, body: PageAccessRequest):
    pages: Pages = request.app.state.pages
    return pages.request_access(request, fid, body)
