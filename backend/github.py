"""GitHub keeps the pull requests attached to a task up to date; it never moves the task.

A task carries its pull request as a link (`tico task link`). A link is information only: opening,
merging or closing the PR, a release tag or a deploy changes the link, never the task's status or
step. A person moves the task. The repository's webhook posts here signed with
`TICO_GITHUB_WEBHOOK_SECRET`; nothing else on this path is trusted:

- a pull request opened, merged or closed -> the link is `open`, `draft`, `merged` or `closed`
- checks                            -> nothing per check; one `pr_checks_done` per head (and result) once every check
                                       on it has finished, which backend/rules.py turns into a wake or a note. Checks
                                       left pending are read afresh from GitHub (`refresh_pending_checks`, and a task
                                       read's refresh): a suite with no check run is not pending
- conflicts and reviews             -> specific owner notices grouped within three minutes; a review or comment that is
                                       not from a person is a note (`pr_review`)
- a link armed with `wake_once`     -> one notice when its checks finish (pass or fail), it gets an
                                       approving or change-requesting review, or a release ships it;
                                       then it disarms. It wakes the owner's turn and changes nothing else. Its checks
                                       result is the head's one `pr_checks_done`, never a second wake.
- a review requested or withdrawn   -> that person is on or off the task in `github_review_role`
- a push to main                    -> the commits are recorded, in order, in `main_pushes`
- a branch moved (a merge, a push)  -> the open pull requests based on it are read for conflicts at once (`base_moved`)

A merge queue (`enqueued`, `dequeued`) sets the link's `merge_queue` state. A removal from the queue for any reason but a
merge is read by the maintenance pass first (`_queue_event`, `refresh_queue_removals`), and wakes the owner once when
the pull request is still open. Nothing else about a queued pull request is news.

The last hop is a fact of the deploy, not of GitHub: the release manifest names the commit the
running code was built from (`release.py` writes it from CI), and `ship_deployed` marks a merged
link `shipped` once its merge commit is at or before that commit on main. Only the repository this
release came from ships that way; a merged link in another repository stays `merged`. A release that
contains the merge and then its revert (a change dropped after QA failed) does not ship it: GitHub is
asked whether the pull request's own lines are still there at the release commit (`change_kept`).
"""

import asyncio
import base64
import hashlib
import hmac
import itertools
import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Request, Response

from . import api_routing
from . import hubdb as H
from .batch_work import isolated
from .deps import Injected
from .store import Problem
from . import bot_settings as BS
from . import pr_identity as PR
from .item_sources import github_runs as RUNS

PATH = "/api/v2/github/webhook"  # under /api/v2: the runner hostname routes only that prefix
PR_LINK = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?$", re.IGNORECASE)
COMMIT_LINK = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/commit/([0-9a-f]{7,40})/?$", re.IGNORECASE)


def verify(secret, headers, body):
    """The `X-Hub-Signature-256` GitHub sends, checked in constant time. False when unset."""
    if not secret:
        return False
    given = str(headers.get("x-hub-signature-256") or "")
    want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(given, want)


def _links_for(c, url):
    identity = PR.identity(url)
    if not identity:
        return []
    return [
        p
        for p in H._rows(
            c.execute(
                "SELECT * FROM task_links WHERE kind='pr' AND repo=? COLLATE NOCASE AND number=?",
                (f"{identity[1]}/{identity[2]}", identity[3]),
            )
        )
        if PR.same(p, url)
    ]


def _due(c, task, burst):
    # A bot owner's burst goes out on the next flush and the release policy's notice wait coalesces it from then
    # (backend/wake_presets.py); a person's keeps the three-minute burst.
    return H.now() if _bot_owner(task) else burst.get("due") or H.shift(H.now(), seconds=170)


def _save_burst(c, task, burst, **parts):
    from .repositories import save_metadata

    kept = {k: v for k, v in {**burst, **parts, "due": _due(c, task, burst)}.items() if v or k == "due"}
    save_metadata(c, "github-task-wake:" + task["id"], kept)


def queue_wake(c, task, item):
    """Keep one bounded, durable burst per task; the scheduler sends it within three minutes.

    News about a task's pull request is its owner's turn: it starts at once, never held by the notice wait (Product
    #546). The burst also carries `done` (a head's finished checks) and `notes` (reviews that are not a person's), each
    sent as its own message so one can never lift or lower another."""
    from .repositories import metadata

    burst = metadata(c, "github-task-wake:" + task["id"])
    items = burst.get("items", [])
    if item not in items:
        items = (items + [item[:1000]])[-50:]
    # `batch`: the notice-wait mark an earlier build kept on a burst, dropped with the burst's next item.
    _save_burst(c, task, {k: v for k, v in burst.items() if k != "batch"}, items=items)


def queue_note(c, task, item):
    """A review or comment on the pull request that is not from a person: a note for the owner's next run."""
    from .repositories import metadata

    burst = metadata(c, "github-task-wake:" + task["id"])
    notes = burst.get("notes", [])
    if item not in notes:
        notes = (notes + [item[:1000]])[-50:]
    _save_burst(c, task, burst, notes=notes)


def queue_checks_done(c, task, head, result, item, armed):
    """Every check on `head` finished with `result` (pass or fail): the one `pr_checks_done` event for it. `armed` is
    the link's `wake_once`, which the same event answers. A result still waiting to be sent for the same head is
    replaced (a suite GitHub never announced finished late), and keeps an arming it already answered. `at` is when Tico
    had the result: a run that began after it already saw it (rules._no_run_needed)."""
    from .repositories import metadata

    burst = metadata(c, "github-task-wake:" + task["id"])
    older = [d for d in burst.get("done", []) if d["head"] == head]
    done = [d for d in burst.get("done", []) if d["head"] != head]
    armed = armed or any(d.get("armed") for d in older)
    done.append(
        {"head": head, "result": result, "item": item[:1000], "at": H.now(), **({"armed": True} if armed else {})}
    )
    _save_burst(c, task, burst, done=done[-10:])


def _bot_owner(task):
    return str(task.get("owner_id") or "").startswith("bot:")


def fire_once(detail, item):
    """A link armed with `wake_once` gives this result, once: disarm it in the same write that queues it."""
    if not detail.get("wake_once"):
        return False
    detail.pop("wake_once")
    detail["wake_once_fired"] = {"at": H.now(), "item": item[:500]}
    return True


def end_own_snooze(c, task_id, why):
    """Every check on a head finished: a snooze the owner bot set on its own task is how it waits for them, so it ends
    here, as SYSTEM, and the head's `pr_checks_done` wakes it (stress run, Nov 12: "wakes when its checks finish" slept
    40 minutes past them). A snooze anyone else set stays, and so does the owner's while the task waits on a person:
    those results stay notes (`rules._pr_decision`). When the checks passing was the last thing the stage asked, it is
    nobody's turn: the snooze ends all the same and the task moves on at once when the next stage has room, else it
    waits for room like any other (Nov 12: Tico Team's Build tasks sat for hours, snoozed "until checks pass", with
    their checks passed and Review 1 unlimited). True when it ended."""
    from . import task_engine as E

    row = E.task(c, task_id)
    if not row or not E.own_snooze(row):
        return False
    if E.ready_but_snoozed(c, row):
        if not E.move_on_past_own_snooze(c, task_id, why):
            E.unsnooze(c, task_id, E.SYSTEM, why)
        return True
    if E._turn_of(c, {**row, "snooze": None})[0] != row["owner_id"]:
        return False
    E.unsnooze(c, task_id, E.SYSTEM, why, consequence="checks_done")  # `pr_checks_done` is its wake
    return True


# A burst's key, as a half-open range of registry_metadata's key so the lookup seeks its primary key (a LIKE scans it).
WAKE_PREFIX = "github-task-wake:"
WAKE_RANGE = "key>=? AND key<?"
WAKE_BOUNDS = (WAKE_PREFIX, WAKE_PREFIX[:-1] + chr(ord(WAKE_PREFIX[-1]) + 1))


def wakes_due(c, now=None):
    """Whether any PR burst is due now: a read, so a poll with none due takes no write lock (`flush_wakes` checks each
    again under it)."""
    now = now or H.now()
    for _, value in c.execute(f"SELECT key,value FROM registry_metadata WHERE {WAKE_RANGE}", WAKE_BOUNDS):
        try:
            burst = json.loads(value)
        except ValueError:
            return True  # unreadable: flush_wakes decides, as it always did
        if not isinstance(burst, dict) or burst.get("due", "") <= now:
            return True
    return False


def flush_wakes(c):
    """Send each due PR burst independently; keep a failed or blocked notice for retry. A burst is up to three
    messages: its grouped items, its review notes, and one `pr_checks_done` per head that finished."""
    from . import task_engine as E
    from .repositories import metadata

    sent = []
    for row in c.execute(f"SELECT key FROM registry_metadata WHERE {WAKE_RANGE}", WAKE_BOUNDS).fetchall():
        with isolated(c, "github_wake", row["key"], private=True):
            burst = metadata(c, row["key"])
            if burst.get("due", "") > H.now():
                continue
            task = H.task_untagged(c, row["key"].split(":", 1)[1])
            live = bool(task and task["status"] == "open")
            if live and task:
                # Through the engine: one keyed wake per part of the burst, a run only on the owner bot's turn.
                at = H.now()
                if burst.get("items"):
                    E.tell_owner(
                        c,
                        task["id"],
                        "\n".join(burst["items"]),
                        f"github:{at}:items",
                        trigger="pr_checks",
                    )
                if burst.get("notes"):  # reviews that are not a person's: a note for the next run
                    E.tell_owner(c, task["id"], "\n".join(burst["notes"]), f"github:{at}:notes", wake=False)
                if burst.get("done"):
                    end_own_snooze(c, task["id"], burst["done"][-1]["item"])
                for done in burst.get("done", []):
                    E.tell_owner(
                        c,
                        task["id"],
                        done["item"],
                        f"github:checks:{done['head']}:{done['result']}:{at}",
                        refs={
                            "pr_head": done["head"],
                            "pr_result": done["result"],
                            **({"pr_done_at": done["at"]} if done.get("at") else {}),
                            **({"pr_armed": True} if done.get("armed") else {}),
                        },
                        trigger="pr_checks",
                    )
            c.execute("DELETE FROM registry_metadata WHERE key=?", (row["key"],))
            if live and task:
                sent.append(task["id"])
    return sent


def _review_role(c, task, payload, role):
    """Who GitHub asks to review is on the task in `role`, matched by the `github` login on the roster.

    A withdrawn request takes the person off; a request GitHub drops because their review arrived
    leaves them on, so the opened and refresh paths only add."""
    from . import task_roles as TRo

    action, role = str(payload.get("action") or ""), TRo.role_name(role)
    if not role or task["status"] in ("done", "closed"):
        return False
    if action in ("review_requested", "review_request_removed"):
        logins = [(payload.get("requested_reviewer") or {}).get("login")]
    elif action in ("opened", "reopened", "ready_for_review", "refresh"):
        logins = [r.get("login") for r in (payload.get("pull_request") or {}).get("requested_reviewers") or []]
    else:
        return False
    from .views import roster

    by_login = {}
    for p in roster(c)["people"]:
        if p.get("github") and not p.get("hidden"):
            by_login.setdefault(p["github"], []).append(p["id"])
    # A login two people share (a roster from before the profile refused duplicates) names nobody.
    matches = [by_login.get(str(login or "").lower()) or [] for login in logins]
    people = [ids[0] for ids in matches if len(ids) == 1]
    people = [H.human_actor(pid) for pid in people if pid and H.human(c, pid)]
    people = [who for who in people if not H.task_private(c, task) or H.task_private_readable(c, who, task)]
    if not people:
        return False
    have = TRo.roles_of(c, task["id"]).get(role, [])
    want = (
        [who for who in have if who not in people]
        if action == "review_request_removed"
        else have + [who for who in people if who not in have]
    )
    if want == have:
        return False
    return TRo.set_roles(
        c,
        H.TICO_ACTOR,
        task["id"],
        {role: want},
        mover=True,
        note="GitHub review " + ("request withdrawn" if action == "review_request_removed" else "requested"),
    )


# The branch `tico task worktree add` names: tico/<the task's first 8 id characters>-<title slug>.
WORKTREE_BRANCH = re.compile(r"^tico/[0-9a-f]{8}-")


LIVE_PR_STATES = ("open", "draft")


def _settle_branch_prs(c, task_id, repo, branch, number, state, have):
    """A task keeps one live pull request per worktree branch: two open on one head are a race (a bot's own
    `gh pr create` and Tico's draft in the same second), and the earliest is kept. Later live links on the branch are
    removed, and so is `have` (this pull request's own link) when an earlier live one exists. A closed pull request is
    never newly linked to a branch that already has one. Returns whether this pull request may stay or be linked."""
    others = H._rows(
        c.execute(
            "SELECT id,number,coalesce(state,'open') AS state FROM task_links WHERE task_id=? AND kind='pr' "
            "AND lower(repo)=? AND branch=? AND number<>?",
            (task_id, repo.lower(), branch, number),
        )
    )
    if not others:
        return True
    if state == "closed":
        return bool(have)
    live = [o for o in others if o["state"] in LIVE_PR_STATES]
    if state == "open" and (not have or have["state"] in LIVE_PR_STATES):
        if any(o["number"] < number for o in live):
            if have:
                H.task_unlink(c, H.TICO_ACTOR, task_id, have["id"])
            return False
        for o in live:
            H.task_unlink(c, H.TICO_ACTOR, task_id, o["id"])
    return True


def register_worktree_pr(c, pr):
    """A pull request whose head is a task worktree's branch in the same repository belongs to that task: its link is
    registered here, so a worktree whose bot never ran `tico task link` still gets the link its release waits on.
    Returns the ids of the links it made; a fork's branch, another organization's repository or a branch no
    worktree holds registers nothing."""
    url = str(pr.get("html_url") or "").split("?")[0].rstrip("/")
    match = PR_LINK.match(url)
    head = pr.get("head") or {}
    branch = str(head.get("ref") or "")
    if not match or not WORKTREE_BRANCH.match(branch):
        return set()
    repo = f"{match.group(1)}/{match.group(2)}"
    # Only a head GitHub names as this same repository: a missing head repository is a deleted fork, not ours.
    if str((head.get("repo") or {}).get("full_name") or "").lower() != repo.lower():
        return set()
    app = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    if not app or str(app["org"] or "").lower() != match.group(1).lower():
        return set()
    from .item_sources import github as GS

    made = set()
    number = int(match.group(3))
    state = "merged" if pr.get("merged") else "closed" if pr.get("state") == "closed" else "open"
    for row in H._rows(
        c.execute(
            "SELECT id,task_id,detail FROM task_links WHERE kind='worktree' AND repo=? COLLATE NOCASE AND branch=?",
            (repo.lower(), branch),
        )
    ):
        have = c.execute(
            "SELECT id,coalesce(state,'open') AS state FROM task_links WHERE task_id=? AND kind='pr' "
            "AND lower(repo)=? AND number=?",
            (row["task_id"], repo.lower(), number),
        ).fetchone()
        # In Merge only a person links a new PR, and the links the stage queues stay as they are.
        if (
            not GS.queues_now(c, row["task_id"])
            and _settle_branch_prs(c, row["task_id"], repo, branch, number, state, have)
            and not have
        ):
            link = H.task_link(c, H.TICO_ACTOR, row["task_id"], url)
            made.add(link["id"])
            H.event(c, H.TICO_ACTOR, "worktree.pr_registered", row["task_id"], {"url": url, "branch": branch})
        # The branch has its pull request now, however it was found, so an earlier failure to open one is over.
        detail = H._json(row["detail"], {}) or {}
        if detail.pop("pr_error", None):
            c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), row["id"]))
    return made


def health_wait_reason(link, detail):
    """The PR condition whose age Health measures, from the already synced link only."""
    if link.get("state") not in ("open", "draft"):
        return ""
    if link.get("mergeable") == "conflict":
        return "conflict"
    reviewed = (
        detail.get("health_reviewed_head") == detail.get("head_sha")
        if "health_reviewed_head" in detail
        else bool(link.get("review_state"))
    )
    if (
        link.get("state") == "open"
        and link.get("mergeable") == "clean"
        and link.get("checks") == "passing"
        and not reviewed
    ):
        return "review"
    return ""


def record_health_wait(link, detail):
    """Keep the first observation through refreshes; a resolved condition clears its clock."""
    reason = health_wait_reason(link, detail)
    old = detail.get("health_wait") or {}
    head = detail.get("head_sha") or ""
    if not reason:
        detail.pop("health_wait", None)
    elif old.get("reason") != reason or reason == "review" and old.get("head") != head:
        detail["health_wait"] = {"reason": reason, "since": H.now(), "head": head}


# GitHub's `dequeued` payload has a required `reason`. Its schema types the field as a plain string and documents no values:
# octokit's webhook schema and GraphQL's RemovedFromMergeQueueEvent.reason are both String, with no enum. The values below
# are the queue merge's as named for this change, not checked against a delivery. Nothing relies on the list being
# complete: any other reason is read again before its owner is woken (refresh_queue_removals).
MERGE_REASONS = ("merge", "already_merged", "merged")  # compared lower-cased


def _queue_event(detail, action, payload, pr, head):
    """A pull request's merge-queue state (`detail["merge_queue"]`): queued on `enqueued`; on `dequeued`, the reason it was
    taken out. A removal that was not a merge is marked `verify`, and the maintenance pass reads the pull request and wakes
    the owner once if it is still open at this head (refresh_queue_removals). The webhook sends nothing itself."""
    if action == "enqueued":
        detail["merge_queue"] = {"state": "queued", "head": head, "at": H.now()}
        return
    reason = str(payload.get("reason") or "").strip()
    before = detail.get("merge_queue") or {}
    if (before.get("state"), before.get("head"), before.get("reason")) == ("dequeued", head, reason):
        return  # a redelivery of the removal already recorded; its read is pending or done
    detail["merge_queue"] = {"state": "dequeued", "reason": reason, "head": head, "at": H.now()}
    if reason.lower() not in MERGE_REASONS and not pr.get("merged"):
        detail["merge_queue"]["verify"] = True


QUEUE_READS_PER_PASS = 20


def refresh_queue_removals(service):
    """The maintenance pass's read of merge-queue removals that were not merges (`_queue_event` marks them `verify`), on open
    pull requests of active tasks. Each is read from GitHub first: one that has merged or closed is no news here (its closed
    event and reconcile say what happened), and one pushed since the removal is not news about that head. An open pull
    request still at the removed head gets the owner's wake once. A read that fails keeps `verify` for the next pass."""
    with service.store.read() as c:
        app = service.row(c)
        if not app:
            return
        marks = ",".join("?" * len(H.ACTIVE_STATUSES))
        rows = H._rows(
            c.execute(
                "SELECT l.id,l.task_id,l.url,l.repo,l.number,l.detail FROM task_links l "
                "JOIN tasks t ON t.id=l.task_id JOIN repositories r ON lower(r.full_name)=lower(l.repo) "
                "WHERE l.kind='pr' AND l.state='open' AND json_extract(l.detail,'$.merge_queue.verify')=1 "
                "AND l.number IS NOT NULL AND r.reachable=1 "
                f"AND lower(l.repo) LIKE ? AND t.status IN ({marks}) "
                "ORDER BY coalesce(l.updated_at,l.created_at),l.id LIMIT ?",
                (str(app["org"] or "").lower() + "/%", *H.ACTIVE_STATUSES, QUEUE_READS_PER_PASS),
            )
        )
    for r in rows:
        try:
            token, _ = service.mint([r["repo"]], {"pull_requests": "read"})
            response = service._call(
                "GET",
                f"/repos/{quote(r['repo'], safe='/')}/pulls/{r['number']}",
                headers={"Authorization": "Bearer " + token},
            )
            if response.status_code not in (200, 404):
                continue  # still marked: the next pass reads it again
            pr = response.json() if response.status_code == 200 else {"state": "closed"}
        except Exception:
            logging.getLogger("tico.github").exception("Queue removal read failed for %s #%s", r["repo"], r["number"])
            continue
        with service.store.transaction() as c:
            _settle_removal(c, r["id"], pr)


CONFLICT_READS_PER_PASS = 30
CONFLICT_UNKNOWN_MINUTES = 5
CONFLICT_STALE_MINUTES = 30
CONFLICT_RETRY_S = 1800  # a read GitHub refused or that failed waits half an hour, not one 10 s pass
# After a base move GitHub answers `mergeable: null` until it has computed the new answer, which the first read starts:
# a PR still unknown is read again after each of these, about a minute in all, then left to the five-minute read.
RECHECK_AFTER_S = (10, 20, 30)
_conflict_retry = {}  # link id -> monotonic time a failed read may be tried again


def base_moved(c, repo, branch, sha="", *, default_branch="", merged_number=None):
    """`branch` of `repo` moved (a pull request merged into it, the merge queue's merge, any push): GitHub sends no event
    for the other pull requests on it, so each open or draft one on an open task is marked to be read on the next pass
    (`detail.recheck`, read by `refresh_conflicts`). A link whose base is not known yet counts as on the default branch.
    One move is one read per pull request: a mark not yet read is left as it is, and so is one already read for the
    same commit (the merge's webhook, the push and Tico's own merge call all report one move). Returns how many links
    were marked."""
    repo, branch = str(repo or ""), str(branch or "")
    if not repo or not branch:
        return 0
    if not default_branch:
        found = c.execute(
            "SELECT default_branch FROM repositories WHERE lower(full_name)=?", (repo.lower(),)
        ).fetchone()
        default_branch = str((found and found[0]) or "")
    marks = ",".join("?" * len(H.ACTIVE_STATUSES))
    rows = H._rows(
        c.execute(
            "SELECT l.id,l.number,l.detail FROM task_links l JOIN tasks t ON t.id=l.task_id "
            "WHERE l.kind='pr' AND l.state IN ('open','draft') AND lower(l.repo)=? AND l.number IS NOT NULL "
            f"AND t.status IN ({marks}) AND (json_extract(l.detail,'$.base_ref')=? "
            "OR (json_extract(l.detail,'$.base_ref') IS NULL AND ?=?))",
            (repo.lower(), *H.ACTIVE_STATUSES, branch, branch, default_branch),
        )
    )
    now, marked = H.now(), 0
    for link in rows:
        if merged_number is not None and int(link["number"]) == int(merged_number):
            continue
        detail = H._json(link["detail"], {}) or {}
        old = detail.get("recheck") or {}
        if old and (not old.get("tries") or not sha or not old.get("sha") or old["sha"] == sha):
            if sha and not old.get("sha"):
                old["sha"] = sha
                c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link["id"]))
            continue
        detail["recheck"] = {"sha": sha, "at": now, "due": now, "tries": 0}
        c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link["id"]))
        marked += 1
    from .item_sources import github as GS

    # A bot snoozed on the Merge stage may wait for this move ("until #3417 merges"): it is woken now.
    GS.base_moved(c, repo, branch, sha, default_branch=default_branch, merged_number=merged_number)
    return marked


