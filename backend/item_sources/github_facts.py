# pyright: strict
"""Verified facts of a GitHub PR beside its metadata (backend/item_sources/github.py): who applied each label and
whether it came after the PR's newest commit (`labels_meta`), and which paths the PR changes against its base, both
sides of a rename (`paths_meta`). Both live in the PR's `item_metadata.fields`; `save_pr` carries them over and never
writes them.

- Fail closed. A label is `proven` only when GitHub's whole answer came back (no GraphQL error, every label, the add
  event found in the timeline window) and its actor is known. A path list GitHub cut short (`paths_truncated`) counts
  as touching every protected path (`protected_veto`).
- Commit-fresh. `fresh_for_head` is True only when the label's `applied_at` is known and later than `head_commit_at`,
  the latest known time the head could have arrived: its commit date, its force-push, and when Tico first saw it. A
  commit made before the label and pushed after it is therefore never fresh.
- Never stale. A `labeled`, `unlabeled` or `synchronize` webhook marks the saved labels dirty and the PR due
  (`invalidate`); a read that began before that webhook saves with the mark kept, so only a later read clears it.
- Bounded. Facts are read only for the PRs a registered demand names (`register_demand`), at most FACTS_BATCH a pass,
  through a GitHub that has the calls (`FactsGitHub`); with no demand nothing is read.
"""

import json
import logging
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol, cast

from .. import item_metadata as IM

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
LOG = logging.getLogger("tico.github_facts")
SOURCE, PR = "github", "pr"
LABELS, PATHS = "labels_meta", "paths_meta"
INVALIDATING_ACTIONS = ("labeled", "unlabeled", "synchronize")
FACTS_BATCH = 10  # at most this many PRs' facts read per pass
DEMAND_MAX = 200  # at most this many PRs taken from all demands per pass
LABELS_REREAD_S = 300  # saved labels older than this are read again while a demand names the PR
DIFF_FILES_MAX = 300  # GitHub's compare lists at most this many files: a PR at the limit may have more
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
        """What the PR changes at `sha` against where it branched off its base (GitHub's compare, `<base>...<sha>`):
        {base_ref, base_sha, head_sha, files: [{path, previous_path, status}], paths_truncated}."""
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
def _graph_actor(actor: object) -> Row | None:
    found = _obj(actor)
    if not found:
        return None
    return {"login": found.get("login"), "id": found.get("id"), "type": found.get("__typename")}


def labels_read_of(found: Row, errors: str) -> Row:
    """`read_pr_labels`'s answer from GraphQL's pull request (backend/github.py LABELS_READ). Partial when GitHub
    reported an error or left out a part, or the newest commit it lists is not the head."""
    head = str(found.get("headRefOid") or "").lower() or None
    commits = cast("list[object]", _obj(found.get("commits")).get("nodes") or [None])
    commit = _obj(_obj(commits[-1]).get("commit"))
    pushes = cast("list[object]", _obj(found.get("pushes")).get("nodes") or [None])
    push = _obj(pushes[-1])
    pushed_here = str(_obj(push.get("afterCommit")).get("oid") or "").lower() == head and bool(head)
    labels_found, events_found = found.get("labels"), found.get("events")
    labels: list[Row] | None = None
    if isinstance(labels_found, dict):
        nodes = cast("list[object]", _obj(labels_found).get("nodes") or [])
        labels = [{"id": _obj(n).get("id"), "name": _obj(n).get("name")} for n in nodes]
    events: list[Row] | None = None
    if isinstance(events_found, dict):
        events = []
        for raw in cast("list[object]", _obj(events_found).get("nodes") or []):
            node = _obj(raw)
            kind = {"LabeledEvent": "labeled", "UnlabeledEvent": "unlabeled"}.get(str(node.get("__typename") or ""))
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
    return {
        "head_sha": head,
        "head_committed_at": commit.get("committedDate"),
        "head_pushed_at": push.get("createdAt") if pushed_here else None,
        "author": _graph_actor(found.get("author")),
        "labels": labels,
        "labels_complete": labels is not None and not _obj(_obj(labels_found).get("pageInfo")).get("hasNextPage", True),
        "events": events,
        "events_complete": events is not None
        and not _obj(_obj(events_found).get("pageInfo")).get("hasPreviousPage", True),
        "partial": bool(errors) or str(commit.get("oid") or "").lower() != head or labels is None or events is None,
        "errors": errors,
    }


