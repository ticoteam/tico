# pyright: strict
"""Task operations: lanes and queue order, links and sessions, the task tree, comments, create and update.

`task_create` and `task_update`, the two writes every task goes through, with the lane and queue end a task is filed
at; `task_link` and `task_unlink`, and the sessions a link records (`task_session_started`, `session_root`); the task
tree (`descendants`, `task_tree`, `children_summaries`), pull request states and ticket labels (`pr_state`,
`ticket_refs`); a task's request and words (`task_request`, `task_words`); comments, their delivery, edits and
withdrawal (`task_comment`, `comment_on`, `task_comment_edit`, `task_comment_delete`); delegations (`delegate`, `task_delegated`); and the copy of a
task note in the chat room the task lives in (`_mirror_task_note`).

Split out of hubdb.py, which re-exports every name here, so `H.task_create` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its own
moved ones too) through `_H()` when it runs, so a test that patches `H.now`, `H.event` or `H.task` patches every caller.
"""

import json
import re
import uuid
import functools
from urllib.parse import urlsplit
from collections.abc import Callable
from typing import Any, cast

from .hubdb_core import hub as _H


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "_lane_for",
    "_has_table",
    "_queue_end",
    "PR_URL",
    "ISSUE_URL",
    "link_kind",
    "worktree_heads",
    "task_link",
    "_arm_wake_once",
    "RESUME_COMMAND",
    "_session_detail",
    "_with_thread",
    "_task_session_link",
    "_demote_sessions",
    "STATELESS_BY_TEMPLATE",
    "stateless",
    "with_stateless",
    "SESSION_ROOT_DEPTH",
    "session_root",
    "SESSION_ROOT_ROW_SQL",
    "prime_session_roots",
    "task_session_started",
    "_task_link_allowed",
    "task_unlink",
    "task_ancestor_party",
    "_task_parent",
    "descendants",
    "children_summaries",
    "children_summary",
    "pr_state",
    "ticket_refs",
    "task_tree",
    "check_model",
    "CHECK_MODEL_SQL",
    "_made_private",
    "_private_followups",
    "task_links",
    "bot_reads_task",
    "task_comment",
    "REQUEST_REF",
    "first_message",
    "task_request",
    "task_request_text",
    "task_words",
    "TASK_SAYS_SQL",
    "comment_way_refs",
    "delegate_woken",
    "delegate",
    "_woken_bots",
    "jobs_mark",
    "comment_delivery",
    "task_comments",
    "REVIEW_ANSWERS_SQL",
    "prime_review_answers",
    "review_answers",
    "comment_on",
    "is_comment",
    "_withdraw_queued_comment_copies",
    "_refresh_comment_replies",
    "_own_comment",
    "task_comment_edit",
    "expire_delegations",
    "task_comment_delete",
    "PR_IN_TEXT",
    "review_finding_route",
    "task_human",
    "human_roles",
    "task_create",
    "title_key",
    "_same_title",
    "AUTOMATION_TURN",
    "_reuse_occurrence",
    "_turn_identity",
    "_retitle",
    "task_update",
    "person_name",
    "actor_name",
    "_task_party",
    "_DELEGATED_SQL",
    "task_delegated",
    "prime_task_delegated",
    "_work_said",
    "stop_ended_work",
    "_mirror_task_note",
]


def _private_task_write[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """hubdb's `private_task_write` around `fn`, applied at its first call: the decorator reaches hubdb when it wraps,
    and this module loads before hubdb exists (hubdb imports it at its top). Each call runs inside the same guard."""
    guarded: list[Callable[P, R]] = []

    @functools.wraps(fn)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        if not guarded:
            guarded.append(_H().private_task_write(fn))
        return guarded[0](*args, **kwargs)

    return call


def _lane_for(conn: Any, lane: Any, owner: Any, actor: Any):
    """The pipeline a new task follows: always company (the product lane is retired). A lane
    is still accepted for compatibility and checked, but not stored."""
    H = _H()
    if lane and lane not in H.TASK_LANES:
        H.refuse(conn, actor, "kind", f"a lane is {'|'.join(H.TASK_LANES)}, not {lane}")
    return "company"


def _has_table(conn: Any, name: Any):
    # A store connection remembers the tables it has seen, per database file (backend/store.py `_pooled`):
    # tables are created at start and not dropped while serving, and a restored file is a new file.
    seen = getattr(conn, "tables_seen", None)
    known = seen.setdefault(conn.pool_file, set()) if seen is not None and conn.pool_file is not None else None
    if known is not None and name in known:
        return True
    present = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())
    if present and known is not None:
        known.add(name)
    return present


def _queue_end(conn: Any, owner: Any, top: Any = False):
    """The rank that puts a task at the bottom (or the top) of this owner's queue."""
    # `status='open'` (hubdb.ACTIVE_STATUSES) is written out: a bound status cannot use the partial index that holds
    # these ranks (tasks_open_pair_rank), and every open task's row is read for its rank instead.
    lo, hi = conn.execute(
        "SELECT MIN(rank), MAX(rank) FROM tasks WHERE owner_id=? AND status='open'", (owner,)
    ).fetchone()
    if top:
        return (lo if lo is not None else 1.0) - 1.0
    return (hi if hi is not None else 0.0) + 1.0


PR_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?$", re.IGNORECASE)


ISSUE_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/issues/(\d+)/?$")


def link_kind(url: Any):
    """What a URL is, from its shape: a pull request, an issue, a document, a link."""
    H = _H()
    if H.PR_URL.match(url):
        return "pr"
    if H.ISSUE_URL.match(url):
        return "issue"
    if re.match(r"^https://(docs\.google\.com|www\.notion\.so|claude\.ai/(code/)?artifact)", url):
        return "doc"
    return "url"


def worktree_heads(detail: Any):
    """What a worktree's branch is known to hold, as the background pass records what it checked: the push webhook's
    head and the computer's committed head, the latter marked while the computer reports it unpushed so a later push
    of that same head is checked again."""
    last = detail.get("last_commit")
    local = last if not last or detail.get("ahead") == 0 else last + " unpushed"
    return sorted({detail.get("pushed"), local} - {None, ""})


_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_BARE_DOMAIN_URL = re.compile(
    rf"^(?:(?:{_HOST_LABEL}\.){{2,}}[A-Za-z]{{2,63}}(?::\d{{1,5}})?(?:/\S*)?"
    rf"|{_HOST_LABEL}\.[A-Za-z]{{2,63}}(?::\d{{1,5}}(?:/\S*)?|/\S*))$"
)
_BOT_COLLAB_LINK_KINDS = frozenset({"url", "doc", "issue"})
SCALAR_METADATA_FIELDS = frozenset(
    {"due", "labels_add", "labels_remove", "rank", "goal_id", "entity", "entity_id", "size", "clear_size"}
)


def is_scalar_metadata_update(fields: Any) -> bool:
    """True when an update changes only low-risk metadata (due, labels_add/labels_remove, rank, goal/entity, size)
    without requiring a seen_version match; full-list `labels` replacement still enforces seen_version."""
    return set(fields) <= SCALAR_METADATA_FIELDS


def normalize_link_url(raw: Any) -> str:
    """Auto-prepend https:// for bare domain URLs (e.g. github.com/..., app.acme.example/...), never bare filenames."""
    url = str(raw or "").strip()
    if _BARE_DOMAIN_URL.match(url):
        return f"https://{url}"
    return url


@_private_task_write
def task_link(
    conn: Any,
    actor: Any,
    task_id: Any,
    url: Any,
    title: Any = None,
    kind: Any = None,
    mover: Any = None,
    wake_once: Any = None,
    release_repo: Any = "",
    connection_id: Any = "",
    item: Any = None,
    plain_when_unsure: Any = False,
):
    """Attach a link to a task.

    `wake_once` arms (True) or disarms (False) one wake on a pull request link: the next time its checks
    finish, it gets an approving or change-requesting review, or a release ships it, the task's owner hears
    once, in the task's conversation. It never changes the task's status (`github.py`).

    A link to an item of a source (backend/item_sources) is stored typed: its source, item type and key. A GitHub PR is
    one in the connected App's organization; any other source's item is typed whatever the link's kind, with the
    connection (a `tools` row) it came through: `connection_id`, or for a site source (Jira) the one serving the link's
    site (item_sources.outside_item). A connection id is a tool's name, not a secret; using the tool needs access. A
    task holds one typed row per item; linking it again by any URL answers that row. `item` is a stored link's (source,
    item type, key, connection), copied as it is (a merge); with `item` given as False the link is a plain one.
    `plain_when_unsure` keeps a link whose connection cannot be chosen (two serve its site) plain instead of refusing
    it (a task created with links, which cannot name one). A URL a task links through one connection is not linked
    again through another."""
    H = _H()
    H._writer(conn, actor, task_id=task_id)
    row = H.task_untagged(conn, task_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no task {task_id}")
    url = str(url or "").strip()
    if kind not in ("session", "worktree"):
        url = normalize_link_url(url)
    H._task_link_allowed(conn, actor, row, mover, kind or H.link_kind(url))
    if kind == "session":
        return H._task_session_link(conn, actor, task_id, url, title)
    connection_id = str(connection_id or "").strip()
    if connection_id and not H._one(conn, "SELECT 1 FROM tools WHERE id=?", (connection_id,)):
        H.refuse(conn, actor, "connection", f"no connection {connection_id}: a connection is a tool's id")
    if not re.match(r"^https?://\S+$", url):
        H.refuse(conn, actor, "kind", "a link is an http(s) URL")
    kind = kind or H.link_kind(url)
    match = H.PR_URL.match(url)
    app = H._one(conn, "SELECT org FROM github_app LIMIT 1") if H._has_table(conn, "github_app") else None
    if kind == "pr" and match and app and match.group(1).lower() != app["org"].lower():
        kind = "url"
    if kind not in H.LINK_KINDS:
        H.refuse(conn, actor, "kind", f"a link is {'|'.join(H.LINK_KINDS)}, not {kind}")
    from . import item_sources as IS

    # Another source's item (GitHub's PR is typed below, only in the App's organization): (source, type, key,
    # connection). A site source's item (Jira's) takes the connection serving its site, or stays a plain link.
    if item is not None:
        outside = tuple(item) if item else None
    else:
        try:
            outside = IS.outside_item(conn, url, connection_id, tuple(s for s in IS.SOURCES if s != "github"))
        except ValueError as error:
            if not plain_when_unsure or connection_id:
                H.refuse(conn, actor, "connection", str(error))
            outside = None
    if connection_id and not outside:
        H.refuse(conn, actor, "connection", "a connection is for a Jira issue or Close opportunity link")
    if wake_once is not None and (kind != "pr" or not app):
        H.refuse(
            conn, actor, "kind", "a one-shot wake needs a pull request link in the connected GitHub App's organization"
        )
    if kind == "pr" and match:
        # GitHub treats owner and repository names case-insensitively, so one pull request is one link.
        # A duplicate made before this matched by exact URL stays reachable through its own URL.
        from . import pr_identity as PR

        candidates = H._rows(
            conn.execute(
                "SELECT * FROM task_links WHERE task_id=? AND kind='pr' AND lower(repo)=? AND number=? "
                "ORDER BY url=? DESC, created_at",
                (task_id, f"{match.group(1)}/{match.group(2)}".lower(), int(match.group(3)), url),
            )
        )
        have = next((p for p in candidates if cast(Any, PR).same(p, url)), None)
    elif outside:
        # One typed row per item on a task, whatever URL names it; the same URL linked before as a plain link (before
        # its site had a connection) becomes that item's row.
        scoped = "source=? AND item_type=? AND item_key=? AND connection_id=?"
        have = H._one(conn, f"SELECT * FROM task_links WHERE task_id=? AND {scoped}", (task_id, *outside))
        bare = H._one(conn, "SELECT * FROM task_links WHERE task_id=? AND url=? AND source IS NULL", (task_id, url))
        other = (
            None
            if have or item is not None
            else H._one(
                conn, "SELECT 1 FROM task_links WHERE task_id=? AND url=? AND source IS NOT NULL", (task_id, url)
            )
        )
        if other:
            H.refuse(conn, actor, "connection", "This task already links that URL through another connection")
        if bare and have:
            # The plain row of this URL is the item's typed row now: one row per item, findable by `?link=`.
            conn.execute("DELETE FROM task_links WHERE id=?", (bare["id"],))
        elif bare:
            conn.execute(
                "UPDATE task_links SET source=?,item_type=?,item_key=?,connection_id=?,updated_at=? WHERE id=?",
                (*outside, H.now(), bare["id"]),
            )
            have = H._one(conn, "SELECT * FROM task_links WHERE id=?", (bare["id"],))
    else:
        have = H._one(conn, "SELECT * FROM task_links WHERE task_id=? AND url=?", (task_id, url))
    if have:
        if wake_once and (
            have["state"] in ("closed", "shipped")
            or have["state"] == "merged"
            and str(have.get("repo") or "").lower() != str(release_repo).lower()
        ):
            H.refuse(
                conn,
                actor,
                "state",
                f"{have['title']} is {have['state']}"
                + (" outside the repository Tico releases" if have["state"] == "merged" else "")
                + ": no result is left to wake on",
            )
        return H._arm_wake_once(conn, actor, have, wake_once)
    if kind == "pr" and match and not H.is_human(actor):
        from .item_sources import github as GS

        if GS.queues_now(conn, task_id):
            # The Merge stage queues the PRs that were signed off: a new one is linked by a person, or after going back.
            H.refuse(conn, actor, "task_stage", GS.LINK_IN_MERGE)
    title = str(title or "").strip()
    if not title:
        m = H.PR_URL.match(url) or H.ISSUE_URL.match(url)
        title = f"{m.group(2)}#{m.group(3)}" if m else urlsplit(cast(str, url)).netloc
    link = {
        "id": H.new_id(),
        "task_id": task_id,
        "kind": kind,
        "url": url,
        "title": title[:200],
        "state": "open" if kind == "pr" else None,
        "added_by": actor,
        "created_at": H.now(),
    }
    conn.execute(
        "INSERT INTO task_links (id, task_id, kind, url, title, state, added_by, created_at) "
        "VALUES (:id, :task_id, :kind, :url, :title, :state, :added_by, :created_at)",
        link,
    )
    match = H.PR_URL.match(url)
    if outside:
        # The item the link is (no row of this task has it: one that did was returned above).
        conn.execute(
            "UPDATE task_links SET source=?,item_type=?,item_key=?,connection_id=? WHERE id=?", (*outside, link["id"])
        )
        link = H._one(conn, "SELECT * FROM task_links WHERE id=?", (link["id"],))
    elif kind == "pr" and match:
        conn.execute(
            "UPDATE task_links SET repo=?,number=?,updated_at=? WHERE id=?",
            (match.group(1) + "/" + match.group(2), int(match.group(3)), H.now(), link["id"]),
        )
        from .item_sources import match_link

        item = match_link(url)
        if item:
            # The item the link is (backend/item_sources), once per task: a second link to it keeps none.
            conn.execute(
                "UPDATE task_links SET source=?,item_type=?,item_key=? WHERE id=? AND NOT EXISTS (SELECT 1 FROM "
                "task_links d WHERE d.task_id=? AND d.source=? AND d.item_type=? AND d.item_key=?)",
                (*item, link["id"], task_id, *item),
            )
        link = H._one(conn, "SELECT * FROM task_links WHERE id=?", (link["id"],))
    H._task_event(conn, task_id, actor, "link", None, url, title)
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task_id))
    H.event(conn, actor, "task.link", task_id, {"url": url, "kind": kind})
    return H._arm_wake_once(conn, actor, link, wake_once)