def merged_by_tico(c, repo, number):
    """Tico's own merge call (or its dequeue) found the pull request merged: its base moved (`base_moved`), before the
    merge's webhook says so."""
    found = c.execute(
        "SELECT json_extract(detail,'$.base_ref') FROM task_links WHERE kind='pr' AND repo=? COLLATE NOCASE "
        "AND number=? AND json_extract(detail,'$.base_ref') IS NOT NULL LIMIT 1",
        (str(repo).lower(), int(number)),
    ).fetchone()
    if found:
        return base_moved(c, repo, found[0], merged_number=number)
    default = c.execute("SELECT default_branch FROM repositories WHERE lower(full_name)=?", (str(repo).lower(),))
    branch = (default.fetchone() or [""])[0]
    return base_moved(c, repo, branch, merged_number=number) if branch else 0


def _settle_recheck(c, ids, at, pr):
    """After a base move's read: a known answer (or a PR no longer open) ends the mark; GitHub's `null` (still computing)
    is read again after the next RECHECK_AFTER_S step, and after the last one the mark ends. A link marked again since
    the read (`at` differs: another move) keeps its new mark."""
    known = (
        pr.get("state") != "open" or pr.get("mergeable") is not None or pr.get("mergeable_state") in ("dirty", "clean")
    )
    for link_id in ids:
        found = c.execute("SELECT detail FROM task_links WHERE id=?", (link_id,)).fetchone()
        detail = H._json(found[0] if found else None, {}) or {}
        mark = detail.get("recheck") or {}
        if mark.get("at") != at:
            continue
        tries = int(mark.get("tries") or 0) + 1
        if known or tries > len(RECHECK_AFTER_S):
            detail.pop("recheck", None)
        else:
            detail["recheck"] = {**mark, "tries": tries, "due": H.shift(H.now(), seconds=RECHECK_AFTER_S[tries - 1])}
        c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link_id))


def refresh_conflicts(service: Any) -> int:
    """The maintenance pass's read of open pull requests on open tasks whose mergeability is not known (read again
    after five minutes: GitHub computes it lazily) or has not been read for thirty (a move of the base branch sends no
    pull request event). First come the pull requests whose base branch moved (`base_moved`, due at once, then while
    GitHub still computes): one read per pull request however many links name it. A conflict found wakes the owner
    once per head, as the webhook's would (`pull_request`). At most CONFLICT_READS_PER_PASS pull requests are read per
    pass, the moved ones first, then the longest unread."""
    with service.store.read() as c:
        app = service.row(c)
        if not app:
            return 0
        marks = ",".join("?" * len(H.ACTIVE_STATUSES))
        moved = H._rows(
            c.execute(
                "SELECT l.id,l.url,l.repo,l.number,json_extract(l.detail,'$.recheck.at') AS recheck FROM task_links l "
                "JOIN tasks t ON t.id=l.task_id JOIN repositories r ON lower(r.full_name)=lower(l.repo) "
                "WHERE l.kind='pr' AND l.state IN ('open','draft') AND l.number IS NOT NULL AND r.reachable=1 "
                f"AND lower(l.repo) LIKE ? AND t.status IN ({marks}) "
                "AND json_extract(l.detail,'$.recheck.due')<=? "
                "ORDER BY json_extract(l.detail,'$.recheck.due'),l.id LIMIT ?",
                (str(app["org"] or "").lower() + "/%", *H.ACTIVE_STATUSES, H.now(), 500),
            )
        )
        rows = H._rows(
            c.execute(
                "SELECT l.id,l.url,l.repo,l.number FROM task_links l "
                "JOIN tasks t ON t.id=l.task_id JOIN repositories r ON lower(r.full_name)=lower(l.repo) "
                "WHERE l.kind='pr' AND l.state='open' AND l.number IS NOT NULL AND r.reachable=1 "
                f"AND lower(l.repo) LIKE ? AND t.status IN ({marks}) "
                "AND ((coalesce(l.mergeable,'unknown')='unknown' AND coalesce(l.updated_at,l.created_at)<?) "
                "OR coalesce(l.updated_at,l.created_at)<?) "
                "ORDER BY coalesce(l.updated_at,l.created_at),l.id LIMIT ?",
                (
                    str(app["org"] or "").lower() + "/%",
                    *H.ACTIVE_STATUSES,
                    H.shift(H.now(), minutes=-CONFLICT_UNKNOWN_MINUTES),
                    H.shift(H.now(), minutes=-CONFLICT_STALE_MINUTES),
                    500,  # the backing-off ones are dropped below, so they never fill the pass
                ),
            )
        )
    # A read refreshes the link's updated_at, so it is not due again for half an hour; a failed read writes nothing,
    # so it waits here instead of being read again every pass.
    now = time.monotonic()
    for gone in [k for k, due in _conflict_retry.items() if due <= now]:
        _conflict_retry.pop(gone, None)
    # One read per pull request: the moved ones first, each with the links (and their marks) it settles.
    due = {}
    for r in moved + rows:
        if r["id"] in _conflict_retry:
            continue
        key = (str(r["repo"]).lower(), int(r["number"]))
        entry = due.setdefault(key, {**r, "marks": {}})
        if r.get("recheck"):
            entry["marks"][r["id"]] = r["recheck"]
    read = 0
    for r in list(due.values())[:CONFLICT_READS_PER_PASS]:
        _conflict_retry[r["id"]] = now + CONFLICT_RETRY_S
        pr = None
        try:
            token, _ = service.mint([r["repo"]], {"pull_requests": "read"})
            response = service._call(
                "GET",
                f"/repos/{quote(r['repo'], safe='/')}/pulls/{r['number']}",
                headers={"Authorization": "Bearer " + token},
            )
            if response.status_code == 200:
                pr = response.json()
                pr["html_url"] = r["url"]
        except Exception:
            logging.getLogger("tico.github").exception("Conflict read failed for %s #%s", r["repo"], r["number"])
        if pr is None and not r["marks"]:
            continue
        with service.store.transaction() as c:
            if pr is not None:
                pull_request(
                    c,
                    {"action": "refresh", "pull_request": pr},
                    review_role=service.settings.github_review_role,
                    release_repo=service.settings.release_repo,
                    read_refresh=True,
                )
            # A failed read ends a base move's mark: the half-hour wait above and the stale read take it from there.
            for at in set(r["marks"].values()):
                _settle_recheck(c, [i for i, a in r["marks"].items() if a == at], at, pr or {"state": "unread"})
        if pr is None:
            continue
        _conflict_retry.pop(r["id"], None)
        read += 1
    return read


FINISHED_READS_PER_PASS = 10
FINISHED_LIST_PAGES = 10  # 100 open pull requests a page: a repository with more is not inferred from (below)
FINISHED_LIST_INTERVAL_S = 1800  # list a repository's open PRs at most once every 30 minutes
_finished_retry = {}  # (repo, number) -> monotonic time a failed read may be tried again
_finished_list_due = {}  # (id(service), repo) -> monotonic time this repo's open PRs may be listed again


def _monotonic() -> float:
    return time.monotonic()


def _open_pr_numbers(service, repo):
    """The numbers of `repo`'s open pull requests (drafts included), or None when the list could not be read whole."""
    token, _ = service.mint([repo], {"pull_requests": "read"})
    numbers = set()
    for page in range(1, FINISHED_LIST_PAGES + 1):
        response = service._call(
            "GET",
            f"/repos/{quote(repo, safe='/')}/pulls",
            headers={"Authorization": "Bearer " + token},
            params={"state": "open", "per_page": 100, "page": page},
        )
        if response.status_code != 200:
            return None
        found = response.json() or []
        numbers.update(int(pr["number"]) for pr in found if pr.get("number") is not None)
        if len(found) < 100:
            return numbers
    return None  # more pages than read: absence would prove nothing


def refresh_finished_task_prs(service: Any) -> int:
    """The maintenance pass's check of pull requests still `open` or `draft` on tasks that are no longer open.
    `refresh_conflicts` reads only open tasks, so a link whose task finished first (a duplicate PR closed after the
    one that merged, Engineering #2398) kept its old state when the close's webhook did not land, and Health's
    `aged_prs` went on naming it with a merge to do.

    Every pass lists each such repository's open pull requests (one call a page); a link whose PR is not in the list
    leaves Health in this pass (its wait is cleared), however many there are and however recently it was read. Each of
    those is then read on its own, at most FINISHED_READS_PER_PASS a pass, to write what happened (closed or merged;
    a 404 is closed); the rest are read on later passes. Links naming one pull request are read once. Only the links
    are written: the task is finished, so nobody is woken and nothing is said on it. A failed read waits
    CONFLICT_RETRY_S; a list that could not be read whole changes nothing. Returns how many pull requests were read."""
    with service.store.read() as c:
        app = service.row(c)
        if not app:
            return 0
        marks = ",".join("?" * len(H.ACTIVE_STATUSES))
        rows = H._rows(
            c.execute(
                "SELECT l.id,l.repo,l.number,l.detail FROM task_links l "
                "JOIN tasks t ON t.id=l.task_id JOIN repositories r ON lower(r.full_name)=lower(l.repo) "
                "WHERE l.kind='pr' AND l.state IN ('open','draft') AND l.number IS NOT NULL AND r.reachable=1 "
                f"AND lower(l.repo) LIKE ? AND t.status NOT IN ({marks}) "
                "ORDER BY coalesce(l.updated_at,l.created_at),l.id",
                (str(app["org"] or "").lower() + "/%", *H.ACTIVE_STATUSES),
            )
        )
    if not rows:
        return 0
    now = _monotonic()
    for stale in [k for k, due in _finished_list_due.items() if due <= now]:
        _finished_list_due.pop(stale, None)
    gone = {}  # (repo, number) -> its links, for each pull request no longer open
    listed = []
    for repo in dict.fromkeys(str(r["repo"]).lower() for r in rows):
        list_key = (id(service), repo)
        if list_key in _finished_list_due:
            continue
        listed.append(repo)
        try:
            open_now = _open_pr_numbers(service, repo)
        except Exception:
            logging.getLogger("tico.github").exception("Open PR list failed for %s", repo)
            continue
        if open_now is None:
            continue
        for r in rows:
            if str(r["repo"]).lower() == repo and int(r["number"]) not in open_now:
                gone.setdefault((repo, int(r["number"])), []).append(r)
    for stale in [k for k, due in _finished_retry.items() if due <= now]:
        _finished_retry.pop(stale, None)
    due = [(key, links) for key, links in gone.items() if key not in _finished_retry]
    # Each repo's open PRs are listed at most every FINISHED_LIST_INTERVAL_S. Every gone link leaves Health in this
    # pass (below); reading what happened to more than FINISHED_READS_PER_PASS of them waits for the next listing.
    for repo in listed:
        _finished_list_due[(id(service), repo)] = now + FINISHED_LIST_INTERVAL_S
    if not gone:
        return 0
    with service.store.transaction() as c:
        # Not open on GitHub: Health stops naming it now, before the read below says closed or merged.
        for links in gone.values():
            for r in links:
                if "health_wait" in (H._json(r["detail"], {}) or {}):
                    c.execute(
                        "UPDATE task_links SET detail=json_remove(coalesce(detail,'{}'),'$.health_wait') WHERE id=?",
                        (r["id"],),
                    )
    read = 0
    for (repo, number), links in due[:FINISHED_READS_PER_PASS]:
        try:
            token, _ = service.mint([repo], {"pull_requests": "read"})
            response = service._call(
                "GET",
                f"/repos/{quote(repo, safe='/')}/pulls/{number}",
                headers={"Authorization": "Bearer " + token},
            )
            if response.status_code not in (200, 404):
                _finished_retry[(repo, number)] = now + CONFLICT_RETRY_S
                continue
            pr = response.json() if response.status_code == 200 else {"state": "closed"}
        except Exception:
            logging.getLogger("tico.github").exception("Finished-task PR read failed for %s #%s", repo, number)
            _finished_retry[(repo, number)] = now + CONFLICT_RETRY_S
            continue
        read += 1
        if pr.get("state") == "open" and not pr.get("merged"):
            continue  # reopened since the list: its next list says so
        state = "merged" if pr.get("merged") else "closed"
        with service.store.transaction() as c:
            for r in links:
                c.execute(
                    "UPDATE task_links SET state=?,updated_at=?,pr_sha=coalesce(?,pr_sha),"
                    "pr_merged_at=coalesce(?,pr_merged_at) WHERE id=? AND state IN ('open','draft')",
                    (
                        state,
                        H.now(),
                        pr.get("merge_commit_sha") if state == "merged" else None,
                        (pr.get("merged_at") or H.now()) if state == "merged" else None,
                        r["id"],
                    ),
                )
    return read


def _engine_speaks(c, task_id):
    """Whether the task is on a pipeline stage that waits on GitHub (an item requirement of source `github`: a PR
    open, checks, a merge, a release) or queues
    its PRs (backend/item_sources/github.py). There the engine tells the stage's owner of a removal from the queue, a merge
    (the move on) and a close (the standing it leaves unmet): this module's wakes for those would be a second message
    about the same event, in other words. The webhook saves the engine's metadata first (`_item_metadata`), so a merge
    has already moved the task on to the stage after Merge when this is asked."""
    from . import task_engine
    from .item_sources import github as GS
    from . import task_requirements as R

    row = task_engine.task(c, task_id)
    if not row or not row.get("visit"):
        return False
    if GS.queues_prs(row.get("stage")):
        return True
    return any(r["kind"] == "item" and r.get("source") == GS.SOURCE for r in R.for_visit(c, row["visit"]))


def _settle_removal(c, link_id, pr):
    """Clear a removal's `verify`. A pull request still open at the removed head wakes its owner once."""
    found = H._rows(c.execute("SELECT id,task_id,url,number,detail FROM task_links WHERE id=?", (link_id,)))
    if not found:
        return
    link = found[0]
    detail = H._json(link["detail"], {}) or {}
    queue = detail.get("merge_queue") or {}
    if not queue.get("verify"):
        return
    head = str((pr.get("head") or {}).get("sha") or "")
    reason = str(queue.get("reason") or "")
    queue.pop("verify", None)
    detail["merge_queue"] = queue
    c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link_id))
    moved = pr.get("merged") or pr.get("state") != "open" or (bool(queue.get("head")) and head != queue["head"])
    if moved:
        return
    task = H.task_untagged(c, link["task_id"])
    H._task_event(c, task["id"], H.TICO_ACTOR, "merge_queue_failed", None, f"{link['url']}@{head}", reason)
    if _engine_speaks(c, link["task_id"]):
        return
    queue_wake(
        c,
        task,
        f"Removed from the merge queue ({reason or 'unknown'}) at {(head or 'unknown')[:12]}: fix and merge again",
    )


def pull_request(c, payload, review_role="", release_repo="", *, read_refresh=False):
    pr = payload.get("pull_request") or {}
    url = str(pr.get("html_url") or "").split("?")[0].rstrip("/")
    action = str(payload.get("action") or "")
    registered = set() if read_refresh else register_worktree_pr(c, pr)
    links = _links_for(c, url)
    merged = []  # the links this event merged for the first time (_merge_wakes)
    for link in links:
        task = H.task_untagged(c, link["task_id"])
        if not task:
            continue
        state = (
            "merged"
            if pr.get("merged")
            else (
                "closed"
                if pr.get("state") == "closed" or action == "closed"
                else "draft"
                if pr.get("draft") or action == "converted_to_draft"
                else "open"
            )
        )
        if link["state"] == "shipped" and state == "merged":
            state = "shipped"
        detail = H._json(link.get("detail"), {}) or {}
        detail.pop("qa_default_pending", None)
        head_sha = (pr.get("head") or {}).get("sha")
        new_head = head_sha and detail.get("head_sha") != head_sha
        mergeable = "unknown" if action == "synchronize" or new_head else link.get("mergeable") or "unknown"
        if action in ("opened", "reopened", "synchronize", "ready_for_review", "refresh"):
            if pr.get("mergeable") is False or pr.get("mergeable_state") == "dirty":
                mergeable = "conflict"
            elif pr.get("mergeable") is True or pr.get("mergeable_state") == "clean":
                mergeable = "clean"
        match = PR_LINK.match(url)
        # A GitHub event is activity for the stale-PR find; an internal refresh of the PR's state is not.
        activity = H.now() if action != "refresh" else link.get("activity_at")
        c.execute(
            "UPDATE task_links SET state=?,mergeable=?,repo=?,number=?,branch=?,updated_at=?,activity_at=?,"
            "pr_sha=coalesce(?,pr_sha),pr_merged_at=coalesce(?,pr_merged_at) WHERE id=?",
            (
                state,
                mergeable,
                match.group(1) + "/" + match.group(2) if match else None,
                int(match.group(3)) if match else pr.get("number"),
                (pr.get("head") or {}).get("ref"),
                H.now(),
                activity,
                pr.get("merge_commit_sha") if state == "merged" else None,
                pr.get("merged_at") or H.now() if state == "merged" else None,
                link["id"],
            ),
        )
        author = str((pr.get("user") or {}).get("login") or "").lower()
        if author:
            detail["author_login"] = author
        base_ref = str((pr.get("base") or {}).get("ref") or "")
        if base_ref:
            detail["base_ref"] = base_ref  # the branch whose moves send this PR's mergeability to be read (base_moved)
        if pr.get("mergeable_state"):
            detail["mergeable_state"] = pr["mergeable_state"]
        elif new_head:
            detail.pop("mergeable_state", None)
        if action != "refresh":
            detail["tracked"] = True
        if head_sha:
            if detail.get("head_sha") != head_sha:
                detail.pop("checks", None)
                detail.pop("checks_dropped", None)
                detail.pop(SUITE_RUNS, None)
                detail.pop(CANCELLED, None)
                detail.pop(READ_ASKED, None)
                detail.pop(REPLACING_JOBS, None)
                detail.pop(JOB_SUITES, None)
                detail.pop(DROPPED_PENDING, None)
                detail.pop("merge_gate", None)  # a new head was never queued: its gate is not the old head's
                detail.pop("head_login", None)
                detail.pop("conflict_head", None)
                detail["health_reviewed_head"] = ""
                c.execute("UPDATE task_links SET checks='pending' WHERE id=?", (link["id"],))
            detail["head_sha"] = head_sha
            login = (
                str((payload.get("sender") or {}).get("login") or "").lower()
                if action == "synchronize"
                else str(payload.get("head_login") or "").lower()
            )
            if login:
                if login == detail.get("author_login"):
                    detail["head_login"] = login
                else:
                    detail.pop("head_login", None)
        wake_once = False
        if (
            state == "merged"
            and link["state"] != "merged"
            and match
            and f"{match.group(1)}/{match.group(2)}".lower() != str(release_repo).lower()
        ):
            # Only the release's own repository ships, so a merge elsewhere is the last result an armed link gets.
            wake_once = fire_once(
                detail,
                f"Merged: {link['title']}; it is not in the repository Tico releases, so no shipped wake follows {url}",
            )
        if action in ("enqueued", "dequeued"):
            _queue_event(detail, action, payload, pr, detail.get("head_sha") or "")
        conflict_head = detail.get("head_sha") or "unknown"
        conflict_wake = mergeable == "conflict" and detail.get("conflict_head") != conflict_head
        # A commit that starts conflicting, or stops at the same commit (its base moved again): news on the Merge stage,
        # where it ends a bot's snooze (item_sources/github.py `mergeable_news`). Clean after a new commit is the push's.
        mergeable_moved = conflict_wake or (mergeable == "clean" and detail.get("conflict_head") == conflict_head)
        if mergeable == "conflict":
            detail["conflict_head"] = conflict_head
        elif mergeable == "clean":
            detail.pop("conflict_head", None)
        record_health_wait(
            {**link, "state": state, "mergeable": mergeable, **({"checks": "pending"} if new_head else {})},
            detail,
        )
        # The merge's one wake (_merge_wakes), recorded with the link: a stale event that reopens the link, and a later
        # reading of the same merge, cannot send it again.
        merge_wake = state == "merged" and link["state"] not in ("merged", "shipped") and not detail.get("merged_wake")
        if merge_wake:
            detail["merged_wake"] = True
        c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link["id"]))
        if merge_wake:
            # One wake per merge per task: an armed link's last result rides on the merge's own wake.
            merged.append({**link, "no_ship": wake_once})
            wake_once = False
            if match and f"{match.group(1)}/{match.group(2)}".lower() == "ticoteam/tico":
                from . import task_effects

                task_effects.engineering_finished(c, task["id"])
        current = c.execute("SELECT * FROM task_links WHERE id=?", (link["id"],)).fetchone()
        changed = [
            field for field in ("state", "repo", "number", "branch", "checks") if current[field] != link.get(field)
        ]
        # GitHub computes unknown mergeability after a push, without a corresponding user action.
        if (
            link.get("mergeable") in ("clean", "conflict")
            and mergeable in ("clean", "conflict")
            and link["mergeable"] != mergeable
        ):
            changed.append("mergeable")
        if new_head:
            changed.append("head")
        if changed and not read_refresh:
            c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task["id"]))
        item = f"{link['title']} {state}" if state != "closed" else f"{link['title']} was closed without merging"
        if mergeable == "conflict":
            item += ": Merge conflict"
        if changed:
            H._task_event(
                c,
                task["id"],
                H.TICO_ACTOR,
                "github",
                f"{link['title']} {link.get('state') or 'unknown'}",
                item,
                f"GitHub: {item} ({', '.join(changed)})",
            )
        if wake_once:
            queue_wake(c, task, detail["wake_once_fired"]["item"])
        if mergeable_moved and match:
            from .item_sources import github as GS

            ref = GS.pr_ref(f"{match.group(1)}/{match.group(2)}", int(match.group(3)))
            if GS.mergeable_news(c, task["id"], ref, str(detail.get("head_sha") or ""), mergeable):
                conflict_wake = False  # that wake says it: no second one from the burst
        if conflict_wake and match:
            from . import pr_conflicts

            # Before Merge a conflict is the bot's that built the PR, not the stage's (a reviewer cannot push): it is
            # woken once per conflicting commit, and the task stays where it is (pr_conflicts).
            pr_key = f"{match.group(1)}/{match.group(2)}#{match.group(3)}".lower()
            if pr_conflicts.tell(c, task["id"], pr_key, conflict_head):
                conflict_wake = False
        closed = state == "closed" and link["state"] != state and link["id"] not in registered
        if closed and not conflict_wake and _engine_speaks(c, task["id"]):
            closed = False
        if closed or conflict_wake:
            # Closed without merging is news; a conflict is a blocker on the bot's own work.
            queue_wake(c, task, item)
        if not read_refresh:
            _review_role(c, task, payload, review_role)
        # A webhook is news; a refresh that read the same pull request again is not (1,250 an hour on a large company).
        if changed or not read_refresh:
            H.event(c, H.TICO_ACTOR, "github.pull_request", task["id"], {"action": action, "url": url})
    _merge_wakes(c, merged, url)
    pr_match = PR_LINK.match(url)
    if action == "closed" and pr_match:
        from .item_sources import github as GS

        # A bot may be snoozed on another task "waiting for #3417 to land": this PR need not be linked to that task.
        repo_name = f"{pr_match.group(1)}/{pr_match.group(2)}"
        GS.named_pr_done(c, repo_name, int(pr_match.group(3)), "merged" if pr.get("merged") else "closed")
    if action == "closed" and pr.get("merged"):
        # The merge moved its base: the other pull requests on it may conflict now, and GitHub tells them nothing.
        repository = payload.get("repository") or {}
        match = PR_LINK.match(url)
        base_moved(
            c,
            repository.get("full_name") or (f"{match.group(1)}/{match.group(2)}" if match else ""),
            (pr.get("base") or {}).get("ref"),
            str(pr.get("merge_commit_sha") or ""),
            default_branch=str(repository.get("default_branch") or ""),
            merged_number=pr.get("number") or (int(match.group(3)) if match else None),
        )
    return {"pr": url, "action": action, "tasks": len(links)}


