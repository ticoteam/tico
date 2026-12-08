# pyright: strict
"""Verified facts of a GitHub PR beside its metadata (backend/item_sources/github.py): who applied each label and
whether it came after the PR's newest commit (`labels_meta`), and which paths the PR changes against its base, both
sides of a rename (`paths_meta`). Both live in the PR's `item_metadata.fields`; `save_pr` carries them over and never
writes them.

- Fail closed. A label is `proven` only when GitHub's whole answer came back (no GraphQL error, no null node, every
  label, the add event found in the timeline window, the PR's author known) and its actor is known. A path list GitHub
  cut short or that moved under the read (`paths_truncated`) counts as touching every protected path (`protected_veto`).
- Commit-fresh. `fresh_for_head` is True only when the label's `applied_at` is known and later than `head_commit_at`,
  the latest known time the head could have arrived: its commit date, its force-push, and when Tico first saw it. A
  commit made before the label and pushed after it is therefore never fresh.
- Never stale. A `labeled`, `unlabeled` or `synchronize` webhook marks the saved labels dirty, and a `synchronize` or
  a base change marks the saved paths dirty (`invalidate`), whether or not a read has saved them yet; a read that began
  before that webhook saves with the mark kept, so only a later read clears it. A failed read marks the labels dirty
  too. Labels older than LABELS_MAX_AGE_S are never current.
- Trust is by GitHub's immutable actor ids only; a login is for display, so a renamed account inherits nothing.
- Bounded and off the queue's path. Facts are read only for the PRs a registered demand names (`register_demand`), at
  most FACTS_BATCH a pass and within FACTS_BUDGET_S, in the Heartbeat's own step after the merge queue's
  (backend/heartbeat.py `pr_facts`), through a GitHub that has the calls (`FactsGitHub`). A PR whose read failed waits
  out a backoff (`facts_retry`) so it cannot take every pass's batch.
"""

import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Protocol, cast

from .. import item_metadata as IM

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
LOG = logging.getLogger("tico.github_facts")
SOURCE, PR = "github", "pr"
LABELS, PATHS, RETRY = "labels_meta", "paths_meta", "facts_retry"
KEPT = (LABELS, PATHS, RETRY)  # the fields `save_pr` carries over as they are
LABEL_ACTIONS = ("labeled", "unlabeled", "synchronize")  # `pull_request` actions that make saved labels stale
FACTS_BATCH = 10  # at most this many PRs' facts read per pass
FACTS_BUDGET_S = 10.0  # no new read starts after this long in one pass
LABELS_REREAD_S = 300  # saved labels older than this are read again while a demand names the PR
LABELS_MAX_AGE_S = 900  # saved labels older than this are never current: a reread that keeps failing ends trust
RETRY_FIRST_S, RETRY_MAX_S = 60, 3600  # a failed read's backoff, doubling per failure up to the cap
DIFF_FILES_MAX = 300  # at most this many of a PR's files are read; a PR at the limit may have more
FILES_PAGE = 100
DEFAULT_PROTECTED_PATHS = (
    ".github/workflows/**",
    "CODEOWNERS",
    ".github/CODEOWNERS",
    "docs/CODEOWNERS",
    "db/migrate/**",
    "lib/tasks/**/*.rake",
)


class FactsGitHub(Protocol):
    """The calls the facts need, beside `item_sources.github.GitHub`. backend/github.py's `AppGitHub` has them; a
    GitHub without them reads no facts."""

    def read_pr_labels(self, repo: str, number: int) -> Row | None:
        """{head_sha, head_committed_at, head_pushed_at (its newest force-push, when the head came by one), author:
        {login, id, type} or None, labels: [{id, name}] or None, labels_complete, events: [{kind: labeled|unlabeled,
        at, label_id, label_name, actor: {login, id, type} or None}] oldest first or None, events_complete, partial,
        errors}. None when the PR does not exist. Raises when GitHub could not be asked."""
        ...

    def pr_paths(self, repo: str, number: int, sha: str) -> Row:
        """The PR's own files (`pr_files_read_of`) while its head is `sha`: {base_ref, base_sha, head_sha, files:
        [{path, previous_path, status}], paths_truncated}."""
        ...