def _arm_wake_once(conn: Any, actor: Any, link: Any, wake_once: Any):
    """Arm or disarm a pull request link's one wake; None leaves it as it is."""
    H = _H()
    if wake_once is None:
        return link
    detail: dict[str, Any] = H._json(link.get("detail"), {}) or {}
    if bool(detail.get("wake_once")) == bool(wake_once):
        return link
    if wake_once:
        detail["wake_once"] = {"by": actor, "at": H.now()}
    else:
        detail.pop("wake_once", None)
    conn.execute("UPDATE task_links SET detail=?,updated_at=? WHERE id=?", (json.dumps(detail), H.now(), link["id"]))
    H.event(conn, actor, "task.link.wake_once", link["task_id"], {"url": link["url"], "armed": bool(wake_once)})
    return H._one(conn, "SELECT * FROM task_links WHERE id=?", (link["id"],))


# A harness's resume command, optionally after the `cd` into the bot's folder that botResumeCommand writes.
RESUME_COMMAND = re.compile(
    r"^(?:cd \S+ && )?(claude|codex|gemini|grok|pi|cursor-agent|antigravity)"
    r"\s+(?:--resume|resume|-r)\s+([\w.:-]+)$"
)


def _session_detail(link: Any) -> dict[str, Any]:
    try:
        detail = json.loads(link.get("detail") or "{}")
    except ValueError:
        return {}
    return cast("dict[str, Any]", detail) if isinstance(detail, dict) else {}


def _with_thread(link: Any):
    """A session link as the API shows it: the provider thread id joins its detail. The url is the one place the
    thread is stored (`session:<bot>/<thread>`, or the resume command it came from), so the detail does not repeat it."""
    H = _H()
    if not link or link.get("kind") != "session":
        return link
    detail, url = H._session_detail(link), str(link.get("url") or "")
    thread = None
    if detail.get("bot") and url.startswith(f"session:{detail['bot']}/"):
        thread = url[len(f"session:{detail['bot']}/") :]
    elif detail.get("harness") and url.startswith("session:"):
        resume = H.RESUME_COMMAND.match(url[len("session:") :])
        thread = resume.group(2) if resume else None
    return {**link, "detail": json.dumps({**detail, "thread_id": thread})} if thread else link


def _task_session_link(conn: Any, actor: Any, task_id: Any, value: Any, title: Any):
    """An alternate session someone tracks on a task: a Bot Desk thread (http), a resume command, an Orca
    reference. Tracking only: task chat goes to the owning bot, never here. A value that is not a page is
    stored as `session:<value>` so nothing that opens a link's url treats it as one."""
    H = _H()
    if not value or len(value) > 500 or any(ord(ch) < 32 for ch in value):
        H.refuse(conn, actor, "kind", "a session link is one line: a URL, a resume command or a reference")
    url = value if re.match(r"^https?://\S+$", value) else "session:" + value
    have = H._one(conn, "SELECT * FROM task_links WHERE task_id=? AND url=?", (task_id, url))
    if have:
        return H._with_thread(have)
    resume = H.RESUME_COMMAND.match(value)
    detail = {"primary": False, **({"harness": resume.group(1)} if resume else {})}
    title = str(title or "").strip() or (
        urlsplit(cast(str, value)).netloc
        if url == value
        else f"{resume.group(1)} {resume.group(2)[:8]}"
        if resume
        else value[:60]
    )
    link = {
        "id": H.new_id(),
        "task_id": task_id,
        "url": url,
        "title": title[:200],
        "added_by": actor,
        "created_at": H.now(),
        "detail": json.dumps(detail),
    }
    conn.execute(
        "INSERT INTO task_links (id, task_id, kind, url, title, added_by, created_at, detail, updated_at) "
        "VALUES (:id, :task_id, 'session', :url, :title, :added_by, :created_at, :detail, :created_at)",
        link,
    )
    H._task_event(conn, task_id, actor, "link", None, url, title)
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task_id))
    H.event(conn, actor, "task.link", task_id, {"url": url, "kind": "session"})
    return H._with_thread(H._one(conn, "SELECT * FROM task_links WHERE id=?", (link["id"],)))


def _demote_sessions(conn: Any, task_id: Any, owner: Any = None):
    """At most one primary session per task: the owning bot's (`owner` is the task's owner, `bot:<slug>`).
    Another owner's stays as an alternate."""
    H = _H()
    for link in H._rows(conn.execute("SELECT * FROM task_links WHERE task_id=? AND kind='session'", (task_id,))):
        detail = H._session_detail(link)
        if detail.get("primary") and "bot:" + str(detail.get("bot")) != owner:
            detail["primary"] = False
            conn.execute(
                "UPDATE task_links SET detail=?,updated_at=? WHERE id=?", (json.dumps(detail), H.now(), link["id"])
            )


# Bots that keep nothing from one task to the next (the Rules Owner, the Loop Agent): each task is judged on its own. Their runner starts a
# session for every task and never resumes one across tasks, reads and keeps no memory/, copies no harness
# memory into the repository. A bot's config says
# `stateless: true`; a template listed here makes its bots stateless too, so bots built before the flag are.
STATELESS_BY_TEMPLATE = ("rules-owner", "loop-agent")


def stateless(config: Any):
    """Whether a bot keeps nothing from one task to the next. An explicit `stateless` in its config wins."""
    H = _H()
    config = config or {}
    if "stateless" in config:
        return config["stateless"] is True
    return config.get("template") in H.STATELESS_BY_TEMPLATE


def with_stateless(config: Any):
    """A copy of `config` with `stateless` set when stateless() says so by the template too. The session keys
    (clients/sessions.py) read only that key, and the runner's attempt config carries it, so a config read without
    its template (a branch's, or a bot's raw row) keys its sessions as the runner does."""
    H = _H()
    config = dict(config or {})
    if H.stateless(config):
        config["stateless"] = True
    return config


# How far up a session root is looked for: deeper trees are rare, and the cap bounds the walk.
SESSION_ROOT_DEPTH = 20


def session_root(conn: Any, bot: Any, task_id: Any, config: Any = None):
    """The task whose session a bot's turn on `task_id` continues. A subtask someone filed for the bot under
    its task (a person's, another bot's, or a person's subtask under it) does not get a session of its own: the
    walk goes up through parents the same bot owns and stops at the topmost, so it continues that task's session.
    A subtask the bot filed for itself is new work it planned out, so it is its own root and runs in its own
    session beside its parent; a dozen filed from one turn would otherwise run one after another in that turn's lane.
    A parent with another owner, or a private parent or subtask, ends the walk: a bot-owned subtask under a
    person's task is its own root, and a private ticket has its own provider session (`task:<id>`), so a session never
    carries one task's words to people who cannot read it.
    `subtask_session: own` in the bot's config keeps every subtask its own session (clients/sessions.py), and a
    subtask on a check model (backend/check_models.py) is always its own: it reads the subtask, not the parent's thread.
    A stateless bot (`stateless`) has no shared session at all: every task is its own."""
    H = _H()
    if (
        not task_id
        or cast("dict[str, Any]", config or {}).get("subtask_session") == "own"
        or H.stateless(config)
        or H.check_model(conn, task_id, bot)
    ):
        return task_id
    root, seen = task_id, {task_id}
    current = H._one(conn, "SELECT id,owner_id,requester_id,private FROM tasks WHERE id=?", (task_id,))
    for _ in range(H.SESSION_ROOT_DEPTH):
        parent_id = H.TR.parent_of(conn, root) if current and current["requester_id"] != "bot:" + bot else None
        if not parent_id or parent_id in seen:
            break
        parent = H._one(conn, "SELECT id,owner_id,requester_id,private FROM tasks WHERE id=?", (parent_id,))
        if (
            not parent
            or parent["owner_id"] != "bot:" + bot
            or H.task_private(conn, current)
            or H.task_private(conn, parent)
        ):
            break
        seen.add(parent_id)
        root, current = parent_id, parent
    return root


SESSION_ROOT_ROW_SQL = "SELECT id,owner_id,requester_id,private FROM tasks WHERE id=?"


def prime_session_roots(conn: Any, task_ids: Any):
    """What session_root reads for these tasks and every ancestor it can reach, one query a level for all of them (their
    parents by prime_ancestry, their rows here), so each job's walk in this snapshot reads none of them again. Without a
    read snapshot it reads nothing: the walk then reads for itself."""
    H = _H()
    from .read_cache import cache, prime

    if cache(conn) is None:
        return
    met = H.TR.prime_ancestry(conn, task_ids)
    rows: dict[Any, Any] = {}
    for part in H.chunks(sorted(met)):
        for row in conn.execute(
            "SELECT id,owner_id,requester_id,private FROM tasks WHERE id IN (%s)" % ",".join("?" * len(part)),
            part,
        ):
            rows[row["id"]] = row
    prime(conn, H.SESSION_ROOT_ROW_SQL, {(tid,): rows.get(tid) for tid in met})


def task_session_started(conn: Any, bot: Any, lane: Any, message_id: Any, thread_id: Any, runtime: Any):
    """Record the owning bot's task session as the task's primary session when its turn starts. Only a
    turn in a task's own lane (`task:<id>`, set at claim from the config the runner keyed its session
    on) is one: a bot's shared thread carries every other conversation too, so it is nobody's task session.
    A subtask's turn runs in its session root's lane (`session_root`), so the link goes on that root: the
    lane set at claim decides, even if the subtask moved since; a lane naming another bot's task links nothing."""
    H = _H()
    msg = H.message(conn, message_id) if message_id else None
    turn_task = msg and H.message_task_id(msg, H.conversation(conn, msg["conversation_id"]))
    task_id = (lane or "")[len("task:") :] if (lane or "").startswith("task:") else None
    row = H.task_untagged(conn, task_id) if turn_task and task_id else None
    if not thread_id or not row or row["owner_id"] != "bot:" + bot:
        return
    url = f"session:{bot}/{thread_id}"
    detail = json.dumps({"primary": True, "harness": runtime, "bot": bot})
    links = H._rows(conn.execute("SELECT * FROM task_links WHERE task_id=? AND kind='session'", (task_id,)))
    # The row this thread already has, else the bot's primary from an earlier thread (a reset, a
    # compaction), which this one replaces in place.
    target = next((link for link in links if link["url"] == url), None) or next(
        (
            link
            for link in links
            if H._session_detail(link).get("primary") and H._session_detail(link).get("bot") == bot
        ),
        None,
    )
    if target and (target["url"], target.get("detail")) != (url, detail):
        conn.execute(
            "UPDATE task_links SET url=?,title=?,detail=?,updated_at=? WHERE id=?",
            (url, bot, detail, H.now(), target["id"]),
        )
    elif not target:
        target = {"id": H.new_id()}
        conn.execute(
            "INSERT INTO task_links (id, task_id, kind, url, title, added_by, created_at, detail, updated_at) "
            "VALUES (?,?,'session',?,?,?,?,?,?)",
            (target["id"], task_id, url, bot, H.TICO_ACTOR, H.now(), detail, H.now()),
        )
    # At most one primary: every other session on the task is an alternate now.
    for link in links:
        if link["id"] != target["id"] and H._session_detail(link).get("primary"):
            other = {**H._session_detail(link), "primary": False}
            conn.execute(
                "UPDATE task_links SET detail=?,updated_at=? WHERE id=?", (json.dumps(other), H.now(), link["id"])
            )


def _task_link_allowed(conn: Any, actor: Any, row: Any, mover: Any = None, kind: Any = None):
    H = _H()
    H._task_private_writer(conn, actor, row)
    if H.is_human(actor) and kind != "worktree":
        return
    if kind in _BOT_COLLAB_LINK_KINDS and H.company_task_bot_collaborator(conn, actor, row):
        return
    if mover is None:
        mover = actor == H.TICO_ACTOR or H.is_human(actor) and H.can_move(conn, actor)
    delegated = H._one(
        conn,
        "SELECT 1 FROM task_delegations WHERE task_id=? AND delegate=? AND expires_at>?",
        (row["id"], actor, H.now()),
    )
    mover = H.task_mover(conn, actor, row, mover)
    if (
        not mover
        and not H.task_participant(conn, actor, row)
        and not delegated
        and not H.task_ancestor_party(conn, actor, row)
        and not (kind is None and H.general_manager_acts(conn, actor, row))
    ):  # relations only, never pull request links
        H.refuse(
            conn,
            actor,
            "identity",
            "Only the owner, requester, their managers, delegates or task movers change this task. Comment on it instead.",
        )


@_private_task_write
def task_unlink(conn: Any, actor: Any, task_id: Any, link_id: Any, mover: Any = None):
    H = _H()
    H._writer(conn, actor, task_id=task_id)
    row = H.task_untagged(conn, task_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no task {task_id}")
    have = H._one(conn, "SELECT * FROM task_links WHERE id=? AND task_id=?", (link_id, task_id))
    if not have:
        H.refuse(conn, actor, "not-found", f"no link {link_id} on {task_id}")
    H._task_link_allowed(conn, actor, row, mover, have["kind"])
    from .worktrees import retired  # pyright: ignore[reportUnknownVariableType]

    if (
        have['kind'] == 'worktree'
        and have.get('state') != 'removed'
        and 'detail' in have
        and not retired(conn, have.get('computer_id'))
    ):
        detail = json.loads(have.get('detail') or '{}')
        detail['delete_requested'] = True
        detail.pop('restore_on_reopen', None)
        # Each authorized request also bypasses the computer's old backoff once, after its safety checks.
        detail['cleanup_retry_generation'] = str(uuid.uuid4())
        for key in ('cleanup_attempts', 'cleanup_retry_at', 'cleanup_gave_up'):
            detail.pop(key, None)
        conn.execute('UPDATE task_links SET detail=?,updated_at=? WHERE id=?', (json.dumps(detail), H.now(), link_id))
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task_id))
        H._task_event(conn, task_id, actor, 'link', have['url'], None, 'cleanup requested')
        H.event(conn, actor, 'task.unlink', task_id, {'url': have['url'], 'cleanup': True})
        return have
    from . import issue_sync

    issue_sync.detach_link(conn, link_id, "unlinked", actor)  # a sync consented on this link ends with it
    conn.execute("DELETE FROM task_links WHERE id=?", (link_id,))
    if have.get("is_primary") and have.get("source") == "close":
        from . import release_closeout

        release_closeout.unlink_close(conn, have)
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task_id))
    H._task_event(conn, task_id, actor, "link", have["url"], None, "removed")
    H.event(conn, actor, "task.unlink", task_id, {"url": have["url"]})
    return have


def task_ancestor_party(conn: Any, actor: Any, row: Any):
    H = _H()
    if not H.task_private_readable(conn, actor, row):
        return False
    for parent_id in H.TR.ancestors(conn, row["id"]):
        parent = H.task_untagged(conn, parent_id)
        if not parent:
            break
        if H.task_participant(conn, actor, parent):
            return True
    return False


def _task_parent(conn: Any, actor: Any, task_id: Any, parent_id: Any):
    H = _H()
    H._writer(conn, actor, task_id=parent_id)
    parent = H.task_untagged(conn, parent_id)
    if not parent:
        H.refuse(conn, actor, "not-found", f"no task {parent_id} to file this under")
    H._task_private_writer(conn, actor, parent)
    if (
        H.is_bot(actor)
        and not H.task_participant(conn, actor, parent)
        and not H.task_ancestor_party(conn, actor, parent)
        and not H._one(
            conn,
            "SELECT 1 FROM task_delegations WHERE task_id=? AND delegate=? AND expires_at>?",
            (parent["id"], actor, H.now()),
        )
    ):
        H.refuse(
            conn,
            actor,
            "identity",
            "Only the task's parties, their managers and delegates file a subtask under it. "
            "File a task of its own, or comment on that one.",
        )
    if task_id and (parent["id"] == task_id or task_id in H.TR.ancestors(conn, parent["id"])):
        H.refuse(conn, actor, "kind", "a task cannot become its own ancestor")
    return parent