def _merge_wakes(c, links, url):
    """A linked pull request merged: the bot that has the link's task gets one wake, to carry it on. A person's task is
    not woken (the person sees it), nor a task that is not open or is snoozed (`H._wake`), and a task a merge of this
    pull request already woke through another of its links is not woken again (`github-merge-wake:<task>` records the
    pull requests each task has been woken for). The caller passes only a merge's first reading. Other tasks hear
    nothing: a task waits on the tasks it filed, never on another task's pull request."""
    from .repositories import metadata, save_metadata

    match = PR_LINK.match(url)
    pr_key = f"{match.group(1)}/{match.group(2)}#{match.group(3)}".lower() if match else url.lower()
    for link in links:
        row = H.task_untagged(c, link["task_id"])
        if not row or not H.is_bot(row["owner_id"]) or row["status"] != "open" or _engine_speaks(c, row["id"]):
            continue
        key = "github-merge-wake:" + row["id"]
        woke = metadata(c, key).get("prs", [])
        if pr_key in woke:
            continue
        save_metadata(c, key, {"prs": [*woke, pr_key]})
        said = f"{link['title']} merged: {url}. Carry this task on: say it is done, or close it."
        if link.get("no_ship"):
            said += " It is not in the repository Tico releases, so no shipped wake follows."
        queue_wake(c, row, said)


def release(c, payload, release_repo=""):
    """A release published: nothing waits on it in General (In a release is a requirement of the Engineering pipeline,
    which comes later). A release of the server's release repository, not a draft or a prerelease (a tag with a
    suffix), is `release.published` for the automations and outgoing webhooks, once: `github-release:<repo>@<tag>`
    records it, so GitHub redelivering the webhook fires nothing. The payload names the release, never a task."""
    from .repositories import metadata, save_metadata

    rel = payload.get("release") or {}
    tag = str(rel.get("tag_name") or "")
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    published = payload.get("action") == "published" and not rel.get("draft")
    action = "published" if published else payload.get("action")
    if published and tag and "-" not in tag and repo and repo.lower() == str(release_repo or "").lower():
        target = f"{repo}@{tag}"
        key = "github-release:" + target.lower()
        if not metadata(c, key):
            save_metadata(c, key, {"at": H.now()})
            facts = {"release": tag, "repository": repo, "url": str(rel.get("html_url") or "")}
            H.hook(c, "release.published", target, lambda: facts, H.TICO_ACTOR, revision=0)
    return {"release": tag, "action": action, "woken": []}


def _own_comment(c, task, payload, key, detail):
    login = str(((payload.get(key) or {}).get("user") or {}).get("login") or "").lower()
    if not login:
        return False
    author = str(((payload.get("pull_request") or {}).get("user") or {}).get("login") or "").lower()
    author = author or str(detail.get("author_login") or "").lower()
    head_login = str(detail.get("head_login") or "").lower()
    app = c.execute("SELECT slug FROM github_app LIMIT 1").fetchone()
    config = BS.one(c, H.actor_id(task["owner_id"]))
    bot_login = (H._json(config[0], {}) or {}).get("github_login", "") if config else ""
    via_app = (payload.get(key) or {}).get("performed_via_github_app") or {}
    return (
        app
        and str(via_app.get("slug") or "").lower() == str(app[0]).lower()
        or login
        in {
            author,
            str(bot_login).lower(),
            head_login if head_login == author else "",
            (str(app[0]) + "[bot]").lower() if app else "",
        }
    )


def by_person(c, payload, key):
    """Whether a review or comment on a pull request came from a person: a login that is not a GitHub App's (`[bot]`,
    or posted through an App), and not a bot's own `github_login`. Everything else is a bot's, which is news."""
    obj = payload.get(key) or {}
    login = str((obj.get("user") or {}).get("login") or "").lower()
    if not login or login.endswith("[bot]") or obj.get("performed_via_github_app"):
        return False
    return not c.execute(
        f"SELECT 1 FROM bot_config bc {BS.JOIN} WHERE lower(s.github_login)=? LIMIT 1", (login,)
    ).fetchone()


def _suite_key(suite, run):
    """One key per check suite: an App such as GitHub Actions makes one suite per workflow."""
    slug = str((suite.get("app") or run.get("app") or {}).get("slug") or "Checks")
    return ("suite:" + slug[:150] + (f"#{suite['id']}" if suite.get("id") else ""))[:200]


def _check_state(result, description=""):
    """One check's result as the link keeps it: passing, skipped, pending, approval, cancelled or failing. A cancelled
    (or stale) run failed nothing: GitHub cancels the older duplicate of a concurrency group, or someone did by hand. A
    run waiting for an approval, one that ended `action_required`, and a pending status whose `description` says so
    (item_sources.github.says_approval) wait for someone to approve them: approval, never "Checks failed", which would
    send the owner hunting for a bug, and never a finished head (`_finish`); Checks pass says it needs approval."""
    from .item_sources.github import says_approval

    if result in ("waiting", "action_required") or (result == "pending" and says_approval(str(description or ""))):
        return "approval"
    return (
        "passing"
        if result in ("success", "neutral")
        else "skipped"
        if result == "skipped"
        else "cancelled"
        if result in ("cancelled", "stale")
        else ("pending" if result in ("pending", "queued", "in_progress", "requested") else "failing")
    )


# A link's `detail` key: {suite key: names of the check runs seen in that suite}, so a cancelled suite is superseded
# only by a newer run of the same workflow (`_counted`). GitHub Actions makes one suite per workflow run, and a check
# suite names no workflow, so its runs' names are what tie two suites to one workflow.
SUITE_RUNS = "suite_runs"
SUITE_RUN_NAMES = 20  # names kept per suite: one shared name is enough to tie two suites

# The state of an Actions suite that replaced an older run of its workflow and is still going, as a fresh read stores it
# (`read_checks`). It counts as pending (`_counted`) until the suite's own end replaces it.
REPLACING = "replacing"

# A link's `detail` key: {suite key: {job: state}} for each `REPLACING` suite. Its jobs stay out of the checks by name,
# where another workflow's job can have the same one, until the suite ends (`_settle_jobs`).
REPLACING_JOBS = "replacing_jobs"


def _hold_job(jobs, suite_key, name, state):
    """Keep one job's state with its REPLACING suite: at most CHECKS_KEPT a suite, and a red one always."""
    held = jobs.setdefault(suite_key, {})
    if name in held or len(held) < CHECKS_KEPT or state in RUNS.RED:
        held[name] = state


def _set_jobs(detail, jobs):
    if jobs:
        detail[REPLACING_JOBS] = jobs
    else:
        detail.pop(REPLACING_JOBS, None)


def _settle_jobs(detail, checks, jobs, suite_key):
    """A REPLACING suite ended: its jobs join the checks by name."""
    for name, state in (jobs.pop(suite_key, None) or {}).items():
        _put_job(detail, checks, name, state, suite_key)


# A link's `detail` key: {job key: [suite key, check run id]} for each stored job in a `HELD` state. Two workflows can
# each have a job of one name, which only the suite tells apart. A cancelled one is kept apart (`CANCELLED`).
JOB_SUITES = "job_suites"
HELD = ("failing", "approval")


def _held_key(suite_key, run_id, name):
    """Where a job's result stays once other news of that name takes its plain key."""
    return f"held:{suite_key or ''}/{run_id or 0}/{name}"


def _held(key):
    """(suite key, check run id, job key) of a `_held_key`, or None."""
    if not key.startswith("held:"):
        return None
    suite, run_id, name = key[5:].split("/", 2)
    return suite, int(run_id), name


def _held_suite(key):
    held = _held(key)
    return held and held[0]


def _clear_held(checks, name, suite_key):
    """Take out the held results that a suite's own job `name` answers for with its news."""
    for key in list(checks):
        held = _held(key)
        if held and (held[0], held[2]) == (suite_key, name):
            del checks[key]


def _put_job(detail, checks, name, state, suite_key, run_id=None):
    """Write one job's news. Another suite's `HELD` result of that name moves to its own key (`_held_key`) and still
    counts, until that suite's own job answers for it."""
    from .item_sources.github import MERGE_OK

    whose = detail.setdefault(JOB_SUITES, {})
    before, (suite, run) = checks.get(name), whose.pop(name, None) or (None, None)
    if name != MERGE_OK and before in HELD and suite and suite != suite_key:
        checks[_held_key(suite, run, name)] = before
    if suite_key:
        _clear_held(checks, name, suite_key)
    checks[name] = state
    if suite_key and state in HELD:
        whose[name] = [suite_key, run_id]


# A link's `detail` key: what GitHub cancelled on the head, {check suite key: {"at": GitHub's time of the last
# cancellation, "runs": {check run id: job key}, "more": some runs are left out, "again": news since then may be of its
# recovery}}. It is apart from the checks, whose keys other news takes and of which a link stores a part (`_kept`). No
# webhook takes an entry out, for none names the workflow attempt it is of: a full read does (`_recovered`).
CANCELLED = "cancelled"

# A link's `detail` key: since when an entry of `CANCELLED` alone keeps the head from passing, which asks
# `refresh_pending_checks` for a read soon.
READ_ASKED = "read_asked"


def _note_cancelled(found, suite_key, at, runs=(), more=False):
    """Note in `found` (`CANCELLED`) that GitHub cancelled the suite, or its check `runs` {id: job key}, at `at`. Past
    CHECKS_KEPT suites, one entry that no read settles stands for the rest: they wait for a new commit."""
    suite_key, at = suite_key or "", str(at or "")
    entry: dict[str, Any] = found.get(suite_key) or {"at": "", "runs": {}}
    known = {**entry["runs"], **{str(run_id or 0): name for run_id, name in dict(runs).items()}}
    newest = sorted(known, key=int)[-SUITE_RUN_NAMES:]
    if suite_key not in found and len(found) >= CHECKS_KEPT:
        found[""] = {"at": "", "runs": {}}
        return
    found[suite_key] = {"at": max(entry["at"], at), "runs": {run_id: known[run_id] for run_id in newest}}
    if more or entry.get("more") or len(known) > len(newest):
        found[suite_key]["more"] = True
    if entry.get("again") and at <= entry["at"]:  # told again
        found[suite_key]["again"] = True


def _note_again(found, suite_runs, suite_key, names, run_id=0):
    """Mark each cancelled entry that news of a check suite, or of its jobs `names`, may be the recovery of: news of the
    same suite, unless the job's check run is older than a cancelled one, and a job of one name in a newer suite of the
    App. It reads pending from then on, never cancelled for the owner to run again, until a full read says."""
    app, _, suite = suite_key.partition("#")
    for key, entry in found.items():
        of, _, older = key.partition("#")
        if key == suite_key:
            again = not run_id or run_id > max(map(int, entry["runs"]), default=0)
        else:
            newer = of == app and suite.isdigit() and older.isdigit() and int(older) < int(suite)
            again = newer and {*entry["runs"].values(), *(suite_runs.get(key) or ())} & set(names)
        if again:
            found[key] = {**entry, "again": True}


def _with_cancelled(checks, found):
    """A head's checks and, each under a key of its own (`_held_key`), what is `CANCELLED` on it."""
    seen = dict(checks)
    for suite_key, entry in (found or {}).items():
        for run_id, name in (entry["runs"] or {0: suite_key or "Checks"}).items():
            seen[_held_key(suite_key, run_id, name)] = "pending" if entry.get("again") else "cancelled"
    return seen


def _recovered(suite_key, entry, suites, checks, runs, jobs_of):
    """Whether a full read proves that a cancelled `entry` of the link was answered. `suites` and `checks` (metadata
    rows) are all that GitHub lists on the head, `runs` its workflow runs and `jobs_of` the jobs of a run's current
    attempt. A suite with a check still going, a time not known and a list that is behind prove nothing.

    For GitHub Actions the last started run of the workflow, the suite's own started again or a newer one, has to have
    finished and passed, with its own jobs the ones listed (`github_runs.proven`), after the cancellation: it started
    later, with later check runs only, or it is a newer run and the cancelled one is listed as of the cancellation. A
    later check run of the same name in the suite proves nothing: one attempt can have two jobs of one name.
    Another App has no attempts: each cancelled check run itself has to be listed as finished, and its suite too."""
    app, _, suite = suite_key.removeprefix("suite:").partition("#")
    own = [check for check in checks if str(check["suite"]) == suite]
    if not entry["at"] or not suite or any(check["state"] in ("pending", "approval") for check in own):
        return False
    if app != RUNS.ACTIONS:
        ended = {str(check["id"]) for check in own if check["state"] in ("success", "failure")}
        listed = next((row for row in suites if str(row.get("id")) == suite), {})
        return (
            not entry.get("more")
            and set(entry["runs"]) <= ended
            and _check_state(listed.get("conclusion") or "pending") in ("passing", "failing")
            and str(listed.get("updated_at") or "") >= entry["at"]
        )
    run = next((row for row in runs if str(row.get("check_suite_id")) == suite), {})
    group = RUNS.group_of(run)
    later = [row for row in runs if group and RUNS.group_of(row) == group and _started(row) >= _started(run)]
    judged = [row for row in later if row.get("status") != "completed" or row.get("conclusion") in RUNS.JUDGED]
    last = max(judged, key=_started, default={})
    if last.get("conclusion") != "success":
        return False
    jobs = jobs_of(last)
    if len(jobs) >= ACTIONS_LISTED or not RUNS.proven(last, jobs, checks):
        return False
    after = _started(last)[0] >= entry["at"]
    after = after and min(int(job["id"]) for job in jobs) > max(map(int, entry["runs"]), default=0)
    return after or last is not run and str(run.get("updated_at") or "") >= entry["at"]


def _started(run):
    return str(run.get("run_started_at") or ""), int(run.get("id") or 0)


def _set_job_suites(detail, whose):
    """Keep whose job each stored `HELD` result is, for the checks the link still stores."""
    kept = {name: suite for name, suite in whose.items() if detail["checks"].get(name) in HELD}
    if kept:
        detail[JOB_SUITES] = kept
    else:
        detail.pop(JOB_SUITES, None)


def _set_cancelled(detail, found, passing=False):
    """Keep what is `CANCELLED` and, while an entry may have recovered and everything else on the head has passed
    (`passing`), since when that asks for a full read. A read that settles nothing leaves the ask as it was."""
    detail.pop(CANCELLED, None)
    if found:
        detail[CANCELLED] = found
    asked = detail.pop(READ_ASKED, None)
    if (passing or asked) and any(entry.get("again") for entry in found.values()):
        detail[READ_ASKED] = asked or H.now()


def _status_key(context):
    """A commit status's key among a head's checks, apart from a check run of the same name: neither answers for the
    other. Tico's own gate keeps its plain name."""
    from .item_sources.github import MERGE_OK

    context = str(context or "Checks")
    return context if context == MERGE_OK else "status:" + context[:200]


# What a key among a head's checks starts with when it is not a check run's name.
KEY_KINDS = ("status:", "suite:", "workflow:", "job:", "old:", "held:")


def _job_key(name):
    """A check run's key among a head's checks: its name, marked `job:` when the name itself reads as another kind of
    key, so a job called `status:lint` never answers for the commit status `lint`."""
    name = str(name or "Checks")[:200]
    return "job:" + name if name.startswith(KEY_KINDS) else name


# A link's `detail` key: its checks are keyed as `_status_key` and `_job_key` say. A link stored before has every check
# under its plain name, where one key can be a job's, a commit status's, a suite's or a workflow's.
OWN_KEYS = "own_keys"


def _own_keys(detail, checks):
    """Key a link stored before `OWN_KEYS` anew, before the first news is written on it. Its keys do not say which kind of
    check each is, so every one that has not passed (failed, cancelled, pending or waiting for approval) is also kept
    under an `old:` key: no news is written there, and only a full read (`apply_checks`) takes it out, by storing the
    head's whole list again."""
    from .item_sources.github import MERGE_OK

    if detail.get(OWN_KEYS):
        return
    detail[OWN_KEYS] = True
    old = dict(checks)
    counted = _counted(old, detail.get(SUITE_RUNS))
    checks.clear()
    for key, state in old.items():
        checks[key if key == MERGE_OK or key.startswith(("suite:", "workflow:")) else _job_key(key)] = state
    checks.update({"old:" + key: state for key, state in counted.items() if state not in ("passing", "skipped")})
    if detail.get(SUITE_RUNS):
        detail[SUITE_RUNS] = {suite: [_job_key(name) for name in names] for suite, names in detail[SUITE_RUNS].items()}


def _add_suite_run(suite_runs, suite_key, name):
    names = suite_runs.setdefault(suite_key, [])
    if name not in names and len(names) < SUITE_RUN_NAMES:
        names.append(name)


def _counted(checks, suite_runs=None):
    """A head's checks without each cancelled suite that a newer suite of the same workflow superseded: a concurrency
    group cancels the older duplicate workflow run when the newer one starts (Nov 12 stress run, I38). The same
    workflow is a newer suite (ids only grow) of the same App with a check run of the same name (`SUITE_RUNS`). A
    suite with no id, or whose runs were never seen, is never superseded: a cancelled workflow is never hidden behind
    another workflow of the same App. Two GitHub Actions workflows can share a job name, so there the suite reads pending
    until a fresh read (`read_checks`) knows its workflow, which keeps no names for a cancelled suite that nothing replaced. A `REPLACING` suite reads pending. Tico's own `tico/merge-ok` is left out too, with the
    suite it ran in: it is the Merge stage's gate, red on every commit the stage did not queue, never a CI result (#395)."""
    from .item_sources.github import MERGE_OK

    suite_runs = suite_runs or {}

    def split(key):
        app, _, sid = key[6:].partition("#")
        return app, int(sid) if sid.isdigit() else 0

    def superseded(key):
        app, sid = split(key)
        names = set(suite_runs.get(key) or ())
        return bool(sid and names) and any(
            other.startswith("suite:")
            and split(other)[0] == app
            and split(other)[1] > sid
            and names & set(suite_runs.get(other) or ())
            for other in checks
        )

    def gate(key):
        return key == MERGE_OK or set(suite_runs.get(key) or ()) == {MERGE_OK}

    counted = {}
    for k, v in checks.items():
        if gate(k):
            continue
        if v == REPLACING:
            v = "pending"
        run = _held_suite(k)
        if run and v in HELD and checks.get(run) == "cancelled" and split(run)[0] != RUNS.ACTIONS and superseded(run):
            continue
        if v == "cancelled" and k.startswith("suite:") and superseded(k):
            if split(k)[0] != RUNS.ACTIONS:
                continue
            v = "pending"
        counted[k] = v
    return counted


def _workflow_key(run):
    return ("workflow:" + str(run.get("name") or "run"))[:200]


