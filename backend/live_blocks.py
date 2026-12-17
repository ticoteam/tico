"""Live blocks in pages (Video Owner plan, work package C): tags a bot's page may carry, which the server replaces with
static HTML for the one viewer the visual address names. Pages stay script-free: a viewer's list is made when the page
is served, from the same rules as Needs you (tasks waiting on a person), the task page (one task) and the Library
(files on a task). Nothing a viewer may not see is written: no title, count or name.

    <tico-tasks waiting-on="viewer" [bot="slug"] [parent="task-id"] [limit="N"]></tico-tasks>
    <tico-task id="task-id"></tico-task>
    <tico-files task="task-id" [kind="page|document|image|data|media|video|audio"] [limit="N"]></tico-files>

A file list links a page to its page view and any other file to its file view; stored video and audio play inline
through per-viewer signed `/visuals/` URLs when served from a visual address. `video` and `audio` are aliases of
`media`. `limit` defaults to 10 and is capped at 50. Attributes not listed are dropped when a page is published (backend/visuals.py clean). A
tag with no answer for this viewer shows nothing, except tico-tasks, which says so. A page fills at most LIVE_TAG_CAP
tags; the rest render empty."""

import html
import re
from urllib.parse import quote

# Kinds a file list takes; video and audio are both kinds of the media group.
FILE_KINDS = {"video": "media", "audio": "media"}
LIVE_ATTRS = {
    "tico-tasks": ("waiting-on", "bot", "parent", "limit"),
    "tico-task": ("id",),
    "tico-files": ("task", "kind", "limit"),
}
DEFAULT_LIMIT, MAX_LIMIT = 10, 50
# A file listing reads at most this many rows to find the ones the viewer may see.
SCAN_LIMIT = 200
# A page fills at most this many live tags, so one page cannot tie up a read for thousands of queries.
LIVE_TAG_CAP = 50
TAG = re.compile(r"<(tico-tasks|tico-task|tico-files)\b([^>]*?)/?>(?:\s*</\1\s*>)?", re.I)
ATTR = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
STYLE = (
    "<style>.tico-live-tasks,.tico-live-files{margin:0;padding-left:1.2em}"
    ".tico-live-media-list{padding-left:0;list-style:none}"
    ".tico-live-media{list-style:none;margin:12px 0}"
    ".tico-live-figure{margin:0}"
    ".tico-live-video{display:block;max-width:100%;max-height:min(70vh,520px);width:auto;height:auto;border-radius:8px;background:#000}"
    ".tico-live-audio{display:block;width:100%;max-width:480px}"
    ".tico-live-caption{margin-top:4px;font-size:13px;opacity:.75}"
    ".tico-live-empty{margin:0;opacity:.7}.tico-live-link{color:inherit}</style>"
)


def has_live(text):
    """Whether a page's text carries any live tag."""
    return bool(TAG.search(text))