def descendants(conn: Any, task_id: Any):
    """Every task below this one, each with its `parent_id` (from task_relations)."""
    H = _H()
    return H._rows(
        conn.execute(
            "WITH RECURSIVE tree(id,parent_id) AS ("
            "SELECT from_task,to_task FROM task_relations WHERE kind='parent' AND to_task=? UNION "
            "SELECT r.from_task,r.to_task FROM task_relations r JOIN tree ON r.to_task=tree.id AND r.kind='parent') "
            f"SELECT t.*,tree.parent_id FROM {H.TASKS} t JOIN tree ON t.id=tree.id ORDER BY t.created_at,t.id",
            (task_id,),
        )
    )


_SUMMARY_KEYS = ("total", "open", "done", "prs_total", "prs_merged", "direct_total", "direct_done")


def children_summaries(conn: Any, task_ids: Any, visible_sql: Any = "1") -> dict[Any, Any]:
    """{task id: how many tasks are below it, open, done and with pull requests} over the ones in `visible_sql` (the
    reader's auth.task_sql). A task the reader cannot open is not counted, nor is anything reached only through it."""
    if not task_ids:
        return {}
    H = _H()
    result = {tid: dict.fromkeys(_SUMMARY_KEYS, 0) for tid in task_ids}
    # The parent links below these tasks, from task_relations alone: most tasks have none, and the reader's rule is
    # then never prepared. UNION ends a loop.
    children: dict[Any, list[Any]] = {}
    for parent, child in conn.execute(
        "WITH RECURSIVE edges(parent,child) AS ("
        "SELECT to_task,from_task FROM task_relations WHERE kind='parent' "
        "AND to_task IN (SELECT value FROM json_each(?)) UNION "
        "SELECT r.to_task,r.from_task FROM edges CROSS JOIN task_relations r "
        "ON r.to_task=edges.child AND r.kind='parent') SELECT parent,child FROM edges",
        (json.dumps(list(result)),),
    ):
        children.setdefault(parent, []).append(child)
    if not children:
        return result
    status = H.TR.readable_statuses(conn, {child for below in children.values() for child in below}, visible_sql)
    if not status:
        return result
    prs = {
        task_id: (total, merged)
        for task_id, total, merged in conn.execute(
            # `+kind`: found by task, never by walking every pull request there is.
            "SELECT task_id,count(*),coalesce(sum(state IN ('merged','shipped')),0) FROM task_links "
            "WHERE task_id IN (SELECT value FROM json_each(?)) AND +kind='pr' AND coalesce(state,'open')!='closed' "
            "GROUP BY task_id",
            (json.dumps(list(status)),),
        )
    }
    for root, counts in result.items():
        # (task, every task between it and the root is open, it is the root's own child), each counted once.
        frontier = [(child, True, True) for child in children.get(root, ()) if child in status]
        reached = set(frontier)
        while frontier:
            task_id, live, direct = frontier.pop()
            is_open, done = status[task_id] == "open", status[task_id] in ("done", "closed")
            total, merged = prs.get(task_id, (0, 0))
            counts["total"] += 1
            counts["open"] += live and is_open
            counts["done"] += done
            counts["prs_total"] += total
            counts["prs_merged"] += merged
            counts["direct_total"] += direct
            counts["direct_done"] += direct and done
            for child in children.get(task_id, ()):
                below = (child, live and is_open, False)
                if child in status and below not in reached:
                    reached.add(below)
                    frontier.append(below)
    return result


def children_summary(conn: Any, task_id: Any, visible_sql: Any = "1", *, has_children: Any = None):
    """One task's children_summaries. `has_children=False`: the caller found none in this snapshot, so none are read."""
    if has_children is False:
        return dict.fromkeys(_SUMMARY_KEYS, 0)
    H = _H()
    return H.children_summaries(conn, [task_id], visible_sql)[task_id]


def pr_state(links: Any):
    states: list[str] = []
    for link in links:
        if link["kind"] != "pr":
            continue
        if link.get("state") in ("merged", "shipped"):
            states.append("merged")
        elif link.get("state") == "closed":
            continue
        elif link.get("checks") == "failing":
            states.append("failing")
        elif link.get("mergeable") == "conflict":
            states.append("conflict")
        elif link.get("review_state") == "changes_requested":
            states.append("changes_requested")
        else:
            states.append("open")
    return next(
        (state for state in ("failing", "conflict", "changes_requested", "open", "merged") if state in states), None
    )


def ticket_refs(conn: Any, ids: Any):
    """Each task's label (the prefix it was made with and its number) and its stage's name, for many ids in one query:
    {id: {"label": str|None, "stage": str|None}}. A task with no number, no prefix or no stage has None for that. The
    prefix is the task's own (`tasks.prefix`, kept when it moves to another pipeline); one made before it was kept
    reads its pipeline's."""
    H = _H()
    ids = list(ids)
    refs: dict[str, dict[str, str | None]] = {ident: {"label": None, "stage": None} for ident in ids}
    if not ids:
        return refs
    marks = ",".join("?" * len(ids))
    for row in H._rows(
        conn.execute(
            "SELECT k.id, k.number, COALESCE(k.prefix, p.prefix) AS prefix, s.name AS stage FROM tasks k "
            "LEFT JOIN pipelines p ON p.id = k.pipeline_id LEFT JOIN stages s ON s.id = k.stage_id "
            f"WHERE k.id IN ({marks})",
            ids,
        )
    ):
        if row["prefix"] and row["number"]:
            refs[row["id"]]["label"] = f"{row['prefix']}{row['number']}"
        refs[row["id"]]["stage"] = row["stage"]
    return refs


def task_tree(conn: Any, task_id: Any, visible_ids: Any = None):
    H = _H()
    rows = H.descendants(conn, task_id)
    nodes = {r["id"]: {k: r[k] for k in ("id", "title", "status", "owner_id")} for r in rows}
    links: dict[Any, list[Any]] = {}
    if nodes:
        marks = ",".join("?" * len(nodes))
        for link in H._rows(
            conn.execute(
                f"SELECT task_id,kind,state,checks,mergeable,review_state FROM task_links WHERE task_id IN ({marks})",
                list(nodes),
            )
        ):
            links.setdefault(link["task_id"], []).append(link)
    refs = H.ticket_refs(conn, nodes)
    for row in rows:
        node = nodes[row["id"]]
        node.update(pr_state=H.pr_state(links.get(row["id"], [])), children=[], **refs[row["id"]])
    roots: list[Any] = []
    for row in rows:
        (nodes[row["parent_id"]]["children"] if row["parent_id"] in nodes else roots).append(nodes[row["id"]])
    if visible_ids is not None:

        def visible(items: Any) -> list[Any]:
            result: list[Any] = []
            for node in items:
                if node["id"] in visible_ids:
                    node["children"] = visible(node["children"])
                    result.append(node)
            return result

        roots = visible(roots)
    return roots


def check_model(conn: Any, task_id: Any, bot: Any = None):
    """The model a bot's check subtask runs on (backend/check_models.py), or None. With `bot`, only while that
    bot both filed the check and owns the subtask: a check handed to another bot is that bot's ordinary task."""
    H = _H()
    if not task_id or not H._has_table(conn, "task_check_models"):
        return None
    if bot is None:
        return H._one(
            conn, "SELECT runtime,model,harness,effort,role FROM task_check_models WHERE task_id=?", (task_id,)
        )
    actor = "bot:" + bot
    return H._one(conn, H.CHECK_MODEL_SQL, (task_id, actor, actor))


CHECK_MODEL_SQL = (
    "SELECT m.runtime,m.model,m.harness,m.effort,m.role FROM task_check_models m "
    "JOIN tasks t ON t.id=m.task_id WHERE m.task_id=? AND m.created_by=? AND t.owner_id=?"
)


def _made_private(conn: Any, actor: Any, task_id: Any):
    """A company-visible task goes private (its new owner's private default, a private pipeline it comes back into):
    the flag, its record, and the follow-ups. Never one the shared Assistant owns or reads (refuse_shared_assistant).
    The tasks under it keep their own privacy."""
    H = _H()
    row: dict[str, Any] = H.task_untagged(conn, task_id) or {}
    H.refuse_shared_assistant(conn, actor, *H.task_parties(row), task=task_id)
    conn.execute("UPDATE tasks SET private=1,visibility='private' WHERE id=?", (task_id,))
    H._task_event(conn, task_id, actor, "private", 0, 1, "")
    H._private_followups(conn, task_id)
    from .reconnects import access_changed as reconnects_access_changed  # pyright: ignore[reportUnknownVariableType]

    reconnects_access_changed(conn, task_id)  # a reconnect's person may not read it now


def _private_followups(conn: Any, task_id: Any):
    """A task just made private: its thread narrows to its parties and delegations end."""
    H = _H()
    H.isolate_private_task(conn, H.task_untagged(conn, task_id))
    conn.execute("DELETE FROM task_delegations WHERE task_id=?", (task_id,))


def task_links(conn: Any, task_id: Any):
    H = _H()
    from .worktrees import statuses  # pyright: ignore[reportUnknownVariableType]

    return [
        H._with_thread(link)
        for link in cast(Any, statuses)(
            conn, conn.execute("SELECT * FROM task_links WHERE task_id=? ORDER BY created_at", (task_id,))
        )
    ]


def bot_reads_task(conn: Any, bot: Any, row: Any):
    """Whether this bot may read the task by every rule a read of it checks (privacy, bot activity access, an
    assignment's scope): a notice or an answer it is sent carries the task's words."""
    H = _H()
    if not H.task_private_readable(conn, bot, row):
        return False
    if not H._has_table(conn, "bot_config"):
        return True  # no bot has an access list: every bot is open
    from .auth import bot_reads_task as reads  # pyright: ignore[reportUnknownVariableType]

    return reads(conn, bot, row)