def _missing_required(checks, required):
    """The names in `required` (the checks the PR's base branch requires, `_required`) that the head has no check run
    or commit status of, in any state but skipped: a skipped required check never ran. Tico's own `tico/merge-ok` is
    the Merge stage's gate, never missing CI (item_sources.github.missing_required)."""
    from .item_sources.github import MERGE_OK

    return [
        name
        for name in required or ()
        if name != MERGE_OK
        and all(checks.get(key, "skipped") == "skipped" for key in (_job_key(name), _status_key(name)))
    ]


def _required(c, link):
    """The check names a PR link's base branch requires, as the PR's last full read saved them for the base it targets
    now (item_sources.github `required_for`, read by `AppGitHub.required_checks`). None while they are unread (before
    the PR's first full read, or after a retarget), so no head reads passing yet: the PR is marked for a full read on
    the next pass, and that read judges the link again (`recheck_required`). () for a PR Tico keeps no copy of, and
    when GitHub refused the read: the link is judged by its checks alone, and Checks pass holds the task."""
    from . import item_metadata as IM
    from .item_sources import github as GS

    if not link.get("repo") or not link.get("number"):
        return ()
    saved = GS.pr(c, str(link["repo"]), int(link["number"]))
    if not saved:
        return ()
    names = GS.required_for(saved)
    if names is not None:
        return tuple(names)
    if GS.required_refused(saved):
        return ()
    IM.mark_due(c, GS.SOURCE, GS.PR, GS.pr_key(str(saved.get("repo") or link["repo"]), int(link["number"])))
    return None


def recheck_required(c, repo, number, read):
    """Judge each open link of a PR again from its stored copy of the head's checks, once a full read (`read`, the PR's
    saved metadata after it) changed the rules its base branch has (`required_for`): a link that read passing under
    rules that no longer hold waits, and a link held pending while they were unread passes, with its "Checks
    finished", only when the read itself found that head passed (its `checks_state`): a stored copy can be older than
    the read (a missed webhook of a newer, skipped run). A copy that dropped a check is left to its own fresh read
    (`refresh_pending_checks`)."""
    for link in H._rows(
        c.execute(
            "SELECT id,checks,detail FROM task_links "
            "WHERE kind='pr' AND state='open' AND lower(repo)=lower(?) AND number=?",
            (repo, number),
        )
    ):
        detail = H._json(link.get("detail"), {}) or {}
        checks, head = detail.get("checks"), detail.get("head_sha")
        if not isinstance(checks, dict) or not checks or not head or detail.get("checks_dropped"):
            continue
        read_passed = read.get("head_sha") == head and read.get("checks_state") == "success"
        seen = _with_cancelled(checks, detail.get(CANCELLED))
        state = _overall(seen, detail.get(SUITE_RUNS) or {}, _required(c, {**link, "repo": repo, "number": number}))
        if state == "passing" and link.get("checks") != "passing" and not read_passed:
            continue
        apply_checks(c, link["id"], head, dict(checks))


def _overall(checks, suite_runs=None, required=()):
    """A head's checks as one state: failing if any failed, else approval if one waits for someone to approve it, else
    pending if any is still going, else cancelled if one
    was cancelled with no newer run of its workflow after it (`_counted`), else passing. A head whose every check was
    skipped has not been checked (a draft pull request's run skips every job, and nothing on main requires a check), so
    it reads pending: an all-skipped head never reads green. So does a head missing a check its base branch requires
    (`required`), or whose rules are unread (`required` None): PR 6218's PR checks workflow never started, CodeRabbit
    alone passed, and Tico said "passed"."""
    states = set(_counted(checks, suite_runs).values())
    if not ({"failing", "approval", "pending", "cancelled"} & states) and (
        required is None or _missing_required(checks, required)
    ):
        return "pending"
    return (
        "failing"
        if "failing" in states
        else "approval"
        if "approval" in states
        else "pending"
        if "pending" in states or states <= {"skipped"}
        else "cancelled"
        if "cancelled" in states
        else "passing"
    )


def _merge_gate(checks):
    """Where Tico's own `tico/merge-ok` gate stands on a head, kept on the link (`merge_gate`) so the task's PR line can
    show it on its own, never as a CI result (#426): "waiting" while it is red (the task has not reached Merge),
    "signed_off" once the Merge stage queued the head, "none" when the head has no gate run."""
    from .item_sources.github import MERGE_OK

    state = checks.get(MERGE_OK)
    return "signed_off" if state == "passing" else "waiting" if state in ("failing", "pending") else "none"


RECOMPUTED_KEY = "github-checks-recomputed-v1"


def checks_recomputed(c: Any) -> bool:
    """Whether `recompute_stored_checks` has run on this install: a read, so a poll takes no write lock for it after."""
    from . import repositories as R

    return bool(R.metadata(c, RECOMPUTED_KEY))


def recompute_stored_checks(c: Any) -> int | None:
    """Once per install: each open pull request link's checks state rebuilt from its own stored copy, as `_overall`
    reads it now. A link read "failing" before Tico's gate was left out of the state (#395) keeps it until GitHub
    sends news of its head, and a failed link with no pending check is never read again (`refresh_pending_checks`),
    so such a link stayed "failing" with every real check passed (#426). The company App's suites count as the gate's
    (it posts only `tico/merge-ok`), as `pr_signal` keys them. Writes the state and the gate only: no wake, no event,
    no "Checks finished". The company App is read as `_own_app` reads it (the one `github_app` row): an install with no
    row when the pass runs gets no second try, and its gate-only links wait for GitHub's next news of their heads.
    Returns how many links changed, or None when it had run already."""
    from . import repositories as R
    from .item_sources.github import MERGE_OK

    if R.metadata(c, RECOMPUTED_KEY):
        return None
    app = c.execute("SELECT slug FROM github_app LIMIT 1").fetchone()
    own = "suite:" + str(app["slug"]).lower() + "#" if app and app["slug"] else None
    changed = 0
    for link in H._rows(
        c.execute("SELECT id,checks,detail FROM task_links WHERE kind='pr' AND state IN ('open','draft')")
    ):
        detail = H._json(link.get("detail"), {}) or {}
        checks = detail.get("checks")
        if not isinstance(checks, dict) or not checks:
            continue
        suite_runs = dict(detail.get(SUITE_RUNS) or {})
        for key in checks:
            if own and key.lower().startswith(own) and key not in suite_runs:
                suite_runs[key] = [MERGE_OK]
        seen = _with_cancelled(checks, detail.get(CANCELLED))
        state = _with_dropped(_overall(seen, suite_runs), detail.get("checks_dropped"))
        gate = _merge_gate(checks)
        if state == link.get("checks") and detail.get("merge_gate") == gate:
            continue
        detail["merge_gate"] = gate
        _set_suite_runs(detail, suite_runs)
        c.execute("UPDATE task_links SET checks=?,detail=? WHERE id=?", (state, json.dumps(detail), link["id"]))
        changed += 1
    R.save_metadata(c, RECOMPUTED_KEY, {"at": H.now(), "changed": changed})
    return changed


CHECKS_KEPT = 100


def _kept(checks, suite_runs=None, required=()):
    """What a link stores of a head's checks: at most CHECKS_KEPT keys, a replacing run still going (`REPLACING`) and
    every failing one first, then one waiting for approval, pending, cancelled, then the most recently added; and beside
    those, each one that the base branch requires (`_required`), however many others have not passed. A later
    webhook reads the stored copy back, so keeping the checks that decide the state keeps `_overall` of the copy equal to
    the head's own state, even when an early failure or a running check is among the older keys. That holds only while at most CHECKS_KEPT of a head's checks have not
    passed: past that some are left out, and `_dropped` notes the worst. A cancelled suite that a newer one superseded
    (`_counted`) goes first: the newer one can be left out too, and the cancelled one would then count again."""
    if len(checks) <= CHECKS_KEPT:
        return dict(checks)
    counted = _counted(checks, suite_runs)
    keys = [k for k, state in checks.items() if k in counted or state != "cancelled" and not _held_suite(k)]
    # What an older link held (`_own_keys`) stays whatever else arrives: a full read alone takes it out.
    chosen = {k for k in keys if k.startswith("old:")}
    # Left out, a required check would read as one that never ran (`_missing_required`).
    needed = {key for name in required or () for key in (_job_key(name), _status_key(name))}
    for want in (REPLACING, "failing", "approval", "pending", "cancelled", None):
        for k in reversed(keys):
            if len(chosen) >= CHECKS_KEPT:
                break
            if want is None or checks[k] == want:
                chosen.add(k)
    chosen |= needed & set(keys)
    return {k: checks[k] for k in keys if k in chosen}


def _left_out(checks, kept, suite_runs=None):
    """The states of the checks that count for the head and that the stored copy `kept` leaves out."""
    return {state for key, state in _counted(checks, suite_runs).items() if key not in kept}


def _dropped(checks, kept, suite_runs=None):
    """The worst state of a check that has not passed and that the stored copy `kept` leaves out, or None. The copy
    cannot show it, so the link keeps this marker (`checks_dropped`) until a fresh read from GitHub (`apply_checks`)
    stores the head's whole list again: the head reads no better than this while the copy's own checks turn green."""
    return _worst(*_left_out(checks, kept, suite_runs))


def _with_dropped(state, dropped):
    """A head's state as a webhook reads it from the stored copy: the copy's state, or the dropped check's if worse."""
    return _worst(state, dropped) or state


def _set_suite_runs(detail, suite_runs):
    """Keep the run names of at most `CHECKS_KEPT` suites, the newest added last, and none when there are none. A
    suite not in the stored copy keeps its names too: a run's webhook can come before its suite's own."""
    kept_runs = dict(list(suite_runs.items())[-CHECKS_KEPT:])
    if kept_runs:
        detail[SUITE_RUNS] = kept_runs
    else:
        detail.pop(SUITE_RUNS, None)


def _worst(*states):
    """The worst state among `states` that is not a pass: failing, then approval (it never finishes by itself), then
    pending, then cancelled, as `_overall` ranks them; None when none of them is one."""
    return next((s for s in ("failing", "approval", "pending", "cancelled") if s in states), None)


# Whether a check the stored copy leaves out was still going: `checks_dropped` keeps only the worst state, so a running
# check left out beside a dropped failure would read "failing" and could never be seen to finish.
DROPPED_PENDING = "checks_dropped_pending"


def _dropped_pending(checks, kept, suite_runs=None):
    return "pending" in _left_out(checks, kept, suite_runs)


def _set_dropped(detail, dropped, pending=False):
    if dropped:
        detail["checks_dropped"] = dropped
    else:
        detail.pop("checks_dropped", None)
    if dropped and pending:
        detail[DROPPED_PENDING] = True
    else:
        detail.pop(DROPPED_PENDING, None)


def _still_going(detail, *also):
    """Whether the stored copy says a check on the head was still going: one it kept, or one it left out. Tico's own
    gate is not a check that is going (`_counted`). `also`: kept states that count as going too (a read afresh takes
    one waiting for approval, as the periodic read does)."""
    seen = _with_cancelled(detail.get("checks") or {}, detail.get(CANCELLED))
    kept = _counted(seen, detail.get(SUITE_RUNS)).values()
    return (
        any(state in kept for state in ("pending", *also))
        or detail.get("checks_dropped") == "pending"
        or bool(detail.get(DROPPED_PENDING))
    )


def _finish(c, task, link, detail, full, checks):
    """Every check on head `full` has finished: the head's one `pr_checks_done` per result. A redelivery or a re-run that
    ends the same way says nothing new, unless the bot armed the link again to hear that re-run. A head whose only
    non-passing check was cancelled (and not superseded, `_counted`) says so: re-run it, there is no code to fix.
    Returns (head, outcome) either way."""
    counted = _counted(checks, detail.get(SUITE_RUNS))

    def shown(key):
        key = held[2] if (held := _held(key)) else key.removeprefix("old:")
        if key.startswith("suite:"):
            return key[6:].split("#")[0]
        return key.removeprefix("job:" if key.startswith("job:") else "status:")

    def named(state):
        return list(dict.fromkeys(shown(k) for k, v in counted.items() if v == state))

    failed, cancelled = named("failing"), named("cancelled")
    if named("approval") and not failed:
        # Not finished: a check waits for someone to approve it. Checks pass says so and tells the owner
        # (item_sources.github.approval_news); a failure beside it still finishes the head as failed.
        return full, "approval"
    outcome = "fail" if failed else "cancelled" if cancelled else "pass"
    finished = detail.get("checks_done", [])
    if f"{full}:{outcome}" in finished and not detail.get("wake_once"):
        return full, outcome
    detail["checks_done"] = list(dict.fromkeys(finished + [f"{full}:{outcome}"]))[-10:]
    sha = full[:12]
    said = (
        "failed (" + ", ".join(failed) + ")"
        if failed
        else "cancelled, not failed (" + ", ".join(cancelled) + "); re-run them, there is no code to fix"
        if cancelled
        else "passed"
    )
    done = f"Checks finished on {link['title']}: {said} {link['url']}/checks" + (f" at {sha}" if sha else "")
    armed = fire_once(detail, done)
    queue_checks_done(c, task, full, outcome, done, armed)
    return full, outcome


class ReadChecks(dict):
    """`read_checks`' answer: {check key: state}, and `suite_runs` ({suite key: its check runs' names}, `SUITE_RUNS`),
    `jobs` (`REPLACING_JOBS`), `job_suites` (`JOB_SUITES`), `cancelled` (what is `CANCELLED` in it with no recovery) and
    `recovered` (the link's own `CANCELLED` entries that it proves answered, as the read was given them)."""

    def __init__(self, checks, suite_runs, jobs, job_suites=None, cancelled=None, recovered=None):
        super().__init__(checks)
        self.suite_runs = suite_runs
        self.jobs = jobs
        self.job_suites = job_suites or {}
        self.cancelled = cancelled or {}
        self.recovered = recovered or {}


# A check suite GitHub queued for a head that has had no check run for this long never started: an installed App (a
# deploy or monitoring service) gets a suite on every push whether or not it runs anything, and no webhook ever says
# it finished (Dev 646: tico-team-hub, tico-team-bots, vercel and sentry suites queued with zero runs on every head).
STUCK_SUITE_MINUTES = 10


ACTIONS_LISTED = 1000  # rows read of one of GitHub's Actions lists; a longer one is cut there