def _h() -> Any:
    from .. import hubdb

    return hubdb


def _key(repo: str, number: int) -> str:
    return f"{repo}#{int(number)}"


def _obj(value: object) -> Row:
    return cast(Row, value) if isinstance(value, dict) else {}


def _when(stamp: object) -> datetime | None:
    """A GitHub or Tico timestamp as an aware datetime, or None when it is missing or unreadable."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _latest(*stamps: object) -> str | None:
    """The latest of the readable timestamps, as given, or None when none is readable."""
    known = [(at, str(stamp)) for stamp in stamps if (at := _when(stamp)) is not None]
    return max(known)[1] if known else None


def _actor(actor: object) -> Row | None:
    """{login, id, type} of a GitHub actor, or None when GitHub did not name one (a deleted account is `ghost`'s null)."""
    found = _obj(actor)
    login = str(found.get("login") or "").strip()
    ident = str(found.get("id") or "").strip()
    if not login and not ident:
        return None
    return {"login": login or None, "id": ident or None, "type": str(found.get("type") or "") or None}


# ----------------------------------------------------------------------------- labels
_KINDS = {"LabeledEvent": "labeled", "UnlabeledEvent": "unlabeled"}


def _graph_actor(actor: object) -> Row | None:
    found = _obj(actor)
    if not found:
        return None
    return {"login": found.get("login"), "id": found.get("id"), "type": found.get("__typename")}


def labels_read_of(found: Row, errors: str) -> Row:
    """`read_pr_labels`'s answer from GraphQL's pull request (backend/github.py LABELS_READ). Partial when GitHub
    reported an error, left out a part or returned a null or untyped node in it (a gap in the timeline), did not name
    the PR's author, or the newest commit it lists is not the head."""
    head = str(found.get("headRefOid") or "").lower() or None
    commits = cast("list[object]", _obj(found.get("commits")).get("nodes") or [None])
    commit = _obj(_obj(commits[-1]).get("commit"))
    pushes = cast("list[object]", _obj(found.get("pushes")).get("nodes") or [None])
    push = _obj(pushes[-1])
    pushed_here = str(_obj(push.get("afterCommit")).get("oid") or "").lower() == head and bool(head)
    labels_found, events_found = found.get("labels"), found.get("events")
    gap = False
    labels: list[Row] | None = None
    if isinstance(labels_found, dict):
        labels = []
        for raw in cast("list[object]", _obj(labels_found).get("nodes") or []):
            node = _obj(raw)
            gap = gap or not node.get("id")
            labels.append({"id": node.get("id"), "name": node.get("name")})
    events: list[Row] | None = None
    if isinstance(events_found, dict):
        events = []
        for raw in cast("list[object]", _obj(events_found).get("nodes") or []):
            node = _obj(raw)
            kind = _KINDS.get(str(node.get("__typename") or ""))
            gap = gap or kind is None
            label = _obj(node.get("label"))
            events.append(
                {
                    "kind": kind,
                    "at": node.get("createdAt"),
                    "label_id": label.get("id"),
                    "label_name": label.get("name"),
                    "actor": _graph_actor(node.get("actor")),
                }
            )
    author = _graph_actor(found.get("author"))
    return {
        "head_sha": head,
        "head_committed_at": commit.get("committedDate"),
        "head_pushed_at": push.get("createdAt") if pushed_here else None,
        "author": author,
        "labels": labels,
        "labels_complete": labels is not None and not _obj(_obj(labels_found).get("pageInfo")).get("hasNextPage", True),
        "events": events,
        "events_complete": events is not None
        and not _obj(_obj(events_found).get("pageInfo")).get("hasPreviousPage", True),
        "partial": bool(errors)
        or gap
        or not (author or {}).get("id")
        or str(commit.get("oid") or "").lower() != head
        or labels is None
        or events is None,
        "errors": errors,
    }


def labels_meta(read: Row, *, saved_head: str | None, head_seen_at: str | None, version: int, now: str) -> Row:
    """`read_pr_labels`'s answer as the saved `labels_meta`: one entry per current label with who applied it and when,
    whether that is after the head arrived (`fresh_for_head`) and whether all of it is known (`proven`). The answer is
    partial, and nothing in it proven, when GitHub reported an error, left out a part, listed only some labels, did not
    name the author, or names another head than the saved one (the metadata has not caught up). `head_seen_at` counts
    only for that head."""
    head = str(read.get("head_sha") or "").lower() or None
    labels_raw = read.get("labels")
    events_raw = read.get("events")
    same_head = bool(head) and head == str(saved_head or "").lower()
    author = _actor(read.get("author"))
    partial = (
        bool(read.get("partial"))
        or bool(read.get("errors"))
        or not isinstance(labels_raw, list)
        or not isinstance(events_raw, list)
        or not read.get("labels_complete")
        or _when(read.get("head_committed_at")) is None
        or not (author or {}).get("id")
        or not same_head
    )
    head_commit_at = _latest(
        read.get("head_committed_at"), read.get("head_pushed_at"), head_seen_at if same_head else None
    )
    events = [_obj(e) for e in cast("list[object]", events_raw if isinstance(events_raw, list) else [])]
    labels: list[Row] = []
    for raw in cast("list[object]", labels_raw if isinstance(labels_raw, list) else []):
        label = _obj(raw)
        label_id = str(label.get("id") or "") or None
        entry = _label_entry(label_id, str(label.get("name") or ""), events, bool(read.get("events_complete")))
        applied, at = _when(entry["applied_at"]), _when(head_commit_at)
        entry["head_commit_at"] = head_commit_at
        entry["fresh_for_head"] = applied is not None and at is not None and applied > at
        if partial and entry["proven"]:
            entry["proven"], entry["unproven_reason"] = False, "partial"
        labels.append(entry)
    return {
        "version": version,
        "read_at": now,
        "head_sha": head,
        "head_commit_at": head_commit_at,
        "head_committed_at": read.get("head_committed_at"),
        "head_pushed_at": read.get("head_pushed_at"),
        "head_seen_at": head_seen_at if same_head else None,
        "author": author,
        "partial": partial,
        "proven": not partial and all(entry["proven"] for entry in labels),
        "labels": labels,
        "dirty": False,
        "dirty_version": None,
    }


def _label_entry(label_id: str | None, name: str, events: list[Row], complete: bool) -> Row:
    """One current label: the newest `labeled` event of its id (its name may have changed since), unproven when there is
    none in the window, a later `unlabeled` contradicts it, or its actor is unknown."""
    entry: Row = {
        "name": name,
        "label_id": label_id,
        "applied_by_login": None,
        "applied_by_id": None,
        "applied_by_type": None,
        "applied_at": None,
        "proven": False,
        "unproven_reason": None,
    }
    mine = [e for e in events if label_id and str(e.get("label_id") or "") == label_id]
    added = [i for i, e in enumerate(mine) if e.get("kind") == "labeled"]
    if not added:
        entry["unproven_reason"] = "no_event" if complete else "events_exhausted"
        return entry
    event = mine[added[-1]]
    actor = _actor(event.get("actor"))
    entry["applied_at"] = event.get("at") or None
    if actor:
        entry.update(applied_by_login=actor["login"], applied_by_id=actor["id"], applied_by_type=actor["type"])
    if any(e.get("kind") == "unlabeled" for e in mine[added[-1] + 1 :]):
        entry["unproven_reason"] = "removed_after"
    elif not actor or not actor["id"]:
        entry["unproven_reason"] = "unknown_actor"
    elif _when(entry["applied_at"]) is None:
        entry["unproven_reason"] = "unknown_time"
    else:
        entry["proven"] = True
    return entry


def evaluate_trusted_labels(
    metadata: Row | None,
    allowed_actor_ids: Iterable[str],
    blocked_actor_ids: Iterable[str] = (),
    *,
    now: str | None = None,
    max_age_s: float = LABELS_MAX_AGE_S,
) -> list[Row]:
    """The PR's saved labels (`labels_meta`), each with `trusted_reviewer`: proven, applied by an actor whose immutable
    GitHub id is allowed, and not by the PR's author or a blocked id (the coding bot: no self-approval). Logins never
    count. `current` says the saved labels are for the PR's head, no webhook or failed read has made them stale since,
    and they were read within `max_age_s` of `now`; `trusted_for_head` is all three of trusted_reviewer, current and
    fresh_for_head. [] when no labels are saved."""
    found = _obj(_obj(metadata).get(LABELS))
    if not found.get("labels"):
        return []
    allowed = {str(a).strip() for a in allowed_actor_ids} - {""}
    blocked = {str(a).strip() for a in blocked_actor_ids} | {str(_obj(found.get("author")).get("id") or "")}
    blocked.discard("")
    head = str(_obj(metadata).get("head_sha") or "").lower()
    read, at = _when(found.get("read_at")), _when(now) if now else datetime.now(timezone.utc)
    fresh_read = read is not None and at is not None and at - read <= timedelta(seconds=max_age_s)
    current = bool(head) and str(found.get("head_sha") or "") == head and not found.get("dirty") and fresh_read
    out: list[Row] = []
    for raw in cast("list[object]", found.get("labels") or []):
        label = dict(_obj(raw))
        actor_id = str(label.get("applied_by_id") or "")
        trusted = bool(label.get("proven")) and actor_id in allowed and actor_id not in blocked
        label["trusted_reviewer"] = trusted
        label["current"] = current
        label["trusted_for_head"] = trusted and current and bool(label.get("fresh_for_head"))
        out.append(label)
    return out


# ----------------------------------------------------------------------------- saving and invalidating
def _fields(conn: "sqlite3.Connection", repo: str, number: int) -> Row | None:
    found = IM.get(conn, SOURCE, PR, _key(repo, number))
    return found if found else None


def _put(conn: "sqlite3.Connection", item_id: str, name: str, value: Row | None) -> None:
    if value is None:
        conn.execute("UPDATE item_metadata SET fields=json_remove(fields, ?) WHERE id=?", (f"$.{name}", item_id))
        return
    conn.execute(
        "UPDATE item_metadata SET fields=json_set(COALESCE(fields, '{}'), ?, json(?)) WHERE id=?",
        (f"$.{name}", json.dumps(value), item_id),
    )


def _save(conn: "sqlite3.Connection", repo: str, number: int, name: str, meta: Row) -> bool:
    """Keep one fact on the PR's saved metadata, leaving its other fields and its version as they are. False, and
    nothing written, when Tico has no metadata of the PR or a newer read is saved. A mark made after this read began
    (`_mark`) stays."""
    found = _fields(conn, repo, number)
    if not found:
        return False
    old = _obj(found["fields"].get(name))
    version = int(meta.get("version") or 0)
    if int(old.get("version") or 0) > version:
        return False
    meta = dict(meta)
    dirty_version = old.get("dirty_version")
    if dirty_version is not None and int(dirty_version) > version:
        meta["dirty"], meta["dirty_version"] = True, int(dirty_version)
    _put(conn, str(found["id"]), name, meta)
    return True


def save_labels(conn: "sqlite3.Connection", repo: str, number: int, meta: Row) -> bool:
    """Keep `labels_meta` (`labels_meta()`) on the PR's saved metadata (`_save`)."""
    return _save(conn, repo, number, LABELS, meta)


def save_paths(conn: "sqlite3.Connection", repo: str, number: int, meta: Row) -> bool:
    """Keep `paths_meta` (`paths_meta()`) on the PR's saved metadata (`_save`)."""
    return _save(conn, repo, number, PATHS, meta)


def _mark(conn: "sqlite3.Connection", found: Row, name: str, version: int) -> None:
    """Mark one fact dirty from `version` on, saved or not yet: a read that began before it saves with the mark kept."""
    old = _obj(found["fields"].get(name))
    marked = max(int(old.get("dirty_version") or 0), int(version))
    _put(conn, str(found["id"]), name, {**old, "dirty": True, "dirty_version": marked})


def invalidate(
    conn: "sqlite3.Connection", repo: str, number: int, action: str, version: int, *, base_changed: bool = False
) -> list[str]:
    """A `pull_request` webhook that can change a fact: a label change or a push makes the labels stale
    (LABEL_ACTIONS), a push or a new base branch the paths. Marked whether or not a read has saved them yet, so a read
    in flight cannot save a stale answer as clean. The facts marked."""
    found = _fields(conn, repo, number)
    if not found:
        return []
    marked = [LABELS] if action in LABEL_ACTIONS else []
    if action == "synchronize" or (action == "edited" and base_changed):
        marked.append(PATHS)
    for name in marked:
        _mark(conn, found, name, version)
        found = _fields(conn, repo, number) or found
    return marked


def _failed(conn: "sqlite3.Connection", repo: str, number: int, version: int, now: str, labels: bool) -> None:
    """A facts read failed or found no PR: the saved labels stop being trusted (when it was theirs) and the PR waits
    out a backoff that doubles per failure, so it cannot take every pass's batch."""
    found = _fields(conn, repo, number)
    if not found:
        return
    if labels:
        _mark(conn, found, LABELS, version)
        found = _fields(conn, repo, number) or found
    failures = int(_obj(found["fields"].get(RETRY)).get("failures") or 0) + 1
    wait = min(RETRY_FIRST_S * 2 ** (failures - 1), RETRY_MAX_S)
    retry = {"failures": failures, "last_attempt_at": now, "next_try_at": _h().shift(now, seconds=wait)}
    _put(conn, str(found["id"]), RETRY, retry)


# ----------------------------------------------------------------------------- paths
def changed_files(files: object) -> tuple[list[Row], bool]:
    """([{path, previous_path, status}], paths_truncated) of GitHub's PR `files`. Truncated, failing closed, when the
    list is missing, at DIFF_FILES_MAX, or has an entry with no path or a rename with no old path."""
    found, capped, incomplete = _files_read(files)
    return found, capped or incomplete


def _files_read(files: object) -> tuple[list[Row], bool, bool]:
    """(files, capped, incomplete) of GitHub's PR `files`: `capped` when the list reached DIFF_FILES_MAX (the PR may
    have more, and reading it again gives the same cut list), `incomplete` when the answer was not a list or an entry
    had no path or a rename no old path (a partial answer, which a later read may give whole)."""
    if not isinstance(files, list):
        return [], False, True
    listed = cast("list[object]", files)
    incomplete = False
    out: list[Row] = []
    for raw in listed:
        found = _obj(raw)
        path = str(found.get("filename") or "")
        previous = str(found.get("previous_filename") or "") or None
        status = str(found.get("status") or "") or None
        if not path or (status == "renamed" and not previous):
            incomplete = True
            if not path:
                continue
        entry: Row = {"path": path, "previous_path": previous, "status": status}
        for stat in ("additions", "deletions"):
            val = found.get(stat)
            if isinstance(val, int) and not isinstance(val, bool):
                entry[stat] = val
        out.append(entry)
    return out, len(listed) >= DIFF_FILES_MAX, incomplete


def pr_files_read_of(before: object, after: object, files: object, sha: str) -> Row:
    """`pr_paths`'s answer from the PR as GitHub gave it before and after reading its files (`/pulls/{n}/files`):
    keyed by the PR's base and head commits. Truncated, failing closed, when the head is not `sha`, the base or head
    moved during the read, or the file list was cut short (`changed_files`). `paths_incomplete` says the read itself
    fell short (a moved or missing base or head, a partial or malformed file list), which a later read may not:
    `refresh_facts` reads it again after a backoff. A list cut at DIFF_FILES_MAX alone is not incomplete: reading it
    again gives the same list, so it is saved as it is, truncated."""
    first, last = _obj(before), _obj(after)
    base = str(_obj(first.get("base")).get("sha") or "").lower() or None
    head = str(_obj(first.get("head")).get("sha") or "").lower() or None
    moved = (
        base != (str(_obj(last.get("base")).get("sha") or "").lower() or None)
        or head != (str(_obj(last.get("head")).get("sha") or "").lower() or None)
        or head != str(sha).lower()
    )
    found, capped, partial = _files_read(files)
    incomplete = partial or moved or not base
    return {
        "base_ref": _obj(first.get("base")).get("ref"),
        "base_sha": base,
        "head_sha": str(sha).lower(),
        "files": found,
        "paths_truncated": capped or incomplete,
        "paths_incomplete": incomplete,
    }


def paths_meta(read: Row, *, version: int, now: str) -> Row:
    """`pr_paths`'s answer as the saved `paths_meta`, keyed by (base_sha, head_sha) of the repo: every path the PR
    changes, both the old and the new path of a rename."""
    files = [_obj(f) for f in cast("list[object]", read.get("files") or [])]
    paths = sorted({str(p) for f in files for p in (f.get("path"), f.get("previous_path")) if p})
    return {
        "version": version,
        "read_at": now,
        "base_ref": read.get("base_ref"),
        "base_sha": str(read.get("base_sha") or "").lower() or None,
        "head_sha": str(read.get("head_sha") or "").lower() or None,
        "files": files,
        "paths": paths,
        "paths_truncated": bool(read.get("paths_truncated")) or not read.get("base_sha") or not read.get("head_sha"),
        # A read that fell short (`pr_files_read_of`) is saved failing closed and still stale, so it is read again.
        "dirty": bool(read.get("paths_incomplete")),
        "dirty_version": None,
    }


def _paths_current(fields: Row, meta: Row, head_sha: str | None = None, base_sha: str | None = None) -> bool:
    head = str(head_sha or fields.get("head_sha") or "").lower()
    base = str(base_sha or fields.get("base_sha") or "").lower()
    return (
        bool(head and base) and not meta.get("dirty") and meta.get("head_sha") == head and meta.get("base_sha") == base
    )


def changed_paths(
    conn: "sqlite3.Connection", repo: str, number: int, head_sha: str | None = None, base_sha: str | None = None
) -> Row | None:
    """The saved `paths_meta` of the PR at exactly its base and head commits (the saved PR's, unless given), or None
    when either is unknown, what Tico kept is for other commits, or a webhook made it stale."""
    found = _fields(conn, repo, number)
    meta = _obj(found["fields"].get(PATHS)) if found else {}
    if not found or not meta.get("version") or not _paths_current(found["fields"], meta, head_sha, base_sha):
        return None
    return meta


_PATTERNS: dict[str, "re.Pattern[str]"] = {}


def _pattern(glob: str) -> "re.Pattern[str]":
    """A path glob as a regular expression: `**` any number of whole directories (none too), `*` and `?` inside one
    name, any character (a newline too) included. Case is ignored, failing closed on a checkout that does not tell
    `.GitHub` from `.github`."""
    if glob not in _PATTERNS:
        parts: list[str] = []
        segments = glob.strip("/").split("/")
        for i, segment in enumerate(segments):
            last = i == len(segments) - 1
            if segment == "**":
                parts.append(".*" if last else "(?:[^/]+/)*")
                continue
            body = "".join("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch) for ch in segment)
            parts.append(body + ("" if last else "/"))
        _PATTERNS[glob] = re.compile("".join(parts), re.IGNORECASE | re.DOTALL)
    return _PATTERNS[glob]


def _path(value: object) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _all_paths(paths: Iterable[object]) -> list[str]:
    """Each path named: strings as they are; PR files and `paths_meta` files by both their new and old path."""
    out: list[str] = []
    for entry in paths:
        if isinstance(entry, dict):
            found = _obj(entry)
            for name in ("path", "previous_path", "filename", "previous_filename"):
                if found.get(name):
                    out.append(_path(found[name]))
        elif entry:
            out.append(_path(entry))
    return [p for p in out if p]


def protected_matches(paths: Iterable[object], patterns: Iterable[str] = DEFAULT_PROTECTED_PATHS) -> list[str]:
    """The paths, old and new sides of renames alike, that a protected pattern matches, sorted."""
    compiled = [_pattern(p) for p in patterns]
    return sorted({p for p in _all_paths(paths) if any(c.fullmatch(p) for c in compiled)})


def protected_paths_touched(paths: Iterable[object], patterns: Iterable[str] = DEFAULT_PROTECTED_PATHS) -> bool:
    """Whether any path (old or new side of a rename) matches a protected pattern."""
    return bool(protected_matches(paths, patterns))


def protected_veto(meta: Row | None, patterns: Iterable[str] = DEFAULT_PROTECTED_PATHS) -> bool:
    """Whether `paths_meta` (`changed_paths`) must stop a skip: none, cut short or stale, or touching a protected path."""
    if not meta or meta.get("paths_truncated") or meta.get("dirty"):
        return True
    named = cast("list[object]", meta.get("files") or []) + list(meta.get("paths") or [])
    return protected_paths_touched(named, patterns)


# ----------------------------------------------------------------------------- demand
Demand = Callable[["sqlite3.Connection"], Iterable[tuple[str, int]]]
_DEMANDS: dict[str, Demand] = {}


def register_demand(name: str, demand: Demand) -> None:
    """Name the PRs whose facts are wanted (a stage's skip candidates: first heads, newly linked PRs). `demand` reads the
    caller's snapshot and yields (repo, number) pairs, most wanted first; they are taken lazily, only until a pass's
    batch is full, and only those PRs' facts are read."""
    _DEMANDS[name] = demand


def unregister_demand(name: str) -> None:
    _DEMANDS.pop(name, None)


def demanded(conn: "sqlite3.Connection") -> Iterator[tuple[str, int]]:
    """Every registered demand's PRs, once each whatever the repo's case, as they are asked for. A demand that fails is
    logged and the others go on."""
    seen: set[str] = set()
    for name, demand in sorted(_DEMANDS.items()):
        try:
            for repo, number in demand(conn):
                ref = f"{str(repo).lower()}#{int(number)}"
                if ref not in seen:
                    seen.add(ref)
                    yield str(repo), int(number)
        except Exception as exc:  # noqa: BLE001 - one bad demand never stops the others or the re-read
            LOG.warning("The facts demand %s failed: %s", name, exc)


def facts_wanted(conn: "sqlite3.Connection", now: str, limit: int | None = None) -> list[Row]:
    """[{repo, number, head_sha, labels: bool, paths: bool}] of the first `limit` (FACTS_BATCH) demanded open PRs whose
    facts are missing or stale and not waiting out a failed read's backoff: labels saved for another head, dirty or
    older than LABELS_REREAD_S; paths not for the PR's base and head commits, or dirty."""
    at = _when(now)
    cutoff = at - timedelta(seconds=LABELS_REREAD_S) if at else None
    wanted_max = FACTS_BATCH if limit is None else limit
    out: list[Row] = []
    for repo, number in demanded(conn):
        if len(out) >= wanted_max:
            break
        found = _fields(conn, repo, number)
        fields = found["fields"] if found else {}
        head = str(fields.get("head_sha") or "").lower()
        if not found or fields.get("state") != "open" or not head:
            continue
        retry = _when(_obj(fields.get(RETRY)).get("next_try_at"))
        if retry is not None and at is not None and retry > at:
            continue
        labels, paths = _obj(fields.get(LABELS)), _obj(fields.get(PATHS))
        read = _when(labels.get("read_at"))
        want_labels = (
            not labels.get("version")
            or bool(labels.get("dirty"))
            or labels.get("head_sha") != head
            or read is None
            or (cutoff is not None and read < cutoff)
        )
        # An unknown base cannot be matched: read when the saved paths are for another head or stale.
        want_paths = (
            not paths.get("version")
            or bool(paths.get("dirty"))
            or paths.get("head_sha") != head
            or (bool(fields.get("base_sha")) and paths.get("base_sha") != str(fields["base_sha"]).lower())
        )
        if want_labels or want_paths:
            out.append({"repo": repo, "number": number, "head_sha": head, "labels": want_labels, "paths": want_paths})
    return out


def file_summaries_wanted(conn: "sqlite3.Connection", now: str, limit: int | None = None) -> list[Row]:
    """Bounded metadata-only file-summary reads for demanded PRs (terminal PRs first linked after merge/close,
    and legacy path caches lacking per-file totals), independent of open-PR `code_veto` facts."""
    at = _when(now)
    wanted_max = FACTS_BATCH if limit is None else limit
    if wanted_max <= 0:
        return []
    out: list[Row] = []
    for repo, number in demanded(conn):
        if len(out) >= wanted_max:
            break
        found = _fields(conn, repo, number)
        fields = found["fields"] if found else {}
        head = str(fields.get("head_sha") or "").lower()
        if not found or not head:
            continue
        retry = _when(_obj(fields.get(RETRY)).get("next_try_at"))
        if retry is not None and at is not None and retry > at:
            continue
        paths = _obj(fields.get(PATHS))
        is_open = fields.get("state") == "open"
        # Open PRs with missing paths are handled by `facts_wanted`; terminal PRs and legacy caches lacking `files`
        # are handled here.
        missing_terminal = not is_open and not paths.get("version")
        legacy_without_files = bool(paths.get("version")) and "files" not in paths
        if missing_terminal or legacy_without_files:
            out.append({"repo": repo, "number": number, "head_sha": head, "labels": False, "paths": True})
    return out


def refresh_facts(store: Any, github: object, now: str | None = None, *, budget_s: float = FACTS_BUDGET_S) -> int:
    """Read the wanted facts (`facts_wanted`) and missing/legacy file summaries (`file_summaries_wanted`), at most
    FACTS_BATCH PRs a pass and no new read after `budget_s`, with no transaction held, and save each with the version
    taken before its read. A read that fails or finds no PR marks the labels untrusted and backs the PR off
    (`_failed`); so does a paths read that fell short (`paths_incomplete`), saved failing closed and stale. A GitHub
    without the calls, or no demand, reads nothing. Returns how many facts were saved."""
    from . import github as GS

    if not _DEMANDS or not (hasattr(github, "read_pr_labels") and hasattr(github, "pr_paths")):
        return 0
    client = cast(FactsGitHub, github)
    H = _h()
    at = now or H.now()
    with store.read() as conn:
        wanted = facts_wanted(conn, at)
        seen_keys = {(str(w["repo"]).lower(), int(w["number"])) for w in wanted}
        remaining = max(0, FACTS_BATCH - len(wanted))
        summaries = (
            [
                w
                for w in file_summaries_wanted(conn, at, limit=remaining + len(seen_keys))
                if (str(w["repo"]).lower(), int(w["number"])) not in seen_keys
            ][:remaining]
            if remaining > 0
            else []
        )
    started = time.monotonic()
    saved = 0
    for want in [*wanted, *summaries]:
        repo, number, head = str(want["repo"]), int(want["number"]), str(want["head_sha"])
        failed = False
        for kind in ("labels", "paths"):
            if not want[kind]:
                continue
            if time.monotonic() - started > budget_s:
                return saved
            version = GS.version_now()
            try:
                read = client.read_pr_labels(repo, number) if kind == "labels" else client.pr_paths(repo, number, head)
            except Exception as exc:  # noqa: BLE001 - backed off and asked again on a later pass
                LOG.warning("Reading the %s of %s failed: %s", kind, GS.pr_ref(repo, number), exc)
                read = None
            with store.transaction() as conn:
                if read is None:
                    failed = True
                    _failed(conn, repo, number, version, H.now(), labels=kind == "labels")
                elif kind == "labels":
                    pr = GS.pr(conn, repo, number) or {}
                    meta = labels_meta(
                        read,
                        saved_head=pr.get("head_sha"),
                        head_seen_at=pr.get("head_seen_at"),
                        version=version,
                        now=H.now(),
                    )
                    saved += save_labels(conn, repo, number, meta)
                else:
                    saved += save_paths(conn, repo, number, paths_meta(read, version=version, now=H.now()))
                    if read.get("paths_incomplete"):
                        # Saved failing closed, and backed off: a moved head, a missing base or a partial list is
                        # read again later, never kept as the PR's paths. A list cut at DIFF_FILES_MAX is not.
                        failed = True
                        _failed(conn, repo, number, version, H.now(), labels=False)
        if not failed:
            with store.transaction() as conn:
                found = _fields(conn, repo, number)
                if found and RETRY in found["fields"]:
                    _put(conn, str(found["id"]), RETRY, None)
    return saved