@_private_task_write
def task_comment(
    conn: Any,
    actor: Any,
    task_id: Any,
    text: Any,
    wake: Any = True,
    *,
    extra_refs: Any = None,
    public: Any = False,
    approval_id: Any = None,
    way: Any = None,
    defer_for: Any = None,
    delegate: Any = None,
    reach: Any = None,
    people_notified: Any = False,
    to: Any = None,
    checked: Any = True,
    in_reply_to: Any = None,
    session: Any = None,
    turn_post: bool = False,
    attachments: Any = None,
):
    """A comment on a task: one message in the task's thread, tagged with the task, from whoever wrote it. It goes as
    any post there does (threads.post): to whom it addresses (its @mentions, the author it replies to), each by its way
    (threads.plan); a plain comment reaches nobody. `in_reply_to`: the message on the task it answers (a Reply).
    `session`: the agent it is written to as a message in that agent's session (stamped, `session_of`), checked by the
    caller: it may read the task. `attachments` are uploaded blobs linked by the thread post.
    `way` (steer, queue, or defer until `defer_for`)
    defaults to Steer when `wake` (D13), else to Defer never: each following bot takes it on its next turn here, and
    nobody following is notified. A bot's comment flagged needs-action steers whatever `wake` says (bot_to_bot).
    `people_notified`: a Defer never that binds the bots only (a reader who may not wake them: people are notified as
    their level says). `delegate`: whether a person's comment delegates the task to the bots it wakes (default: `wake`;
    only one who may direct the task does). `reach`: the bot's Identity when this is its own write through the API, so
    whoever the comment reaches is checked against the bot's reach as a thread post is (reach.check_thread). `to`: the
    bot it is written to besides (a relayed answer). A bot's question to a person is its comment that @mentions them
    (person_asks.mention). `checked` False: words Tico's own feature wrote for a bot (person_asks.mention), so the
    bot's standing to write here (a quarantine, reading a private task) is not asked."""
    H = _H()
    if checked:
        H._writer(conn, actor, task_id=task_id)
    row = H.task_untagged(conn, task_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no task {task_id}")
    if checked:
        H._task_private_writer(conn, actor, row)
    text = str(text or "").strip()
    if not text and not attachments:
        H.refuse(conn, actor, "lint", "write the comment")
    if public:
        from .task_publication import check_public_comment  # pyright: ignore[reportUnknownVariableType]

        if extra_refs or attachments:
            H.refuse(conn, actor, 'kind', 'A public comment is plain text without attachments')
        check_public_comment(conn, actor, row, text, approval_id)
    refs: dict[str, Any] = {"task": task_id, "comment": True, **(extra_refs or {})}
    if way is None:
        way = "steer" if wake or (H.is_bot(actor) and refs.get("needs_action") is True) else "defer"
        defer_for = defer_for or ("never" if way == "defer" else None)
    conv = H.conversation(conn, row["conversation_id"])
    if not conv:
        H.refuse(conn, actor, "not-found", f"task {task_id} has no conversation")
    refs.update(H.comment_way_refs(way, defer_for))
    if people_notified and way == "defer":
        refs["send_people"] = True
    from . import task_followers, threads

    # A system line is addressed to the task's owner bot, and so is a comment on a task with no thread of its own
    # (filed into a shared chat, which has no task followers): everyone else is reached as in any thread.
    owner = row["owner_id"]
    to = to or (
        owner
        if (
            (actor == H.TICO_ACTOR or not cast(Any, task_followers).thread_id(conn, row))
            and H.is_bot(owner)
            and owner != actor
            and H.task_private_readable(conn, owner, row)
        )
        else None
    )
    if to == actor or (to and not H.task_private_readable(conn, to, row)):
        to = None
    to = session or to
    if reach is not None:
        from . import reach as R

        cast(Any, R).check_thread(conn, reach, conv["id"], text, to=to)
    with H.session_of(session, actor):
        msg: Any = cast(Any, threads).post(
            conn,
            actor,
            conv["id"],
            text,
            refs=refs,
            to_actor=to,
            in_reply_to=in_reply_to,
            attachments=attachments,
            turn_post=turn_post or reach is not None,
        )
    from . import wake_rules

    cast(Any, wake_rules).own_comment(
        conn, msg, row
    )  # token saving 2/9: a bot's own comment never wakes it; log the skip
    H.hook(
        conn,
        "task.commented",
        task_id,
        lambda: H._task_facts(conn, task_id, actor, comment_id=msg["id"]),
        actor,
        revision=msg["id"],
    )
    if H.is_human(actor) and (wake if delegate is None else delegate):
        H.delegate_woken(conn, task_id, actor, msg)
    if H.is_human(actor) and H.is_bot(owner) and owner in (bot for bot, _ in H._woken_bots(conn, msg)):
        from . import task_engine

        task_engine.person_spoke(conn, task_id, actor)  # the owner bot's run on it is the first of a new count
    if public:
        conn.execute('UPDATE messages SET public=1 WHERE id=?', (msg['id'],))
        # Reloaded for its public flag, it keeps the post's warnings (an @mention that reached nobody).
        msg = {**H.message(conn, msg['id']), **({"warnings": msg["warnings"]} if msg.get("warnings") else {})}
    return msg


# The mark on a task's first message: the request it was made with (task_create, the description migration).
REQUEST_REF = "request"


def first_message(conn: Any, actor: Any, task_id: Any, conversation_id: Any, text: Any, title: Any = ""):
    """A new task's request: its first chat message, from `actor`, who wrote it. A quiet post (Defer never): the task
    is assigned through its stage, which wakes and tells whoever has it, so the message reaches the owner bot in that
    run and notifies nobody besides. None when there is nothing to say (empty, or only the title again)."""
    H = _H()
    text = str(text or "").strip()
    if not text or text == str(title or "").strip():
        return None
    from . import threads

    refs = {"task": task_id, "comment": True, H.REQUEST_REF: True, **H.comment_way_refs("defer", "never")}
    return cast(Any, threads).post(conn, actor, conversation_id, text, refs=refs)


def task_request(conn: Any, task_id: Any):
    """A task's request, its first message (`first_message`): {id, from, text, at}, or None when it was made with
    none. Its chat may say more since; this is what was asked."""
    H = _H()
    found = conn.execute(
        "SELECT id, sender_id, body, created_at FROM messages WHERE json_extract(refs, '$.task')=? "
        f"AND json_extract(refs, '$.{H.REQUEST_REF}')=1 AND deleted_at IS NULL ORDER BY created_at, rowid LIMIT 1",
        (task_id,),
    ).fetchone()
    if not found:
        return None
    return {"id": found[0], "from": found[1], "text": str(found[2] or ""), "at": found[3]}


def task_request_text(conn: Any, task_id: Any):
    """The words of a task's request, "" when it has none (`task_request`)."""
    H = _H()
    found = H.task_request(conn, task_id)
    return found["text"] if found else ""


def task_words(conn: Any, task_id: Any):
    """Everything a task was asked with: its request and the instructions Tico gave its bot (task_wakes.instructions),
    "" when neither. What reading its description used to give."""
    H = _H()
    from . import task_wakes

    return "\n\n".join(
        filter(None, (H.task_request_text(conn, task_id), cast(Any, task_wakes).instructions(conn, task_id)))
    )


# A task whose request or Tico's instructions say `?` (instr): what reading its body for a mark used to do. The
# messages are found by their task (messages_refs_task). `+tasks.id` drops the column's TEXT affinity, without which
# SQLite cannot search that expression index from a correlated subquery and scans every message instead.
TASK_SAYS_SQL = (
    "EXISTS (SELECT 1 FROM messages m WHERE json_extract(m.refs, '$.task')=+tasks.id AND m.deleted_at IS NULL "
    f"AND (json_extract(m.refs, '$.{REQUEST_REF}')=1 OR (m.sender_id='keeper' "
    "AND json_extract(m.refs, '$.instructions') IN (1, 'all'))) AND instr(m.body, ?)>0)"
)


def comment_way_refs(way: Any, defer_for: Any = None) -> dict[str, Any]:
    """The marks a comment's way leaves on it (threads.WAY_KEYS, as the thread routes write them): Steer leaves
    none."""
    if way == "queue":
        return {"send_way": "queue", "delivery": "queue"}
    if way == "defer":
        return {"send_way": "defer", "quiet": True, **({"send_defer_for": defer_for} if defer_for else {})}
    return {}


def delegate_woken(conn: Any, task_id: Any, person: Any, msg: Any):
    """task_delegations: each bot a person's message on the task woke (its own run, or a steer or queue delivery
    pending for it) acts on the task with party rights for 24 hours."""
    H = _H()
    for recipient, mid in H._woken_bots(conn, msg):
        H.delegate(conn, task_id, recipient, person, mid)


def delegate(conn: Any, task_id: Any, bot: Any, person: Any, message_id: Any):
    """`bot` acts on the task with party rights for 24 hours, lent by `person`'s message that woke it."""
    H = _H()
    conn.execute(
        "INSERT OR IGNORE INTO task_delegations(task_id,delegate,requested_by,message_id,expires_at) VALUES(?,?,?,?,?)",
        (task_id, bot, person, message_id, H.shift(H.now(), hours=24)),
    )


def _woken_bots(conn: Any, msg: Any) -> list[Any]:
    """The bots a message wakes, each with the message that starts its run: the bot it is written to, unless it is
    quiet, and each bot a steer or queue delivery is pending for."""
    H = _H()
    woken: list[Any] = []
    refs: dict[str, Any] = H._json(msg.get("refs"), {}) or {}
    if H.is_bot(msg.get("recipient_id")) and not refs.get("quiet"):
        woken.append((msg["recipient_id"], msg["id"]))
    return woken + [
        (r["recipient"], r["carrier_id"])
        for r in H._rows(
            conn.execute(
                "SELECT recipient, carrier_id FROM message_deliveries WHERE message_id=? AND recipient LIKE 'bot:%' "
                "AND carrier_id IS NOT NULL AND mode IN ('steer','queue') AND state='pending'",
                (msg["id"],),
            )
        )
    ]


def jobs_mark(conn: Any):
    """Where the jobs table stands, to tell later which bot jobs a write queued (comment_delivery)."""
    return conn.execute("SELECT coalesce(max(rowid),0) FROM jobs").fetchone()[0]


def comment_delivery(conn: Any, msg: Any, *, since: Any = 0):
    """What a comment write did, for its response: `woke` is true only when the write queued a bot job (the bot will
    take a turn on it), counting the comment's own job, its carriers' and any the write caused elsewhere; `since` is jobs_mark from before the write.
    `delivered` is true when it reached a person, who sees it in their own lists."""
    H = _H()
    queued = conn.execute("SELECT 1 FROM jobs WHERE rowid>? OR message_id=?", (since, msg["id"])).fetchone() is not None
    delivered = (
        H.is_human(msg.get("recipient_id"))
        or conn.execute(
            "SELECT 1 FROM message_deliveries WHERE message_id=? AND recipient LIKE 'human:%' LIMIT 1", (msg["id"],)
        ).fetchone()
        is not None
    )
    return {"woke": queued, "delivered": delivered}


def task_comments(
    conn: Any,
    task_id: Any,
    *,
    actor: Any = None,
    session: Any = None,
    comments: Any = False,
    limit: Any = None,
    room: Any = None,
) -> list[Any]:
    """Every comment and ask on this task, oldest first, with who wrote it. A deleted comment is not
    listed; an edited one carries `edited_at`. `session` (an agent) keeps only that agent's session and `comments`
    only the comments (threads.session_sql); neither, everything, which is what a writer reads its own write back
    from. `limit`: only the newest that many that pass every check, newest first. `room`: every stored row of the task's
    room with its rowid, for a caller that has read them in this snapshot (privacy.page takes the same). They are read
    again when they are not the whole answer: a room that moved, a view or a limit."""
    H = _H()
    from . import task_privacy as privacy

    row = H.task_untagged(conn, task_id)
    if not row or not row.get("conversation_id"):
        return []
    # A person's old chat with the bot moved into its Home, comments and all: read from where it was written and from
    # the Home it is in now (backend/bot_home_merge.py history_ids).
    from . import bot_home_merge

    cids = cast(Any, bot_home_merge).history_ids(conn, row["conversation_id"])
    conv = H.conversation(conn, cids[-1])
    out, clauses, args = cast("list[Any]", []), cast("list[Any]", []), cast("list[Any]", [])
    # In a bot's room, only the messages that name the task (backend/message_links.py), not the whole room.
    from .message_links import named  # pyright: ignore[reportUnknownVariableType]

    for cid in cids:
        ids = cast(Any, named)(conn, task_id, cid)
        if ids is None:
            clauses.append("conversation_id=?")
            args.append(cid)
        else:
            clauses.append("(+conversation_id=? AND id IN (SELECT value FROM json_each(?)))")
            args += [cid, H._dump(sorted(ids))]
    sql = "(" + " OR ".join(clauses) + ")"
    if session or comments:
        from .threads import session_sql  # pyright: ignore[reportUnknownVariableType]

        view_sql, view_args = cast(Any, session_sql)(cids, session, comments)
        sql, args = sql + view_sql, [*args, *view_args]
    if actor is not None:
        # The rows below are read in the snapshot their checks use, so each check takes the row as stored.
        cast(Any, privacy).snapshot(conn)
    query = "SELECT * FROM messages WHERE " + sql + " AND deleted_at IS NULL ORDER BY created_at"
    # With a limit, newest first in bounded chunks, so a long task is not read and primed whole for a few rows.
    chunk = max(limit * 8, 16) if limit else 0
    whole = room is not None and not (session or comments or limit) and clauses == ["conversation_id=?"]
    offset = 0
    while True:
        if limit:
            rows = H._rows(conn.execute(query + " DESC, rowid DESC LIMIT ? OFFSET ?", [*args, chunk, offset]))
            offset += chunk
        elif whole:
            # The order the query gives: by time, a tie by rowid, a row with no time first.
            kept = [m for m in room if m["deleted_at"] is None]
            kept.sort(key=lambda m: (m["created_at"] or "", m["rowid"]))
            rows = [{key: value for key, value in m.items() if key != "rowid"} for m in kept]  # its own: changed below
        else:
            rows = H._rows(conn.execute(query, args))
        for m in rows:
            m["refs"] = H._json(m.get("refs"), {}) or {}
        if actor is not None:
            cast(Any, privacy).prime_messages(conn, rows)
        for m in rows:
            if limit and len(out) >= limit:
                break
            if H.shows_on_task(m, conv, task_id):
                if actor is not None and not cast(Any, privacy).message_readable(conn, actor, m, current=True):
                    continue
                if m["kind"] == "ask" and m["refs"].get("questions"):
                    m["ask"] = {**{k: m["refs"].get(k) for k in ("questions", "who")}, "by": m["sender_id"]}
                    m["answers"] = H.review_answers(conn, m["id"], actor=actor)
                if m["refs"].get("answer"):
                    m["answer"] = m["refs"]["answer"]
                m.pop("wake_key", None)  # the engine's (message_view)
                out.append(m)
        if not limit or len(out) >= limit or len(rows) < chunk:
            break
    from . import approval_asks

    approvals = approval_asks.views(conn, [m["id"] for m in out], actor)  # the line under a reply to a Human approval
    for m in out:
        if m["id"] in approvals:
            m["approval"] = approvals[m["id"]]
    return out


REVIEW_ANSWERS_SQL = (
    "SELECT * FROM messages WHERE deleted_at IS NULL AND ((kind='answer' AND in_reply_to=?) "
    "OR id=(SELECT answered_by_id FROM messages WHERE id=?)) ORDER BY created_at,rowid"
)


def prime_review_answers(conn: Any, messages: Any) -> list[Any]:
    """Read question replies together as stored rows; each reader still filters their provenance in review_answers."""
    H = _H()
    from .read_cache import cache, prime_rows, rows  # pyright: ignore[reportUnknownVariableType]

    values = cache(conn)
    if values is None:
        return []
    asks: dict[Any, Any] = {}
    for msg in messages:
        refs = H._json(msg["refs"], {}) or cast("dict[str, Any]", {})
        if msg["kind"] == "ask" and isinstance(refs, dict) and cast("dict[str, Any]", refs).get("questions"):
            asks[msg["id"]] = msg
    wanted = {mid: m for mid, m in asks.items() if (H.REVIEW_ANSWERS_SQL, (mid, mid)) not in values}
    for part in H.chunks(sorted(wanted)):
        marks = ",".join("?" * len(part))
        answered: dict[Any, set[Any]] = {}
        for mid in part:
            if wanted[mid]["answered_by_id"]:
                answered.setdefault(wanted[mid]["answered_by_id"], set()).add(mid)
        found: dict[Any, list[Any]] = {mid: [] for mid in part}
        answers = conn.execute(
            f"SELECT * FROM messages WHERE deleted_at IS NULL AND ((kind='answer' AND in_reply_to IN ({marks})) "
            "OR id IN (SELECT value FROM json_each(?))) ORDER BY created_at,rowid",
            (*part, H._dump(list(answered))),
        )
        for row in answers:
            linked = set(answered.get(row["id"], ()))
            if row["kind"] == "answer" and row["in_reply_to"] in found:
                linked.add(row["in_reply_to"])
            for mid in linked:
                found[mid].append(row)
        cast(Any, prime_rows)(conn, H.REVIEW_ANSWERS_SQL, {(mid, mid): replies for mid, replies in found.items()})
    return [row for mid in asks for row in cast(Any, rows)(conn, H.REVIEW_ANSWERS_SQL, (mid, mid))]


def review_answers(conn: Any, message_id: Any, *, actor: Any = None):
    H = _H()
    from . import task_privacy as privacy
    from .read_cache import rows  # pyright: ignore[reportUnknownVariableType]

    out: list[Any] = []
    for row in cast(Any, rows)(conn, H.REVIEW_ANSWERS_SQL, (message_id, message_id)):
        if actor is not None and not cast(Any, privacy).message_readable(conn, actor, row, current=True):
            continue
        refs: dict[str, Any] = H._json(row["refs"], {}) or {}
        out.append(refs.get("answer") or {"by": row["sender_id"], "text": row["body"], "at": row["created_at"]})
    return out


def comment_on(conn: Any, task_row: Any, message_id: Any):
    """The message `message_id` when it is on this task's thread the way `task_comments` finds it
    (deleted or not, any kind), else None."""
    H = _H()
    from . import bot_home_merge

    msg = H.message(conn, message_id, include_deleted=True)
    if not msg or not task_row or not task_row.get("conversation_id"):
        return None
    # The task's history: its room, and the Homes a person's old chat moved into (bot_home_merge.history_ids).
    if msg["conversation_id"] not in cast(Any, bot_home_merge).history_ids(conn, task_row["conversation_id"]):
        return None
    return msg if H.message_task_id(msg, H.conversation(conn, msg["conversation_id"])) == task_row["id"] else None


def is_comment(msg: Any):
    """Written by `task_comment`: a say tagged `comment`. Not a question, an answer, a notice,
    a bot's reply to its run or a chat message that only mentions the task."""
    refs: dict[str, Any] = msg.get("refs") or {}
    # `moved_home`: the mark a comment in a room that moved into a Home carries (bot_home_merge._mark_moved); the
    # rest are the marks its way and a bot-to-bot hold leave (threads.PRIMARY_MARKS).
    return (
        msg.get("kind") == "say"
        and bool(refs.get("comment"))
        and not (
            set(refs)
            - {
                "task",
                "comment",
                "quiet",
                "via",
                "rule",
                "wake_immediate",
                "delivery",
                "moved_home",
                "send_way",
                "send_defer_for",
                "send_people",
                "can_wait",
                "held_by",
                "no_mentions",  # an agent's done note (task_calls.done_note)
                "by_run",  # a comment a run posted with a tool call (_write_message)
                "turn_post",
            }
        )
    )


def _withdraw_queued_comment_copies(conn: Any, message_id: Any, *, redact: Any = True):
    """Stop stale copies. Redaction also clears the local text of an earlier delivery."""
    H = _H()
    if H._has_table(conn, "outbound_actions"):
        from . import outbound_slack

        cast(Any, outbound_slack).withdraw(conn, message_id, redact=redact)


def _refresh_comment_replies(conn: Any, msg: Any):
    """A retry keeps its original effect, but never replays withdrawn comment words."""
    H = _H()
    conn.execute(
        "UPDATE events SET detail=json_remove(detail,'$.old') "
        "WHERE target=? AND action IN ('message.edited','message.deleted')",
        (msg["id"],),
    )
    if not H._has_table(conn, "idempotency"):
        return

    def refresh(value: Any) -> Any:
        if isinstance(value, dict):
            if cast("dict[str, Any]", value).get("id") == msg["id"] and ("sender_id" in value or "from_actor" in value):
                return {
                    **cast("dict[str, Any]", value),
                    **msg,
                }  # what the route added beside the message (thread_id, warnings) stays
            return {k: refresh(v) for k, v in cast("dict[str, Any]", value).items()}
        if isinstance(value, list):
            return [
                refresh(v)
                for v in cast("list[Any]", value)
                if not (
                    msg.get("deleted_at")
                    and isinstance(v, dict)
                    and cast("dict[str, Any]", v).get("id") == msg["id"]
                    and ("sender_id" in v or "from_actor" in v)
                )
            ]
        return value

    # By index (backend/idempotency_messages.py): reading every stored answer here held the write lock for 35 s.
    for row in H.idempotency_messages.quoting(conn, msg["id"]):
        conn.execute(
            "UPDATE idempotency SET response=? WHERE rowid=?",
            (H._dump(refresh(H._json(row["response"], {}))), row["rowid"]),
        )


def _own_comment(conn: Any, actor: Any, task_id: Any, message_id: Any):
    """The live comment `message_id` on this task, when `actor` wrote it; refused otherwise."""
    H = _H()
    H._writer(conn, actor, task_id=task_id)
    row = H.task_untagged(conn, task_id)
    # Looked up among hubdb's names, as it was before the move: this module's own globals do not hold it.
    readable: Any = cast("dict[str, Any]", vars(H)).get("task_private_readable")
    if row and row.get("private") and (not readable or not readable(conn, actor, row)):
        H.refuse(conn, actor, "identity", "This task is not available to you")
    msg = H.comment_on(conn, row, message_id)
    if not msg or msg.get("deleted_at"):
        H.refuse(conn, actor, "not-found", f"no comment {message_id} on task {task_id}")
    if not H.is_comment(msg):
        H.refuse(
            conn,
            actor,
            "kind",
            "only a comment is edited or deleted, not a question, an answer, a notice or a chat message",
        )
    if msg["sender_id"] != actor:
        H.refuse(
            conn, actor, "identity", f"{H.actor_name(conn, msg['sender_id'])} wrote this comment; only they change it"
        )
    H._message_writer(conn, actor, msg, H.conversation(conn, msg["conversation_id"]))
    return msg


@_private_task_write
def task_comment_edit(conn: Any, actor: Any, task_id: Any, message_id: Any, text: Any, approval_id: Any = None):
    """The author changes a comment's text. The new text gets the checks a new comment's text gets
    (`task_comment`, `say`); rule 7's lint is for unsolicited items, and a comment is tagged with its
    task, so it never applies. Nothing is sent and nobody wakes: whoever reads the task next reads the
    new text."""
    H = _H()
    msg = H._own_comment(conn, actor, task_id, message_id)
    text = str(text or "").strip()
    if not text:
        H.refuse(conn, actor, "lint", "write the comment")
    if msg.get('public') and text != msg['body']:
        from .task_publication import check_public_comment  # pyright: ignore[reportUnknownVariableType]

        check_public_comment(conn, actor, H.task_untagged(conn, task_id), text, approval_id)
    H.path_mentioned(conn, actor, "task note edit", text, task_id)
    if actor == "bot:librarian":
        text = H.librarian_text(text)
    if text == msg["body"]:
        return msg  # the same words are no edit: no mark, no history line
    if not msg.get("delivered_at") and len(text.encode("utf-8")) > len(msg["body"].encode("utf-8")):
        H._held_queue_admit(conn, actor, msg["recipient_id"], text, msg["refs"], replacing=message_id)
    ts = H.now()
    conn.execute("UPDATE messages SET body=?, edited_at=? WHERE id=?", (text, ts, message_id))
    H._task_event(conn, task_id, actor, "comment", message_id, message_id)
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=? AND status='open'", (ts, task_id))
    H.event(conn, actor, "message.edited", message_id, {"task": task_id})
    edited = H.message(conn, message_id)
    H._withdraw_queued_comment_copies(conn, message_id, redact=False)
    H._refresh_comment_replies(conn, edited)
    return edited


def expire_delegations(conn: Any, message_id: Any, ts: Any):
    """A message taken back: the task delegations it lent end now (`delegate_woken`), its own and those of the bots it
    woke beyond the first, each through a carrier (threads.deliver), keyed by the carrier's id. A carrier is found by
    the message it carries (`refs.carries`), not by today's deliveries: an edit that drops and adds a mention again
    replaces the delivery and its carrier, while the grant stays on the first. Both deletes call it: a task comment's
    (`task_comment_delete`) and a thread message's (threads._revise), which is how the chat deletes a comment. Returns
    the message ids that may have started runs: it and its carriers."""
    woke = [message_id] + [
        r[0]
        for r in conn.execute(
            "SELECT carrier_id FROM message_deliveries WHERE message_id=? AND carrier_id IS NOT NULL", (message_id,)
        )
    ]
    # Through messages_refs_carries: no scan of the delegations or of the room's messages.
    carried = [
        r[0] for r in conn.execute("SELECT id FROM messages WHERE json_extract(refs,'$.carries')=?", (message_id,))
    ]
    woke += [m for m in carried if m not in woke]
    marks = ",".join("?" * len(woke))
    conn.execute(
        f"UPDATE task_delegations SET expires_at=? WHERE message_id IN ({marks}) AND expires_at>?", (ts, *woke, ts)
    )
    return woke


@_private_task_write
def task_comment_delete(conn: Any, actor: Any, task_id: Any, message_id: Any):
    """The author takes a comment back. Only its metadata stays for the audit trail, excluded from future comment reads: a run it queued and nobody started is canceled, the questions it answered
    are open again, and the bot it woke loses the delegation that came with it (`task_delegations`)."""
    H = _H()
    H._own_comment(conn, actor, task_id, message_id)
    ts = H.now()
    conn.execute(
        "UPDATE messages SET body='',refs=?,deleted_at=? WHERE id=?",
        (H._dump({"task": task_id, "comment": True}), ts, message_id),
    )
    reopened = [r["id"] for r in H._rows(conn.execute("SELECT id FROM messages WHERE answered_by_id=?", (message_id,)))]
    conn.execute("UPDATE messages SET answered_by_id=NULL WHERE answered_by_id=?", (message_id,))
    woke = H.expire_delegations(conn, message_id, ts)
    marks = ",".join("?" * len(woke))
    canceled = (
        H._has_table(conn, "jobs")
        and conn.execute(
            f"UPDATE jobs SET state='canceled' WHERE message_id IN ({marks}) AND state='queued'", tuple(woke)
        ).rowcount
        > 0
    )
    H._task_event(conn, task_id, actor, "comment", message_id, None)
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=? AND status='open'", (ts, task_id))
    row = H.task_untagged(conn, task_id)
    H.recount(conn, [row["owner_id"], row["requester_id"]])
    H.event(
        conn, actor, "message.deleted", message_id, {"task": task_id, "reopened": reopened, "canceled_run": canceled}
    )
    deleted = H.message(conn, message_id, include_deleted=True)
    H._withdraw_queued_comment_copies(conn, message_id)
    H._refresh_comment_replies(conn, deleted)
    return deleted


PR_IN_TEXT = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)", re.IGNORECASE)