def _actions(service, repo, path, field, per_page, **params):
    """Every row of one of GitHub's Actions lists, or None when the App may not read it (an installation that has not
    accepted Actions: read, or GitHub's 403). Any other failure, a rate limit too, raises, so the caller keeps what it
    had."""
    from .github_app import rate_limited

    try:
        token, _ = service.mint([repo], {"actions": "read", "metadata": "read"})
    except Problem as problem:
        if problem.code != "github_app_permissions":
            raise
        return None
    found = []
    for page in range(1, ACTIONS_LISTED // per_page + 1):
        response = service._call(
            "GET",
            f"/repos/{quote(repo, safe='/')}/actions/runs{path}",
            headers={"Authorization": "Bearer " + token},
            params={**params, "per_page": per_page, "page": page},
        )
        if response.status_code == 403 and not rate_limited(response):
            return None
        if response.status_code != 200:
            raise GitHubRefused(f"GitHub answered HTTP {response.status_code}")
        got = response.json().get(field) or []
        found.extend(got)
        if len(got) < per_page:
            break
    return found


def _workflow_runs(service, repo, head):
    """The GitHub Actions workflow runs on `head`, or None when the App may not read them: the checks are then judged
    without them."""
    return _actions(service, repo, "", "workflow_runs", 100, head_sha=head)


def _attempt_jobs(service, repo, run):
    """The jobs of the attempt a workflow run is on, as its row says. Forty a page: GitHub answers 502 to a hundred of a
    run started again."""
    path = f"/{int(run['id'])}/attempts/{int(run.get('run_attempt') or 1)}/jobs"
    return _actions(service, repo, path, "jobs", 40) or []


def _settled(service, repo, sha, listed, rows=lambda found: found):
    """A commit's checks (`listed()`), with the check suites a newer workflow run replaced and those runs still going
    (`github_runs.replaced`), all three of one moment. `rows` gives such checks as metadata rows
    (`item_sources.github.run_check`). When a run was replaced, the checks are listed again after the workflow runs, and
    the runs again after those, until the runs say the same on both sides: a newer run that ended, or a finished one
    started again under the same id, changes what the checks hold. A finished run replaces another only when its own jobs
    are the checks listed (`github_runs.proven`). None when `listed` gave none."""

    def listed_runs():
        return _workflow_runs(service, repo, sha) or []  # refused: every run counts

    def proof(run):
        return RUNS.proven(run, _attempt_jobs(service, repo, run), rows(checks))

    checks = listed()
    if checks is None or not RUNS.red(rows(checks)):
        return checks and (checks, set(), [])
    runs = listed_runs()
    for _ in range(4):
        if not RUNS.replaced(runs)[0]:
            return checks, set(), []
        checks = listed()
        if checks is None:
            return None
        before, runs = runs, listed_runs()
        if RUNS.moment(runs) == RUNS.moment(before):
            return checks, *RUNS.replaced(runs, proof)
    raise GitHubRefused(f"GitHub's workflow runs on {repo} kept changing")  # the caller keeps what it had


def read_checks(service, headers, repo, head, cancelled=None):
    """The checks on `head` as GitHub has them now, keyed as `pr_signal` keys them: each check run (the latest per name),
    each commit status (the latest per context) and each check suite, except a suite not completed with no check run
    that has sat `STUCK_SUITE_MINUTES`, which is not pending (a completed one keeps its conclusion, failed or not). None when GitHub's answer is incomplete or there is nothing on the head
    (a fresh read never turns a head with no checks green). A workflow run that a newer run of the same workflow replaced
    is left out, with its suite (`github_runs.replaced`), and the newer one reads `REPLACING` until it ends. When the App
    may not read the workflow runs, every run counts. `cancelled` is what the link holds as `CANCELLED`: the answer says
    which of it, and of what is cancelled in the read, recovered (`_recovered`)."""
    from .item_sources import github as GS

    base = f"/repos/{quote(repo, safe='/')}/commits/{quote(head, safe='')}"

    def pages(path, field):
        rows = []
        for page in range(1, 11):
            response = service._call("GET", base + path, headers=headers, params={"per_page": 100, "page": page})
            if response.status_code != 200:
                return None
            got = response.json().get(field) or []
            rows.extend(got)
            if len(got) < 100:
                return rows
        return None

    def listed():
        found = (
            pages("/check-suites", "check_suites"),
            pages("/check-runs", "check_runs"),
            pages("/status", "statuses"),
        )
        return None if None in found else found

    def actions(suites):
        return {
            s.get("id"): _check_state(s.get("conclusion") or s.get("status") or "pending")
            for s in suites
            if (s.get("app") or {}).get("slug") == RUNS.ACTIONS
        }

    def rows(found):
        suites = [
            {"name": "", "app": RUNS.ACTIONS, "suite": suite, "id": None, "state": state}
            for suite, state in actions(found[0]).items()  # red with no red job too, as for a workflow that never began
        ]
        return suites + [GS.run_check(run, "") for run in found[1]]

    settled = _settled(service, repo, head, listed, rows)
    if settled is None:
        return None
    (suites, runs, statuses), gone, going = settled
    left, recovered = _read_cancelled(service, repo, head, settled[0], gone, cancelled or {})
    suites = [s for s in suites if s.get("id") not in gone]
    runs = [r for r in runs if (r.get("check_suite") or {}).get("id") not in gone]
    states = actions(suites)
    stuck_before = H.parse_ts(H.shift(H.now(), minutes=-STUCK_SUITE_MINUTES))
    checks = {}
    for suite in suites:
        created = H.parse_ts(suite.get("created_at"))
        if (
            suite.get("status") != "completed"
            and not suite.get("latest_check_runs_count")
            and created
            and created <= stuck_before
        ):
            continue
        checks[_suite_key(suite, suite)] = _check_state(suite.get("conclusion") or suite.get("status") or "pending")
    for run in going:  # before its first job too, however long it has been queued
        checks[f"suite:{RUNS.ACTIONS}#{run['suite']}"] = REPLACING
    suite_runs, jobs, whose = {}, {}, {}
    for run in sorted(runs, key=lambda r: int(r.get("id") or 0)):  # listed newest first; the newest of a name stays
        name = _job_key(run.get("name"))
        state = _check_state(run.get("conclusion") or run.get("status") or "pending")
        suite_id = (run.get("check_suite") or {}).get("id")
        key = _suite_key(run["check_suite"], run) if suite_id else None
        if key and checks.get(key) == REPLACING and state != "approval":
            _hold_job(jobs, key, name, state)
        else:
            checks[name] = state
            if key:
                whose[name] = [key, int(run.get("id") or 0)]
        if key and states.get(suite_id) != "cancelled":  # a name would leave it in doubt (`_counted`)
            _add_suite_run(suite_runs, key, name)
    for status in statuses:
        checks[_status_key(status.get("context"))] = _check_state(
            status.get("state") or "pending", status.get("description")
        )
    return ReadChecks(checks, suite_runs, jobs, whose, left, recovered) if checks else None


def _read_cancelled(service, repo, head, listed, gone, cancelled):
    """What is `CANCELLED` in a full read's lists (`listed`: suites, check runs, statuses) and did not recover, and
    those entries of `cancelled`, the link's own, that did. `gone`: the suites a newer run replaced (`_settled`). The
    workflow runs are listed after the checks, so a run started again meanwhile reads as going and proves nothing."""
    from .item_sources import github as GS

    suites, checks, _ = listed
    found = {}
    for run in checks:
        if _check_state(run.get("conclusion") or "pending") == "cancelled" and run.get("name") != GS.MERGE_OK:
            own = run.get("check_suite") or {}
            key = _suite_key(own, run) if own.get("id") else ""
            _note_cancelled(found, key, run.get("completed_at"), {run.get("id"): _job_key(run.get("name"))})
    ended = {_suite_key(s, s): _check_state(s.get("conclusion") or "pending") for s in suites}
    for suite in suites:
        if ended[_suite_key(suite, suite)] == "cancelled":
            _note_cancelled(found, _suite_key(suite, suite), suite.get("updated_at"))
    replaced = {f"suite:{RUNS.ACTIONS}#{suite}" for suite in gone}
    for key in found:
        if key in replaced or ended.get(key) == "pending":
            found[key] = {**found[key], "again": True}
    known = {**found, **cancelled}
    if not known:
        return {}, {}
    actions = any(key.startswith(f"suite:{RUNS.ACTIONS}#") for key in known)
    runs = (_workflow_runs(service, repo, head) or []) if actions else []
    runs = runs if len(runs) < ACTIONS_LISTED else []  # a list cut short proves nothing
    jobs = {}

    def jobs_of(run):
        if run["id"] not in jobs:
            jobs[run["id"]] = _attempt_jobs(service, repo, run)
        return jobs[run["id"]]

    rows = [GS.run_check(run, "") for run in checks]

    def recovered(key, entry):
        return _recovered(key, entry, suites, rows, runs, jobs_of)

    return (
        {key: entry for key, entry in found.items() if not recovered(key, entry)},
        {key: entry for key, entry in cancelled.items() if recovered(key, entry)},
    )


def _fresh_checks(service, repo, head, cancelled=None):
    token, _ = service.mint([repo], {"checks": "read", "statuses": "read"})
    return read_checks(service, {"Authorization": "Bearer " + token}, repo, head, cancelled)


PENDING_READ_EVERY_S = 600  # one fresh read per pending link per ten minutes
PENDING_READS_PER_PASS = 10
# How long a link that asks for a read (`READ_ASKED`) is quiet before it, so that GitHub's lists have caught up.
ASKED_READ_MINUTES = 1
_pending_reads = {}  # (link id, since when it asks for a read) -> monotonic time its next read is due
_pending_lock = threading.Lock()


def refresh_pending_checks(service):
    """The background pass's read of checks that have sat pending with no word from GitHub for `STUCK_SUITE_MINUTES`,
    on open pull requests of active tasks: each is rebuilt from GitHub's current lists (`read_checks`, `apply_checks`),
    so a suite that never started stops holding a green head (Dev 646). A failed head whose stored copy still has a
    pending check is read too: a failure outranks pending, so such a link reads "failing", but the pending suite keeps
    the webhook from finishing the head, and its failed-check hand-off never came (Nov 8, PR 3055). A check waiting
    for approval is unfinished the same way: the read keeps it at approval while it waits, and a missed webhook after
    the approval cannot leave it there. A link whose stored
    copy dropped a non-passing check (`checks_dropped`) is read the same way, so the copy's green cannot stand. So is
    every red link: a newer run of the same workflow may have answered it with its webhooks missed, or a replaced run's
    own webhook may have come late and turned a green head red. A link that only a cancelled check keeps from passing asks
    for the read that settles it (`READ_ASKED`): it is read first, after `ASKED_READ_MINUTES`, then as the others. Reads outside the write, and applies
    a read only to a link nothing wrote while it ran (a webhook's newer check stands); the longest-quiet links first.
    Returns the ids of pending links that left pending."""
    with service.store.read() as c:
        app = service.row(c)
        if not app:
            return []
        marks = ",".join("?" * len(H.ACTIVE_STATUSES))
        rows = H._rows(
            c.execute(
                "SELECT l.id,l.repo,l.number,l.updated_at,l.checks,json_extract(l.detail,'$.head_sha') AS head, "
                f"json_extract(l.detail,'$.{READ_ASKED}') AS asked,json_extract(l.detail,'$.{CANCELLED}') AS cancelled "
                "FROM task_links l "
                "JOIN tasks t ON t.id=l.task_id JOIN repositories r ON lower(r.full_name)=lower(l.repo) "
                "WHERE l.kind='pr' AND l.state='open' AND (l.checks IN ('pending','approval','failing','cancelled') "
                "OR json_extract(l.detail,'$.checks_dropped') IS NOT NULL) "
                "AND l.number IS NOT NULL AND r.reachable=1 "
                f"AND lower(l.repo) LIKE ? AND t.status IN ({marks}) AND coalesce(l.updated_at,l.created_at)<? "
                "AND (asked IS NOT NULL OR coalesce(l.updated_at,l.created_at)<?) "
                "ORDER BY asked IS NULL,coalesce(l.updated_at,l.created_at),l.id LIMIT 200",
                (
                    str(app["org"] or "").lower() + "/%",
                    *H.ACTIVE_STATUSES,
                    H.shift(H.now(), minutes=-ASKED_READ_MINUTES),
                    H.shift(H.now(), minutes=-STUCK_SUITE_MINUTES),
                ),
            )
        )
    now = time.monotonic()
    with _pending_lock:
        listed = {(r["id"], r["asked"]) for r in rows}
        for key in [key for key, at in _pending_reads.items() if key not in listed and at <= now]:
            del _pending_reads[key]
        due = [r for r in rows if r["head"] and _pending_reads.get((r["id"], r["asked"]), 0) <= now]
        due = due[:PENDING_READS_PER_PASS]
        for r in due:
            _pending_reads[r["id"], r["asked"]] = now + PENDING_READ_EVERY_S
    left, read = [], {}
    for r in due:
        key = (r["repo"].lower(), r["head"], r["cancelled"])
        try:
            if key not in read:
                read[key] = _fresh_checks(service, r["repo"], r["head"], H._json(r["cancelled"], {}))
            if read[key]:
                with service.store.transaction() as c:
                    state = apply_checks(c, r["id"], r["head"], read[key], since=r["updated_at"])
                    if r["checks"] == "pending" and state not in (None, "pending"):
                        left.append(r["id"])
        except Exception:
            logging.getLogger("tico.github").exception("Checks read failed for %s #%s", r["repo"], r["number"])
    return left


def apply_checks(c, link_id, head, checks, since=None):
    """Rebuild a PR link's checks from a fresh read (`read_checks`) at the head the link is at now. Checks that leave
    pending this way finish the head as a webhook's last check would (`_finish`).
    Only a full read settles which kind of check each key is (`OWN_KEYS`): the stored copy judged again
    (`recheck_required`) leaves an older link's keys as they were.
    What the link holds as cancelled (`CANCELLED`) stays unless the read proved that very entry answered.
    `since` is the link's updated stamp when the read began: a link written after it (a webhook during the read) keeps
    its checks, which are newer than the read. A failed head whose stored copy had a pending check and whose read has
    none finishes too, though it read "failing" before and after: the pending check is what kept it from finishing.
    Returns the link's checks state, or None when the read no longer applies (another head, a closed PR, a write since)."""
    row = c.execute("SELECT * FROM task_links WHERE id=?", (link_id,)).fetchone()
    link = dict(row) if row else None
    detail = H._json(link.get("detail"), {}) or {} if link else {}
    task = link and H.task_untagged(c, link["task_id"])
    if not checks or link is None or not task or link.get("state") != "open" or detail.get("head_sha") != head:
        return None
    if since is not None and link.get("updated_at") != since:
        return None
    full = isinstance(checks, ReadChecks)
    cancelled = detail.get(CANCELLED) or {}
    if full:
        cancelled = {suite: entry for suite, entry in cancelled.items() if checks.recovered.get(suite) != entry}
        for suite, entry in checks.cancelled.items():
            _note_cancelled(cancelled, suite, entry["at"], entry["runs"], entry.get("more"))
            if suite in cancelled:
                cancelled[suite] = {**cancelled[suite], "again": bool(entry.get("again"))}
    # The state and the failures named come from the whole read; only the stored copy is cut.
    suite_runs = getattr(checks, "suite_runs", None)
    if suite_runs is not None:
        suite_runs = {k: v for k, v in suite_runs.items() if k in checks}
    else:
        suite_runs = detail.get(SUITE_RUNS) or {}
    jobs = getattr(checks, "jobs", detail.get(REPLACING_JOBS) or {})
    whose = getattr(checks, "job_suites", detail.get(JOB_SUITES) or {})
    required = _required(c, link)
    seen = _with_cancelled(checks, cancelled)
    state, kept = _overall(seen, suite_runs, required), _kept(checks, suite_runs, required)
    dropped, dropped_pending = _dropped(checks, kept, suite_runs), _dropped_pending(checks, kept, suite_runs)
    # The stored copy still held a running check (kept or left out): a read that finds none going finishes the head
    # even when its state stays the same.
    counted = _counted(seen, suite_runs)
    held = _still_going(detail) and "pending" not in counted.values()
    # A cancelled check left out keeps the webhooks from finishing the head (`pr_signal`): this read says so, once.
    held = held or (
        state == "cancelled"
        and detail.get("checks_dropped") == "cancelled"
        and f"{head}:cancelled" not in detail.get("checks_done", [])
    )
    if (
        detail.get("checks") == kept
        and link.get("checks") == state
        and detail.get("checks_dropped") == dropped
        and bool(detail.get(DROPPED_PENDING)) == dropped_pending
        and (detail.get(SUITE_RUNS) or {}) == suite_runs
        and (detail.get(REPLACING_JOBS) or {}) == jobs
        and (detail.get(JOB_SUITES) or {}) == {k: v for k, v in whose.items() if kept.get(k) in HELD}
        and (detail.get(CANCELLED) or {}) == cancelled
        and detail.get("merge_gate") == _merge_gate(checks)
        and (detail.get(OWN_KEYS) or not full)
        and not held
    ):
        return state
    detail["checks"] = kept
    _set_job_suites(detail, whose)
    _set_cancelled(detail, cancelled)
    if full:
        detail[OWN_KEYS] = True
    detail["merge_gate"] = _merge_gate(checks)
    _set_suite_runs(detail, suite_runs)
    _set_jobs(detail, jobs)
    _set_dropped(detail, dropped, dropped_pending)
    changed = state != link.get("checks")
    # As the webhook: a head finishes only once no check on it is still going, whatever has failed already.
    finished = state != "pending" and "pending" not in counted.values() and (changed or held)
    if finished:
        _finish(c, task, link, detail, head, seen)
    record_health_wait({**link, "checks": state}, detail)
    c.execute(
        "UPDATE task_links SET checks=?,detail=?,updated_at=? WHERE id=?", (state, json.dumps(detail), H.now(), link_id)
    )
    if changed:
        c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task["id"]))
        H.event(c, H.TICO_ACTOR, "github.checks_read", task["id"], {"url": link["url"], "head": head, "checks": state})
    return state


def _own_app(c, suite):
    """Whether a check suite is the company GitHub App's own, the one that posts `tico/merge-ok`."""
    slug = str((suite.get("app") or {}).get("slug") or "").lower()
    app = c.execute("SELECT slug FROM github_app LIMIT 1").fetchone()
    return bool(slug and app and str(app["slug"]).lower() == slug)


def _signal_of(payload):
    """The part of a signal's payload that carries its state, its commit and the pull requests it names."""
    return payload.get("check_run") or payload.get("check_suite") or payload.get("workflow_run") or payload


def _signal_links(c, event, payload):
    """The PR links a signal is about: the pull requests it names, else the ones whose head it is on."""
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    pr = payload.get("pull_request") or {}
    signal = _signal_of(payload)
    if event == "workflow_run" and (payload.get("action") != "completed" or not payload.get("workflow_run")):
        return []  # only a finished workflow run is news; a started one is a check still going
    prs = signal.get("pull_requests") or ([pr] if pr else [])

    def base_repo(p):
        base = (p.get("base") or {}).get("repo") or {}
        return base.get("full_name") or (
            repo.rsplit("/", 1)[0] + "/" + base["name"] if base.get("name") and "/" in repo else repo
        )

    urls = {
        p.get("html_url") or f"https://github.com/{base_repo(p)}/pull/{p['number']}"
        for p in prs
        if p.get("number") or p.get("html_url")
    }
    links = []
    for url in urls:
        links.extend(_links_for(c, url))
    if event == "status" or event in ("check_run", "check_suite", "workflow_run") and not prs:
        # Fork checks and commit statuses can omit the PR list.
        sha = payload.get("sha") if event == "status" else signal.get("head_sha")
        # A workflow run on a push to main has no PR list either: only an open PR's head is its news, never a
        # merged PR whose head is now main's.
        still_open = " AND state IN ('open','draft')" if event == "workflow_run" else ""
        links = H._rows(
            c.execute(
                "SELECT * FROM task_links WHERE kind='pr' AND repo=? COLLATE NOCASE "
                "AND json_extract(detail,'$.head_sha')=?" + still_open,
                (repo, sha),
            )
        )
    return links


def _signal_matches(c, event, payload):
    """Whether a signal is about anything Tico keeps: a PR link (`pr_signal`), or the PR metadata `GS.webhook` saves or
    marks due. False means neither would write."""
    from . import item_metadata as IM
    from .item_sources import github as GS

    if _signal_links(c, event, payload):
        return True
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    if event == "workflow_run":
        return bool(GS.run_news(c, payload))
    if not repo or event not in ("pull_request_review", "check_run", "status"):
        return False
    if event == "pull_request_review":
        number = int((payload.get("pull_request") or {}).get("number") or 0)
        return bool(number) and IM.linked(c, GS.SOURCE, GS.PR, GS.pr_key(repo, number))
    run = payload.get("check_run") or {}
    sha = payload.get("sha") if event == "status" else run.get("head_sha")
    if GS._open_at_head(c, repo, str(sha or "")):
        return True
    named = (int(p.get("number") or 0) for p in run.get("pull_requests") or [])
    return any((GS.pr(c, repo, number) or {}).get("state") == "open" for number in named if number)


def _signal_cancelled(c, event, signal, name, state, found, suite_runs):
    """What is `CANCELLED` on a link after one signal: its own cancellation noted, and marked when the signal may be of a
    recovery (`_note_again`). Tico's own gate is not a check."""
    from .item_sources.github import MERGE_OK

    found, own = dict(found), signal.get("check_suite") or {}
    if event == "status" or name == MERGE_OK or event == "check_suite" and _own_app(c, signal):
        return found
    if event == "check_run":
        suite, at = _suite_key(own, signal) if own.get("id") else "", signal.get("completed_at")
        run_id, names = int(signal.get("id") or 0), [name]
    else:
        suite = name if event == "check_suite" else f"suite:{RUNS.ACTIONS}#{signal.get('check_suite_id')}"
        at, run_id, names = signal.get("updated_at"), 0, []
    if state != "cancelled":
        _note_again(found, suite_runs, suite, names, run_id)
        return found
    _note_cancelled(found, suite, at, dict.fromkeys([run_id], name) if names else {})
    for other, seen in suite_runs.items():
        if other != suite:  # a newer run can have been heard of first
            _note_again(found, suite_runs, other, seen)
    return found


def pr_signal(c, event, payload):
    """Checks, commit statuses, reviews and review comments update every attached PR."""
    signal = _signal_of(payload)
    links = _signal_links(c, event, payload)
    for link in links:
        task = H.task_untagged(c, link["task_id"])
        if not task:
            continue
        detail = H._json(link.get("detail"), {}) or {}
        fields = {}
        label = link["title"]
        wake, is_review, who_key = False, False, ""
        if event in ("check_run", "check_suite", "status", "workflow_run"):
            if signal.get("head_sha") and detail.get("head_sha") and signal["head_sha"] != detail["head_sha"]:
                continue
            state = _check_state(
                # A run waiting for approval has no conclusion yet: its `status` says so.
                signal.get("conclusion")
                or ("waiting" if signal.get("status") == "waiting" else "")
                or signal.get("state")
                or "pending",
                signal.get("description") if event == "status" else "",
            )
            checks = detail.get("checks", {})
            _own_keys(detail, checks)
            name = (
                _suite_key(signal, signal)
                if event == "check_suite"
                else _workflow_key(signal)
                if event == "workflow_run"
                else _status_key(signal.get("context"))
                if event == "status"
                else _job_key(signal.get("name"))
            )
            # Approval is unfinished too: approved and then green is a finish like pending then green.
            left_pending = checks.get(name) in ("pending", "approval") and state not in ("pending", "approval")
            own = (signal.get("check_suite") or {}) if event == "check_run" else {}
            own_key = _suite_key(own, signal) if own.get("id") else None
            run_id = int(signal.get("id") or 0) or None
            jobs = detail.get(REPLACING_JOBS) or {}
            if own_key and checks.get(own_key) == REPLACING and state != "approval":
                _hold_job(jobs, own_key, name, state)
                _clear_held(checks, name, own_key)
                if checks.get(name) == "approval" and (detail.get(JOB_SUITES) or {}).get(name, [None])[0] == own_key:
                    del checks[name]  # approved: the job goes on
            elif event == "check_run":
                _put_job(detail, checks, name, state, own_key, run_id)
            elif checks.get(name) != REPLACING:
                checks[name] = state
            elif state != "pending":
                checks[name] = state
                _settle_jobs(detail, checks, jobs, name)
            if (
                own
                and own.get("status") != "completed"
                and (signal.get("status") != "completed" or checks.get(_suite_key(own, signal), "pending") == "pending")
            ):
                # A run says its suite is still running even when that suite's `requested` never came here. A run
                # that is still going reopens it (a re-run keeps the suite id); a finished run delivered after its
                # suite completed is a stale snapshot and does not. One a read found replacing an older run stays so.
                if checks.get(_suite_key(own, signal)) != REPLACING:
                    checks[_suite_key(own, signal)] = "pending"
            suite_runs = detail.get(SUITE_RUNS) or {}
            if own.get("id"):
                _add_suite_run(suite_runs, _suite_key(own, signal), name)
            if event == "check_suite" and _own_app(c, signal):
                # The company App posts only `tico/merge-ok`: its suite is the gate's even before its run is seen.
                from .item_sources.github import MERGE_OK

                _add_suite_run(suite_runs, name, MERGE_OK)
            cancelled = _signal_cancelled(c, event, signal, name, state, detail.get(CANCELLED) or {}, suite_runs)
            required = _required(c, link)
            kept = _kept(checks, suite_runs, required)
            dropped = _worst(detail.get("checks_dropped"), _dropped(checks, kept, suite_runs))
            pending = bool(detail.get(DROPPED_PENDING)) or _dropped_pending(checks, kept, suite_runs)
            detail["checks"] = kept
            _set_job_suites(detail, detail.get(JOB_SUITES) or {})
            detail["merge_gate"] = _merge_gate(checks)
            _set_jobs(detail, jobs)
            _set_dropped(detail, dropped, pending)
            _set_suite_runs(detail, suite_runs)
            others = {key: value for key, value in checks.items() if value != "cancelled"}
            waits = _overall(others, suite_runs, required) == "passing"  # for nothing but what is cancelled
            if not waits:
                detail.pop(READ_ASKED, None)
            _set_cancelled(detail, cancelled, waits)
            seen = _with_cancelled(checks, cancelled)
            fields["checks"] = _with_dropped(_overall(seen, suite_runs, required), dropped)
            # One check finishing writes nothing (rule `pr_check`). A suite completes once all of its runs have; a
            # single run or commit status may be one of many. A run or status that finishes after a suite already has
            # can be the last one, so it counts too.
            # Tico's own gate and its App's suite are not CI (`_counted`): one queued that never runs holds nothing.
            counted = _counted(seen, suite_runs)
            suite_done = any(k.startswith("suite:") and v != "pending" for k, v in counted.items())
            if (
                (
                    event == "check_suite"
                    and signal.get("status") == "completed"
                    and state != "pending"
                    or event == "workflow_run"
                    and state != "pending"
                    or event not in ("check_suite", "workflow_run")
                    and left_pending
                    and (suite_done or not any(k.startswith("suite:") for k in counted))
                )
                and "pending" not in counted.values()
                and not set(counted.values()) <= {"skipped"}
                # A head missing a check its base branch requires reads pending (`_overall`): not finished (PR 6218).
                and fields["checks"] != "pending"
                # A copy that dropped a check cannot finish the head green: only its own failure finishes it.
                and (not dropped or "failing" in counted.values())
                # A check the copy left out may still be going: the next fresh read (apply_checks) finishes the head.
                and not _still_going(detail)
            ):
                # GitHub sends a suite's `requested` only to its own App, so a single run or status still pending
                # is often the only sign that another service's checks are not done.
                full = str(signal.get("head_sha") or payload.get("sha") or detail.get("head_sha") or "")
                _finish(c, task, link, detail, full, seen)
        elif event == "pull_request_review":
            state = str((payload.get("review") or {}).get("state") or "").lower()
            if payload.get("action") == "dismissed":
                state = "commented"
            if state not in ("approved", "changes_requested", "commented"):
                continue
            review = payload.get("review") or {}
            review_id = str(review.get("id") or "")
            reviews = detail.get("reviews", {})
            signature = str(payload.get("action") or "") + ":" + state
            fresh = reviews.get(review_id) != signature if review_id else link.get("review_state") != state
            if review_id:
                reviews[review_id] = signature
                detail["reviews"] = dict(list(reviews.items())[-100:])
            fields["review_state"] = state
            if payload.get("action") != "dismissed" and not _own_comment(c, task, payload, "review", detail):
                detail["health_reviewed_head"] = review.get("commit_id") or detail.get("head_sha") or ""
            wake = (
                fresh
                and payload.get("action") != "dismissed"
                and (
                    state == "changes_requested"
                    or state == "commented"
                    and not _own_comment(c, task, payload, "review", detail)
                )
            )
            item = f"Review {state.replace('_', ' ')} on {label}"
            is_review, who_key = True, "review"
            if fresh and payload.get("action") == "submitted" and state in ("approved", "changes_requested"):
                who = str((review.get("user") or {}).get("login") or "")
                done = item + (f" by {who}" if who else "") + " " + str(review.get("html_url") or link["url"])
                if fire_once(detail, done):
                    wake, item, is_review = True, done, False
        else:
            action = payload.get("action")
            if action not in ("created", "deleted"):
                continue
            comment_id = str((payload.get("comment") or {}).get("id") or "")
            comments = detail.get("comments", {})
            if comment_id:
                if action == "created" and comments.get(comment_id) == "created":
                    continue
                if action == "deleted" and comments.get(comment_id) == "deleted":
                    continue
                comments[comment_id] = action
                detail["comments"] = dict(list(comments.items())[-100:])
            fields["pending_comments"] = max(
                0, (link.get("pending_comments") or 0) + (1 if action == "created" else -1)
            )
            wake = action == "created" and not _own_comment(c, task, payload, "comment", detail)
            item = f"{fields['pending_comments']} review comments on {label}"
            is_review, who_key = True, "comment"
        if event in ("pull_request_review", "pull_request_review_comment"):
            fields["activity_at"] = H.now()  # the stale-PR find's clock (automation_actions FIND)
        changed = any(value != link.get(field) for field, value in fields.items())
        record_health_wait({**link, **fields}, detail)
        fields.update(detail=json.dumps(detail), updated_at=H.now())
        if changed:
            c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), task["id"]))
        c.execute(
            "UPDATE task_links SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
            (*fields.values(), link["id"]),
        )
        if wake and is_review and not by_person(c, payload, who_key):
            queue_note(c, task, item)  # a bot's or an App's review is news for the next run, not a wake
        elif wake:
            queue_wake(c, task, item)
    return {"tasks": len({l["task_id"] for l in links})}