def labels_meta(read: Row, *, saved_head: str | None, head_seen_at: str | None, version: int, now: str) -> Row:
    """`read_pr_labels`'s answer as the saved `labels_meta`: one entry per current label with who applied it and when,
    whether that is after the head arrived (`fresh_for_head`) and whether all of it is known (`proven`). The answer is
    partial, and nothing in it proven, when GitHub reported an error, left out a part, listed only some labels, or
    names another head than the saved one (the metadata has not caught up). `head_seen_at` counts only for that head."""
    head = str(read.get("head_sha") or "").lower() or None
    labels_raw = read.get("labels")
    events_raw = read.get("events")
    same_head = bool(head) and head == str(saved_head or "").lower()
    partial = (
        bool(read.get("partial"))
        or bool(read.get("errors"))
        or not isinstance(labels_raw, list)
        or not isinstance(events_raw, list)
        or not read.get("labels_complete")
        or _when(read.get("head_committed_at")) is None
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
        "author": _actor(read.get("author")),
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
    elif not actor or not actor["login"] or not actor["id"]:
        entry["unproven_reason"] = "unknown_actor"
    elif _when(entry["applied_at"]) is None:
        entry["unproven_reason"] = "unknown_time"
    else:
        entry["proven"] = True
    return entry


def normalized_login(login: object, kind: object = None) -> str:
    """A login as allowlists compare it: trimmed, lower case, and a GitHub App's bot always with its `[bot]` suffix, so
    a person can never pass as a bot of the same name or the other way round."""
    text = str(login or "").strip().lower()
    if str(kind or "") == "Bot" and text and not text.endswith("[bot]"):
        text += "[bot]"
    return text


def _is(actor_id: object, login: str, allowed: set[str], allowed_logins: set[str]) -> bool:
    return (bool(actor_id) and str(actor_id) in allowed) or (bool(login) and login in allowed_logins)


def evaluate_trusted_labels(
    metadata: Row | None, allowed_actors: Iterable[str], blocked_actors: Iterable[str] = ()
) -> list[Row]:
    """The PR's saved labels (`labels_meta`), each with `trusted_reviewer`: proven, applied by an allowed actor (by its
    immutable id, or its `normalized_login`), and not by the PR's author or a blocked actor (the coding bot: no
    self-approval). `current` says the saved labels are for the PR's head and no webhook has made them stale since;
    `trusted_for_head` is all three of trusted_reviewer, current and fresh_for_head. [] when no labels are saved."""
    found = _obj(_obj(metadata).get(LABELS))
    if not found:
        return []
    allowed = {str(a).strip() for a in allowed_actors if str(a).strip()}
    allowed_logins = {normalized_login(a) for a in allowed}
    blocked = {str(a).strip() for a in blocked_actors if str(a).strip()}
    blocked_logins = {normalized_login(a) for a in blocked}
    author = _obj(found.get("author"))
    if author:
        blocked.add(str(author.get("id") or ""))
        blocked_logins.add(normalized_login(author.get("login"), author.get("type")))
    blocked.discard("")
    blocked_logins.discard("")
    head = str(_obj(metadata).get("head_sha") or "").lower()
    current = bool(head) and str(found.get("head_sha") or "") == head and not found.get("dirty")
    out: list[Row] = []
    for raw in cast("list[object]", found.get("labels") or []):
        label = dict(_obj(raw))
        login = normalized_login(label.get("applied_by_login"), label.get("applied_by_type"))
        actor_id = label.get("applied_by_id")
        trusted = (
            bool(label.get("proven"))
            and _is(actor_id, login, allowed, allowed_logins)
            and not _is(actor_id, login, blocked, blocked_logins)
        )
        label["trusted_reviewer"] = trusted
        label["current"] = current
        label["trusted_for_head"] = trusted and current and bool(label.get("fresh_for_head"))
        out.append(label)
    return out


def _fields(conn: "sqlite3.Connection", repo: str, number: int) -> Row | None:
    found = IM.get(conn, SOURCE, PR, _key(repo, number))
    return found if found else None


def _put(conn: "sqlite3.Connection", item_id: str, name: str, value: Row) -> None:
    conn.execute(
        "UPDATE item_metadata SET fields=json_set(COALESCE(fields, '{}'), ?, json(?)) WHERE id=?",
        (f"$.{name}", json.dumps(value), item_id),
    )


def save_labels(conn: "sqlite3.Connection", repo: str, number: int, meta: Row) -> bool:
    """Keep `labels_meta` on the PR's saved metadata, leaving its other fields and its version as they are. False, and
    nothing written, when Tico has no metadata of the PR or a newer read is saved. A webhook that made the labels stale
    after this read began keeps them stale."""
    found = _fields(conn, repo, number)
    if not found:
        return False
    old = _obj(found["fields"].get(LABELS))
    if old and int(old.get("version") or 0) > int(meta.get("version") or 0):
        return False
    meta = dict(meta)
    dirty_version = old.get("dirty_version")
    if dirty_version is not None and int(dirty_version) > int(meta.get("version") or 0):
        meta["dirty"], meta["dirty_version"] = True, int(dirty_version)
    _put(conn, str(found["id"]), LABELS, meta)
    return True


def invalidate(conn: "sqlite3.Connection", repo: str, number: int, action: str, version: int) -> bool:
    """A `pull_request` webhook that can change what the labels prove (`INVALIDATING_ACTIONS`): mark the saved labels
    dirty from `version` on and the PR due, so the next read replaces them, whatever order webhooks came in. Whether
    there were saved labels to mark."""
    if action not in INVALIDATING_ACTIONS:
        return False
    found = _fields(conn, repo, number)
    old = _obj(found["fields"].get(LABELS)) if found else {}
    if not found or not old:
        return False
    marked = max(int(old.get("dirty_version") or 0), int(version))
    _put(conn, str(found["id"]), LABELS, {**old, "dirty": True, "dirty_version": marked})
    IM.mark_due(conn, SOURCE, PR, str(found["item_key"]))
    return True


# ----------------------------------------------------------------------------- paths
def changed_files(files: object) -> tuple[list[Row], bool]:
    """([{path, previous_path, status}], paths_truncated) of GitHub's compare `files`. Truncated, failing closed, when
    the list is missing, at GitHub's limit, or has an entry with no path."""
    if not isinstance(files, list):
        return [], True
    listed = cast("list[object]", files)
    truncated = len(listed) >= DIFF_FILES_MAX
    out: list[Row] = []
    for raw in listed:
        found = _obj(raw)
        path = str(found.get("filename") or "")
        if not path:
            truncated = True
            continue
        previous = str(found.get("previous_filename") or "") or None
        out.append({"path": path, "previous_path": previous, "status": str(found.get("status") or "") or None})
    return out, truncated


def paths_read_of(compare: object, base_ref: str | None, sha: str) -> Row:
    """`pr_paths`'s answer from GitHub's compare of the PR's base branch with `sha`: where it branched off
    (`merge_base_commit`) is the base it is keyed by."""
    body = _obj(compare)
    files, truncated = changed_files(body.get("files"))
    base_sha = str(_obj(body.get("merge_base_commit")).get("sha") or "").lower() or None
    return {
        "base_ref": base_ref,
        "base_sha": base_sha,
        "head_sha": str(sha).lower(),
        "files": files,
        "paths_truncated": truncated or not base_sha,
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
    }


def save_paths(conn: "sqlite3.Connection", repo: str, number: int, meta: Row) -> bool:
    """Keep `paths_meta` on the PR's saved metadata, leaving its other fields and version as they are. False when Tico
    has no metadata of the PR or a newer read is saved."""
    found = _fields(conn, repo, number)
    if not found:
        return False
    old = _obj(found["fields"].get(PATHS))
    if old and int(old.get("version") or 0) > int(meta.get("version") or 0):
        return False
    _put(conn, str(found["id"]), PATHS, meta)
    return True


def changed_paths(
    conn: "sqlite3.Connection", repo: str, number: int, head_sha: str, base_sha: str | None = None
) -> Row | None:
    """The saved `paths_meta` of the PR at exactly `head_sha` (and `base_sha` when given), or None when what Tico kept
    is for another commit or there is none."""
    found = _fields(conn, repo, number)
    meta = _obj(found["fields"].get(PATHS)) if found else {}
    if not meta or meta.get("head_sha") != str(head_sha).lower():
        return None
    if base_sha is not None and meta.get("base_sha") != str(base_sha).lower():
        return None
    return meta


_PATTERNS: dict[str, "re.Pattern[str]"] = {}


def _pattern(glob: str) -> "re.Pattern[str]":
    """A path glob as a regular expression: `**` any number of whole directories (none too), `*` and `?` inside one
    name. Case is ignored, failing closed on a checkout that does not tell `.GitHub` from `.github`."""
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
        _PATTERNS[glob] = re.compile("".join(parts), re.IGNORECASE)
    return _PATTERNS[glob]


def _path(value: object) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _all_paths(paths: Iterable[object]) -> list[str]:
    """Each path named: strings as they are; compare files and `paths_meta` files by both their new and old path."""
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
    """Whether saved `paths_meta` must stop a skip: none saved, cut short by GitHub, or touching a protected path."""
    if not meta or meta.get("paths_truncated"):
        return True
    return protected_paths_touched(
        cast("list[object]", meta.get("files") or []) + list(meta.get("paths") or []), patterns
    )


# ----------------------------------------------------------------------------- demand
Demand = Callable[["sqlite3.Connection"], Iterable[tuple[str, int]]]
_DEMANDS: dict[str, Demand] = {}


def register_demand(name: str, demand: Demand) -> None:
    """Name the PRs whose facts are wanted (a stage's skip candidates: first heads, newly linked PRs). `demand` reads the
    caller's snapshot and returns (repo, number) pairs; only those PRs' facts are read, FACTS_BATCH a pass."""
    _DEMANDS[name] = demand


def unregister_demand(name: str) -> None:
    _DEMANDS.pop(name, None)


def demanded(conn: "sqlite3.Connection") -> list[tuple[str, int]]:
    """Every registered demand's PRs, once each whatever the repo's case, at most DEMAND_MAX. A demand that fails is
    logged and left out."""
    seen: set[str] = set()
    out: list[tuple[str, int]] = []
    for name, demand in sorted(_DEMANDS.items()):
        try:
            pairs = list(demand(conn))
        except Exception as exc:  # noqa: BLE001 - one bad demand never stops the others or the re-read
            LOG.warning("The facts demand %s failed: %s", name, exc)
            continue
        for repo, number in pairs:
            ref = f"{str(repo).lower()}#{int(number)}"
            if ref not in seen and len(out) < DEMAND_MAX:
                seen.add(ref)
                out.append((str(repo), int(number)))
    return out


def facts_wanted(conn: "sqlite3.Connection", now: str) -> list[Row]:
    """[{repo, number, head_sha, labels: bool, paths: bool}] of each demanded open PR whose facts are missing or stale:
    labels saved for another head, dirty or older than LABELS_REREAD_S; paths saved for another head. Oldest first."""
    cutoff = _when(_h().shift(now, seconds=-LABELS_REREAD_S))
    out: list[Row] = []
    for repo, number in demanded(conn):
        found = _fields(conn, repo, number)
        fields = found["fields"] if found else {}
        head = str(fields.get("head_sha") or "").lower()
        if not found or fields.get("state") != "open" or not head:
            continue
        labels, paths = _obj(fields.get(LABELS)), _obj(fields.get(PATHS))
        read = _when(labels.get("read_at"))
        want_labels = (
            not labels
            or labels.get("dirty")
            or labels.get("head_sha") != head
            or read is None
            or (cutoff is not None and read < cutoff)
        )
        want_paths = not paths or paths.get("head_sha") != head
        if want_labels or want_paths:
            out.append(
                {
                    "repo": repo,
                    "number": number,
                    "head_sha": head,
                    "labels": bool(want_labels),
                    "paths": bool(want_paths),
                    "seen": str(labels.get("read_at") or ""),
                }
            )
    return sorted(out, key=lambda w: w["seen"])


def refresh_facts(store: Any, github: object, now: str | None = None) -> int:
    """Read the wanted facts (`facts_wanted`), at most FACTS_BATCH PRs a pass, with no transaction held, and save each
    with the version taken before its read. A call GitHub fails is logged and asked again on the next pass; a GitHub
    without the calls reads nothing. Returns how many facts were saved."""
    from . import github as GS

    if not (hasattr(github, "read_pr_labels") and hasattr(github, "pr_paths")):
        return 0
    client = cast(FactsGitHub, github)
    H = _h()
    with store.read() as conn:
        wanted = facts_wanted(conn, now or H.now())[:FACTS_BATCH]
    saved = 0
    for want in wanted:
        repo, number, head = str(want["repo"]), int(want["number"]), str(want["head_sha"])
        if want["labels"]:
            version = GS.version_now()
            try:
                read = client.read_pr_labels(repo, number)
            except Exception as exc:  # noqa: BLE001 - asked again on the next pass
                LOG.warning("Reading the labels of %s failed: %s", GS.pr_ref(repo, number), exc)
                read = None
            if read is not None:
                with store.transaction() as conn:
                    pr = GS.pr(conn, repo, number) or {}
                    meta = labels_meta(
                        read,
                        saved_head=pr.get("head_sha"),
                        head_seen_at=pr.get("head_seen_at"),
                        version=version,
                        now=H.now(),
                    )
                    saved += save_labels(conn, repo, number, meta)
        if want["paths"]:
            version = GS.version_now()
            try:
                found = client.pr_paths(repo, number, head)
            except Exception as exc:  # noqa: BLE001 - asked again on the next pass
                LOG.warning("Reading the paths of %s failed: %s", GS.pr_ref(repo, number), exc)
                continue
            with store.transaction() as conn:
                saved += save_paths(conn, repo, number, paths_meta(found, version=version, now=H.now()))
    return saved