def review_finding_route(conn: Any, actor: Any, task_id: Any, target: Any):
    """A bot never gives a person a General task about a pull request that an open pipeline task owns: a finding on a
    task's own pull request goes back to whoever builds that task (its feature owner, or a Builder on Engineering of the
    pair Product replaced) through its review (docs/dev/pipelines-v3.md, "Product"),
    and what only a person decides there (the spec, the OK) is asked on that task. The pull request is one the task
    links, or one its title or request (its first message) names by URL. Refused as `review_route`, naming the task it belongs on;
    its title and stage only to a bot that can read it (task_private_readable), and never in the refusal kept on record."""
    H = _H()
    if not H.is_bot(actor) or not H.is_human(target):
        return
    row = H.task_untagged(conn, task_id)
    if not row or row.get("pipeline_id") != H.GENERAL_PIPELINE:
        return
    prs = {
        (str(repo).lower(), int(number))
        for repo, number in conn.execute(
            "SELECT repo, number FROM task_links WHERE task_id=? AND kind='pr' AND repo IS NOT NULL "
            "AND number IS NOT NULL",
            (task_id,),
        )
    }
    words = f"{row.get('title') or ''}\n{H.task_request_text(conn, task_id)}"
    prs |= {(f"{owner}/{name}".lower(), int(number)) for owner, name, number in H.PR_IN_TEXT.findall(words)}
    for repo, number in sorted(prs):
        own = conn.execute(
            "SELECT t.id, t.title, s.name FROM task_links l JOIN tasks t ON t.id=l.task_id "
            "JOIN stages s ON s.id=t.stage_id "
            "WHERE l.kind='pr' AND lower(l.repo)=? AND l.number=? AND t.id<>? AND t.status='open' "
            "AND t.pipeline_id IS NOT NULL AND t.pipeline_id<>? ORDER BY t.created_at LIMIT 1",
            (repo, number, task_id, H.GENERAL_PIPELINE),
        ).fetchone()
        if own:
            owner_row = H.task_untagged(conn, own[0])
            said = (
                f"{repo}#{number} is the pull request of {{}}. A finding on it goes back to whoever builds that task "
                "through its review (blocking on the Review page, or `no` on the reviewers' answer in QA), never to a "
                "person: put it there and close this task with a link. Only what the pipeline gives a person (the spec, "
                "the OK) is theirs, asked on that task."
            )
            # A private task's title and stage are its readers' only: a caller who can't read it hears neither, and the
            # refusal kept on record (copied into Agent Ops review tasks) never holds them.
            hidden = said.format("a pipeline task you can't read")
            if not H.task_private_readable(conn, actor, owner_row):
                H.refuse(conn, actor, "review_route", hidden)
            H.refuse(
                conn,
                actor,
                "review_route",
                said.format(f"the task “{own[1]}”, now in {own[2]}"),
                stored={"detail": hidden, "extra": {}} if H.task_private(conn, owner_row) else None,
            )


def task_human(conn: Any, actor: Any, value: Any):
    """The person the old `human` field on a task's create or update names, as stored: `value` (`human:ana`, `ana`) as
    a person's actor. Until the upgrade floor passes the release that retired a task's Human, `human` sets the task's
    `human` role and nothing else (`human_roles`). Refused for a bot, a group, nobody known, or a person who left or
    cannot sign in."""
    H = _H()
    from . import task_requirements

    found = H.resolve_actor(conn, value)
    if not found or not H.is_human(found):
        H.refuse(conn, actor, "kind", f"The human role is a person, not {value}")
    if not task_requirements.active_person(conn, found):
        H.refuse(conn, actor, "kind", f"{H.actor_name(conn, found)} can't sign in, so can't be in the human role")
    return found


def human_roles(conn: Any, actor: Any, value: Any, roles: Any) -> Any:
    """`roles` ({role: [actors]}, each role name as task_roles stores it) with the old `human` field folded in:
    {"human": [person]}, or [] for "" (takes the role off); `roles` as it is when `human` was not sent (None). The role
    is a label, written as task_roles writes every role, so naming someone who cannot read a private task is refused
    there. Sent both ways (`roles.Human` is `roles.human`), they must name the same people, else the write is
    refused."""
    H = _H()
    if value is None:
        return roles
    wanted = [H.task_human(conn, actor, value)] if value else []
    try:
        named: dict[str, Any] = H.TRo.clean(roles) or {}
    except ValueError as exc:
        H.refuse(conn, actor, "kind", str(exc))
    if "human" in named and [H.resolve_actor(conn, who) or who for who in named["human"]] != wanted:  # pyright: ignore[reportPossiblyUnboundVariable, reportUnknownVariableType]
        H.refuse(conn, actor, "kind", "human and roles.human name different people: send one of them")
    return {**named, "human": wanted}  # pyright: ignore[reportPossiblyUnboundVariable]