def refresh_task_prs(service, task_id):
    """Schedule a bounded refresh; task reads always use the last known state."""
    # A task read serves stored PR state. A background inventory may hold this mutex
    # while reading a large checkout set; scheduling a refresh must never wait for it.
    if not service.lock.acquire(blocking=False):
        return
    try:
        if getattr(service, "pr_refresh_running", False):
            return
        cache = getattr(service, "pr_refresh_cache", {})
        cached = [
            repo + "#" + str(number)
            for (repo, number), entry in cache.items()
            if entry.get("next", 0) > time.monotonic()
        ]
        with service.store.read() as c:
            app = service.row(c)
            if not app:
                return
            sql = (
                "SELECT l.* FROM task_links l JOIN repositories r ON lower(r.full_name)=lower(l.repo) "
                "WHERE l.task_id=? AND l.kind='pr' AND l.number IS NOT NULL AND r.reachable=1 "
                "AND lower(l.repo) LIKE ?"
            )
            args = [task_id, str(app["org"] or "").lower() + "/%"]
            if cached:
                sql += " AND (lower(l.repo)||'#'||l.number) NOT IN (" + ",".join("?" * len(cached)) + ")"
                args.extend(cached)
            links = H._rows(c.execute(sql + " ORDER BY coalesce(l.updated_at,l.created_at),l.id LIMIT 20", args))
        due = list({(l["repo"].lower(), l["number"]): l for l in links}.values())
        if not due:
            return
        service.pr_refresh_running = True
        service.pr_refresh_cache = cache
    finally:
        service.lock.release()

    def refresh():
        try:
            for link in due:
                key = (link["repo"].lower(), link["number"])
                success = False
                try:
                    token, _ = service.mint([link["repo"]], {"pull_requests": "read", "contents": "read"})
                    response = service._call(
                        "GET",
                        f"/repos/{quote(link['repo'], safe='/')}/pulls/{link['number']}",
                        headers={"Authorization": "Bearer " + token},
                    )
                    if response.status_code == 200:
                        pr = response.json()
                        pr["html_url"] = link["url"]
                        head = (pr.get("head") or {}).get("sha")
                        head_login = None
                        if head:
                            try:
                                commit_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name") or link[
                                    "repo"
                                ]
                                commit = service._call(
                                    "GET",
                                    f"/repos/{quote(commit_repo, safe='/')}/commits/{quote(head, safe='')}",
                                    headers={"Authorization": "Bearer " + token},
                                )
                                if commit.status_code == 200:
                                    data = commit.json()
                                    head_login = str(
                                        (data.get("author") or {}).get("login")
                                        or (data.get("committer") or {}).get("login")
                                        or ""
                                    ).lower()
                            except Exception:
                                logging.getLogger("tico.github").debug("Head identity unavailable for %s #%s", *key)
                        # Pending checks, and a copy that dropped a check, are read afresh: a suite that never starts sends
                        # no webhook (Dev 646), and a dropped check's own webhook cannot say the others are green. So is
                        # a failing link that still holds a running check: this refresh moves the link's updated_at, so
                        # task reads every few minutes would keep refresh_pending_checks from ever reading it (PR 3055).
                        # A check waiting for approval is read the same way, for the same reason, and so is a
                        # red link, which a newer run may have answered.
                        checks = None
                        stored = H._json(link.get("detail"), {}) or {}
                        dropped = stored.get("checks_dropped")
                        if (
                            head
                            and (
                                link.get("checks") in ("pending", "approval", "failing", "cancelled")
                                or dropped
                                or _still_going(stored, "approval")
                            )
                            and pr.get("state") == "open"
                        ):
                            try:
                                same = stored.get("head_sha") == head
                                checks = _fresh_checks(
                                    service, link["repo"], head, stored.get(CANCELLED) if same else None
                                )
                            except Exception:
                                logging.getLogger("tico.github").debug("Checks unavailable for %s #%s", *key)
                        with service.store.transaction() as c:
                            current = c.execute(
                                "SELECT updated_at FROM task_links WHERE id=?", (link["id"],)
                            ).fetchone()
                            if not current or current[0] != link.get("updated_at"):
                                success = True
                                continue
                            pull_request(
                                c,
                                {"action": "refresh", "pull_request": pr, "head_login": head_login},
                                review_role=service.settings.github_review_role,
                                release_repo=service.settings.release_repo,
                                read_refresh=True,
                            )
                            if checks:
                                apply_checks(c, link["id"], head, checks)
                        success = True
                except Exception:
                    logging.getLogger("tico.github").exception("PR refresh failed for %s #%s", *key)
                finally:
                    with service.lock:
                        failures = 0 if success else min(cache.get(key, {}).get("failures", 0) + 1, 5)
                        if key not in cache and len(cache) >= 512:
                            cache.pop(next(iter(cache)))
                        cache[key] = {
                            "failures": failures,
                            "next": time.monotonic() + (180 if success else min(300 * 2 ** (failures - 1), 3600)),
                        }
        finally:
            with service.lock:
                service.pr_refresh_running = False

    threading.Thread(target=refresh, name="tico-pr-refresh", daemon=True).start()


def _worktree_detail(service, repo, branch, change):
    """Apply `change(detail)` to every worktree link on this repository branch, in its own write."""
    with service.store.transaction() as c:
        for row in H._rows(
            c.execute(
                "SELECT id,detail FROM task_links WHERE kind='worktree' AND repo=? COLLATE NOCASE AND branch=?",
                (repo.lower(), branch),
            )
        ):
            detail = H._json(row["detail"], {}) or {}
            change(detail)
            c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), row["id"]))


def _pr_error(service, repo, branch, text):
    """A failure the task and the cap view show on the branch's worktrees until its pull request is registered
    (register_worktree_pr clears it); the next pass tries again."""
    _worktree_detail(service, repo, branch, lambda detail: detail.update(pr_error=text))


def _open_draft(service, repo, branch, worktree):
    """A pushed worktree branch with no pull request gets a draft one, so its work is never an orphan. Any failure,
    before GitHub answers too, is recorded with a reason that carries no GitHub text, and the next pass tries again.
    Returns the created pull request as a one-item list, or an empty one."""
    failed = f"Opening a draft pull request for {branch} failed"
    try:
        token = service.mint([repo], {"pull_requests": "write", "contents": "read"})[0]
    except Exception:
        _pr_error(service, repo, branch, failed + " (no GitHub token for it)")
        return []
    try:
        response = service._call(
            "POST",
            f"/repos/{quote(repo, safe='/')}/pulls",
            headers={"Authorization": "Bearer " + token},
            json={
                "title": (worktree.get("title") or branch)[:200],
                "head": branch,
                "base": worktree.get("base") or "main",
                "draft": True,
                "body": "Opened as a draft by Tico at this task branch's first push. Mark it "
                "ready for review (`gh pr ready`) and edit it (`gh pr edit`) when the "
                "work is.",
            },
        )
    except Exception:
        _pr_error(service, repo, branch, failed + " (GitHub did not answer)")
        return []
    if response.status_code != 201:
        _pr_error(service, repo, branch, failed + f" (GitHub {response.status_code})")
        return []
    return [_one_draft(service, repo, branch, response.json(), token)]


def _one_draft(service, repo, branch, mine, token):
    """GitHub accepts two pull requests on one head when both are opened in the same moment (a bot's own
    `gh pr create` racing the draft above). The branch's open pull requests are read again right after: the earliest
    on the same base is kept, and each later one is unlinked from its tasks and then closed with a note, so its close
    is no news to anyone. Returns the kept pull request; a read that fails keeps the new draft."""
    number = mine.get("number")
    if not isinstance(number, int):
        return mine
    auth = {"Authorization": "Bearer " + token}
    path = f"/repos/{quote(repo, safe='/')}"
    try:
        response = service._call(
            "GET",
            path + "/pulls",
            headers=auth,
            params={"head": repo.split("/")[0] + ":" + branch, "state": "open", "per_page": 10},
        )
        listed = response.json() if response.status_code == 200 else []
    except (Problem, ValueError):  # GitHub unreachable, or an answer that is not JSON
        logging.getLogger("tico.github").warning("Reading %s %s after its draft failed", repo, branch)
        return mine
    base = (mine.get("base") or {}).get("ref")
    same = {
        pr["number"]: pr
        for pr in (listed if isinstance(listed, list) else [])
        if isinstance(pr, dict)
        and isinstance(pr.get("number"), int)
        and (pr.get("head") or {}).get("ref") == branch
        and (pr.get("base") or {}).get("ref") == base
    }
    same[number] = mine
    kept = same[min(same)]
    later = sorted(n for n in same if n != kept["number"])
    if not later:
        return mine
    with service.store.transaction() as c:
        for row in H._rows(
            c.execute(
                "SELECT id,task_id FROM task_links WHERE kind='pr' AND lower(repo)=? AND number IN ("
                + ",".join("?" * len(later))
                + ") AND coalesce(state,'open') IN ('open','draft')",
                (repo.lower(), *later),
            )
        ):
            H.task_unlink(c, H.TICO_ACTOR, row["task_id"], row["id"])
    for n in later:
        try:
            service._call(
                "POST",
                f"{path}/issues/{n}/comments",
                headers=auth,
                json={"body": f"Closed by Tico as a duplicate: #{kept['number']} is this branch's pull request."},
            )
            service._call("PATCH", f"{path}/pulls/{n}", headers=auth, json={"state": "closed"})
        except Problem:  # GitHub unreachable: the task already keeps only the earliest
            logging.getLogger("tico.github").warning("Closing duplicate %s #%s failed", repo, n)
    logging.getLogger("tico.github").info(
        "Two pull requests opened on %s %s at once: kept #%s, closed %s", repo, branch, kept["number"], later
    )
    return kept


def _remote_work(service, repo, branch, base, auth):
    """How many commits the branch has on GitHub that its base does not: None when GitHub has no such branch, the
    evidence a missed push webhook leaves behind and the line between a task's own work and a branch only moved to
    newer main."""
    response = service._call(
        "GET",
        f"/repos/{quote(repo, safe='/')}/compare/{quote(base, safe='')}...{quote(branch, safe='')}",
        headers=auth,
        params={"per_page": 1},
    )
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise RuntimeError(f"GitHub {response.status_code}")
    return int(response.json().get("ahead_by") or 0)


def _covered(service, repo, branch, prs, auth):
    """The open pull request of the same task that already holds all of this branch's work, by number, or None. A bot
    that rebases a task's pull request from its own worktree pushes the pull request's branch, and its worktree's
    branch can be pushed too, at the same commit: that is no new work, and a draft for it would be the task's second
    pull request. A pull request whose head is not known yet is read."""
    for number, head in sorted(prs.items()):
        if not head:
            response = service._call("GET", f"/repos/{quote(repo, safe='/')}/pulls/{number}", headers=auth)
            head = (response.json().get("head") or {}).get("sha") if response.status_code == 200 else None
        if head and _remote_work(service, repo, branch, head, auth) == 0:
            return number
    return None


def reconcile_worktree_prs(service):
    """The background repair for the pull request links a worktree's release reads. Unfinished links on any task that
    holds a worktree (closed, declined and never-read tasks too) are read again, and a worktree branch with no link is
    looked up on GitHub, so a missed webhook heals without anyone opening the task; a branch with commits of its own
    and no pull request gets its draft. At most one pass every three minutes and 20 items a pass, shared between
    links and branches with the least recently read first, so neither kind can starve the other. A branch is asked
    again after 15 minutes when it has no pull request, or as soon as a new head is pushed or reported."""
    with service.lock:
        now = time.monotonic()
        if (
            getattr(service, "worktree_reconcile_running", False)
            or getattr(service, "worktree_reconcile_next", 0) > now
        ):
            return
        service.worktree_reconcile_next = now + 180
        cache = service.__dict__.setdefault("worktree_reconcile_cache", {})
        with service.store.read() as c:
            app = service.row(c)
            if not app:
                return
            org = str(app["org"] or "").lower() + "/%"
            held = (
                "EXISTS (SELECT 1 FROM repositories r WHERE lower(r.full_name)=lower({0}.repo) AND r.reachable=1) "
                "AND lower({0}.repo) LIKE ?"
            )
            # Both lists are as long as the worktrees the cap allows, so no row limit can leave one unread.
            links = H._rows(
                c.execute(
                    "SELECT p.* FROM task_links p WHERE p.kind='pr' AND p.number IS NOT NULL "
                    "AND coalesce(p.state,'open') NOT IN ('merged','closed','shipped') AND "
                    + held.format("p")
                    + " AND EXISTS (SELECT 1 FROM task_links w WHERE w.task_id=p.task_id AND w.kind='worktree' "
                    "AND coalesce(w.state,'unknown')<>'removed')",
                    (org,),
                )
            )
            branches = {}
            for w in H._rows(
                c.execute(
                    "SELECT w.repo,w.branch,w.detail,CASE WHEN coalesce(t.private,0)=0 THEN t.title END AS title,"
                    "(SELECT r.default_branch FROM repositories r WHERE lower(r.full_name)=lower(w.repo)) AS base,"
                    "(SELECT json_group_array(json_array(p.number,json_extract(p.detail,'$.head_sha'))) FROM task_links p "
                    "WHERE p.task_id=w.task_id AND p.kind='pr' AND lower(p.repo)=lower(w.repo) AND p.number IS NOT NULL "
                    "AND coalesce(p.state,'open') IN ('open','draft')) AS prs "
                    "FROM task_links w JOIN tasks t ON t.id=w.task_id WHERE w.kind='worktree' "
                    "AND coalesce(w.state,'unknown')<>'removed' AND w.branch LIKE 'tico/%' AND "
                    + held.format("w")
                    + " AND NOT EXISTS (SELECT 1 FROM task_links p WHERE p.task_id=w.task_id AND p.kind='pr' "
                    "AND lower(p.repo)=lower(w.repo) AND p.branch=w.branch)",
                    (org,),
                )
            ):
                b = branches.setdefault((w["repo"], w["branch"]), {**w, "title": None, "heads": set(), "prs": {}})
                b["title"] = min(filter(None, (b["title"], w["title"])), default=None)
                b["prs"].update((n, sha) for n, sha in H._json(w["prs"], []) or [])
                b["heads"].update(H.worktree_heads(H._json(w["detail"], {}) or {}))
            branches = list(branches.values())

        def ready(kind, repo, key, heads=None):
            seen = cache.get((kind, repo, key))
            return not seen or seen["next"] <= now or heads is not None and seen.get("heads") != heads

        def last(item):
            return (cache.get(item[:3]) or {}).get("last", 0)

        prs = sorted(
            (("pr", l["repo"], l["number"], l) for l in links if ready("pr", l["repo"], l["number"])), key=last
        )
        heads = {(b["repo"], b["branch"]): sorted(b["heads"]) for b in branches}
        found = sorted(
            (
                ("branch", b["repo"], b["branch"], b)
                for b in branches
                if WORKTREE_BRANCH.match(b["branch"])
                and ready("branch", b["repo"], b["branch"], heads[(b["repo"], b["branch"])])
            ),
            key=last,
        )
        due = [item for pair in itertools.zip_longest(prs, found) for item in pair if item][:20]
        if not due:
            return
        service.worktree_reconcile_running = True

    def reconcile():
        tokens = {}
        try:
            for kind, repo, key, link in due:
                retry = 900
                started = H.now()
                try:
                    if repo.lower() not in tokens:
                        tokens[repo.lower()] = service.mint([repo], {"pull_requests": "read", "contents": "read"})[0]
                    auth = {"Authorization": "Bearer " + tokens[repo.lower()]}
                    path = f"/repos/{quote(repo, safe='/')}/pulls"
                    if kind == "pr":
                        response = service._call("GET", f"{path}/{key}", headers=auth)
                        found = [response.json()] if response.status_code == 200 else []
                        retry = 180 if response.status_code == 200 else 900
                    else:
                        response = service._call(
                            "GET",
                            path,
                            headers=auth,
                            params={"head": repo.split("/")[0] + ":" + key, "state": "all", "per_page": 10},
                        )
                        if response.status_code != 200:
                            raise RuntimeError(f"GitHub {response.status_code}")
                        found = response.json() if isinstance(response.json(), list) else []
                        retry = 180 if found else 900
                        if not found:
                            known = heads[(repo, key)]
                            ahead = _remote_work(service, repo, key, link["base"] or "main", auth)
                            # What GitHub held when asked covers every head known before asking.
                            _worktree_detail(
                                service,
                                repo,
                                key,
                                lambda detail, ahead=ahead, known=known: detail.update(
                                    remote={"ahead": ahead or 0, "absent": ahead is None, "heads": known, "at": H.now()}
                                ),
                            )
                            covered = ahead and _covered(service, repo, key, link["prs"], auth)
                            if covered:
                                logging.getLogger("tico.github").info(
                                    "No draft for %s %s: its work is already in #%s", repo, key, covered
                                )
                            elif ahead:
                                found = _open_draft(service, repo, key, link)
                                retry = 180 if found else 900
                    registering = kind == "branch" and found
                    try:
                        with service.store.transaction() as c:
                            for pr in found:
                                if kind == "pr":
                                    current = c.execute(
                                        "SELECT updated_at FROM task_links WHERE id=?", (link["id"],)
                                    ).fetchone()
                                    if not current or current[0] != link.get("updated_at"):
                                        continue
                                    pr["html_url"] = link["url"]
                                match = PR_LINK.match(str(pr.get("html_url") or "").split("?")[0].rstrip("/"))
                                # A webhook that wrote or registered this pull request while it was being read holds
                                # newer metadata, for every task it is linked to.
                                if (
                                    match
                                    and c.execute(
                                        "SELECT 1 FROM task_links WHERE kind='pr' AND lower(repo)=? AND number=? "
                                        "AND updated_at>=?",
                                        (f"{match.group(1)}/{match.group(2)}".lower(), int(match.group(3)), started),
                                    ).fetchone()
                                ):
                                    continue
                                pull_request(
                                    c,
                                    {"action": "refresh", "pull_request": pr},
                                    review_role=service.settings.github_review_role,
                                    release_repo=service.settings.release_repo,
                                )
                    except Exception:
                        if registering:
                            _pr_error(
                                service,
                                repo,
                                key,
                                f"The pull request for {key} was found but linking it to "
                                "the task failed; the next pass links it",
                            )
                        raise
                except Exception:
                    logging.getLogger("tico.github").exception("Worktree PR reconcile failed for %s %s", repo, key)
                    retry = 900
                with service.lock:
                    if (kind, repo, key) not in cache and len(cache) >= 512:
                        cache.pop(next(iter(cache)))
                    cache[(kind, repo, key)] = {
                        "next": time.monotonic() + retry,
                        "last": time.monotonic(),
                        "heads": heads.get((repo, key)) if kind == "branch" else None,
                    }
        finally:
            with service.lock:
                service.worktree_reconcile_running = False

    threading.Thread(target=reconcile, name="tico-worktree-pr-reconcile", daemon=True).start()


def push(c, payload):
    """A push to the default branch: every commit, in order, so a deploy can be placed on main. A push to any branch
    has the open pull requests based on it read again (`base_moved`)."""
    ref = str(payload.get("ref") or "")
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    default = str((payload.get("repository") or {}).get("default_branch") or "main")
    head_commit = payload.get("head_commit") or {}
    head_sha = str(head_commit.get("id") or payload.get("after") or "")
    login = str(
        (payload.get("sender") or {}).get("login")
        or (head_commit.get("committer") or {}).get("username")
        or (head_commit.get("author") or {}).get("username")
        or ""
    ).lower()
    if head_sha and login:
        for link in H._rows(
            c.execute(
                "SELECT id,detail FROM task_links WHERE kind='pr' AND lower(repo)=? "
                "AND json_extract(detail,'$.head_sha')=?",
                (repo.lower(), head_sha),
            )
        ):
            detail = H._json(link["detail"], {}) or {}
            if login == detail.get("author_login"):
                detail["head_login"] = login
            else:
                detail.pop("head_login", None)
            c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link["id"]))
    branch = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ""
    if WORKTREE_BRANCH.match(branch) and not payload.get("deleted") and head_sha:
        # A worktree branch's first push asks for its draft pull request; the background pass opens or reuses it
        # (reconcile_worktree_prs), so nothing here calls GitHub inside the write and the push's checks run as usual.
        for link in H._rows(
            c.execute(
                "SELECT id,detail FROM task_links WHERE kind='worktree' AND repo=? COLLATE NOCASE AND branch=?",
                (repo.lower(), branch),
            )
        ):
            detail = H._json(link["detail"], {}) or {}
            detail.update(pushed=head_sha, pushed_at=detail.get("pushed_at") or H.now(), pushed_last_at=H.now())
            detail.pop("stale_push_cleared", None)  # a release names only a stale push the newest push left behind
            c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link["id"]))
    if branch and not payload.get("deleted") and payload.get("after"):
        # Any branch that moved may be some open pull request's base (a merge, the merge queue's, a direct push).
        base_moved(c, repo, branch, str(payload["after"]), default_branch=default)
    if ref != "refs/heads/" + default:
        return {"ref": ref, "commits": 0}
    shas = [str(x.get("id") or "") for x in (payload.get("commits") or [])]
    head = str((payload.get("head_commit") or {}).get("id") or "")
    if head and head not in shas:
        shas.append(head)
    n = 0
    for sha in shas:
        if sha and not c.execute("SELECT 1 FROM main_pushes WHERE sha=?", (sha,)).fetchone():
            c.execute("INSERT INTO main_pushes(sha, repo, pushed_at) VALUES(?,?,?)", (sha, repo, H.now()))
            n += 1
    return {"ref": ref, "commits": n}