def _limit(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = DEFAULT_LIMIT
    return max(1, min(number, MAX_LIMIT))


def _link(base, task_id, title, route=None):
    href = html.escape(f"{base}/{route or '#/task/' + quote(task_id, safe='')}", quote=True)
    return (
        f'<a class="tico-live-link" href="{href}" target="_blank" rel="noopener">'
        f'{html.escape(title or "Untitled task")}</a>'
    )


def _tasks(c, auth, who, attrs, base):
    from .store import H
    from . import waiting_on

    if attrs.get("waiting-on") != "viewer":
        return ""
    # Needs you itself (waiting_on.needs: what waits on the viewer, never a snoozed task), and a task the reader may see
    # (task_sql).
    waiting = sorted({item["task_id"] for item in waiting_on.needs(c, who.actor) if item.get("task_id")})
    if not waiting:
        return '<p class="tico-live-empty">Nothing waiting on you</p>'
    clauses, args = (
        ["id IN (" + ",".join("?" * len(waiting)) + ")", "(" + auth.task_sql(c, who) + ")"],
        list(waiting),
    )
    if attrs.get("bot"):
        bot = (H.resolve_bot(c, attrs["bot"]) or {}).get("id", attrs["bot"])
        clauses.append("owner_id=?")
        args.append("bot:" + bot)
    if attrs.get("parent"):
        clauses.append("parent_id=?")
        args.append(attrs["parent"])
    rows = c.execute(
        "SELECT id,title FROM tasks WHERE " + " AND ".join(clauses) + " ORDER BY created_at LIMIT ?",
        (*args, _limit(attrs.get("limit"))),
    ).fetchall()
    if not rows:
        return '<p class="tico-live-empty">Nothing waiting on you</p>'
    items = "".join(f"<li>{_link(base, row['id'], row['title'])}</li>" for row in rows)
    return f'<ul class="tico-live-tasks">{items}</ul>'


def _media_html(c, files, who, row, link, visual_key, visual_origin, writer, viewer_cache, writer_cache):
    """Inline <video>/<audio> HTML for a stored media file both the viewer and page writer may open on /visuals."""
    if (
        not visual_key
        or not visual_origin
        or writer is None
        or row["is_page"]
        or row["locator"] != "tico_blob"
        or not row["current_version"]
    ):
        return None
    from .files import version_refusal
    from .visuals import kind_of, mint

    vkind = kind_of(row["version_mime"], row["version_size"])
    if vkind not in ("video", "audio") or not row["version_digest"]:
        return None
    version = int(row["current_version"])
    v = {"blob_id": row["version_blob_id"]}
    if (
        version_refusal(c, files.auth, who, row, version, v, viewer_cache)
        or not files.visible(c, writer, row, writer_cache)
        or version_refusal(c, files.auth, writer, row, version, v, writer_cache)
    ):
        return None
    task_actor = getattr(who, "task_actor", "")
    prefix = visual_origin.rstrip("/") + "/visuals/"
    src = prefix + mint(visual_key, who.actor, row["id"], version, task_actor=task_actor)
    if vkind == "video":
        poster_attr = ""
        if row["version_poster_blob_id"]:
            poster = prefix + mint(visual_key, who.actor, row["id"], version, "poster", task_actor=task_actor)
            poster_attr = f' poster="{html.escape(poster, quote=True)}"'
            preload = "none"
        else:
            src += "#t=0.001"
            preload = "metadata"
        player = (
            f'<video class="tico-live-video" src="{html.escape(src, quote=True)}"'
            f'{poster_attr} controls playsinline preload="{preload}"></video>'
        )
    else:
        player = f'<audio class="tico-live-audio" src="{html.escape(src, quote=True)}" controls preload="none"></audio>'
    return (
        f'<li class="tico-live-media"><figure class="tico-live-figure">{player}'
        f'<figcaption class="tico-live-caption">{link}</figcaption></figure></li>'
    )


def _file_item(c, files, who, base, row, visual_key, visual_origin, writer, viewer_cache, writer_cache):
    if row["is_page"]:
        link = _link(base, row["id"], row["title"], "#/page/" + quote(row["id"], safe=""))
        kind = "page"
    else:
        link = _link(base, row["id"], row["title"], "#/file/" + quote(row["id"], safe=""))
        kind = row["kind"] or ""
    media = _media_html(c, files, who, row, link, visual_key, visual_origin, writer, viewer_cache, writer_cache)
    if media is not None:
        return media, True
    return f'<li>{link} <span class="tico-live-kind">{html.escape(kind)}</span></li>', False


def _task(c, auth, who, attrs, base):
    if not attrs.get("id"):
        return ""
    from .store import H

    row = c.execute(
        "SELECT id,title,status FROM tasks WHERE id=? AND (" + auth.task_sql(c, who) + ")", (attrs["id"],)
    ).fetchone()
    if not row:
        return ""
    turn = (H.task_waits(c, [row["id"]]).get(row["id"]) or [None])[0] if row["status"] == "open" else None
    if turn and getattr(turn, "who", None) == who.actor:
        label = "Waiting on you"  # whose turn it is; no one else is named here
    else:
        label = (row["status"] or "").replace("_", " ").capitalize()
    return (
        f'<span class="tico-live-task">{_link(base, row["id"], row["title"])} '
        f'<span class="tico-live-status">{html.escape(label)}</span></span>'
    )


def _files(c, files, who, attrs, base, visual_key=None, visual_origin="", writer=None):
    from . import file_library, page_links
    from .store import Problem

    task_id = attrs.get("task")
    if not task_id:
        return ""
    try:
        files.auth.task(c, who, task_id)
    except Problem as exc:
        if exc.status not in (403, 404):
            raise
        return ""
    where = [
        "f.id IN (" + page_links.TASK_FILE_IDS + ")",
        "f.state<>'deleted'",
        "f.archived=0",
        "COALESCE(p.archived,0)=0",
    ]
    args = [task_id, "task:" + task_id, "task:" + task_id]
    kind = FILE_KINDS.get(attrs.get("kind", ""), attrs.get("kind", ""))
    if kind == "page":
        where.append("p.file_id IS NOT NULL")
    elif kind in file_library.STORED:
        where.append("p.file_id IS NULL AND f.kind IN (%s)" % ",".join("?" * len(file_library.STORED[kind])))
        args += list(file_library.STORED[kind])
    elif kind:
        return ""  # an unknown kind lists nothing
    rows = c.execute(
        "SELECT f.*, p.file_id IS NOT NULL AS is_page,"
        " v.blob_id AS version_blob_id, v.digest AS version_digest, v.mime AS version_mime,"
        " v.size AS version_size, v.poster_blob_id AS version_poster_blob_id "
        "FROM bot_files f "
        "LEFT JOIN pages p ON p.file_id=f.id "
        "LEFT JOIN bot_file_versions v ON v.file_id=f.id AND v.version=f.current_version "
        "WHERE " + " AND ".join(where) + " ORDER BY f.last_activity_at DESC LIMIT ?",
        (*args, SCAN_LIMIT),
    ).fetchall()
    viewer_cache, writer_cache, shown, limit = {}, {}, [], _limit(attrs.get("limit"))
    for row in rows:
        if len(shown) >= limit:
            break
        if files.visible(c, who, row, viewer_cache):
            shown.append(row)
    if not shown:
        return ""
    rendered = [
        _file_item(c, files, who, base, row, visual_key, visual_origin, writer, viewer_cache, writer_cache)
        for row in shown
    ]
    items = "".join(item for item, _ in rendered)
    cls = "tico-live-files tico-live-media-list" if all(is_media for _, is_media in rendered) else "tico-live-files"
    return f'<ul class="{cls}">{items}</ul>'


def fill(text, c, who, auth, files, visual_key=None, visual_origin="", writer=None):
    """The page's text with each live tag replaced by what `who` may see. Call it inside the read that checked `who`'s
    access to the page, so every list sees the same database."""
    base = (auth.settings.public_url or "").rstrip("/")
    used = []

    def replace(match):
        if len(used) >= LIVE_TAG_CAP:
            return ""
        used.append(True)
        name = match.group(1).lower()
        attrs = {
            key.lower(): html.unescape(quoted or single or bare)
            for key, quoted, single, bare in ATTR.findall(match.group(2))
            if key.lower() in LIVE_ATTRS[name]
        }
        if name == "tico-tasks":
            body = _tasks(c, auth, who, attrs, base)
        elif name == "tico-task":
            body = _task(c, auth, who, attrs, base)
        else:
            body = _files(c, files, who, attrs, base, visual_key, visual_origin, writer)
        return STYLE + body if len(used) == 1 else body

    return TAG.sub(replace, text)