def task_create(
    conn: Any,
    actor: Any,
    title: Any,
    body: Any,
    owner: Any,
    due: Any = None,
    parent_id: Any = None,
    *,
    deduplicate: Any = True,
    allow_planned: Any = False,
    conversation_id: Any = None,
    lane: Any = None,
    labels: Any = None,
    top: Any = False,
    lint: Any = True,
    goal_id: Any = None,
    pipeline: Any = None,
    stage: Any = None,
    link: Any = "sub_task",
    number: Any = None,
    mover: Any = None,
    private: Any = None,
    requester_actor: Any = None,
    requester_said: Any = False,
    own_room: Any = True,
    visibility: Any = None,
    public_title: Any = None,
    public_summary: Any = None,
    wake_refs: Any = None,
    reconcile_related: Any = True,
    trigger: Any = None,
    trigger_source: Any = None,
    routine: Any = False,
    routine_for: Any = None,
    housekeeping: Any = False,
    same: Any = None,
    occurrence: Any = None,
    occurrence_step: Any = None,
    rule_due_id: Any = None,
    public_warning: Any = "",
    follow: Any = False,
    readers: Any = (),
    readers_check: Any = None,
    unassigned: Any = False,
    asks: Any = None,
    instructions: Any = None,
    entity_id: Any = "",
    acceptance: Any = "[]",
) -> Any:
    """Rule 5. Anyone may open a task for any active owner; a human owner's General task is linted (rule 7), and so is
    a bot's own task that asks a person (`asks`: the person its question is for, backend/person_asks.py).

    The task is made and put into the first stage of its pipeline in one step (`task_engine.enter`): `pipeline` is a
    pipeline's id, General when none is given. `owner` is who the task is given to (its assignee); the stage says who
    owns it there, which in General is the assignee. A bot that owns it is woken. `parent_id` files it under the task
    that asked for it, as a sub-task or (`link`) a handoff. Nothing is left behind when the engine refuses.

    `public_warning` is an org rule's Warn line (backend/org_rule_check.py): when the task is stored public, its
    public summary carries the line, past the summary's cap the bot's own text met.
    `conversation_id` attaches a person's task to an existing chat room. A room is not claimed as this task's private
    thread: many tasks share one room, and messages carry `refs.task`. A bot's task gets its own room whatever is
    passed; the chat room named gets a quiet "Started task" line.
    `lane` is company or product (default by the owner's team); the task joins the bottom of the owner's queue unless
    `top`.
    `number` keeps an imported task's number: a mover's (`mover`), and free.
    `routine` is an automation's own run: a Monitor or Reviewer takes it as its own work.
    `housekeeping` is upkeep the server files for a bot (an Improve review, backend/improve.py; an automation's own turn,
    automation_actions.start_turn): Tico is its requester, while `actor` still files it, routes it and keeps reading it
    (a reader when it is private), and it is stored as routine (`tasks.routine`), so lists can keep it quiet. A person's
    own message routine's turn keeps that person as its requester. A task for a person is never housekeeping. Only
    server code passes it: no request body reaches it.
    `unassigned` enters it with no assignee: `owner` is still its requester and reach, but a stage owned by the task's
    assignee has nobody, and its pipeline's manager is woken to pick one (a handoff, backend/stage_effects.py).
    `occurrence` is the marker of a due-date routine's occurrence, "<automation_id>:<due_on>": each day's task is its
    own, so an open one with the same title (an overdue day's) does not count as a duplicate of it, and it is stored
    on the task (`tasks.occurrence`) for the sweeps and the app. With `occurrence_step` too, the task is one per
    occurrence per producing step: a retry of a run whose step already opened it gets that task back
    (`_reuse_occurrence`), never a second one.
    `wake_refs`, `trigger` and `trigger_source` go on the owner bot's wake: what the run it starts is for.
    `reconcile_related` lets a task whose result is shared with another audience keep unrelated work out of that wake.
    `follow` is accepted and ignored: nobody follows a task (backend/task_followers.py).
    `readers` are who else sees a private task (`set_task_readers`, `readers_check(task_id, added)` its check), set
    before it enters its first stage: the engine lets a private task in only where whoever has it there reads it.

    A task is a title and a chat: it has no description. `body` is its first message, the request, posted in its chat
    as its author's (`first_message`), and none when it is empty or only repeats the title. `instructions` are a
    routine's or a setup's working instructions for the bot that owns it: they reach that bot through its run (the
    wake it starts from, task_engine.enter), never the chat. What Tico itself files for a bot is the same:
    Tico tells a bot things in its run, so its words are the bot's instructions, not a chat message.
    """
    from . import rooms

    H = _H()
    H._writer(conn, actor)
    # Public text is only ever what someone wrote as public text; the internal title and body never stand in.
    public_title = str(public_title or "").strip()
    public_summary = str(public_summary or "").strip()
    if len(public_title) > 300 or len(public_summary) > 8000:
        H.refuse(conn, actor, 'lint', 'Public title is at most 300 characters and public summary at most 8000')
    from .shared_bots import route  # pyright: ignore[reportUnknownVariableType]

    owner = cast(Any, route)(conn, actor, owner)
    H._learner(conn, actor)
    target = H._reach(conn, actor, owner, allow_planned=allow_planned)
    H._agent_ops_only(conn, actor, target)
    from . import profiles

    labels = cast(Any, profiles).review_labels(title, parent_id, H._labels(labels))
    H._takes_tasks(conn, actor, target, title, parent_id, routine, labels=labels)
    H._learning(conn, actor, target)
    if occurrence and occurrence_step:
        again = H._one(
            conn, "SELECT id FROM tasks WHERE occurrence=? AND occurrence_step=? LIMIT 1", (occurrence, occurrence_step)
        )
        if again:
            return H._reuse_occurrence(conn, actor, target, again["id"], title, wake_refs, trigger, trigger_source)
    parent = H._task_parent(conn, actor, None, parent_id) if parent_id else None
    from . import private_pipelines, task_engine

    # Whoever files a subtask asked for it: it shows them as asking and their notices reach them.
    requester = actor
    pipeline_id = str(pipeline or H.GENERAL_PIPELINE)
    pipe = task_engine.pipeline(conn, pipeline_id)
    in_private_pipeline = private_pipelines.is_private(pipe)
    # One rule (new_task_private): a private pipeline (its readers are written before it enters) or a stage-held
    # parent, else the filer's choice, else a sensitive default; never the parent's privacy.
    bot = actor if not H.is_human(actor) else bool(H.VIA.get())
    private = H.new_task_private(conn, actor, target, private, bot=bot, parent=parent, pipeline=pipe)
    sealed = H.stage_read_held(conn, actor, parent) if parent else None
    if sealed:
        # A bot that reads the parent only while it holds its stage shares it with nobody: what it files from it is
        # private, with the parent's readers, and owned by itself or by someone who already reads the parent.
        shared = H.task_readers(parent)
        if any((H.resolve_actor(conn, r) or r) not in shared for r in readers or ()) or (
            target and target != actor and not H.task_private_readable(conn, target, parent)
        ):
            H.refuse_stage_reader(conn, actor, parent)
        readers = shared
    from .task_publication import BOTS_NEED_A_PUBLISH_OK

    # Bots (and Assistant/Agent Ops acting for a person) publish only through an approved publication.
    bot_review = (H.is_bot(actor) or H.VIA.get()) and BOTS_NEED_A_PUBLISH_OK
    if bot_review and (visibility == 'public' or public_title or public_summary):
        # Said rather than dropped, so the bot knows its public text was not saved.
        H.refuse(
            conn,
            actor,
            'approval',
            'A bot publishes only through an approved publication: create the task, then '
            'request one with POST /api/v2/tasks/{id}/publication-preview',
        )
    if visibility == 'public' and not public_title and not private:
        H.refuse(
            conn, actor, 'lint', 'Write a public title to publish this task; its internal title and body stay private'
        )
    keeps_house = bool(housekeeping) and H.is_bot(target)
    if keeps_house and requester_actor in (None, H.TICO_ACTOR):
        requester = H.TICO_ACTOR  # nobody asked for it: the server's own upkeep
    elif requester_actor is not None:
        # Tico may attribute server-filed work to a person; a bot may attribute only its own verified work, or
        # a person's own ask, checked against the message they sent (`requester_said`: app.filed_for).
        if (
            not H.is_human(requester_actor)
            or (actor != H.TICO_ACTOR and target != actor and not requester_said)
            or not H.human(conn, requester_actor)
        ):
            H.refuse(conn, actor, "identity", "Human requester attribution requires the bot's own verified work")
        requester = requester_actor
    # A person's message routine's turn (automation_actions.start_turn, `routine_for` that person) stays the Assistant's,
    # as it was, and so does a follow-up from a call in their own room that they are the requester of
    # (call_follow_ups.file_task); its runs are personal ones (rooms.personal_run). It is the person's own: they read it
    # as its requester, from here on (the duplicate check included), and the Assistant's runs only when for them.
    routine_turn = bool(
        private
        and (routine or requester == routine_for)
        and H.is_human(routine_for)
        and target == H.assistant_actor(conn)
    )
    if routine_turn:
        requester = routine_for
    # Whoever housekeeping is filed for read it as its requester before Tico was: they still read it, and can be asked
    # on it. Tico makes them a reader once it is filed (they cannot read it yet to add themselves).
    filer_reads = bool(keeps_house and private and requester == H.TICO_ACTOR and actor not in (target, H.TICO_ACTOR))
    title = str(title or "").strip()
    body = str(body or "")
    instructions = str(instructions or "").strip()
    if actor == H.TICO_ACTOR and H.is_bot(target) and body.strip():
        instructions = "\n\n".join(filter(None, (body.strip(), instructions)))
        body = ""
    H.path_mentioned(conn, actor, "new task", f"{title}\n{body}".strip())
    lane = H._lane_for(conn, lane, target, actor)
    if not pipe or pipe.get("retired_at") or not task_engine.main_work(task_engine.stages(conn, pipeline_id)):
        H.refuse(conn, actor, "task_no_such_stage", "No such pipeline")
    if parent and task_engine.depth(conn, parent["id"]) >= task_engine.MAX_DEPTH:
        H.refuse(conn, actor, "task_too_deep", f"Sub-tasks nest at most {task_engine.MAX_DEPTH} deep")
    general = pipeline_id == H.GENERAL_PIPELINE
    if not title:
        H.refuse(conn, actor, "lint", "give it a title that says what you are asking for")
    asked = target if H.is_human(target) else asks if H.is_human(asks) else None
    if H.is_bot(actor) and asked and lint and general:
        # The card leads with the ask. Check its size and contents before the org rule judges readability.
        refused = H.plain_ask_refusal(H.person_ask_of_body(body, title))
        if refused:
            H.refuse(conn, actor, "lint", refused)
    labels = H._labels(labels)
    if str(title).lstrip().lower().startswith("incident:") and "incident" not in labels:
        labels.insert(0, "incident")
    if labels and H.is_bot(actor) and not mover:
        H._create_labels(conn, actor, labels)  # people, movers and Tico as before
    # An automation's turn is the same work as another only when its wake names the same run, step and record: two
    # finds' items (or two runs) may share a title, and the title is never what makes a turn a duplicate.
    turn = H._turn_identity(wake_refs)
    scope = (
        "SELECT id,title FROM tasks WHERE requester_id=? AND owner_id=? "
        f"AND coalesce({H.TR.parent_sql()},'')=? "
        f"AND status IN ({','.join('?' * len(H.ACTIVE_STATUSES))})"
    )
    if turn:
        same_turn = " AND ".join(f"json_extract(m.refs,'$.{k}')=?" for k in H.AUTOMATION_TURN)
        twins = H._rows(
            conn.execute(
                scope
                + f" AND EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=tasks.conversation_id AND {same_turn})"
                " ORDER BY created_at,id",
                (requester, target, parent_id or "", *H.ACTIVE_STATUSES, *(turn[k] for k in H.AUTOMATION_TURN)),
            )
        )
        dup = twins[0] if twins else None
    elif not occurrence and (deduplicate if actor == H.TICO_ACTOR else same is not None):
        dup = H._same_title(
            conn,
            scope + " ORDER BY title<>?,created_at,id",
            (requester, target, parent_id or "", *H.ACTIVE_STATUSES, title),
            title,
            keep=same,
        )
    else:
        dup = None
    if dup:
        existing = H.task(conn, dup["id"])
        if H.task_private_readable(conn, H.running_as(conn, actor), existing):
            if not turn and dup["title"] == title:
                return {**existing, "reused": True}
            detail = (
                "An existing task already asks for this work"
                if H.VIA.get() and H.task_private(conn, existing)
                else f"{dup['id']} already asks {H.actor_name(conn, target)} for this"
            )
            H.refuse(conn, actor, "duplicate", detail + ": add to that task instead of opening another")
    if H.is_human(target):
        from . import run_asks

        run_asks.check(conn, actor, target)
    if number is not None:
        if not (actor == H.TICO_ACTOR or mover or mover is None and H.can_move(conn, actor)):
            H.refuse(
                conn,
                actor,
                "identity",
                f"a task's number is given by the Owner or an Admin, not by {H.actor_name(conn, actor)}",
            )
        number = H._number_free(conn, actor, number)
    if private:
        H.refuse_shared_assistant(
            conn,
            actor,
            *(() if routine_turn else (target, requester)),
            *((actor,) if filer_reads else ()),
            *(readers or ()),
        )
    from contextlib import ExitStack

    from . import task_calls

    # One step: if anything below is refused, the task's thread and its row go with it.
    told_readers: str | None = None
    with ExitStack() as undo:
        if conn.in_transaction:
            undo.enter_context(task_calls.savepoint(conn))
        ts = H.now()
        dedicated = False
        # A bot's task always gets its own room: its comments, notices and replies stay out of the chat
        # the bot's main session reads. The chat it was started from gets one "Started task" line.
        # `own_room=False` keeps the old way: a task filed into the chat it came from, as before task rooms.
        started_in = (
            H.conversation(conn, conversation_id) if conversation_id and H.is_bot(target) and own_room else None
        )
        if conversation_id and not private and (not H.is_bot(target) or not own_room):
            conv = H.conversation(conn, conversation_id)
            if not conv:
                H.refuse(conn, actor, "not-found", f"no conversation {conversation_id}")
        else:
            if conversation_id and not private and not started_in:
                H.refuse(conn, actor, "not-found", f"no conversation {conversation_id}")
            # The person of the chat it came from follows it into its room, where its replies reach them.
            watcher = (
                H._room_person(conn, started_in, {"requester_id": requester, "owner_id": target})
                if started_in and not private
                else None
            )
            conv = H.open_conversation(
                conn,
                actor,
                list(dict.fromkeys([actor, requester, target, *([watcher] if H.is_human(watcher) else [])])),
                kind="task",
                subject=title,
                scope="task",
                allow_planned=allow_planned,
                announce=False,
            )
            dedicated = True
        if goal_id is None and parent and link == "sub_task" and not H.task_private(conn, parent):
            # A sub-task serves its parent's goal unless it names one; a private parent's goal stays its own, and so
            # does a goal of a bot not everyone may Read: copied down, its id would reach the sub-task's readers.
            from . import goals as _goals

            inherited = _goals.goal(conn, parent["goal_id"]) if parent.get("goal_id") else None
            if inherited and not _goals.restricted_owner(conn, inherited["owner_id"]):
                goal_id = inherited["id"]
        # Only a company task created with public text is published. A visibility that is neither is refused below.
        published = visibility == "public" and bool(public_title) and not private
        if published and public_warning:
            public_summary = public_warning + ("\n\n" + public_summary if public_summary else "")
        row: dict[str, Any] = {
            "id": H.new_id(),
            "title": title,
            "body": "",
            "requester_id": requester,
            "owner_id": target,
            "status": "open",
            "due_at": due,
            "conversation_id": conv["id"],
            "created_at": ts,
            "updated_at": ts,
            "done_at": None,
            "closed_at": None,
            "closed_by_id": None,
            "note": "",
            "lane": lane,
            "rank": H._queue_end(conn, target, top),
            "goal_id": goal_id or None,
            "number": number,
            "private": int(private),
            "occurrence": occurrence or None,
            "occurrence_step": occurrence_step or None,
            "rule_due_id": (rule_due_id or None) if occurrence else None,
            "entity_id": entity_id or "",
            "routine": int(keeps_house),
            "origin_thread_id": rooms.assistant_origin(conn) or (parent or {}).get("origin_thread_id"),
            "visibility": "public" if published else "private",
            "public_title": public_title,
            "public_summary": public_summary,
            "acceptance": acceptance,
        }
        conn.execute(
            "INSERT INTO tasks (id, title, body, requester_id, owner_id, status, due_at, "
            "conversation_id, created_at, updated_at, done_at, closed_at, closed_by_id, note, lane, rank, "
            "goal_id, number, private, occurrence, occurrence_step, rule_due_id, entity_id, routine, "
            "origin_thread_id, visibility, public_title, public_summary, acceptance) VALUES "
            "(:id, :title, :body, :requester_id, :owner_id, :status, :due_at, "
            ":conversation_id, :created_at, :updated_at, :done_at, :closed_at, :closed_by_id, :note, "
            ":lane, :rank, :goal_id, :number, :private, :occurrence, :occurrence_step, :rule_due_id, :entity_id, "
            ":routine, :origin_thread_id, :visibility, :public_title, :public_summary, :acceptance)",
            row,
        )
        H._building(conn, row["id"])  # its first stage is part of task.created, not a change
        if parent:
            # Filed under its parent as it is made: _task_parent above checked the parent.
            H.TR._insert(conn, actor, row["id"], parent["id"], "parent", ts)
            H._task_event(conn, row["id"], actor, "parent_id", None, parent["id"], "")
            H._task_event(conn, parent["id"], actor, "subtask", None, row["id"], "")
        H._set_task_tags(conn, actor, row["id"], labels)
        if row["private"] and labels and "make-rule" in {str(k).strip().lower() for k in labels}:
            # A "Make this a rule" clerk task must be adoptable by the company owner (org_rules._adopter):
            # under Guard S4, Owner chain access is browser-only & read-only, so include the company owner as an
            # explicit direct reader at filing time (leaving other Admins out unless explicitly shared).
            from . import access

            owner_email = access.load_owner(conn, getattr(conn, "settings", None))["email"]
            if owner_email:
                found_owner = conn.execute(
                    "SELECT id FROM humans WHERE lower(email)=?", (owner_email.lower(),)
                ).fetchone()
                if found_owner:
                    owner_actor = H.human_actor(found_owner["id"])
                    cur = H.task_untagged(conn, row["id"])
                    if owner_actor and not H.task_private_readable(conn, owner_actor, cur):
                        H.task_reach(conn, H.TICO_ACTOR, cur, owner_actor)
        if filer_reads:
            H.task_reach(conn, H.TICO_ACTOR, row, actor)
        filing_readers: list[str] = []

        def apply_readers() -> None:
            H.set_task_readers(
                conn,
                actor,
                row["id"],
                add=readers,
                mover=mover,
                check=(lambda added: readers_check(row["id"], added)) if readers_check else None,  # pyright: ignore[reportUnknownLambdaType]
            )
            filing_readers[:] = H.task_readers(H.task_untagged(conn, row["id"]))

        if private and readers:
            apply_readers()
        if sealed:  # after its readers, the parent's, are copied: from here the filer shares it no more than them
            H._task_event(conn, row["id"], actor, H.STAGE_READ_FILED, None, actor, sealed)
        if in_private_pipeline:
            cast(Any, private_pipelines).admit(conn, row["id"], pipe)
        if dedicated:
            conn.execute("UPDATE conversations SET task_id=? WHERE id=?", (row["id"], conv["id"]))
        if number is not None:
            H._task_event(conn, row["id"], actor, "number", None, number, "")
        if (visibility or 'private') not in ('public', 'private'):
            H.refuse(conn, actor, 'kind', 'visibility is public or private')
        for field, value in (('public_title', public_title), ('public_summary', public_summary)):
            if value:  # written public text leaves a record, as a later publication's does
                H._task_event(conn, row['id'], actor, field, None, value, '')
        if goal_id:
            H._task_event(conn, row["id"], actor, "goal_id", None, goal_id, "")
        if entity_id:
            H._task_event(conn, row["id"], actor, "entity_id", None, entity_id, "")
        # Give a bot the rest of this relationship's active work with the new task. The runner puts current-message refs
        # in its prompt, so the bot can reuse or reconcile overlapping work without merging distinct deliverables.
        related = []
        if reconcile_related and H.is_bot(target):
            # Each direction stops at its first eight on tasks_open_pair_rank: an OR of the two reads and sorts every open
            # task between them. UNION, not UNION ALL: a bot that files for itself has one direction, named twice.
            pair = (
                "SELECT * FROM (SELECT id,title,status,owner_id,requester_id,rank,private,created_at FROM tasks "
                "WHERE owner_id=? AND requester_id=? AND status='open' AND id<>? "
                "ORDER BY (rank IS NULL),rank,created_at LIMIT 8)"
            )
            related = H._rows(
                conn.execute(
                    f"SELECT id,title,status,owner_id,requester_id,rank,private FROM ({pair} UNION {pair}) "
                    "ORDER BY (rank IS NULL),rank,created_at LIMIT 8",
                    (target, actor, row["id"], actor, target, row["id"]),
                )
            )
            # The wake lands in this task's conversation. A private task its readers can't read is left out: listed
            # there, it made the whole run private and its reply undeliverable. A public task's own room is read by
            # everyone who may read the task, so it lists no private task.
            audience = set(conv.get("participants") or []) | {conv.get("owner_id"), target} - {None}
            related = [
                item
                for item in related
                if all(H.task_private_readable(conn, reader, item) for reader in audience)
                and (private or not dedicated or not H.task_private(conn, item))
                # A turn of the shared Assistant reads its own task and no other private one (rooms.run_scope).
                and not (target == H.assistant_actor(conn) and H.task_private(conn, item))
            ]
        reconcile = (
            {
                "with_actor": actor,
                "active": [
                    {k: item.get(k) for k in ("id", "title", "status", "owner_id", "requester_id")} for item in related
                ],
                "guidance": "Check for overlap. Reuse shared work; keep distinct decisions and deliverables separate.",
            }
            if related
            else None
        )
        # A task a bot files for itself in one of its runs starts its own run only once that run has ended
        # (execution.job_refusal): the filing run may finish it first, and the claim then cancels the wake rather than
        # start a run that finds nothing left to do. A task filed with no owner (`unassigned`) goes to whoever its stage
        # picks, who starts at once: the filer only stands in as its requester.
        filed_in = H.RUN.get() if H.is_bot(target) and target == actor and not unassigned else ""
        wake: dict[str, Any] = {
            **({"reconcile": reconcile} if reconcile else {}),
            **({"filed_in": filed_in} if filed_in else {}),
            "news": "assignment",
            **(wake_refs or {}),
            **({"instructions": instructions} if instructions else {}),
        }
        # The request comes before anything the move into its first stage writes.
        H.first_message(conn, actor, row["id"], conv["id"], body, title)
        filing_readers[:] = H.task_readers(H.task_untagged(conn, row["id"])) if private else []
        # Into the first stage of its pipeline: the engine sets the stage and the owner, opens the visit and wakes a bot
        # that owns it, with `wake` on that wake.
        entered = task_engine.enter(
            conn,
            row["id"],
            pipeline_id,
            actor,
            assignee=None if unassigned else target,
            parent=parent["id"] if parent else None,
            link=link,
            wake=wake,
            trigger=trigger,
            source=trigger_source,
            start=stage,
            apply_readers=apply_readers if readers and not private else None,
        )
        H._next_number(conn, actor, row["id"], pipeline_id)
        # A private task's filer is told who else reads it as it moves (Product #449); never a refusal.
        from . import private_readers

        told_readers = private_readers.told(conn, row["id"], actor, filing_readers)
        H.event(conn, actor, "task.create", row["id"], {"owner": target, "title": title})
        H._building(conn, None)
        if dedicated:
            from . import threads

            cast(Any, threads)._emit_thread_created(conn, H.conversation(conn, conv["id"]), actor)
        H.hook(
            conn,
            "task.created",
            row["id"],
            # A company task under a private parent names no parent: its id is the private task's.
            lambda: H._task_facts(
                conn,
                row["id"],
                actor,
                parent_id=None if parent and not private and H.task_private(conn, parent) else parent_id,
            ),
            actor,
            revision=0,
        )
        if started_in:
            H._task_started(conn, H.task_untagged(conn, row["id"]), started_in)
        if dedicated:
            # Its own thread: the maker reads the wake their action wrote; a requester who did not make it sees it as new.
            from . import task_wakes, threads

            notice = H._one(
                conn, "SELECT id FROM messages WHERE wake_key=?", (task_wakes.key(row["id"], entered["visit"]["id"]),)
            )
            cast(Any, threads).task_opened(conn, conv, actor, requester, notice)
        made = H.task(conn, row["id"])
        if made is None:
            raise LookupError(f"task {row['id']} is not there after its insert")
        H.recount(conn, [target, actor, made.get("owner_id")])
    extra: dict[str, Any] = {
        **({"private_readers": told_readers} if told_readers else {}),
    }
    return {**made, **extra} if extra else made