# A computer that says it takes them (runner-rs/src/fetch_fresh.rs) is told of a push to its bots' repositories.
PUSH_HINTS = "push_hints_v1"


def tell_pushed(c, settings, payload):
    """A push to a repository's default branch, the branch a bot's checkout tracks: each computer that runs a bot whose
    repository it is, and says it takes the hint (PUSH_HINTS), gets a `runner` row `pushed` naming the bot. It fetches
    that checkout at once, and no chat turn there starts on its fetch from before the push. A computer that does not
    say so is told nothing: an older runner reads every endpoint again for a kind it does not know. The bots told."""
    from .execution import _github_app, capability_set, runner_repository
    from .repositories import Homes

    found = payload.get("repository") or {}
    repo = str(found.get("full_name") or "").lower()
    default = str(found.get("default_branch") or "main")
    if not repo or payload.get("deleted") or str(payload.get("ref") or "") != "refs/heads/" + default:
        return []
    app, homes = (_github_app(c),), Homes(c)
    told = []
    hinted = [
        row
        for row in c.execute(
            "SELECT a.bot,a.runner_id,r.capabilities FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id "
            "WHERE r.revoked_at IS NULL ORDER BY a.bot"
        ).fetchall()
        if PUSH_HINTS in capability_set(row["capabilities"])
    ]
    # Every hinted bot's configuration and its original's, read together, not two reads a bot under the webhook's
    # write lock (about 340 for a fleet of 170).
    configs = _configs_of(c, [row["bot"] for row in hinted])
    for row in hinted:
        # The repository the computer fetches the bot from: "" when Tico does not use it (another company's, or one
        # the App is not installed on), and then it is told nothing of that repository.
        if (runner_repository(c, settings, row["bot"], configs.get, app=app, homes=homes) or "").lower() != repo:
            continue
        c.execute(
            "INSERT INTO changes(topic,kind,subject_id,bot,created_at) VALUES('runner','pushed',?,?,?)",
            (row["runner_id"], row["bot"], H.now()),
        )
        told.append(row["bot"])
    return told


def _configs_of(c, bots):
    """{bot: its bot_config row with `config` as shared_bots.declared reads it, and `repo`}, for these bots, and `repo`
    alone for the bots they are branches of (execution._repository_of's `rows` reads no more of an original), in a few
    set reads."""
    from . import bot_settings as BS
    from .shared_bots import _json, source_of

    found = {}

    def load(slugs, columns):
        for part in H.chunks(sorted(set(slugs) - set(found))):
            found.update(
                (r["bot"], r)
                for r in c.execute(
                    f"SELECT bot,{columns},repo FROM bot_config bc {BS.JOIN} WHERE bot IN (%s)"
                    % ",".join("?" * len(part)),
                    part,
                )
            )

    load(bots, f"{BS.CONFIG} AS config")
    load({source_of(_json(r["config"])) for r in found.values()} - {""}, "NULL AS config")
    return found


DEPLOY_QUERY = (
    "SELECT l.*,p.seq AS merge_seq FROM task_links l JOIN tasks t ON t.id=l.task_id "
    "LEFT JOIN main_pushes p ON p.sha=l.pr_sha "
    "WHERE l.kind='pr' AND l.state='merged' AND l.url LIKE ? ESCAPE '\\' "
    "AND l.pr_sha IS NOT NULL AND t.status NOT IN ('done','closed')"
)


def refresh_deployed_tasks(service):
    """Verify release ancestry outside transactions, then mark the contained links shipped."""
    settings = service.settings
    repo, commit = settings.release_repo.lower(), settings.release_commit
    if settings.rehearsal or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return
    with service.lock:
        now = time.monotonic()
        if getattr(service, "deploy_refresh_running", False) or getattr(service, "deploy_refresh_next", 0) > now:
            return
        service.deploy_refresh_next = now + 180
        with service.store.read() as c:
            app = service.row(c)
            if not app or repo.split("/")[0] != app["org"].lower():
                return
            if not c.execute("SELECT 1 FROM repositories WHERE lower(full_name)=? AND reachable=1", (repo,)).fetchone():
                return
            shas = [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT l.pr_sha FROM task_links l JOIN tasks t ON t.id=l.task_id "
                    "WHERE t.status NOT IN ('done','closed') AND l.kind='pr' AND l.state='merged' AND lower(l.repo)=? "
                    "AND l.pr_sha IS NOT NULL",
                    (repo,),
                )
            ]
        keys = [(repo, sha, commit) for sha in shas if sha != commit and re.fullmatch(r"[0-9a-f]{40}", sha)]
        cache = getattr(service, "deploy_refresh_cache", {})
        due = sorted(
            (
                key
                for key in keys
                if not cache.get(key, {}).get("verified") and cache.get(key, {}).get("next", 0) <= now
            ),
            key=lambda key: cache.get(key, {}).get("next", 0),
        )[:20]
        service.deploy_refresh_cache = cache
        service.deploy_refresh_running = True

    def refresh():
        try:
            token = None
            for key in due:
                if service.repository_stop.is_set():
                    return
                verified = reverted = False
                try:
                    if token is None:
                        token, _ = service.mint([repo], {"contents": "read"}, diagnose=False)
                    response = service._call(
                        "GET",
                        f"/repos/{quote(repo, safe='/')}/compare/{key[1]}...{commit}",
                        params={"per_page": 1},
                        headers={"Authorization": "Bearer " + token},
                    )
                    if response.status_code == 200:
                        data = response.json()
                        verified = (
                            data.get("status") in ("ahead", "identical")
                            and (data.get("base_commit") or {}).get("sha") == key[1]
                            and (data.get("merge_base_commit") or {}).get("sha") == key[1]
                        )
                    if verified and change_kept(_reader(service, token), repo, key[1], commit) is False:
                        # Both commits are fixed, so the answer is too: never asked again for this release.
                        verified, reverted = False, True
                        logging.getLogger("tico.github").info(
                            "Release %s reverts %s in %s: not shipped", commit[:12], key[1][:12], repo
                        )
                except Exception:
                    verified = False
                    logging.getLogger("tico.github").warning("Release ancestry unavailable for %s at %s", repo, key[1])
                with service.lock:
                    if key not in cache and len(cache) >= 512:
                        cache.pop(next(iter(cache)))
                    cache[key] = {"verified": verified, "next": float("inf") if reverted else time.monotonic() + 300}
            if service.repository_stop.is_set():
                return
            with service.lock:
                verified = {key for key in keys if cache.get(key, {}).get("verified")}
            # Current links are read again after the network reads.
            if (settings.release_repo.lower(), settings.release_commit) == (repo, commit):
                with service.store.transaction() as c:
                    ship_deployed(c, settings, ancestry=verified)
        except Exception:
            logging.getLogger("tico.github").exception("Deployed task reconciliation failed")
        finally:
            with service.lock:
                service.deploy_refresh_running = False

    threading.Thread(target=refresh, name="tico-deploy-refresh", daemon=True).start()


# What a release kept of a pull request is read hunk by hunk: tests are cut routinely, so the product files decide
# when the pull request has any.
TEST_PATH = re.compile(r"(^|/)(tests?|testdata|fixtures)/|(^|/)test_[^/]*$|_test\.[a-z]+$|\.test\.[a-z]+$")


def _hunks(patch):
    """Each hunk of a unified diff as (lines before, lines after), context included and whitespace kept exactly."""
    hunks, before, after = [], None, None
    for line in (patch or "").removesuffix("\n").split("\n"):
        if line.startswith("@@"):
            if before is not None:
                hunks.append((before, after))
            before, after = [], []
        elif before is None or line.startswith("\\"):
            continue
        elif line[:1] == "+":
            after.append(line[1:])
        elif line[:1] == "-":
            before.append(line[1:])
        else:
            before.append(line[1:])
            after.append(line[1:])
    if before is not None:
        hunks.append((before, after))
    return [(b, a) for b, a in hunks if b != a]


def _contains(lines, block):
    """`block` appears in `lines` as a run of consecutive lines."""
    n = len(block)
    return any(lines[i : i + n] == block for i in range(len(lines) - n + 1) if lines[i] == block[0])


def _reader(service, token):
    """`change_kept`'s get(path, **params): one GitHub read with this token."""
    return lambda path, **params: _read(service, token, path, params)


def _read(service, token, path, params):
    """One GitHub read for `change_kept`: the JSON, None when it is not there, an exception otherwise."""
    response = service._call("GET", path, params=params or None, headers={"Authorization": "Bearer " + token})
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise RuntimeError(f"GitHub answered {response.status_code} for {path}")
    return response.json()


def change_kept(get, repo, merge, release):
    """Whether `release`, which contains `merge`, still has what that merge changed.

    False only for a revert: in every hunk of every file it measures, the text after the change (with its context)
    is gone from the release and the text before it is back where it was, under the old name of a renamed file. True
    as soon as one hunk is still there, or is neither (changed again since); None when a file has no diff to read
    (binary, too large), which leaves ancestry to decide as before."""
    base = f"/repos/{quote(repo, safe='/')}"
    commit = get(f"{base}/commits/{merge}")
    if not commit:
        return None
    parents = commit.get("parents") or []
    files = commit.get("files") or []
    if len(parents) > 1:  # a merge commit: the pull request is what it changed on top of main
        files = (get(f"{base}/compare/{parents[0]['sha']}...{merge}") or {}).get("files") or []
    product = [f for f in files if not TEST_PATH.search(f["filename"])]
    if not (product or files):
        return None
    cache = {}

    def at_release(path):
        """The file's lines in the release ([] when it isn't there) and its blob sha."""
        if path not in cache:
            there = get(f"{base}/contents/{quote(path)}", ref=release)
            sha = there.get("sha") if isinstance(there, dict) else None
            text = ""
            if sha:
                blob = get(f"{base}/git/blobs/{sha}") or {}
                text = base64.b64decode(blob.get("content") or "").decode("utf-8", "replace")
            cache[path] = (text.removesuffix("\n").split("\n") if text else [], sha)
        return cache[path]

    unknown = False
    for f in product or files:
        hunks = _hunks(f.get("patch"))
        if not hunks:
            unknown = True
            continue
        new, sha = at_release(f["filename"])
        if sha and f.get("status") != "removed" and sha == f.get("sha"):
            return True  # the file is as the merge left it
        old = at_release(f.get("previous_filename") or f["filename"])[0]
        for before, after in hunks:
            if after and _contains(new, after):
                return True  # this part of the change is still there
            if before and not _contains(old, before):
                return True  # changed again since: not a revert
    return None if unknown else False


def checked_on_github(c, settings, repo):
    """`refresh_deployed_tasks` can ask GitHub about this release, so it decides what ships, reverts included."""
    app = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    return bool(
        not settings.rehearsal
        and app
        and repo.split("/")[0].lower() == str(app["org"]).lower()
        and c.execute("SELECT 1 FROM repositories WHERE lower(full_name)=? AND reachable=1", (repo.lower(),)).fetchone()
    )


def ship_deployed(c, settings, *, ancestry=None):
    """Every merged pull request link in the running release is `shipped`; the task itself does not move."""
    commit, repo = settings.release_commit, settings.release_repo
    if not commit or not repo:
        return []
    # Push order alone can't see a revert; it ships only where GitHub can't be asked.
    here = (
        ancestry is None
        and not checked_on_github(c, settings, repo)
        and c.execute("SELECT seq FROM main_pushes WHERE sha=?", (commit,)).fetchone()
    )
    shipped = []
    candidates = H._rows(
        c.execute(
            DEPLOY_QUERY,
            ("https://github.com/" + repo.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/pull/%",),
        )
    )

    def included(link):
        match = PR_LINK.match(link["url"])
        if not match or f"{match.group(1)}/{match.group(2)}".lower() != repo.lower():
            return False
        verified = (repo.lower(), link["pr_sha"], commit) in (ancestry or ())
        historical = ancestry is None and here and link["merge_seq"] and link["merge_seq"] <= here["seq"]
        return bool(link["pr_sha"] == commit or verified or historical)

    for link in candidates:
        with isolated(c, "ship_deployed", link["task_id"], private=True):
            if not included(link):
                continue
            c.execute("UPDATE task_links SET state='shipped',updated_at=? WHERE id=?", (H.now(), link["id"]))
            c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (H.now(), link["task_id"]))
            detail = H._json(link.get("detail"), {}) or {}
            item = f"Shipped: {link['title']} is in the running release {commit[:12]} {link['url']}"
            if fire_once(detail, item):
                c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(detail), link["id"]))
                queue_wake(c, H.task_untagged(c, link["task_id"]), item)
            evidence = {"release": commit, "url": link["url"]}
            if (repo.lower(), link["pr_sha"], commit) in (ancestry or ()):
                evidence["ancestry"] = {
                    "repository": repo.lower(),
                    "merge": link["pr_sha"],
                    "deployed": commit,
                    "comparison": f"https://github.com/{repo}/compare/{link['pr_sha']}...{commit}",
                }
            H.event(c, H.TICO_ACTOR, "github.shipped", link["task_id"], evidence)
            if link["task_id"] not in shipped:
                shipped.append(link["task_id"])
    return shipped


def _item_metadata(c, github_app, event, payload):
    """The engine's PR and release metadata from a webhook (backend/item_sources/github.py), in a savepoint: a fault there is
    logged and the 5-minute re-read brings it, and what else the webhook does still happens."""
    from .item_sources import github as GS

    if event not in ("pull_request", "pull_request_review", "check_run", "status", "release", "workflow_run"):
        return []
    app = github_app.row(c) if github_app is not None else None
    c.execute("SAVEPOINT item_metadata")
    try:
        found = GS.webhook(c, event, payload, (app["slug"] if app else None) or None)
    except Exception:
        c.execute("ROLLBACK TO item_metadata")
        logging.getLogger("tico.github").exception("Saving the metadata of a %s webhook failed", event)
        found = []
    c.execute("RELEASE item_metadata")
    return found


router = api_routing.router()


# The events pr_signal takes.
PR_SIGNALS = (
    "check_run",
    "check_suite",
    "status",
    "pull_request_review",
    "pull_request_review_comment",
    "workflow_run",
)


# GitHub sends no webhook over 25 MB: every delivery fits, and nothing past it is held.
WEBHOOK_BYTES = 25 * 1024 * 1024


@router.post(PATH)
@api_routing.guarded(public_auth="all", body_limit=api_routing.BodyLimit(WEBHOOK_BYTES))
async def webhook(request: Request, deps: Injected):
    # The secret read (sealed, maybe KMS) and the write transaction wait on the database: off the event loop.
    return await asyncio.to_thread(
        _handle, request.headers, await request.body(), request.app, deps.settings, deps.store
    )


def _handle(headers, body, app: FastAPI, settings, store):
    if not (
        verify(settings.github_webhook_secret, headers, body)
        or verify(app.state.github_app.webhook_secret(), headers, body)
    ):
        # unset: nothing to verify against, and the path does not exist for anyone
        raise Problem("forbidden", "Bad signature", 403 if settings.github_webhook_secret else 404)
    try:
        payload = json.loads(body or b"{}")
    except ValueError as exc:
        raise Problem("payload", "Send JSON", 400) from exc
    event = str(headers.get("x-github-event") or "")
    if event == "ping":
        return {"ok": True}
    if event in ("installation", "installation_repositories"):
        from .repositories import queue_sync

        # Accepting new permissions arrives here: a turn asks for all its reads again at once.
        app.state.github_app.live.pop("turn-reads", None)
        app.state.github_app.live.pop("workflows-refused", None)
        queue_sync(app.state.github_app, refresh=True)
        return {"ok": True}
    if event == "merge_group":
        return _merge_group(headers, payload, app, store)
    # Answered before the write transaction, which these have nothing to put in: events Tico does not take.
    if event not in ("pull_request", "push", "release", *PR_SIGNALS):
        return Response(status_code=204)
    # Most checks and statuses are on commits no task links (merge queue branches, main), and a workflow run not finished
    # yet matters only to a pull request whose checks it may replace (`GS.run_news`). One that matches nothing is
    # not recorded as taken either: sent again once its PR is linked, it counts.
    if event in PR_SIGNALS:
        with store.read_transaction() as c:
            if not _signal_matches(c, event, payload):
                return {"ok": True, "tasks": 0}
    # notify: a push tells the computers of the bots it concerns at once (tell_pushed), through their streams' bell.
    with store.transaction(notify=True) as c:
        from .item_sources import github as GS

        # A delivery GitHub sends again (a retry, a redelivery) is taken once (docs/dev/pipelines-v3.md "GitHub").
        if GS.seen_delivery(c, headers.get("x-github-delivery"), event):
            return {"ok": True, "repeat": True}
        metadata = _item_metadata(c, app.state.github_app, event, payload)
        if event == "pull_request":
            result = pull_request(
                c, payload, review_role=settings.github_review_role, release_repo=settings.release_repo
            )
        elif event in PR_SIGNALS:
            result = pr_signal(c, event, payload)
        elif event == "push":
            result = push(c, payload)
            result["shipped"] = ship_deployed(c, settings)
            result["told"] = tell_pushed(c, settings, payload)
        else:  # release
            result = release(c, payload, release_repo=settings.release_repo)
    return {"ok": True, **result, **({"metadata": metadata} if metadata else {})}


def _merge_group(headers, payload, app: FastAPI, store):
    """GitHub's merge queue asks for the checks on a group's merge commit: `tico/merge-ok` is answered there at
    once (item_sources/github.py `answer_merge_group`), with no transaction held during GitHub's calls."""
    from .item_sources import github as GS

    with store.transaction() as c:
        if GS.seen_delivery(c, headers.get("x-github-delivery"), "merge_group"):
            return {"ok": True, "repeat": True}
    answer = GS.answer_merge_group(store, AppGitHub(app.state.github_app), payload)
    return {"ok": True, "merge_ok": answer.get("ok"), "posted": answer.get("posted")}


# ----------------------------------------------------------------------------- the engine's GitHub (item_sources.github.GitHub)
FACT_READ = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
mergeCommitAllowed squashMergeAllowed rebaseMergeAllowed
pullRequest(number:$number){id state merged isDraft headRefName headRefOid baseRefName baseRefOid mergedAt mergeCommit{oid}
isInMergeQueue isMergeQueueEnabled autoMergeRequest{enabledAt} mergeable mergeStateStatus reviewDecision additions deletions body
timelineItems(last:1,itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT,AUTO_MERGE_ENABLED_EVENT,
AUTO_MERGE_DISABLED_EVENT]){nodes{__typename ... on RemovedFromMergeQueueEvent{reason createdAt}
... on AutoMergeDisabledEvent{reason reasonCode createdAt}}}}}}"""
# Who applied each of a PR's labels, and when its head arrived (item_sources/github_facts.py `labels_read_of`), apart from
# FACT_READ so the queue's read stays one timeline item.
LABELS_READ = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
pullRequest(number:$number){headRefOid author{...A} commits(last:1){nodes{commit{oid committedDate}}}
labels(first:100){pageInfo{hasNextPage} nodes{id name}}
pushes:timelineItems(last:1,itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]){nodes{
... on HeadRefForcePushedEvent{createdAt afterCommit{oid}}}}
events:timelineItems(last:100,itemTypes:[LABELED_EVENT,UNLABELED_EVENT]){pageInfo{hasPreviousPage} nodes{__typename
... on LabeledEvent{createdAt label{id name} actor{...A}} ... on UnlabeledEvent{createdAt label{id name} actor{...A}}}}}}}
fragment A on Actor{__typename login ... on User{id} ... on Bot{id} ... on Mannequin{id}}"""
FACT_ENQUEUE = """mutation($id:ID!,$head:GitObjectID!){
enqueuePullRequest(input:{pullRequestId:$id,expectedHeadOid:$head}){clientMutationId}}"""
FACT_AUTO = """mutation($id:ID!,$head:GitObjectID!){
enablePullRequestAutoMerge(input:{pullRequestId:$id,expectedHeadOid:$head}){clientMutationId}}"""
FACT_MERGE = """mutation($id:ID!,$head:GitObjectID!,$method:PullRequestMergeMethod!){
mergePullRequest(input:{pullRequestId:$id,expectedHeadOid:$head,mergeMethod:$method}){clientMutationId}}"""
FACT_READY = """mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){clientMutationId}}"""
FACT_DEQUEUE = """mutation($id:ID!){dequeuePullRequest(input:{id:$id}){clientMutationId}}"""
FACT_AUTO_OFF = """mutation($id:ID!){disablePullRequestAutoMerge(input:{pullRequestId:$id}){clientMutationId}}"""
MERGE_GROUP_READ = """query($owner:String!,$name:String!,$branch:String!){repository(owner:$owner,name:$name){
mergeQueue(branch:$branch){entries(first:100){nodes{position headCommit{oid} pullRequest{number headRefOid}}}}}}"""
WRITE_PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}


# The checks a base branch requires, read at most once per REQUIRED_READ_S per (repo, branch): every open PR a task
# waits on is read every few minutes (item_sources.github.refresh), and most share one base branch.
REQUIRED_READ_S = 600
REQUIRED_READ_MAX = 512
_required_read: dict[tuple[str, str], tuple[float, list[str]]] = {}
_required_lock = threading.Lock()