_PUNCTUATION = re.compile(r"[^\w\s]+")


def title_key(title: Any):
    """What two task titles are compared by, for a duplicate: case-folded, punctuation read as a space, trimmed, inner
    spaces collapsed, so "Connect Google!" and "connect google" are one ask while "v1.2" and "v12" stay two. The
    create and rename refusals, the General Manager's duplicates and the stale review's twin all use it; the stored
    title stays as typed. In Python, since SQLite's lower() folds ASCII only."""
    return " ".join(_PUNCTUATION.sub(" ", str(title or "")).split()).casefold()


def _same_title(conn: Any, sql: Any, args: Any, title: Any, keep: Any = None):
    """The first row `sql` reads (id, title) whose title is `title` by title_key, or None. `keep(conn, task_id)`, when
    given, also has to say it is the same work: a file review asks the same words about other versions."""
    H = _H()
    key = H.title_key(title)
    return next(
        (
            r
            for r in H._rows(conn.execute(sql, args))
            if H.title_key(r["title"]) == key and (keep is None or keep(conn, r["id"]))
        ),
        None,
    )


AUTOMATION_TURN = ("automation_run", "automation_step", "automation_key")  # what names an automation's turn


def _reuse_occurrence(
    conn: Any, actor: Any, target: Any, task_id: Any, title: Any, wake_refs: Any, trigger: Any, trigger_source: Any
):
    """The task an occurrence's step opened before (a retry whose step had already committed): returned as it is. A
    bot turn wakes its bot again for the new run, since the turn is the run's; a task that is already finished takes
    no turn, so that step is refused and the run fails rather than wait for a turn that never comes."""
    H = _H()
    row = H.task(conn, task_id)
    if H._turn_identity(wake_refs):
        if row["status"] not in H.ACTIVE_STATUSES:
            H.refuse(conn, actor, "duplicate", f"that occurrence's task {task_id} is already finished")
        H._wake(
            conn,
            row,
            target,
            f"Again: {title}",
            wake_refs,
            trigger=trigger or "status_or_relation",
            source=trigger_source,
        )
    return row


def _turn_identity(wake_refs: Any):
    """The run, step and record an automation turn's wake names (backend/automation_actions.py `start_turn`), or None
    for any other task. Another action of the same automation (a create_task) names its run but not its step."""
    H = _H()
    refs: dict[str, Any] = wake_refs or {}
    if any(refs.get(k) in (None, "") for k in H.AUTOMATION_TURN):
        return None
    return {k: str(refs[k]) for k in H.AUTOMATION_TURN}


def _retitle(conn: Any, actor: Any, row: Any, title: Any, owner: Any) -> None:
    """A new title gets the checks a new task's title would, against the task as the update
    leaves it: never empty, and no active task between the same requester and owner, under the same
    parent, already called that (task_create's duplicate rule: a finished one does not count)."""
    H = _H()
    target = H.resolve_actor(conn, owner) if owner is not None else row["owner_id"]
    parent = H.TR.parent_of(conn, row["id"])
    if not title:
        H.refuse(conn, actor, "lint", "give it a title that says what you are asking for")
    dup = H._same_title(
        conn,
        "SELECT id,title FROM tasks WHERE id<>? AND requester_id=? AND owner_id=? "
        f"AND coalesce({H.TR.parent_sql()},'')=? "
        f"AND status IN ({','.join('?' * len(H.ACTIVE_STATUSES))}) ORDER BY created_at,id",
        (row["id"], row["requester_id"], target, parent or "", *H.ACTIVE_STATUSES),
        title,
    )
    dup_row = H.task_untagged(conn, dup["id"]) if dup else None
    if dup and H.task_private_readable(conn, H.running_as(conn, actor), dup_row):
        detail = (
            "An existing task already asks for this work"
            if H.VIA.get() and H.task_private(conn, dup_row)
            else f"{dup['id']} already asks {H.actor_name(conn, target)} for this"
        )
        H.refuse(conn, actor, "duplicate", detail)


@_private_task_write
def task_update(
    conn: Any,
    actor: Any,
    task_id: Any,
    status: Any = None,
    note: Any = None,
    owner: Any = None,
    due: Any = None,
    lane: Any = None,
    labels: Any = None,
    rank: Any = None,
    mover: Any = None,
    goal_id: Any = None,
    quiet: Any = False,
    *,
    number: Any = None,
    title: Any = None,
    private: Any = None,
    roles: Any = None,
    visibility: Any = None,
    public_title: Any = None,
    public_summary: Any = None,
    approval_id: Any = None,
    size: Any = None,
    clear_size: Any = False,
    public_allowance: Any = 0,
    seen_version: Any = None,
    human_role: Any = None,
    entity_id: Any = None,
    labels_add: Any = None,
    labels_remove: Any = None,
) -> Any:
    """Edit a task's fields: title, due date, note, labels, lane, rank, goal, the Contacts entity it is for
    (`entity_id`, "" for none; the caller resolved it as one the editor sees), number, privacy, roles, size, its
    `human` role and its public text. One edit raises the task's version once. `seen_version` is the version the
    caller looked at: an edit against an older one is refused.

    This never writes the task's status, stage or owner: the engine does (backend/task_engine.py). For the callers
    that still say it this way, `status="done"` is `task_done`, `status="closed"` is `task_close`, `status="open"` on
    a task that ended reopens it, and `owner=` is `task_reassign`, each with `note` as its reason, after the field
    edits. Any other status is an error.

    `lane` is a mover's to change. Direct teammates may change plain labels on a company task they can read
    (`_label_writer`). `rank` is the position in the owner's queue. `goal_id` names the goal the task serves; "" takes it off.
    `number` gives a task that has none its number; it never changes. `title` renames it, checked as a new task's
    title would be (`_retitle`). `roles` replaces the people in the roles it names ({role: [actors]}; task_roles).
    `human_role` is the person the old `human` field names for the `human` role (`human_roles`); "" takes it off. A
    task has no description to edit: what it asks is said on its chat.
    """
    H = _H()
    if status is not None and status not in ("open", "done", "closed"):
        raise ValueError(f"a task is open, done or closed, not {status!r}: move it with task_move")
    if labels is not None and (labels_add is not None or labels_remove is not None):
        raise ValueError("send either labels or labels_add/labels_remove, not both")
    H._writer(conn, actor, task_id=task_id)
    # Only a label edit is checked against the labels the task has.
    edits_labels = any(v is not None for v in (labels, labels_add, labels_remove))
    row = H.task(conn, task_id) if edits_labels else H.task_untagged(conn, task_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no task {task_id}")
    H._task_private_writer(conn, actor, row)
    changed_fields = {
        name
        for name, val in (
            ("title", title),
            ("note", note),
            ("labels", labels),
            ("labels_add", labels_add),
            ("labels_remove", labels_remove),
            ("due", due),
            ("rank", rank),
            ("goal_id", goal_id),
            ("entity_id", entity_id),
            ("size", size),
            ("clear_size", True if clear_size else None),
            ("status", status),
            ("owner", owner),
            ("private", private),
            ("lane", lane),
            ("number", number),
            ("roles", roles),
            ("human_role", human_role),
            ("visibility", visibility),
            ("public_title", public_title),
            ("public_summary", public_summary),
            ("approval_id", approval_id),
        )
        if val is not None
    }
    if (
        seen_version is not None
        and not is_scalar_metadata_update(changed_fields)
        and int(seen_version) != int(row.get("version") or 0)
    ):
        H.refuse(conn, actor, "task_changed", "The task changed since you looked. Read it again.", task=task_id)
    if labels_add is not None or labels_remove is not None:
        drop = set(H._labels(labels_remove or ()))
        merged = [x for x in H.task_labels(row) if x not in drop]
        for tag in H._labels(labels_add or ()):
            if tag not in merged:
                merged.append(tag)
        if len(merged) > 20:
            H.refuse(conn, actor, "kind", "A task can have at most 20 labels", task=task_id)
        labels = merged
    if private is not None and bool(private) != H.task_private(conn, row):
        if private and not H.task_participant(conn, actor, row):
            H.refuse(conn, actor, "private", "Only the requester, assignee or their managers can change task privacy")
        requester = row["requester_id"]
        if not private and not (
            H.is_human(actor)
            and not H.VIA.get()
            and (actor == requester or H.is_bot(requester) and H.can_move(conn, actor))
        ):
            H.refuse(conn, actor, "private", "Only the requester or an Owner or Admin on a bot's task can publish it")
        # A private parent does not keep it private: privacy does not spread (new_task_private).
        from . import private_pipelines

        if not private and private_pipelines.of_task(conn, task_id):
            H.refuse(conn, actor, "private", private_pipelines.STAYS_PRIVATE)
        if private:
            H.refuse_shared_assistant(conn, actor, *H.task_parties(row), task=task_id)
            if conn.execute(
                "SELECT 1 FROM page_links l JOIN bot_files f ON f.id=l.page_id "
                "WHERE f.task_id=? AND l.role='memory' AND l.target LIKE 'entity:%'",
                (task_id,),
            ).fetchone():
                # An entity's memory page is read by everyone who sees the entity (pages.shared_memory).
                H.refuse(
                    conn,
                    actor,
                    "task_memory_page",
                    "A page on this task is an entity's memory page, read by everyone who sees it; unlink it first",
                    task=task_id,
                )
    # The same owner sent in another form (`cmo` for `bot:cmo`) is no reassignment.
    if owner is not None and H.resolve_actor(conn, owner) == row["owner_id"]:
        owner = None
    from . import task_calls

    mine = H._task_party(conn, actor, row) or H.general_manager_acts(conn, actor, row)
    if H.actor_kind(actor) == "integration":
        # Two-way issue sync's integration (backend/issue_sync.py) renames the task it syncs, nothing else.
        others = (status, note, owner, due, lane, labels, rank, goal_id, number, private, roles, visibility)
        more = (public_title, public_summary, approval_id, size, human_role, entity_id)
        if any(v is not None for v in others + more) or clear_size:
            H.refuse(conn, actor, "identity", "Sync changes only a task's title and stage")
        mine = True
    if actor == H.GENERAL_MANAGER and actor not in (row["owner_id"], row["requester_id"]):
        # Its grant is narrow (general_manager_acts): notes, a move and a reassignment, nothing else.
        beyond = [
            name
            for name, value in (
                ("lane", lane),
                ("labels", labels),
                ("rank", rank),
                ("number", number),
                ("title", title),
                ("due", due),
                ("goal", goal_id),
                ("entity", entity_id),
                ("private", private),
                ("roles", roles),
                ("human", human_role),
                ("visibility", visibility),
                ("public title", public_title),
                ("public summary", public_summary),
                ("size", size),
                ("approval", approval_id),
            )
            if value is not None
        ]
        if beyond or clear_size:
            H.refuse(
                conn,
                actor,
                "identity",
                f"The General Manager moves, notes and reassigns tasks only, not {', '.join(beyond or ['size'])}",
            )
    if mover is None:
        mover = actor == H.TICO_ACTOR or H.is_human(actor) and H.can_move(conn, actor)
    mover = H.task_mover(conn, actor, row, mover)
    labels_only = (
        labels is not None
        and not clear_size
        and all(
            v is None
            for v in (
                status,
                note,
                owner,
                due,
                lane,
                rank,
                goal_id,
                entity_id,
                number,
                title,
                private,
                roles,
                human_role,
                visibility,
                public_title,
                public_summary,
                size,
            )
        )
    )
    # The bot that manages or owns the task's pipeline may change its labels (_label_writer decides which); nothing
    # else on the task becomes its to change.
    mine = (
        mine
        or labels_only
        and H.is_bot(actor)
        and H.task_private_readable(conn, actor, row)
        and H.task_pipeline_head(conn, actor, row)
    )
    # A bot a mover granted particular tags (tags.bot_writers) may set those, and only those, on a task it reads.
    if not mine and labels_only and H.is_bot(actor):
        changed = set(H._labels(labels)) ^ set(H.task_labels(row))
        mine = bool(changed) and changed <= H._granted_labels(conn, actor, row, changed)
    collaborator = H.company_task_collaborator(actor, row)
    bot_collaborator = H.company_task_bot_collaborator(conn, actor, row)
    edits_publication = any(v is not None for v in (visibility, public_title, public_summary))
    can_edit = (collaborator and not roles and human_role is None and not edits_publication) or (
        bot_collaborator
        and not roles
        and human_role is None
        and not edits_publication
        and owner is None
        and status is None
        and private is None
        and approval_id is None
    )
    if not mine and not mover and not can_edit and actor != H.TICO_ACTOR:
        H.refuse(
            conn,
            actor,
            "identity",
            f"{task_id} is changed by its owner, whoever asked for it, their managers, delegates or task movers. "
            "Comment on it, or file a new task.",
        )
    if number is not None and number == row.get("number"):
        number = None  # sent back unchanged
    wanted = [k for k, v in (("lane", lane), ("number", number)) if v is not None]
    if (
        not H.is_bot(actor)
        and not collaborator
        and labels is not None
        and not any(H.is_bot(row[k]) and H.task_represents(conn, actor, row[k]) for k in ("owner_id", "requester_id"))
    ):
        wanted.insert(1, "labels")
    if wanted and not mover:
        H.refuse(
            conn,
            actor,
            "identity",
            f"{', '.join(wanted)} on a task {'is' if len(wanted) == 1 else 'are'} changed by "
            f"the Owner or an Admin, not by {H.actor_name(conn, actor)}",
        )
    if labels is not None and not mover:
        H._label_writer(conn, actor, row, labels)
    if lane is not None:
        lane = H._lane_for(conn, lane, row["owner_id"], actor)  # a task moves only onto company
    if title is not None:
        title = str(title).strip()
    if title == row["title"]:
        title = None  # sent back unchanged: nothing to check or record
    if title is not None:
        H._retitle(conn, actor, row, title, None)
    ts = H.now()
    sets, args = cast("list[Any]", []), cast("dict[str, Any]", {})
    if number is not None:
        if row.get("number") is not None:
            H.refuse(conn, actor, "kind", f"this task is #{row['number']}; a task's number never changes")
        conn.execute("UPDATE tasks SET number=? WHERE id=?", (H._number_free(conn, actor, number), task_id))
        H._task_event(conn, task_id, actor, "number", None, number, note or "")
        sets.append("updated_at=:updated_at")
    if private is not None and bool(private) != H.task_private(conn, row):
        sets.append("private=:private")
        args["private"] = int(private)
        H._task_event(conn, task_id, actor, "private", int(H.task_private(conn, row)), int(private), "")
        if not private and H.task_readers(row):
            # Everyone sees a company task: its reader list goes, so making it private again starts from its parties.
            sets.append("readers=NULL")
            for reader in H.task_readers(row):
                H._task_event(conn, task_id, actor, "reader", reader, None, "")
    for field, value in (("title", title), ("note", note), ("due", due), ("lane", lane)):
        if value is None:
            continue
        if field == "title":
            H.path_mentioned(conn, actor, f"task {field}", str(value), task_id)
        column = "due_at" if field == "due" else field  # the event's field keeps its name
        if value == row.get(column):
            continue
        sets.append(f"{column}=:{column}")
        args[column] = value
        why = "" if field == "note" else note or ""  # a new note is the change itself, not its reason
        H._task_event(conn, task_id, actor, field, row.get(column), value, why)
    if labels is not None:
        H._set_task_tags(conn, actor, task_id, labels, note or "")
        sets.append("updated_at=:updated_at")
    if rank is not None:
        sets.append("rank=:rank")
        args["rank"] = float(rank)
    if goal_id is not None and (goal_id or None) != row.get("goal_id"):
        sets.append("goal_id=:goal_id")
        args["goal_id"] = goal_id or None
        H._task_event(conn, task_id, actor, "goal_id", row.get("goal_id"), goal_id or None, note or "")
    if entity_id is not None and entity_id != (row.get("entity_id") or ""):
        sets.append("entity_id=:entity_id")
        args["entity_id"] = entity_id
        H._task_event(conn, task_id, actor, "entity_id", row.get("entity_id") or None, entity_id or None, note or "")
    roles = H.human_roles(conn, actor, human_role, roles)
    edited = bool(
        sets or roles or clear_size or any(v is not None for v in (visibility, public_title, public_summary, size))
    )
    after = row
    if edited:
        # Rules and automations write bookkeeping notes. Collaborators can edit without authority to restart work.
        if (
            row["status"] != "open"
            and status is None
            and "note" in args
            and actor != H.TICO_ACTOR
            and not (H.VIA.get() or "").startswith("automation:")
            and task_calls.can_work(conn, actor, row, mover)
        ):
            from . import task_engine

            task_engine.reopen_for_write(conn, row, actor)
        # A bot's result rewritten: that run's outcome.
        if title is not None:
            H.RT.turn_result(conn, actor, row, "edited", H.event)
        args["id"] = task_id
        args["updated_at"] = ts
        sets = [one for one in dict.fromkeys(sets) if one != "updated_at=:updated_at"]
        from . import paid_renders

        # Who its paid shots to reconcile wait on, if any, read only for a write that may move it.
        moves = paid_renders.MOVES.intersection(one.split("=")[0] for one in sets)
        before = paid_renders.holder(conn, task_id) if moves else None
        conn.execute(
            f"UPDATE tasks SET {', '.join([*sets, 'updated_at=:updated_at', 'version=version+1'])} WHERE id=:id", args
        )
        paid_renders.holder_moved(conn, task_id, before)
        if args.get("private"):
            # Made private: keep the human who made it private on `readers` so they don't lock themselves out of
            # same-call reassignments or subsequent edits (Guard S4: Owner/chain access is browser-only & read-only).
            if H.is_human(actor):
                priv_row = H.task_untagged(conn, task_id)
                if priv_row and not H.task_private_readable(conn, actor, priv_row):
                    existing_readers = list(H.task_readers(priv_row))
                    if actor not in existing_readers:
                        conn.execute(
                            "UPDATE tasks SET readers=? WHERE id=?",
                            (H._dump([*existing_readers, actor]), task_id),
                        )
            # Made private: a reconnect card's person may not read it now (backend/reconnects.py).
            from .reconnects import access_changed as reconnects_access_changed  # pyright: ignore[reportUnknownVariableType]

            cast(Any, reconnects_access_changed)(conn, task_id)
        if roles:
            # After the rest is saved, so who may be added is checked against the new privacy; the checks above
            # already said this actor may change the task.
            try:
                H.TRo.set_roles(conn, actor, task_id, roles, note=note or "", checked=True)
            except ValueError as exc:
                H.refuse(conn, actor, "kind", str(exc))
        if title is not None:
            # The task's own thread was named after it; a room many tasks share keeps its subject.
            conn.execute(
                "UPDATE conversations SET subject=? WHERE id=? AND task_id=? AND subject=?",
                (title, row["conversation_id"], task_id, row["title"]),
            )
        # Read once: the public text, size and audit row written next change none of its parties, privacy or room.
        after = H.task_untagged(conn, task_id) or row
        if after["visibility"] != "private" and H.task_private(conn, after):
            conn.execute("UPDATE tasks SET visibility='private' WHERE id=?", (task_id,))
            after["visibility"] = "private"
        if edits_publication:
            from .task_publication import publication  # pyright: ignore[reportUnknownVariableType]

            cast(Any, publication)(
                conn, actor, after, visibility, public_title, public_summary, approval_id, allowance=public_allowance
            )
        if size is not None or clear_size:
            import math

            if size is not None and (not math.isfinite(size) or size < 0):
                H.refuse(conn, actor, 'kind', 'Size is a nonnegative finite number')
            conn.execute('UPDATE tasks SET size=?,updated_at=? WHERE id=?', (size, H.now(), task_id))
            H._task_event(conn, task_id, actor, 'size', row.get('size'), size, '')
        H.event(conn, actor, "task.update", task_id, {"note": note})
        after = H.isolate_private_task(conn, after)
        if private is not None or H.task_private(conn, after) != H.task_private(conn, row):
            conn.execute("DELETE FROM task_delegations WHERE task_id=?", (task_id,))
        if note is not None and note != row.get("note") and not quiet and status is None:
            H._mirror_task_note(conn, actor, after, note)
        H.recount(conn, [after["owner_id"], after["requester_id"]])
    # The moves, for the callers that still say them as fields. Each is the engine's, checked there. The version the
    # engine is given is the task's own after the field edits above, but only where the caller gave one or may leave it
    # out: a bot that sent none is refused there, as on any move.
    versionless = H.is_bot(actor) and seen_version is None

    def fresh():
        return None if versionless else (H.task_untagged(conn, task_id) or row).get("version")

    if owner is not None:
        after = task_calls.task_reassign(conn, actor, task_id, owner, note or None, fresh(), mover=mover)
    if status is not None:
        seen = fresh()
        current = (H.task_untagged(conn, task_id) or row)["status"]
        if status == "done":
            after = task_calls.task_done(conn, actor, task_id, note or "", seen, mover=mover)
        elif status == "closed":
            after = task_calls.task_close(conn, actor, task_id, note or "", seen, mover=mover)
        elif current != "open":
            after = task_calls.task_move(conn, actor, task_id, task_calls.REOPEN, note or None, seen, mover=mover)
    after = H.task(conn, task_id) or after
    if after is None:  # refuse() above raises for a missing task; the checker cannot see it
        raise LookupError(f"no task {task_id}")
    return after


def person_name(conn: Any, person: Any) -> Any:
    H = _H()
    return cast("dict[str, Any]", H.human(conn, person) or {}).get("name") or H.actor_id(person)


def actor_name(conn: Any, actor: Any) -> Any:
    """What a person reads for an actor: a bot's display name (else its slug), or a person's name. A bot made since ids
    has a UUID id, which means nothing to a person, so it is never written into text a person reads."""
    H = _H()
    if actor in (H.TICO_ACTOR, "bot:" + H.TICO_ACTOR):
        return "Tico"  # Tico itself (hubdb_core.TICO_ACTOR): never shown as the id it is stored under
    if H.actor_kind(actor) == "integration":
        from . import issue_sync

        return issue_sync.actor_label(conn, actor)  # "Jira (via sync)": never the connection's id
    key = H.actor_id(actor)
    if not str(actor).startswith("human:"):
        row = H.bot(conn, key)
        if row:
            return row.get("display_name") or row.get("slug") or key
    return cast("dict[str, Any]", H.human(conn, key) or {}).get("name") or key


def _task_party(conn: Any, actor: Any, row: Any):
    """Whether `actor` is on the task as a change to it counts (task_update): its requester, owner or their managers, a delegate it
    lent its rights to for now, or a party to a task above it."""
    H = _H()
    if H.task_participant(conn, actor, row):
        return True
    if H.task_delegated(conn, row["id"], actor):
        return True
    return H.task_ancestor_party(conn, actor, row)


_DELEGATED_SQL = (
    "SELECT DISTINCT task_id FROM task_delegations WHERE delegate=? AND expires_at>? "
    "AND task_id IN (SELECT value FROM json_each(?))"
)


def task_delegated(conn: Any, task_id: Any, actor: Any):
    """Whether the task lends `actor` its rights for now (task_delegations), once a snapshot (or for many tasks
    together by `prime_task_delegated`); a write reads it again (read_cache)."""
    H = _H()
    from . import read_cache

    def build():
        return bool(conn.execute(H._DELEGATED_SQL, (actor, H.now(), json.dumps([task_id]))).fetchone())

    return read_cache.value(conn, ("task_delegated", task_id, actor), build, shared=True)


def prime_task_delegated(conn: Any, task_ids: Any, actor: Any):
    """`task_delegated` of many tasks for one actor, one statement, for the checks that follow in this snapshot."""
    H = _H()
    from . import read_cache

    values = read_cache.cache(conn)
    if values is None:
        return
    unread = sorted({str(t) for t in task_ids if t and ("task_delegated", str(t), actor) not in values})
    if not unread:
        return
    lent = {str(r[0]) for r in conn.execute(H._DELEGATED_SQL, (actor, H.now(), json.dumps(unread)))}
    for task_id in unread:
        values.setdefault(("task_delegated", task_id, actor), task_id in lent)


def _work_said(stopped: Any, canceled: Any):
    """The history line a close writes about the bot work it stopped (`stop_ended_work`), or None when none was in flight."""
    parts: list[str] = []
    if stopped:
        parts.append(f"stopped {stopped} running {'turn' if stopped == 1 else 'turns'}")
    if canceled:
        parts.append(f"canceled {canceled} queued {'run' if canceled == 1 else 'runs'}")
    return ("; ".join(parts) + ".").capitalize() if parts else None


def stop_ended_work(conn: Any, actor: Any, task_id: Any, status: Any):
    """A task closed: the bot work on it stops (execution.end_task_work). Its queued runs are canceled and its
    running turns asked to stop, never the turn that makes the close. One history event on the task counts them."""
    H = _H()
    from . import execution

    stopped, canceled = cast(Any, execution).end_task_work(conn, actor, task_id, status)
    said = H._work_said(stopped, canceled)
    if said:
        H._task_event(
            conn, task_id, actor, "work", None, said, data={"stopped": stopped, "canceled": canceled, "ended": status}
        )
    return stopped, canceled


def _mirror_task_note(conn: Any, actor: Any, task_row: Any, note: Any):
    """Copy a task note into the chat room a person's task lives in so people and later turns can read it.
    A bot's task has its own room instead."""
    H = _H()
    if H.task_private(conn, task_row) or H.is_bot(task_row["owner_id"]):
        return
    text = str(note or "").strip()
    if not text:
        return
    conv = H.conversation(conn, task_row["conversation_id"])
    if not conv or conv.get("kind") != "chat" or conv.get("scope") not in ("personal", "shared"):
        return
    if H._one(
        conn, "SELECT id FROM messages WHERE conversation_id=? AND sender_id=? AND body=?", (conv["id"], actor, text)
    ):
        return
    people = [p for p in cast("list[Any]", conv.get("participants") or []) if H.is_human(p)]
    target = conv.get("owner_id") if conv.get("scope") == "personal" else (people[0] if people else None)
    if not target or target == task_row["owner_id"]:
        others = [p for p in cast("list[Any]", conv.get("participants") or []) if p != task_row["owner_id"]]
        target = others[0] if others else None
    if not target or target == task_row["owner_id"]:
        return
    try:
        H.say(conn, actor, target, text, conversation_id=conv["id"], refs={"task": task_row["id"], "note": True})
    except H.Refused:
        return