def _monotonic() -> float:
    return time.monotonic()


class GitHubRefused(RuntimeError):
    """A GitHub call that failed or was refused; the message is GitHub's reason."""


class AppGitHub:
    """`item_sources.github.GitHub` through the company's GitHub App (backend/github_app.py `GitHubApp`): what the PR and release
    metadata reads, and the merge queue's enqueue and dequeue (GraphQL). Each call mints a token for the one repo. A failed
    call raises `GitHubRefused` (or the app's Problem) with GitHub's reason; the caller keeps the metadata as it was."""

    def __init__(self, service):
        self.service = service

    def _headers(self, repo, permissions):
        token, _ = self.service.mint([repo], permissions)
        return {"Authorization": "Bearer " + token}

    def _get(self, repo, path, permissions, params=None, ok=(200,)):
        response = self.service._call(
            "GET", f"/repos/{quote(repo, safe='/')}{path}", headers=self._headers(repo, permissions), params=params
        )
        if response.status_code not in ok:
            raise GitHubRefused(f"GitHub answered HTTP {response.status_code}")
        return response

    def _graphql(self, repo, permissions, query, variables):
        """(data, errors) of one GraphQL call; an HTTP failure raises."""
        response = self.service._call(
            "POST", "/graphql", headers=self._headers(repo, permissions), json={"query": query, "variables": variables}
        )
        if response.status_code != 200:
            raise GitHubRefused(f"GitHub answered HTTP {response.status_code}")
        body = response.json() or {}
        errors = "; ".join(str((e or {}).get("message") or e) for e in body.get("errors") or [])
        return body.get("data") or {}, errors

    def _pull(self, repo, number, permissions):
        """(repository, pullRequest) from GraphQL, the pull request None when it does not exist."""
        owner, name = repo.split("/", 1)
        data, errors = self._graphql(
            repo, permissions, FACT_READ, {"owner": owner, "name": name, "number": int(number)}
        )
        repository = data.get("repository") or {}
        found = repository.get("pullRequest")
        if not found and errors and "Could not resolve" not in errors:
            raise GitHubRefused(errors)
        return repository, found

    # ------------------------------------------------------------------ reads
    def read_pr(self, repo, number):
        from .item_sources import github as GS

        _, found = self._pull(repo, number, {"pull_requests": "read", "metadata": "read"})
        if not found:
            return None
        merged = bool(found.get("merged"))
        state = "merged" if merged else "open" if found.get("state") == "OPEN" else "closed"
        meta = {
            "state": state,
            "draft": bool(found.get("isDraft")),
            "head_ref": found.get("headRefName") or None,
            "head_sha": str(found.get("headRefOid") or "").lower() or None,
            "base_ref": found.get("baseRefName") or None,
            "base_sha": str(found.get("baseRefOid") or "").lower() or None,
            "mergeable": str(found.get("mergeable") or "").lower() or None,
            "merge_state_status": str(found.get("mergeStateStatus") or "").lower() or None,
            "review_decision": str(found.get("reviewDecision") or "").lower() or None,
            "additions": found.get("additions") if isinstance(found.get("additions"), int) else None,
            "deletions": found.get("deletions") if isinstance(found.get("deletions"), int) else None,
            "body": str(found.get("body") or "")[:2000] or None,
            "merged_sha": ((found.get("mergeCommit") or {}).get("oid") or None) if merged else None,
            "merged_at": found.get("mergedAt") if merged else None,
            "queue_state": "none",
            "removed_reason": None,
            "failing_check": None,
            "failing_check_url": None,
        }
        if merged or state != "open":
            return meta
        if found.get("isInMergeQueue"):
            meta["queue_state"] = "queued"
        elif found.get("autoMergeRequest"):
            meta["queue_state"] = "auto_merge"
        else:
            last = ((found.get("timelineItems") or {}).get("nodes") or [None])[-1] or {}
            kind = last.get("__typename")
            reason = str(last.get("reasonCode") or last.get("reason") or "")
            if kind in ("RemovedFromMergeQueueEvent", "AutoMergeDisabledEvent") and (
                reason.lower() not in GS.MERGED_REASONS
            ):
                meta["queue_state"] = "removed"
                meta["removed_reason"] = GS.removal_words(reason)
                if kind == "RemovedFromMergeQueueEvent":
                    failed = self._queue_failure(repo, number, str(last.get("createdAt") or ""))
                    if failed:
                        meta["failing_check"], meta["failing_check_url"] = failed
        if meta["base_ref"]:
            try:
                meta["required_checks"] = self.required_checks(repo, str(meta["base_ref"]))
            except Exception:  # noqa: BLE001 - None says the rules are unread; the PR's own read still counts
                meta["required_checks"] = None
                logging.getLogger("tico.github").warning(
                    "Reading the required checks of %s failed", repo, exc_info=True
                )
        return meta

    def required_checks(self, repo, branch):
        """The check names `branch` requires before a merge: its active rulesets' required status checks (readable
        with Metadata: read) and its branch protection's (shown on the branch with Contents: read), sorted. Raises when
        GitHub refuses either read."""
        key = (repo.lower(), branch)
        now = _monotonic()
        with _required_lock:
            cached = _required_read.get(key)
            if cached is not None and cached[0] <= now:
                _required_read.pop(key, None)
                cached = None
        if cached is not None:
            return list(cached[1])
        ref = quote(branch, safe="")
        rules: list = []
        for page in range(1, 11):  # GitHub pages a branch's rules, 30 by default: a later page can hold the check rule
            found_rules = self._get(
                repo, f"/rules/branches/{ref}", {"metadata": "read"}, {"per_page": 100, "page": page}
            ).json()
            if not isinstance(found_rules, list):
                break
            rules.extend(found_rules)
            if len(found_rules) < 100:
                break
        names = {
            str(check.get("context"))
            for rule in rules
            if isinstance(rule, dict) and rule.get("type") == "required_status_checks"
            for check in (rule.get("parameters") or {}).get("required_status_checks") or []
            if check.get("context")
        }
        found = self._get(repo, f"/branches/{ref}", {"contents": "read"}).json() or {}
        protection = (found.get("protection") or {}).get("required_status_checks") or {}
        if protection.get("enforcement_level", "off") != "off":
            names.update(str(n) for n in protection.get("contexts") or [] if n)
            names.update(str(c.get("context")) for c in protection.get("checks") or [] if c.get("context"))
        out = sorted(names)
        now = _monotonic()
        with _required_lock:
            expired = [k for k, (exp, _) in _required_read.items() if exp <= now]
            for k in expired:
                _required_read.pop(k, None)
            _required_read.pop(key, None)
            _required_read[key] = (now + REQUIRED_READ_S, out)
            while len(_required_read) > REQUIRED_READ_MAX:
                _required_read.pop(next(iter(_required_read)))
        return list(out)

    def _queue_failure(self, repo, number, before):
        """(name, url) of what failed in the PR's newest merge-queue run (GitHub Actions `merge_group`, on its
        `gh-readonly-queue/<base>/pr-<number>-<sha>` branch) up to `before`: its failing legs, else the checks job's line
        (`item_sources.github.failing_leg`). None when GitHub will not say."""
        from .item_sources import github as GS

        try:
            runs = (
                self._get(
                    repo,
                    "/actions/runs",
                    {"actions": "read", "metadata": "read"},
                    params={"event": "merge_group", "per_page": 50},
                )
                .json()
                .get("workflow_runs")
                or []
            )
            mine = [
                r
                for r in runs
                if f"/pr-{int(number)}-" in str(r.get("head_branch") or "")
                and (not before or str(r.get("created_at") or "") <= before)
            ]
            for found in sorted(mine, key=lambda r: str(r.get("created_at") or ""), reverse=True)[:1]:
                jobs = self.service._call(
                    "GET",
                    str(found.get("jobs_url") or ""),
                    headers=self._headers(repo, {"actions": "read", "metadata": "read"}),
                )
                if jobs.status_code != 200:
                    return None
                return GS.failing_leg(jobs.json().get("jobs") or [], lambda job: self._checks_line(repo, job))
        except Exception:  # noqa: BLE001 - the removal stands without its check
            logging.getLogger("tico.github").info("No merge-queue run read for %s #%s", repo, number)
        return None

    def _checks_line(self, repo, job):
        """The `Failed: ...` error line the workflow's checks job printed (an annotation on its check run), or None when
        there is none or GitHub will not say. The removal names the run without it."""
        url = str(job.get("check_run_url") or "")
        if not url:
            return None
        try:
            notes = self.service._call(
                "GET", url + "/annotations", headers=self._headers(repo, {"checks": "read", "metadata": "read"})
            )
            if notes.status_code != 200:
                return None
            for note in notes.json() or []:
                message = str(note.get("message") or "")
                if message.startswith("Failed: "):
                    return message
        except Exception:  # noqa: BLE001 - the removal names the run's outcome without the line
            logging.getLogger("tico.github").info("No checks line read for %s", repo)
        return None

    def read_checks(self, repo, sha):
        """Every check run (`filter=latest`: GitHub's newest run of each name in each check suite) and commit status on
        `sha`, one row per check (`item_sources.github.latest_checks`). Two runs with one name in two suites (two
        workflows, or two Apps) are two checks; a red one is never hidden behind a green one of the same name. Only a
        newer run of the same workflow replaces a run (`github_runs.replaced`)."""
        from .item_sources import github as GS

        slug = ""
        row = self.service.row()
        if row is not None:
            slug = str(row["slug"] or "")
        permissions = {"checks": "read", "statuses": "read", "metadata": "read"}
        base = f"/commits/{quote(sha, safe='')}"

        def listed():
            checks = []
            for page in range(1, 11):
                params = {"per_page": 100, "page": page, "filter": "latest"}
                runs = self._get(repo, base + "/check-runs", permissions, params).json().get("check_runs") or []
                checks.extend(GS.run_check(run, slug) for run in runs)
                if len(runs) < 100:
                    break
            for status in (
                self._get(repo, base + "/status", permissions, {"per_page": 100}).json().get("statuses") or []
            ):
                checks.append(GS.status_check(status))
            return GS.latest_checks(checks, hold=False)

        checks, gone, going = _settled(self.service, repo, sha, listed) or ([], set(), [])
        return [c for c in checks if c["app"] != RUNS.ACTIONS or c["suite"] not in gone] + going

    def read_releases(self, repo):
        response = self._get(repo, "/releases", {"contents": "read", "metadata": "read"}, {"per_page": 100}, (200, 404))
        if response.status_code == 404:
            return []
        return [
            {
                "tag": r["tag_name"],
                "commit_sha": None,  # a release names its tag; `contains` compares against the tag
                "prerelease": bool(r.get("prerelease")),
                "published_at": r.get("published_at") or r.get("created_at"),
            }
            for r in response.json() or []
            if r.get("tag_name") and not r.get("draft")
        ]

    def contains(self, repo, release_sha, commit_sha):
        path = f"/compare/{quote(commit_sha, safe='')}...{quote(release_sha, safe='')}"
        response = self._get(repo, path, {"contents": "read", "metadata": "read"}, ok=(200, 404))
        if response.status_code == 404:
            return False
        return (response.json() or {}).get("status") in ("ahead", "identical")

    def pr_diff(self, repo, number, sha):
        from .item_sources import github as GS

        permissions = {"contents": "read", "pull_requests": "read", "metadata": "read"}
        base = str(
            ((self._get(repo, f"/pulls/{int(number)}", permissions).json() or {}).get("base") or {}).get("ref") or ""
        )
        if not base:
            return {"diff_id": None, "commits": None, "files": None}
        path = f"/compare/{quote(base, safe='')}...{quote(sha, safe='')}"
        return GS.diff_of(self._get(repo, path, permissions).json() or {})

    def read_pr_labels(self, repo, number):
        from .item_sources import github_facts as GF

        owner, name = repo.split("/", 1)
        data, errors = self._graphql(
            repo,
            {"pull_requests": "read", "metadata": "read"},
            LABELS_READ,
            {"owner": owner, "name": name, "number": int(number)},
        )
        found = (data.get("repository") or {}).get("pullRequest")
        if not found:
            if errors and "Could not resolve" not in errors:
                raise GitHubRefused(errors)
            return None
        return GF.labels_read_of(found, errors)

    def pr_paths(self, repo, number, sha):
        """The PR's own files (`/pulls/{n}/files`, a page at a time up to github_facts.DIFF_FILES_MAX), read between two
        reads of the PR so a base or head that moved meanwhile is caught (`pr_files_read_of`)."""
        from .item_sources import github_facts as GF

        permissions = {"contents": "read", "pull_requests": "read", "metadata": "read"}
        before = self._get(repo, f"/pulls/{int(number)}", permissions).json() or {}
        files = []
        if str((before.get("head") or {}).get("sha") or "").lower() == str(sha).lower():
            for page in range(1, GF.DIFF_FILES_MAX // GF.FILES_PAGE + 1):
                params = {"per_page": GF.FILES_PAGE, "page": page}
                listed = self._get(repo, f"/pulls/{int(number)}/files", permissions, params).json()
                if not isinstance(listed, list):
                    files = None
                    break
                files.extend(listed)
                if len(listed) < GF.FILES_PAGE:
                    break
        after = self._get(repo, f"/pulls/{int(number)}", permissions).json() or {}
        return GF.pr_files_read_of(before, after, files, sha)

    # ------------------------------------------------------------------ the merge queue
    def ready(self, repo, number):
        _, found = self._pull(repo, number, WRITE_PERMISSIONS)
        if not found or not found.get("isDraft") or found.get("state") != "OPEN":
            return
        _, errors = self._graphql(repo, WRITE_PERMISSIONS, FACT_READY, {"id": found["id"]})
        if errors:
            raise GitHubRefused(errors)

    def enqueue(self, repo, number, head_sha):
        repository, found = self._pull(repo, number, WRITE_PERMISSIONS)
        if not found:
            return {"ok": False, "how": None, "reason": "The pull request is gone"}
        if found.get("merged"):
            return {"ok": True, "how": "merged", "reason": ""}
        if found.get("state") != "OPEN":
            return {"ok": False, "how": None, "reason": "The pull request is not open"}
        if str(found.get("headRefOid") or "").lower() != str(head_sha).lower():
            return {"ok": False, "how": None, "reason": "The head moved"}
        if found.get("isInMergeQueue"):
            return {"ok": True, "how": "queued", "reason": ""}
        if found.get("autoMergeRequest"):
            return {"ok": True, "how": "auto_merge", "reason": ""}
        # A PR that conflicts with its base branch would only come back out of the queue: the Builder rebases it first.
        # Reading `mergeable` also starts GitHub's work on it when it has none yet, so the next try has the answer.
        from .item_sources import github as GS

        mergeable = str(found.get("mergeable") or "").upper()
        if mergeable == "CONFLICTING" or str(found.get("mergeStateStatus") or "").upper() == "DIRTY":
            return {"ok": False, "how": None, "reason": GS.CONFLICTS}
        if mergeable == "UNKNOWN":
            raise GitHubRefused(GS.MERGEABLE_UNKNOWN)
        ids = {"id": found["id"], "head": head_sha}
        if found.get("isMergeQueueEnabled"):
            _, errors = self._graphql(repo, WRITE_PERMISSIONS, FACT_ENQUEUE, ids)
            return {"ok": not errors, "how": "queued" if not errors else None, "reason": errors}
        _, errors = self._graphql(repo, WRITE_PERMISSIONS, FACT_AUTO, ids)
        if not errors:
            return {"ok": True, "how": "auto_merge", "reason": ""}
        if "clean status" not in errors.lower():
            return {"ok": False, "how": None, "reason": errors}
        # Auto-merge refuses a PR that can merge now: merge it, with the first way the repo allows.
        method = next(
            (m for m, on in (("MERGE", "mergeCommitAllowed"), ("SQUASH", "squashMergeAllowed")) if repository.get(on)),
            "REBASE",
        )
        _, errors = self._graphql(repo, WRITE_PERMISSIONS, FACT_MERGE, {**ids, "method": method})
        return {"ok": not errors, "how": "merged" if not errors else None, "reason": errors}

    def post_check(self, repo, sha, ok, summary):
        """Tico's `tico/merge-ok` check run on `sha`, completed as success (`ok` True), failure (False) or neutral (None:
        a merge group of PRs no Tico task links; GitHub counts neutral as passing) (a new run each time: GitHub counts
        the newest run of a name). Minted with the server's own Checks: write token (`mint_checks`), which no
        bot's token carries. False when the installation has no Checks: write (nothing posted: the check is only extra
        where a ruleset does not require it, and GitHub refuses the merge where one does)."""
        from .item_sources import github as GS

        permissions = self.service.live_permissions()
        if permissions is None:
            raise GitHubRefused("GitHub did not say whether the App may post checks")
        token = self.service.mint_checks(repo) if permissions.get("checks") == "write" else None
        if not token:
            return False
        response = self.service._call(
            "POST",
            f"/repos/{quote(repo, safe='/')}/check-runs",
            headers={"Authorization": "Bearer " + token},
            json={
                "name": GS.MERGE_OK,
                "head_sha": sha,
                "status": "completed",
                "conclusion": "neutral" if ok is None else "success" if ok else "failure",
                "output": {
                    "title": "Not a Tico task" if ok is None else "Signed off in Tico" if ok else "Not queued by Tico",
                    "summary": summary[:500],
                },
            },
        )
        if response.status_code not in (200, 201):
            raise GitHubRefused(f"GitHub answered HTTP {response.status_code} to {GS.MERGE_OK}")
        return True

    def merge_group_prs(self, repo, base_ref, head_sha):
        branch = str(base_ref or "").removeprefix("refs/heads/")
        owner, name = repo.split("/", 1)
        data, errors = self._graphql(
            repo,
            {"contents": "read", "pull_requests": "read", "metadata": "read"},
            MERGE_GROUP_READ,
            {"owner": owner, "name": name, "branch": branch},
        )
        if errors:
            raise GitHubRefused(errors)
        queue = (data.get("repository") or {}).get("mergeQueue") or {}
        entries = sorted(
            ((queue.get("entries") or {}).get("nodes") or []), key=lambda e: int((e or {}).get("position") or 0)
        )
        out = []
        for entry in entries:
            pull = (entry or {}).get("pullRequest") or {}
            out.append({"number": int(pull.get("number") or 0), "head_sha": str(pull.get("headRefOid") or "").lower()})
            if str(((entry or {}).get("headCommit") or {}).get("oid") or "").lower() == head_sha.lower():
                return out  # the group: this entry and every one ahead of it
        return []

    def dequeue(self, repo, number):
        _, found = self._pull(repo, number, WRITE_PERMISSIONS)
        if not found:
            return {"ok": True, "how": "absent", "reason": ""}
        if found.get("merged"):
            return {"ok": True, "how": "merged", "reason": ""}
        if found.get("isInMergeQueue"):
            mutation = FACT_DEQUEUE
        elif found.get("autoMergeRequest"):
            mutation = FACT_AUTO_OFF
        else:
            return {"ok": True, "how": "absent", "reason": ""}
        _, errors = self._graphql(repo, WRITE_PERMISSIONS, mutation, {"id": found["id"]})
        if errors:
            raise GitHubRefused(errors)
        return {"ok": True, "how": "dequeued", "reason": ""}

    # ------------------------------------------------------------------ a release (item_sources/github_release.py)
    def cut_release(self, repo, kind, name, sha):
        """Run the release workflow `name` on the default branch, or create the tag `name` at `sha`. The token names
        only the one permission it needs; an installation without it is a not-ok answer saying so (never retried:
        only a person can grant it). A failed call raises, to be tried again."""
        from .item_sources import github_release as GR

        needed, missing = ("actions", GR.MISSING_ACTIONS) if kind == "workflow" else ("contents", GR.MISSING_CONTENTS)
        permissions = {needed: "write", "metadata": "read"}
        live = self.service.live_permissions()
        if live is not None and live.get(needed) != "write":
            return {"ok": False, "how": None, "reason": missing}
        try:
            headers = self._headers(repo, permissions)
        except Problem as problem:
            if problem.code == "github_app_permissions":
                return {"ok": False, "how": None, "reason": missing}
            raise
        path = f"/repos/{quote(repo, safe='/')}"
        if kind == "workflow":
            branch = (self._get(repo, "", {"metadata": "read"}).json() or {}).get("default_branch") or "main"
            response = self.service._call(
                "POST",
                f"{path}/actions/workflows/{quote(name, safe='')}/dispatches",
                headers=headers,
                json={"ref": branch},
            )
            if response.status_code == 204:
                return {"ok": True, "how": f"workflow {name} on {branch}", "reason": ""}
        else:
            response = self.service._call(
                "POST", f"{path}/git/refs", headers=headers, json={"ref": f"refs/tags/{name}", "sha": sha}
            )
            if response.status_code == 201:
                return {"ok": True, "how": f"tag {name}", "reason": ""}
            if response.status_code == 422:  # the tag is there: fine when it already names this commit
                found = self._get(
                    repo,
                    f"/git/ref/tags/{quote(name, safe='')}",
                    {"metadata": "read", "contents": "read"},
                    ok=(200, 404),
                )
                target = ((found.json() or {}).get("object") or {}).get("sha") if found.status_code == 200 else None
                if target and str(target).lower() == sha.lower():
                    return {"ok": True, "how": f"tag {name}", "reason": ""}
                return {"ok": False, "how": None, "reason": f"The tag {name} is already on another commit"}
        try:
            said = str((response.json() or {}).get("message") or "")[:200]
        except (ValueError, AttributeError):
            said = ""
        if response.status_code == 403 and "not accessible" in said.lower():
            return {"ok": False, "how": None, "reason": missing}
        if response.status_code in (404, 422):  # no such workflow, or it has no workflow_dispatch trigger
            return {"ok": False, "how": None, "reason": f"GitHub answered HTTP {response.status_code}: {said}"}
        raise GitHubRefused(f"GitHub answered HTTP {response.status_code}: {said}")
