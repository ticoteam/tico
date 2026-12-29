"""Task worktree authorization and computer lifecycle reports (task_links v2 schema)."""

import json
import re
import sqlite3
import shlex
import uuid
import unicodedata
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal

import anyio.to_thread
from fastapi import Request
from pydantic import Field
from clients import git_repository

from . import api_routing, hubdb as H, repositories as R, runner_wire, worktree_waits as waits
from .auth import validate_identity
from .deps import Injected
from .fast_json import answering_json
from .models import Contract
from .slugs import slugify
from .store import Problem, readiness_document

if TYPE_CHECKING:
    from .github_app import GitHubApp

CLOSED = ('done', 'closed')
PR_FINISHED = ('merged', 'closed', 'shipped')
RESTORE_PROGRESS = (
    'attached_pending',
    'initializing',
    'checkout_ready',
    'setup_running',
    'setup_failed',
    'ready',
    'legacy_present',
    'unverified',
)
# How far a modern checkout has got. A computer builds its heartbeat report from the record it read on an
# earlier pass, so a report can echo a state the record has since moved past; it never moves a record back.
CHECKOUT_PROGRESS = {
    'queued': 0,
    'attached_pending': 0,
    'initializing': 1,
    'checkout_ready': 2,
    'setup_running': 3,
    'setup_failed': 3,
    'ready': 4,
}
IDENTITY = ('expected_head', 'checkout_target', 'expected_base')
# A computer reports each failed worktree action (restore, prepare, remove) with this prefix until that action succeeds.
ACTION_FAILED = 'Worktree action failed;'
REMOVAL = ('cleanup_requested', 'release_requested', 'delete_requested')
RETIRED = 'Left on a retired computer'
# A `left_behind` mark that names no computer: the checkout's bot is archived (`saved_away`).
ARCHIVED = 'archived'
WORKTREE_OWNER = (
    "coalesce(json_extract(l.detail,'$.owner'),CASE WHEN l.added_by LIKE 'bot:%' THEN l.added_by ELSE t.owner_id END)"
)


def retired(c, computer):
    """Offline computers still own their trees; only a revoked or deleted registration is gone."""
    return bool(
        computer and not c.execute('SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL', (computer,)).fetchone()
    )


def left_behind(c, row, computer):
    """The computer the checkout's bot was moved to, when it is not `computer`, or None. A bot runs on one computer;
    a checkout it left on another, still live one is never worked in there again, and that computer is the only place
    its unpushed work exists. So that computer saves the checkout to GitHub and removes it, and the bot's current
    computer sets it up again as a retired computer's would be (task #6829). A bot assigned nowhere is paused, not
    moved: its checkouts stay where they are."""
    owner = row.get('owner_id') or ''
    if not H.is_bot(owner):
        return None
    now = home_computer(c, H.actor_id(owner))
    return now if now and now != computer else None


def saved_away(c, row, computer):
    """Why `computer` saves and removes the checkout, never to be worked in there again: the computer its bot was moved
    to (`left_behind`), or ARCHIVED when its bot is archived. An archived bot has no assignment, so it is not moved,
    yet nobody works in its checkouts again: each is saved and removed as a left-behind one of a finished task, with
    the same fresh tries and its ignored files kept aside (runner-rs worktrees.rs), and set up on no computer
    (`carry_over` reads `left_behind` only). Before, they sat given up on 'kept: ignored files' (task #7448)."""
    if row.get('bot_state') == 'archived':
        return ARCHIVED
    return left_behind(c, row, computer)


def home_computer(c, bot):
    """The live computer `bot`'s task checkouts belong on, or None: the one it is assigned to, or, while it is a guest
    on an overflow computer (compute_pool), the one it goes back to: its own shared Base's computer, else the computer
    it left. A guest runs no task turn there (`base_only`), so its checkouts wait for it at home and are not left
    behind, and a new one is made there."""
    found = c.execute(
        'SELECT coalesce(shared.id,left_from.id,a.runner_id) FROM assignments a '
        'JOIN runners r ON r.id=a.runner_id AND r.revoked_at IS NULL '
        'LEFT JOIN burst_guests g ON g.bot=a.bot AND g.runner_id=a.runner_id '
        "LEFT JOIN cloud_machines p ON g.bot IS NOT NULL AND p.bot=a.bot AND p.mode='cloud' AND p.placement='shared' "
        "LEFT JOIN cloud_machines m ON p.bot IS NOT NULL AND m.bot=coalesce(p.base,'_shared') "
        'LEFT JOIN runners shared ON shared.id=m.runner_id AND shared.revoked_at IS NULL AND shared.id<>a.runner_id '
        'LEFT JOIN runners left_from ON left_from.id=g.base_runner AND left_from.revoked_at IS NULL '
        'WHERE a.bot=?',
        (bot,),
    ).fetchone()
    return found[0] if found else None


def worktree_task(c, bot, task_id, root):
    """The child owns its worktree selection even if its checkout needs recovery."""
    from .read_cache import one

    if (
        root
        and root != task_id
        and not one(
            c,
            "SELECT 1 FROM task_links l JOIN tasks t ON t.id=l.task_id "
            "WHERE l.task_id=? AND l.kind='worktree' AND coalesce(l.state,'unknown')<>'removed' "
            f"AND {WORKTREE_OWNER}=? LIMIT 1",
            (task_id, 'bot:' + bot),
        )
    ):
        return root
    return task_id


def worktree_links(c, task_ids):
    """Each queued task and possible session root, with its worktrees grouped by owner.

    An owner with links on retired computers still has a child worktree to recover, but no home to wait for there.
    """
    if not task_ids:
        return {}
    found = {}
    for task_id, owner, computer in c.execute(
        "WITH RECURSIVE related(id) AS ("
        " SELECT value FROM json_each(?) UNION "
        " SELECT tr.to_task FROM related JOIN task_relations tr ON tr.from_task=related.id AND tr.kind='parent'"
        f") SELECT DISTINCT related.id,CASE WHEN l.task_id IS NOT NULL THEN {WORKTREE_OWNER} END,r.id "
        "FROM related LEFT JOIN tasks t ON t.id=related.id "
        "LEFT JOIN task_links l INDEXED BY task_links_task ON l.task_id=t.id "
        "AND l.kind='worktree' AND coalesce(l.state,'unknown')<>'removed' "
        "LEFT JOIN runners r ON r.id=l.computer_id AND r.revoked_at IS NULL",
        (json.dumps(sorted(task_ids)),),
    ):
        owners = found.setdefault(task_id, {})
        if owner is not None:
            homes = owners.setdefault(owner, set())
            if computer is not None:
                homes.add(computer)
    return found


def worktree_homes(c, bot, task_id, root=None, links=None):
    """Computers that still own this bot's task worktrees, including offline registrations."""
    from .read_cache import rows

    owner = 'bot:' + bot
    if links is not None and task_id in links and (not root or root in links):
        homes = links[task_id].get(owner)
        if homes is None and root:
            homes = links[root].get(owner)
        return homes if homes is not None else set()
    task_id = worktree_task(c, bot, task_id, root)
    return {
        row[0]
        for row in rows(
            c,
            "SELECT DISTINCT l.computer_id FROM task_links l INDEXED BY task_links_task JOIN tasks t ON t.id=l.task_id "
            "JOIN runners r ON r.id=l.computer_id AND r.revoked_at IS NULL "
            "WHERE l.task_id=? AND l.kind='worktree' AND coalesce(l.state,'unknown')<>'removed' "
            f"AND {WORKTREE_OWNER}=?",
            (task_id, owner),
        )
    }


def status(c, row, *, gone=None):
    """Keep the last report as history without presenting a retired computer's checkout as ready."""
    row = dict(row)
    if (
        row.get('kind') == 'worktree'
        and row.get('state') != 'removed'
        and (retired(c, row.get('computer_id')) if gone is None else gone)
    ):
        detail = json.loads(row.get('detail') or '{}')
        facts = [
            row.get('branch') or 'branch unknown',
            'head ' + str(detail.get('last_commit') or 'unknown'),
            'published head ' + str(detail.get('pushed') or 'unknown'),
            str(detail.get('ahead', 'unknown')) + ' unpushed commits (last report)',
        ]
        detail.update(checkout_state='retired', error=RETIRED + ': ' + '; '.join(facts))
        row.update(state='retired', detail=json.dumps(detail))
    return row


def statuses(c, rows):
    """Read computer liveness once per batch, including installations with many old task links."""
    rows = [dict(row) for row in rows]
    computers = {r.get('computer_id') for r in rows if r.get('kind') == 'worktree' and r.get('computer_id')}
    live = set()
    for part in H.chunks(computers):
        live.update(
            r[0]
            for r in c.execute(
                'SELECT id FROM runners WHERE revoked_at IS NULL AND id IN (%s)' % ','.join('?' * len(part)), part
            )
        )
    return [status(c, row, gone=bool(row.get('computer_id') and row['computer_id'] not in live)) for row in rows]


def finished_and_retired(row):
    """A retired checkout of a done or closed task needs nothing: re-adding it helps nobody, and work left unpushed on
    the retired computer cannot be fetched either way. Reopening the task restores the checkout. `row` carries the
    task's status as `task_status`."""
    return row['state'] == 'retired' and row.get('task_status') in ('done', 'closed')


def recovery_prompt(c, task, bot):
    """The owner turn can recover a retired checkout without waiting for a person."""
    if task['owner_id'] != 'bot:' + bot or start_refusal(c, task):
        return []
    notes = []
    for row in statuses(
        c, c.execute("SELECT * FROM task_links WHERE task_id=? AND kind='worktree' AND state<>'removed'", (task['id'],))
    ):
        detail = json.loads(row['detail'] or '{}')
        if detail.get('owner', task['owner_id']) != task['owner_id'] or not row['repo']:
            continue
        if row['state'] == 'retired' or detail.get('recovery') and row['state'] == 'pending':
            command = 'setup' if detail.get('checkout_state') in ('setup_running', 'setup_failed') else 'add'
            notes.append(
                f"{RETIRED}: {row['repo']}, branch {row['branch']}. Before code work, run "
                f"`tico task worktree {command} {shlex.quote(row['repo'])} --task {task['id']}`. "
                "This brings back published work on your current computer. Work that was not pushed "
                "stayed on the retired computer; do not ask a person to restore this checkout first."
            )
        elif row['state'] == 'present' and detail.get('backup_error'):
            notes.append(  # the checkout still works; its unpushed commits are on this computer's disk alone
                f"{detail['backup_error']} ({row['repo']}, branch {row['branch']}). Push your commits to the task "
                "branch: a replaced computer loses what is on its disk alone."
            )
    return notes


def ready(state, detail):
    """The computer's acknowledgement that checkout and setup finished, naming what it checked out."""
    return (
        state == 'present'
        and detail.get('checkout_state') == 'ready'
        and not detail.get('setup_pending')
        and all(detail.get(key) for key in IDENTITY)
    )


def current_error(state, detail):
    """The worktree's failure still in force. A failed restore or prepare is over once the worktree is set up and
    acknowledged ready, though a computer keeps repeating its last action error until another action succeeds; a
    refused removal stays while removal is asked, and a failure seen when inspecting the tree is always current."""
    error = str(detail.get('error') or '') or (
        str(detail['pending_expired']) if state == 'pending' and detail.get('pending_expired') else ''
    )
    if error.startswith(ACTION_FAILED) and ready(state, detail) and not any(detail.get(key) for key in REMOVAL):
        return ''
    return error


def refused_cleanup(state, detail):
    """A cleanup the computer refused that is still asked. A computer keeps its action errors in memory, so after a
    restart its report has none; the stored error stays, or the backoff before the next attempt would be skipped."""
    return (
        state != 'removed'
        and str(detail.get('error') or '').startswith(ACTION_FAILED)
        and detail.get('cleanup_attempts', 0) > 0
        and any(detail.get(key) for key in REMOVAL)
    )


def stale_checkout_report(detail, reported_state):
    current = detail.get('checkout_state')
    if current == 'ready' and reported_state == 'unverified':
        return all(detail.get(key) for key in IDENTITY)
    return (
        current in CHECKOUT_PROGRESS
        and reported_state in CHECKOUT_PROGRESS
        and CHECKOUT_PROGRESS[reported_state] < CHECKOUT_PROGRESS[current]
    )


def restore_requested(row, detail):
    if row['state'] == 'removed' and detail.get('removed_by') == 'cleanup' and detail.get('restore_on_reopen'):
        return True
    checkout_state = detail.get('checkout_state')
    progress_recorded = checkout_state in RESTORE_PROGRESS or detail.get('setup_pending') and checkout_state != 'queued'
    return row['state'] == 'pending' and row['added_by'].startswith('human:') and not progress_recorded


def _demoted_legacy_report(row, detail):
    """Recognize a legacy present row demoted by a heartbeat without checkout fields.

    The old backend persisted these report fields before changing present to pending. They are
    history for the upgraded runner to re-verify, not checkout completion proof by themselves.
    """
    last_commit = detail.get('last_commit')
    dirty_files = detail.get('dirty_files')
    return (
        row['state'] == 'pending'
        and detail.get('checkout_state') in (None, 'unverified')
        and not detail.get('setup_pending')
        and not any(detail.get(key) for key in ('expected_head', 'checkout_target', 'expected_base'))
        and bool(row['branch'])
        and detail.get('current_branch') == row['branch']
        and isinstance(last_commit, str)
        and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', last_commit)
        and type(dirty_files) is int
        and dirty_files >= 0
    )


class Create(Contract):
    repo: str = Field(max_length=200)


class Attach(Contract):
    path: str = Field(max_length=1000)
    repo: str | None = Field(default=None, max_length=200)
    branch: str | None = Field(default=None, max_length=200)


class SessionTask(Contract):
    bot: str = Field(min_length=1, max_length=100)
    task: str = Field(min_length=1, max_length=100)


class SessionTasks(Contract):
    sessions: list[SessionTask] = Field(max_length=500)


class Update(Contract):
    state: Literal['pending', 'present', 'missing', 'removed', 'unknown'] | None = None
    path: str | None = Field(default=None, max_length=1000)
    computer_id: str | None = None
    branch: str | None = Field(default=None, max_length=200)
    cleanup: bool = False
    preserved_locally: bool = False
    recovery_branch_missing: bool = False
    setup_pending: bool | None = None
    checkout_state: (
        Literal[
            'queued',
            'attached_pending',
            'initializing',
            'checkout_ready',
            'setup_running',
            'setup_failed',
            'ready',
            'legacy_present',
            'unverified',
        ]
        | None
    ) = None
    expected_head: str | None = Field(default=None, pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')
    checkout_target: str | None = Field(default=None, max_length=300)
    expected_base: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    snapshot_skipped: str | None = Field(default=None, max_length=300)
    restore_source: str | None = Field(default=None, max_length=100)
    skipped_files: list[str] | None = Field(default=None, max_length=100)


def relative(path):
    p = PurePosixPath(path)
    if (
        not path
        or p.is_absolute()
        or '..' in p.parts
        or '\\' in path
        or any(ord(ch) < 32 for ch in path)
        or str(p) in ('.', 'repos')
        or p.parts[0].lower() == 'repos'
    ):
        raise Problem('worktree_path', 'Use a worktree path inside the team workspace, outside repos', 422)
    return str(p)


LIMIT = 100  # live worktrees per bot; the computer's free-disk floor can stop it sooner
# The computer a left-behind checkout goes to and the runner version of the one it is on, when its cleanup tries were
# last counted afresh (task #7027).
LEFT_BEHIND_TRIES = 'left_behind_tries'
CLEANUP_TRIES = 6  # a refused worktree cleanup is asked again after 2, 4, ... 64 minutes, then left
READINGS = ('last_activity', 'size_mb', 'activity_at')  # a worktree report's readings that move as a bot works
READINGS_EVERY = 300
PENDING_HOURS = 6  # a checkout or setup with no progress this long has failed; its owner is told and may retry


def live_turn(c, task_id, owner, memo=None):
    """The owner bot is in a turn on this task now: a leased or running attempt that carries the task. Only the turns
    of the bot that owns both the tree and the task count: a reviewer's or another bot's turn on the task, or a turn of
    a bot the task has since moved away from, neither holds the tree nor shields it from the setup deadline."""
    if not task_id or not H.is_bot(owner or ''):
        return False
    memo = {} if memo is None else memo
    if ("task_owner", task_id) in memo:  # the heartbeat's cleanup pass reads its tasks' owners together
        task_owner = memo[("task_owner", task_id)]
    else:
        task = c.execute('SELECT owner_id FROM tasks WHERE id=?', (task_id,)).fetchone()
        task_owner = task and task[0]
    if task_owner != owner:
        return False
    key = ("live_turn", owner)
    if key not in memo:
        memo[key] = _live_tasks(c, H.actor_id(owner), memo)
    return task_id in memo[key]


def _live_tasks(c, bot, memo):
    from .task_privacy import attempt_tasks

    try:
        rows = c.execute(
            "SELECT id, task_id FROM attempts WHERE bot_id=? AND state IN ('leased','running')", (bot,)
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if 'no such table' not in str(exc):
            raise  # a fault must not release a checkout under its running turn
        return frozenset()  # a local hub has no attempts table
    # A turn's task is its attempt's task_id; the messages it carried name the rest.
    return frozenset(
        {row[1] for row in rows if row[1]} | {tid for row in rows for tid in attempt_tasks(c, row[0], memo)}
    )


def live_turn_cache(c, computer):
    """Prepare provenance without the write lock; the caller validates its source clock before using it."""
    from . import provenance_clock

    memo = {("provenance_clock",): provenance_clock.current(c)}
    owners = {row['owner_id'] for row in inventory(c, computer) if H.is_bot(row['owner_id'] or '')}
    for owner in owners:
        memo[("live_turn", owner)] = _live_tasks(c, H.actor_id(owner), memo)
    return memo


def start_refusal(c, task):
    """Why no new worktree starts for this task now, or '': a finished task gets none. An open task is being worked,
    or will be on its owner's next turn, and gets one."""
    if task['status'] in CLOSED:
        return f"This task is {task['status']}: a finished task gets no new worktree."
    return ''


def task_pull_requests(c, task_ids):
    """{task id: its pull request links, the last finished first}, for all of `task_ids` in one read."""
    out = {}
    for part in H.chunks(set(task_ids)):
        for pr in c.execute(
            "SELECT task_id,number,state,created_at,pr_merged_at,repo,branch,json_extract(detail,'$.head_sha') AS head_sha "
            "FROM task_links WHERE kind='pr' AND task_id IN (%s) "
            "ORDER BY coalesce(pr_merged_at,updated_at,created_at) DESC" % ','.join('?' * len(part)),
            part,
        ):
            out.setdefault(pr['task_id'], []).append(pr)
    return out


def _same_repo(a, b):
    return bool(a and b) and a.lower() == b.lower()


def _pushed_heads(detail):
    """The heads of a worktree's branch that are on GitHub and may be the task's own work, as far as its record knows."""
    remote = detail.get("remote") or {}
    heads = {detail.get("pushed"), detail.get("last_commit") if detail.get("ahead") == 0 else None}
    return heads - {None, "", detail.get("expected_head"), *(remote.get("heads") or [])}


def unlinked_pushes(c, trees, prs):
    """The ids of the worktree links in `trees` ((row, detail) pairs) whose branch carries pushed commits of the task's
    own and no pull request link on that repository (`prs`, from `task_pull_requests`; a link whose branch GitHub has not
    reported yet counts): work that would be left with nothing to review, merge or release, so its tree is held. Pushed
    is the push webhook's head, or a committed head the computer reports nothing unpushed on; the background pass's look
    at the branch on GitHub (github.reconcile_worktree_prs) settles both, so a missed webhook still counts and a branch
    only moved to newer main does not. A branch that pass can read and has not read since its last known head counts too:
    a push whose webhook was missed and that no computer has reported is on GitHub only. A head the tree started at, or
    one on the repository's default branch, is no work of the task's.

    Every heartbeat asks this of every finished tree on the computer, under the write lock, so what it needs is read once
    for all of them."""
    trees = [
        (row, detail)
        for row, detail in trees
        if row["repo"] is not None
        and row["branch"] is not None
        and not any(
            _same_repo(pr["repo"], row["repo"]) and pr["branch"] in (None, row["branch"])
            for pr in prs.get(row["task_id"], [])
        )
    ]
    if not trees:
        return set()
    # The GitHub App's table exists only once its module has set up the store; without it no branch is readable.
    app = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone() if H._has_table(c, "github_app") else None
    on_main = set()
    for part in H.chunks({head for _, detail in trees for head in _pushed_heads(detail)}):
        marks = ",".join("?" * len(part))
        on_main.update(
            (sha, repo.lower())
            for sha, repo in c.execute(f"SELECT sha,repo FROM main_pushes WHERE sha IN ({marks})", part)
            if repo is not None
        )
    reachable = set()
    for part in H.chunks({row["repo"] for row, _ in trees}) if app else ():
        marks = ",".join("?" * len(part))
        reachable.update(
            name.lower()
            for (name,) in c.execute(
                f"SELECT full_name FROM repositories WHERE reachable=1 AND full_name IN ({marks})", part
            )
        )
    out = set()
    for row, detail in trees:
        remote, repo = detail.get("remote") or {}, row["repo"].lower()
        work = remote.get("ahead") or any((head, repo) not in on_main for head in _pushed_heads(detail))
        readable = (
            app
            and re.match(r"^tico/[0-9a-f]{8}-", row["branch"])
            and repo.startswith(str(app[0] or "").lower() + "/")
            and repo in reachable
        )
        read = remote.get("at") and set(H.worktree_heads(detail)) <= set(remote.get("heads") or [])
        if work or readable and not read:
            out.add(row["id"])
    return out


def released_event(c, row, detail):
    """One `worktree.released` event per tree, with why: the task's run history and Health read it."""
    reason = detail.get('release_reason') or 'cleanup'
    data = {'link': row['id'], 'path': row['path'], 'reason': reason}
    if (
        reason == 'task finished'
        and (detail.get('dirty_files') or detail.get('ahead'))
        and not detail.get('snapshot_skipped')
    ):
        data['wip_branch'] = 'wip/' + row['task_id'][:8] + '-' + row['id'][:6]  # runner-rs/src/worktrees.rs wip_branch
    if detail.get('stale_push_cleared'):
        data['reason'] += f" (stale push {detail['stale_push_cleared'][:12]} cleared)"
    H.event(c, H.TICO_ACTOR, 'worktree.released', row['task_id'], data)


def cancel_pending(c, row, detail, reason):
    """End a `pending` worktree nothing was checked out for (queued, or an attach not yet confirmed): no computer is
    asked, nothing on disk is touched, its place frees at once. A reserved wait for it ends once with the reason."""
    detail = {**detail, 'removed_by': 'canceled', 'release_reason': 'pending canceled', 'canceled': reason}
    # Guarded on the stored state: serving waits and the heartbeat's own pass can both reach one reservation.
    if not c.execute(
        "UPDATE task_links SET state='removed',detail=?,updated_at=? WHERE id=? AND state='pending'",
        (json.dumps(detail), H.now(), row['id']),
    ).rowcount:
        return
    if wait := waits.preparing(c, row['id']):
        waits._finish(c, wait, 'canceled', reason)
    released_event(c, row, detail)


def checked_out(detail):
    """A pending checkout that may have a folder on disk with its recorded proof: it resumes, never starts over."""
    return detail.get('checkout_state') in ('initializing', 'checkout_ready', 'setup_running', 'setup_failed') and all(
        detail.get(key) for key in IDENTITY
    )


def expire_pending(c, row, detail):
    """A checkout or setup that made no progress for PENDING_HOURS has failed: it would otherwise hold a place
    forever. The tree keeps its place and says why, its computer stops preparing it, a reserved wait ends, and its
    owner is told once how to try again on the same worktree."""
    reason = f'Setup did not finish within {PENDING_HOURS} h'
    detail['pending_expired'] = reason
    if wait := waits.preparing(c, row['id']):
        waits._finish(c, wait, 'failed', reason)
    retry = ('tico task worktree setup ' if checked_out(detail) else 'tico task worktree add ') + (row['repo'] or '')
    if row.get('bot_state', 'active') == 'active':
        H._wake(
            c,
            H.task(c, row['task_id']),
            row['owner_id'],
            f"Tico stopped preparing this task's {row['repo'] or ''} worktree at {row['path']}: {reason}. Its place "
            f"stays this task's; run `{retry}` to try again on the same worktree.",
            refs={'wake': 'blocker'},
            trigger='other',
            source=row['id'],
        )


def held_reason(c, row, detail, memo=None, prs=None):
    """Why a tree whose pull requests are finished is not released yet, or '': its bot is in a turn on the task (a
    fix-forward or review fix starting), or its pushed branch has moved past the head of the last finished pull
    request on it (fix-forward commits after a merge). Both clear on their own: the turn ends, or a new pull request
    carries the commits and finishes. `prs`: the task's `task_pull_requests`, when the caller has read them."""
    if live_turn(c, row['task_id'], row.get('owner_id'), memo):
        return 'held: live turn'
    if prs is None:
        prs = task_pull_requests(c, [row['task_id']]).get(row['task_id'], [])
    last = next(
        (
            pr
            for pr in prs
            if row['branch']
            and pr['branch'] == row['branch']
            and pr['state'] in PR_FINISHED
            and _same_repo(pr['repo'], row['repo'])
        ),
        None,
    )
    pr_head = last['head_sha'] if last else None
    # The computer's committed head, once it has nothing unpushed, is the branch as it is now. A push webhook's head
    # that differs from the merged head holds too (a push from elsewhere), but only until the computer's first report
    # after that delivery: a clean tree with nothing unpushed at the merged head proves it stale (a delayed or
    # replayed delivery), and it is cleared and named in the release.
    runner = detail.get('last_commit') if detail.get('ahead') == 0 else None
    if pr_head and runner and runner != pr_head:
        return f"held: new commits since PR #{last['number']}"
    pushed = detail.get('pushed')
    if pr_head and pushed and pushed != pr_head:
        seen = detail.get('runner_report_at') or ''
        if (
            seen > (detail.get('pushed_last_at') or detail.get('pushed_at') or '')
            and runner == pr_head
            and not detail.get('dirty_files')
        ):
            detail['stale_push_cleared'] = detail.pop('pushed')
            return ''
        return f"held: new commits since PR #{last['number']}"
    return ''


def inventory(c, computer):
    if retired(c, computer):
        return []
    owner = WORKTREE_OWNER
    return [
        dict(r)
        for r in c.execute(
            f"SELECT l.*,{owner} AS owner_id,t.status AS task_status,"
            "coalesce(b.state,'active') AS bot_state FROM task_links l JOIN tasks t ON t.id=l.task_id "
            # 'bot:'||slug = owner exactly when owner starts with 'bot:' and slug = its rest. Written that way the
            # join seeks bots' slug key; the expression form scanned every bot for each worktree link kept.
            f"LEFT JOIN bots b ON b.id=substr({owner},5) AND substr({owner},1,4)='bot:' "
            "WHERE l.kind='worktree' AND l.computer_id=? AND (coalesce(l.state,'unknown')<>'removed' "
            "OR (t.status NOT IN ('done','closed') AND b.state='active'))",
            (computer,),
        )
    ]


def attached(c, task_id, computer, bot):
    """The task's worktrees this bot's turn on this computer works in: its own, set up, not removed. A claimed
    task turn carries them (backend/execution.py) so the runner adds each to the session with its repo's rules."""
    if not task_id or not computer:
        return []
    rows = c.execute(
        "SELECT l.repo,l.branch,l.path,l.detail FROM task_links l JOIN tasks t ON t.id=l.task_id "
        f"WHERE l.task_id=? AND l.kind='worktree' AND l.computer_id=? AND l.state='present' AND {WORKTREE_OWNER}=? "
        "ORDER BY l.created_at",
        (task_id, computer, "bot:" + bot),
    ).fetchall()
    return [
        {"repo": r["repo"] or "", "branch": r["branch"] or "", "path": r["path"]}
        for r in rows
        if r["path"] and not json.loads(r["detail"] or "{}").get("setup_pending")
    ]


def allocation_has_pr(row, detail, prs):
    """A finished PR can release working trees only from the allocation it was opened for.

    A revived link keeps its original creation date and branch, so its allocation needs its own timestamp.
    Legacy links use creation; missing PR branch/repo metadata keeps its established compatibility behavior.
    """
    since = H.parse_ts(detail.get('allocation_started') or row['created_at'])
    if since is None:
        return False

    def at_or_after(value):
        # GitHub merge times can omit fractions that allocation timestamps include.
        timestamp = H.parse_ts(value)
        return timestamp is not None and timestamp >= since

    return any(
        at_or_after(pr['created_at'])
        and (not pr['pr_merged_at'] or at_or_after(pr['pr_merged_at']))
        and (not pr['repo'] or not row['repo'] or pr['repo'].casefold() == row['repo'].casefold())
        and (not pr['branch'] or not row['branch'] or pr['branch'] == row['branch'])
        for pr in prs
    )


def holdings(c, owner):
    """The bot's live worktrees, each with what clears it: `merged` or `closed` (its pull requests are finished and the
    computer releases it once the bot is idle), `merge_ready` (an approved, passing pull request), `task_finished`,
    or `in_progress`. A worktree the computer kept says why in `kept`."""
    rows = c.execute(
        "SELECT l.id,l.task_id,l.path,l.repo,l.branch,l.detail,l.created_at,coalesce(l.updated_at,l.created_at) AS updated_at,t.title,t.status FROM task_links l "
        "JOIN tasks t ON t.id=l.task_id WHERE l.kind='worktree' AND coalesce(l.state,'unknown')<>'removed' "
        "AND (l.computer_id IS NULL OR EXISTS (SELECT 1 FROM runners r WHERE r.id=l.computer_id AND r.revoked_at IS NULL)) "
        "AND coalesce(json_extract(l.detail,'$.owner'),t.owner_id)=? ORDER BY l.created_at",
        (owner,),
    ).fetchall()
    out = []
    for row in rows:
        prs = c.execute(
            "SELECT url,state,review_state,checks,mergeable,created_at,pr_merged_at,repo,branch FROM task_links WHERE task_id=? AND kind='pr'",
            (row['task_id'],),
        ).fetchall()
        states = [p['state'] for p in prs]
        detail = json.loads(row['detail'] or '{}')
        if row['status'] in CLOSED:
            clear, why = 'task_finished', 'task ' + row['status']
        elif (
            prs
            and all(s in PR_FINISHED for s in states)
            and (row['status'] != 'open' or allocation_has_pr(row, detail, prs))
        ):
            clear = 'merged' if any(s in ('merged', 'shipped') for s in states) else 'closed'
            why = 'pull request ' + clear
        elif any(
            p['state'] == 'open'
            and p['review_state'] == 'approved'
            and p['checks'] not in ('failing', 'approval')
            and p['mergeable'] != 'conflict'
            for p in prs
        ):
            clear, why = 'merge_ready', 'pull request approved, ready to merge'
        else:
            clear, why = 'in_progress', 'in progress'
        item = {
            'link_id': row['id'],
            'task_id': row['task_id'],
            'task': row['title'],
            'path': row['path'],
            'repo': row['repo'],
            'branch': row['branch'],
            'clear': clear,
            'why': why,
            'updated_at': row['updated_at'],
            'pull_requests': [{'url': p['url'], 'state': p['state']} for p in prs],
        }
        if detail.get('error') and (detail.get('cleanup_requested') or detail.get('release_requested')):
            item['kept'] = detail['error']
        elif detail.get('held') or detail.get('pr_error'):
            item['kept'] = detail.get('held') or detail['pr_error']
        out.append(item)
    order = {'merged': 0, 'closed': 1, 'task_finished': 2, 'merge_ready': 3, 'in_progress': 4}
    return sorted(out, key=lambda w: order[w['clear']])


def preparable(c, row, detail):
    """An idle computer prepares a reserved wait or a requested recovery with the same checkout proof."""
    if (
        row['state'] != 'pending'
        or detail.get('error')
        or detail.get('pending_expired')
        or detail.get('checkout_state') not in ('queued', 'initializing', 'checkout_ready', 'setup_running')
    ):
        return False
    recovery = bool(detail.get('recovery'))
    if recovery:
        task = H.task(c, row['task_id'])
        owner = detail.get('owner')
        if task['owner_id'] != owner or home_computer(c, H.actor_id(owner)) != row['computer_id']:
            return False
        computer = c.execute(
            'SELECT readiness FROM runners_with_state WHERE id=? AND revoked_at IS NULL', (row['computer_id'],)
        ).fetchone()
        if not computer or not readiness_document(computer['readiness']).get('worktree_recovery'):
            return False
        if start_refusal(c, task):
            return False
    return recovery or bool(detail.get('wait_id') and waits.preparing(c, row['id']))


def heartbeat(c, who, reports, capable, default_org="", live_tasks=None, *, preserve_replaced=False):
    rows = {r['id']: r for r in inventory(c, who.runner_id)}
    saved = []  # checkouts this computer has just saved and removed
    for report in reports or []:
        row = rows.get(report.link_id)
        if not row:
            continue
        if report.repo and row['repo'] is None:
            connection = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
            grants = R.access(c, H.actor_id(row['owner_id']), connection['org'] if connection else default_org)[
                'effective'
            ]
            grant = next(
                (r for r in grants if r['full_name'].lower() == report.repo.lower() and r['access'] == 'write'), None
            )
            if connection and not grant:
                c.execute(
                    "UPDATE task_links SET state='unknown',detail=?,updated_at=? WHERE id=?",
                    (
                        json.dumps(
                            {
                                **json.loads(row['detail'] or '{}'),
                                'error': 'This bot needs write access to the attached repository',
                            }
                        ),
                        H.now(),
                        row['id'],
                    ),
                )
                continue
            if not connection:
                try:
                    git_repository.address(report.repo)
                except ValueError:
                    continue
            row['repo'] = grant['full_name'] if connection else report.repo
            c.execute('UPDATE task_links SET repo=? WHERE id=?', (row['repo'], row['id']))
        detail = json.loads(row['detail'] or '{}')
        if detail.get('preserved_locally'):
            continue
        before = (row['state'], row['branch'], dict(detail))
        # 0.2.x runners do not send checkout_state. Keep their established report semantics
        # for links that were already known to exist (including offline/unknown links), while
        # never using that compatibility path for a modern queued/setup-pending checkout.
        legacy_restore_receipt = detail.get('legacy_restore_pending') is True or (row['added_by'] or '').startswith(
            'human:'
        )
        legacy_restore_passthrough = (
            legacy_restore_receipt
            and row['state'] in ('present', 'missing', 'unknown')
            and report.state in ('present', 'missing')
            and detail.get('checkout_state') is None
            and report.checkout_state is None
            and detail.get('setup_pending')
        )
        legacy_passthrough = (
            row['state'] in ('present', 'unknown', 'missing')
            and report.state in ('present', 'missing')
            and detail.get('checkout_state') is None
            and report.checkout_state is None
            and not detail.get('setup_pending')
        ) or legacy_restore_passthrough
        now = H.now()
        # A report that leaves a reading out (a removed checkout has no commit or activity) changes nothing:
        # detail keeps the last value, so comparing None with it would count as activity on every heartbeat.
        changed = any(
            getattr(report, key) is not None and detail.get(key) != getattr(report, key)
            for key in ('last_commit', 'dirty_files', 'last_activity')
        )
        # A push changes none of the above; only the count of commits not on the remote drops.
        pushed = report.ahead < detail.get('ahead', 0)
        if (changed or pushed) and detail.get('release_requested'):
            # A released worktree kept for unsaved work is tried again once that work changes (pushed, saved).
            for key in ('cleanup_attempts', 'cleanup_retry_at', 'cleanup_gave_up'):
                detail.pop(key, None)
        if changed or 'activity_at' not in detail:
            detail['activity_at'] = now
            detail.pop('stalled_woke', None)
        if detail.get('checkout_state') == 'legacy_present' and row['state'] not in ('present', 'unknown'):
            detail['checkout_state'] = 'unverified'
        legacy_complete = (
            detail.get('checkout_state') == 'legacy_present'
            and row['state'] in ('present', 'unknown')
            and not detail.get('setup_pending')
        )
        initialization_pending = (
            not legacy_complete
            and not legacy_passthrough
            and (
                detail.get('checkout_state') != 'ready'
                or not detail.get('expected_head')
                or not detail.get('checkout_target')
                or not detail.get('expected_base')
                or detail.get('setup_pending')
            )
        )
        if report.state == 'missing' and not initialization_pending:
            detail.setdefault('missing_since', now)
        else:
            detail.pop('missing_since', None)
            detail.pop('missing_woke', None)
        # Most reports have no overdue wake; read current task state only when one is due.
        if row['bot_state'] == 'active':
            for key, since, days, message in (
                ('missing_woke', detail.get('missing_since'), 1, 'Worktree missing for a day'),
                (
                    'stalled_woke',
                    detail.get('activity_at') if report.ahead else None,
                    3,
                    'Worktree has unpushed commits and no activity for three days',
                ),
            ):
                if (
                    since
                    and not detail.get(key)
                    and (
                        datetime.now(timezone.utc) - datetime.fromisoformat(since.replace('Z', '+00:00'))
                    ).total_seconds()
                    >= days * 86400
                ):
                    task = H._one(c, f"SELECT * FROM {H.TASKS} tasks WHERE id=?", (row['task_id'],))
                    if task['status'] not in CLOSED:
                        H._wake(
                            c,
                            task,
                            task['owner_id'],
                            message + ': ' + row['path'],
                            trigger='stall_check',
                            source=row['id'],
                        )
                        detail[key] = True
        # A stamped report is stale when the record was added, attached, re-queued or patched after the
        # computer read it; heartbeat writes don't count, or a busy worktree's reports would always be stale.
        # An unstamped one (an older computer) is stale only when it would move the checkout back.
        stale = (
            report.record_updated < (detail.get('record_changed') or row['updated_at'] or '')
            if report.record_updated is not None
            else stale_checkout_report(detail, report.checkout_state)
        )
        if report.state == 'removed' and not stale and detail.get('cleanup_requested'):
            if row['state'] != 'removed':
                released_event(c, row, detail)
                saved.append(row['id'])
            detail['removed_by'] = 'cleanup'
        reported = report.model_dump(
            exclude_none=True,
            exclude={'link_id', 'state', 'branch', 'checkout_state', 'record_updated', *(IDENTITY if stale else ())},
        )
        detail.update(reported)
        if detail.get('pushed') and (detail.get('pushed_last_at') or '') >= (detail.get('runner_report_at') or ''):
            detail['runner_report_at'] = now  # the computer's first report after a push webhook's delivery
        if report.error is None and not refused_cleanup(report.state, detail):
            detail.pop('error', None)  # every report carries the computer's current error, if any
        if report.backup_error is None:
            detail.pop('backup_error', None)  # and its latest wip/ copy's failure, if any
        legacy_present = (
            report.state == 'present'
            and report.checkout_state == 'legacy_present'
            and not detail.get('setup_pending')
            and (
                row['state'] == 'present'
                and detail.get('checkout_state') in (None, 'legacy_present')
                or row['state'] == 'unknown'
                and detail.get('checkout_state') == 'legacy_present'
                or _demoted_legacy_report(row, detail)
            )
        )
        if (
            report.checkout_state is not None
            and not stale
            and (report.checkout_state != 'legacy_present' or legacy_present)
        ):
            detail['checkout_state'] = report.checkout_state
        checkout_state = detail.get('checkout_state')
        completion_proven = (
            (
                checkout_state == 'ready'
                and bool(detail.get('expected_head'))
                and bool(detail.get('checkout_target'))
                and bool(detail.get('expected_base'))
                and not detail.get('setup_pending')
            )
            or legacy_present
            or (
                checkout_state == 'legacy_present'
                and not detail.get('setup_pending')
                and row['state'] in ('present', 'unknown')
            )
        )
        state = (
            (row['state'] if stale else 'removed')
            if report.state == 'removed'
            else report.state
            if legacy_passthrough
            else 'pending'
            if not completion_proven
            else row['state']
            if stale and report.state in ('pending', 'present')
            else 'pending'
            if row['state'] == 'pending'
            and report.state == 'present'
            and report.checkout_state not in ('ready', 'legacy_present')
            else 'pending'
            if row['state'] == 'pending' and row['repo'] and report.state == 'missing'
            else report.state
        )
        detail['current_branch'] = report.branch
        if not current_error(state, detail):
            detail.pop('error', None)
        branch = report.branch if report.state == 'present' and row['branch'] is None else None
        # Every heartbeat reports every worktree; only a difference is written. A write is a task change that every
        # open board follows (backend/events.py), and a computer retrying a failed cleanup reports every few seconds.
        # A tree a bot is working in moves its activity and size on every beat: those alone are written at most every
        # READINGS_EVERY seconds, nothing decides on them sooner (the stall wake waits days).
        readings = (
            (state, row['branch'] or branch) == before[:2]
            and row['updated_at']
            and row['updated_at'] > H.shift(now, seconds=-READINGS_EVERY)
            and all(detail.get(k) == before[2].get(k) for k in set(detail) | set(before[2]) if k not in READINGS)
        )
        if (state, row['branch'] or branch, detail) != before and not readings:
            c.execute(
                'UPDATE task_links SET state=?,branch=coalesce(branch,?),detail=?,updated_at=? WHERE id=?',
                (state, branch, json.dumps(detail), H.now(), row['id']),
            )
            row['updated_at'] = H.now()
        row['state'] = state
        row['detail'] = json.dumps(detail)
        if branch:
            row['branch'] = branch
    for link_id in saved:
        if carry_over(c, link_id, who.runner_id):
            rows.pop(link_id)  # now the new computer's: this computer's cleanup pass must not write its old record
    # What this computer reported may have freed a place, or finished preparing a reserved worktree.
    hosted = [r[0] for r in c.execute("SELECT 'bot:' || bot FROM assignments WHERE runner_id=?", (who.runner_id,))]
    waits.serve(c, hosted, default_org)
    if not capable:
        c.execute(
            "UPDATE task_links SET state='unknown' WHERE kind='worktree' AND computer_id=? AND state<>'removed' AND state<>'unknown'",
            (who.runner_id,),
        )
        return []
    # Serving can revive a removed link from the inventory read before the reports. Use its new allocation
    # state and detail, or this cleanup pass can overwrite the reset with the retired allocation's flags.
    rows.update({r['id']: r for r in inventory(c, who.runner_id)})
    # PR metadata is unchanged by cleanup; load it once rather than once per checkout.
    task_prs = task_pull_requests(c, (row['task_id'] for row in rows.values()))
    actions = []
    # This pass changes checkout records, not the tasks carried by active attempts. Share provenance only
    # inside this transaction: fifty finished trees must not walk the same hundred runs fifty times.
    live_tasks = {} if live_tasks is None else live_tasks
    # What decides whether a finished tree may go is read once for all of them: a computer keeps dozens (each refused
    # cleanup stays), and asked tree by tree one heartbeat ran 288 statements under the write lock.
    finishing = [
        (row, json.loads(row['detail'] or '{}'))
        for row in rows.values()
        if row['state'] in ('present', 'pending')
        and (links := task_prs.get(row['task_id']))
        and all(pr['state'] in PR_FINISHED for pr in links)
    ]
    unlinked_trees = unlinked_pushes(c, finishing, task_prs)
    for part in H.chunks({row['task_id'] for row, _ in finishing}):
        for task_id, owner in c.execute(
            'SELECT id,owner_id FROM tasks WHERE id IN (%s)' % ','.join('?' * len(part)), part
        ):
            live_tasks[("task_owner", task_id)] = owner
    moved_to = {}  # each owner's computer when it is not this one, read once per pass
    runner_version = None  # this computer's runner version, read once per pass when a checkout is left behind
    for row in rows.values():
        detail = json.loads(row['detail'] or '{}')
        if detail.get('preserved_locally'):
            continue
        stored = dict(detail)
        pr_links = task_prs.get(row['task_id'], [])
        prs = [pr['state'] for pr in pr_links]
        finished = all(state in PR_FINISHED for state in prs)
        closed = row['task_status'] in CLOSED or row['bot_state'] == 'archived' or detail.get('delete_requested')
        if row['state'] == 'removed':
            away = None
        elif (away := moved_to.get(row['owner_id'], '')) == '':
            away = moved_to[row['owner_id']] = saved_away(c, row, who.runner_id)
        if away:
            detail['left_behind'] = away
            if runner_version is None:
                found = c.execute('SELECT version FROM runner_states WHERE runner_id=?', (who.runner_id,)).fetchone()
                runner_version = (found and found[0]) or ''
            tries_for = f'{away} {runner_version}'.strip()
            if detail.get(LEFT_BEHIND_TRIES) != tries_for:
                # Saving and removing a left-behind checkout is a new job: refusals before the move (a finished task's
                # ignored files, the token the bot's old assignment was refused) must not have used up its tries. A
                # checkout marked before this key existed gets its fresh count once too. So does one whose computer
                # was updated since: an older runner refuses what a newer one saves and removes, and a server updated
                # first must not have spent the tries on it (task #7027).
                detail[LEFT_BEHIND_TRIES] = tries_for
                for key in ('cleanup_attempts', 'cleanup_retry_at', 'cleanup_gave_up'):
                    detail.pop(key, None)
        else:
            detail.pop('left_behind', None)
            detail.pop(LEFT_BEHIND_TRIES, None)
        # A worktree whose pull requests are all merged or closed has done its job even while its task waits on
        # something else (a release, an acceptance): it is released so it stops counting against the bot's limit.
        # The computer removes it only while no turn runs on its task and only when it is clean and pushed (runner-rs worktrees.rs).
        # A `pending` one too: a reservation or checkout that never finished must not hold a place for work that is
        # done (one sat pending for days after its pull request shipped).
        # A tree coming back for a reopened task is new work starting: it is judged once it is present.
        released = (
            not closed
            and not away  # a release refuses unsaved work; a left-behind checkout's is saved before it goes
            and bool(prs)
            and finished
            and (row['state'] == 'present' or row['state'] == 'pending' and not detail.get('restore_on_reopen'))
        )
        # Its own branch's commits with no pull request linked are nobody's yet: the tree stays and says why.
        unlinked = released and row['id'] in unlinked_trees
        held = (
            f"held: commits on {row['branch']} with no pull request linked"
            if unlinked
            else held_reason(c, row, detail, live_tasks, pr_links)
            if released
            else ''
        )
        if row['state'] == 'pending' and (released or closed) and waits.preparing(c, row['id']):
            held = held or 'held: reserved for a waiting turn'
        if held:
            released = False
            detail['held'] = held
        else:
            detail.pop('held', None)
        if released and row['task_status'] == 'open' and not allocation_has_pr(row, detail, pr_links):
            released = False
        reason = (
            'task finished'
            if closed
            else 'bot moved to another computer'
            if away
            else 'pull request merged'
            if any(s in ('merged', 'shipped') for s in prs)
            else 'pull request closed'
        )
        if (
            row['state'] == 'pending'
            and not held
            and (released or away or closed and (finished or detail.get('delete_requested')))
            and detail.get('checkout_state') in ('queued', 'attached_pending')
            and not (detail.get('current_branch') or detail.get('last_commit'))
        ):  # nothing reported on disk
            cancel_pending(c, row, detail, 'No longer needed: ' + reason)
            if away and detail.get('recovery'):
                carry_over(c, row['id'], who.runner_id)  # the bot moved on before its saved work was set up here
            continue
        # A tree released in this same pass is not told to retry its setup: the retry would only be removed again.
        if (
            row['state'] == 'pending'
            and not closed
            and not released
            and not away
            and not detail.get('pending_expired')
            and detail.get('checkout_state') != 'setup_failed'
            and H.shift(row['updated_at'] or row['created_at'], hours=PENDING_HOURS) < H.now()
            and not live_turn(c, row['task_id'], row['owner_id'], live_tasks)
        ):
            expire_pending(c, row, detail)
        if released and not detail.get('release_requested'):
            detail['release_requested'] = True
            for key in ('cleanup_attempts', 'cleanup_retry_at', 'cleanup_gave_up'):
                detail.pop(key, None)
        elif not released and detail.get('release_requested') and row['state'] != 'removed':
            detail.pop('release_requested', None)
            if closed:
                # The release's refusals do not count against the finished task's removal: that one saves unpushed
                # commits to wip/ instead of refusing (runner-rs worktrees.rs), so it gets its own tries.
                for key in ('cleanup_attempts', 'cleanup_retry_at', 'cleanup_gave_up'):
                    detail.pop(key, None)
        # Only worktrees that actually existed when closed are eligible on reopening.
        if closed and row['state'] == 'present' and not detail.get('delete_requested'):
            detail['restore_on_reopen'] = True
        # A closed task's tree goes even while a pull request is still open: its branch is already on GitHub, and the
        # computer saves anything unsaved or unpushed to a wip/ branch before it removes the tree (runner-rs worktrees.rs).
        # Restore and guarded retired-computer preparation select the same saved history before setup.
        action = (
            'remove'
            if (closed or released or away) and row['state'] != 'removed'
            else 'restore'
            if not closed
            and restore_requested(row, detail)
            and (row['state'] == 'removed' or not detail.get('recovery'))
            else 'prepare'
            if not closed and preparable(c, row, detail)
            else None
        )
        if action == 'restore' and row['state'] == 'removed':
            # Cleanup on this computer restores local history; the earlier remote recovery is over.
            detail.pop('recovery', None)
        if detail.get('delete_requested') and row['state'] == 'removed':
            c.execute('DELETE FROM task_links WHERE id=?', (row['id'],))
            continue
        if action == 'remove':
            detail['cleanup_requested'] = True
            detail['release_reason'] = reason
            if preserve_replaced and row['task_status'] in CLOSED and not detail.get('preservation_retry'):
                # Retry removals that exhausted their attempts before this computer could keep a checkout locally.
                detail['preservation_retry'] = True
                for key in ('cleanup_attempts', 'cleanup_retry_at', 'cleanup_gave_up'):
                    detail.pop(key, None)
            # A refused cleanup (a worktree holding files it keeps) is asked again with backoff, then left for a
            # person: retried on every heartbeat it never succeeds and only churns the task (CLEANUP_TRIES).
            if detail.get('error'):
                now = H.now()
                if detail.get('cleanup_retry_at') and now < detail['cleanup_retry_at']:
                    action = None
                elif detail.get('cleanup_attempts', 0) >= CLEANUP_TRIES:
                    if away:
                        # Keep trying a blocked handoff after the fast retries, for example after access is restored.
                        detail.pop('cleanup_gave_up', None)
                        detail['cleanup_retry_at'] = H.shift(now, hours=1)
                    else:
                        action = None
                        detail['cleanup_gave_up'] = True
                else:
                    detail['cleanup_attempts'] = detail.get('cleanup_attempts', 0) + 1
                    detail['cleanup_retry_at'] = H.shift(now, minutes=2 ** detail['cleanup_attempts'])
        elif detail.get('cleanup_requested') and row['state'] != 'removed' and not away:
            # Removal is no longer asked (the task reopened): the refused cleanup's record goes with it.
            for key in (
                'cleanup_requested',
                'cleanup_attempts',
                'cleanup_retry_at',
                'cleanup_gave_up',
                'release_reason',
            ):
                detail.pop(key, None)
        if detail != stored:
            c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps(detail), row['id']))
        if action and (action == 'remove' or row['repo'] and row['branch']):
            actions.append(
                {
                    'link_id': row['id'],
                    'action': action,
                    'branch': row['branch'],
                    'path': row['path'],
                    'task_id': row['task_id'],
                    'repo': row['repo'],
                    'owner': H.actor_id(row['owner_id']),
                    'prs_finished': bool(prs) and finished,
                    'task_closed': bool(closed),
                    **({'release': True} if released else {}),
                    **(
                        {'cleanup_retry_generation': detail['cleanup_retry_generation']}
                        if action == 'remove' and detail.get('cleanup_retry_generation')
                        else {}
                    ),
                }
            )

    return actions


def _recovery(existing, detail):
    """Turn a checkout record on a retired computer into a queued recovery: its last report becomes history and the
    next computer restores it from the task branch or a newer wip/ copy (runner-rs recover_retired)."""
    old = {
        k: detail[k]
        for k in (
            'last_commit',
            'pushed',
            'ahead',
            'behind',
            'dirty_files',
            'current_branch',
            'recovery_note',
            'backed_up',
        )
        if k in detail
    }
    old.update(computer_id=existing['computer_id'], branch=existing['branch'], path=existing['path'])
    # A later checkout cannot account for work left on an earlier computer.
    history = detail.get('retired_worktrees') or (
        [detail['retired_worktree']] if detail.get('retired_worktree') else []
    )
    history = [*history, old]
    previous = detail.get('recovery') or {}
    # A fallback starts another branch; its origin need not contain the abandoned branch's heads.
    heads = {h for tree in history if tree.get('branch') == existing['branch'] for h in H.worktree_heads(tree)}
    if previous.get('branch') == existing['branch']:
        heads.update(previous.get('published_heads') or [previous.get('published_head')])
    heads = sorted(h for h in heads if isinstance(h, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', h))
    head = detail.get('pushed') or (detail.get('last_commit') if detail.get('ahead') == 0 else None)
    if not isinstance(head, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', head):
        head = heads[-1] if heads else None
    detail['retired_worktree'] = old
    detail['retired_worktrees'] = history
    detail['recovery'] = {
        'branch': existing['branch'],
        'published_head': head,
        'published_heads': heads,
        'fallback_branch': f"tico/{existing['task_id'][:8]}-recovery-{uuid.uuid4().hex[:12]}",
    }
    # The old report belongs to that computer. New reports describe only the replacement checkout.
    for key in (
        'last_commit',
        'pushed',
        'ahead',
        'behind',
        'dirty_files',
        'current_branch',
        'size_mb',
        'runner_report_at',
        'wait_id',
        'recovery_note',
        'missing_since',
        'stale_notified',
        'backed_up',
        'backup_error',
    ):
        detail.pop(key, None)


def _reallocate(c, existing, detail, computer, owner, attaching=False):
    """Queue link `existing` again on `computer` for `owner`, with `detail` already carrying any recovery."""
    # This is a new allocation on the same link, not another attempt to release the retired tree.
    # A link released before the spelling changed holds `cancelled` in its stored detail.
    for key in (
        *REMOVAL,
        'release_reason',
        'removed_by',
        'restore_on_reopen',
        'canceled',
        'cancelled',
        'cleanup_attempts',
        'cleanup_retry_at',
        'cleanup_gave_up',
        'cleanup_retry_generation',
        'pending_expired',
        'error',
        'held',
        'left_behind',
        LEFT_BEHIND_TRIES,
    ):
        detail.pop(key, None)
    detail['allocation_started'] = H.now()
    detail['owner'] = owner
    detail.update(checkout_state='attached_pending' if attaching else 'queued', setup_pending=not attaching)
    detail.pop('expected_head', None)
    detail.pop('checkout_target', None)
    detail.pop('expected_base', None)
    now = detail['record_changed'] = H.now()
    c.execute(
        "UPDATE task_links SET state='pending',computer_id=?,detail=?,updated_at=? WHERE id=?",
        (computer, json.dumps(detail), now, existing['id']),
    )


def follow_replacement(c, gone, computer, bots):
    """A cloud machine made again on a new disk: its new computer `computer` takes the place of the computers in `gone`
    (revoked). Each open checkout the machine's `bots` had there moves to `computer` as a queued recovery, so the new
    computer rebuilds it from the task branch or the newer wip/ copy its predecessor pushed, without the bot asking
    (task #3448). A checkout of a finished task, one asked to be removed, or one of a task that changed hands is closed
    instead, its last report kept as history. Other computers
    (a bot's own, re-registered by a person) never come here. Returns (moved, closed)."""
    gone = [g for g in gone if g and g != computer and retired(c, g)]
    owners = {'bot:' + b for b in bots}
    if not gone or not owners:
        return 0, 0
    moved = closed = 0
    for part in H.chunks(gone):
        rows = c.execute(
            "SELECT l.*,t.owner_id,t.status AS task_status FROM task_links l JOIN tasks t ON t.id=l.task_id "
            "WHERE l.kind='worktree' AND coalesce(l.state,'unknown')<>'removed' AND l.computer_id IN (%s) "
            "ORDER BY l.created_at" % ','.join('?' * len(part)),
            part,
        ).fetchall()
        for existing in rows:
            detail = json.loads(existing['detail'] or '{}')
            owner = detail.get('owner', existing['owner_id'])
            if owner not in owners or not existing['repo']:
                continue  # another computer's bot, or an attached folder with no repository to rebuild from
            # Closed, not moved: a finished task; a checkout someone asked to delete (`tico task unlink`, which a
            # rebuild would undo); a task that changed hands, whose new owner adds its own checkout. The last report
            # is kept (head, published head, unpushed count, the wip/ copy's head): reopening the task recovers it.
            changed_hands = owner != existing['owner_id']
            if existing['task_status'] in CLOSED or changed_hands or detail.get('delete_requested'):
                last = json.loads(status(c, existing, gone=True)['detail'] or '{}')
                now = detail['record_changed'] = H.now()
                detail.update(removed_by='replacement', release_reason=last.get('error') or RETIRED)
                c.execute(
                    "UPDATE task_links SET state='removed',detail=?,updated_at=? WHERE id=?",
                    (json.dumps(detail), now, existing['id']),
                )
                closed += 1
                continue
            _recovery(existing, detail)
            _reallocate(c, existing, detail, computer, owner)
            moved += 1
    return moved, closed


def carry_over(c, link_id, computer):
    """A left-behind checkout `computer` has just saved and removed: an open task its bot still owns gets it back on
    the bot's current computer, as the same queued recovery a retired computer's checkout gets (runner-rs
    recover_retired: the task branch or the newer wip/ copy this computer pushed). That is `computer` itself when the
    bot came back while it was being removed. A finished task, or one that changed hands, gets nothing back: reopening
    it restores the checkout, and a new owner adds its own. Called once, by whichever report of the removal comes
    first: the task link's or the heartbeat's."""
    row = c.execute(
        f"SELECT l.*,{WORKTREE_OWNER} AS owner_id,t.status AS task_status,t.owner_id AS task_owner "
        "FROM task_links l JOIN tasks t ON t.id=l.task_id WHERE l.id=? AND l.state='removed' AND l.computer_id=?",
        (link_id, computer),
    ).fetchone()
    if not row or not row['repo'] or row['task_status'] in CLOSED or row['owner_id'] != row['task_owner']:
        return False
    detail = json.loads(row['detail'] or '{}')
    to = home_computer(c, H.actor_id(row['owner_id'])) if H.is_bot(row['owner_id'] or '') else None
    if (
        detail.get('preserved_locally')
        or detail.get('delete_requested')
        or not to
        or to == computer
        and not detail.get('left_behind')
    ):
        return False
    _recovery(row, detail)
    _reallocate(c, row, detail, to, row['owner_id'])
    return True


def provision(c, who, task, repo, path=None, branch=None, default_org='', brief=False):
    """The one path a task worktree is made or reused by: the owner bot's request, a person's, and a worktree wait
    being served (backend/worktree_waits.py) all go through it, so each checks permission, ownership and computer.
    `brief` refuses a bot at its limit without listing its worktrees: a wait asks on every heartbeat, and nobody reads
    that refusal."""
    bot = H.actor_id(task['owner_id'])
    connection = c.execute("SELECT * FROM github_app WHERE id='app'").fetchone()
    org = connection['org'] if connection else default_org
    grants = R.access(c, bot, org)['effective']
    grant = next(
        (r for r in grants if repo and r['full_name'].lower() == repo.lower() and r['access'] == 'write'), None
    )
    if repo and connection and not grant:
        raise Problem('forbidden', 'This bot needs write access to this repository', 403)
    if repo and not connection:
        try:
            git_repository.address(repo)
        except ValueError as exc:
            raise Problem('worktree_repo', str(exc), 422) from None
    assigned = waits._computer(c, bot)
    if not assigned or not readiness_document(assigned['readiness']).get('worktrees'):
        raise Problem('computer_update', 'Update this computer to use task worktrees', 409)
    if (
        who.role == 'bot'
        and who.runner_id != assigned['id']
        and not (who.actor != task['owner_id'] and H.task_represents(c, who.actor, task['owner_id']))
    ):
        raise Problem('forbidden', 'Worktree belongs on the bot\'s computer', 403)
    attaching = path is not None
    short = task['id'][:8]
    repo = grant['full_name'] if connection and grant else repo
    path = relative(path or f'tasks/{short}/{git_repository.folder(repo)}')
    parts = PurePosixPath(path).parts
    if attaching and parts[0].casefold() == 'tasks' and (len(parts) < 3 or parts[1] != short):
        raise Problem('worktree_path', 'This worktree belongs to another task', 409)
    candidates = list(
        c.execute(
            "SELECT * FROM task_links WHERE kind='worktree' AND (computer_id=? OR task_id=?)",
            (assigned['id'], task['id']),
        )
    )
    canonical = unicodedata.normalize('NFC', path).casefold()
    existing = next(
        (r for r in candidates if unicodedata.normalize('NFC', r['path'] or '').casefold() == canonical), None
    )
    if not attaching and not existing:
        # An attached tree or an earlier allocation can have a different folder from today's managed name.
        existing = next(
            (
                r
                for r in candidates
                if r['task_id'] == task['id']
                and (r['repo'] or '').lower() == repo.lower()
                and r['state'] != 'removed'
                and retired(c, r['computer_id'])
                and json.loads(r['detail'] or '{}').get('owner', task['owner_id']) == task['owner_id']
            ),
            None,
        )
        if existing:
            path = relative(existing['path'])
            canonical = unicodedata.normalize('NFC', path).casefold()
            if any(
                r['id'] != existing['id']
                and r['computer_id'] == assigned['id']
                and unicodedata.normalize('NFC', r['path'] or '').casefold() == canonical
                for r in candidates
            ):
                raise Problem('worktree_path', 'This worktree path is already used on this computer', 409)
    suffix = ''
    if existing and not attaching and existing['task_id'] == task['id']:
        owner = json.loads(existing['detail'] or '{}').get('owner', task['owner_id'])
        if owner != task['owner_id'] and existing['state'] != 'removed':
            suffix = '-' + ((H.bot(c, bot) or {}).get('slug') or bot)  # a folder name people read: the slug now
            path = relative(path + suffix)
            canonical = unicodedata.normalize('NFC', path).casefold()
            existing = next(
                (r for r in candidates if unicodedata.normalize('NFC', r['path'] or '').casefold() == canonical), None
            )
    if existing:
        detail = json.loads(existing['detail'] or '{}')
        owner = detail.get('owner', task['owner_id'])
        if (
            existing['task_id'] != task['id']
            or existing['path'] != path
            or owner != task['owner_id']
            and existing['state'] != 'removed'
        ):
            raise Problem('worktree_path', 'This worktree belongs to another task', 409)
        if detail.get('preserved_locally'):
            raise Problem(
                'worktree_path', 'This path holds a preserved checkout from before the repository changed', 409
            )
        if (
            existing['state'] != 'removed'
            and existing['computer_id'] != assigned['id']
            and not retired(c, existing['computer_id'])
        ):
            raise Problem('forbidden', 'Worktree belongs to another live computer', 403)
        if existing['state'] != 'removed' and not retired(c, existing['computer_id']):
            detail = json.loads(existing['detail'] or '{}')
            if (
                detail.get('recovery')
                and detail.get('checkout_state') == 'queued'
                and not readiness_document(assigned['readiness']).get('worktree_recovery')
            ):
                raise Problem('computer_update', 'Update this computer to bring back work from a retired computer', 409)
            if existing['state'] == 'pending' and detail.get('pending_expired'):
                # A retry after the deadline starts the same worktree over: same link, path and branch.
                if why := start_refusal(c, task):
                    raise Problem('worktree_start', why, 409)
                # A folder already checked out keeps its phase and proof: the registered setup command
                # (`tico task worktree setup`, the one the expiry names) resumes it in place. Only a checkout that
                # never got that far is queued again.
                for key in ('pending_expired', 'error'):
                    detail.pop(key, None)
                if checked_out(detail):
                    detail['setup_pending'] = True
                elif detail.get('checkout_state') != 'attached_pending':
                    for key in IDENTITY:
                        detail.pop(key, None)
                    detail.update(checkout_state='queued', setup_pending=True)
                now = detail['record_changed'] = H.now()
                c.execute(
                    'UPDATE task_links SET detail=?,updated_at=? WHERE id=?', (json.dumps(detail), now, existing['id'])
                )
            return {
                'link_id': existing['id'],
                'branch': existing['branch'],
                'path': existing['path'],
                'state': existing['state'],
                'checkout_state': detail.get('checkout_state'),
                'setup_pending': detail.get('setup_pending', False),
                'expected_head': detail.get('expected_head'),
                'checkout_target': detail.get('checkout_target'),
                'expected_base': detail.get('expected_base'),
                **{
                    k: detail[k]
                    for k in ('recovery', 'retired_worktree', 'retired_worktrees', 'recovery_note')
                    if k in detail
                },
            }
    # A new or restored tree only for work a coding step can run on now; an existing one is still answered above.
    if why := start_refusal(c, task):
        raise Problem('worktree_start', why, 409)
    count = c.execute(
        "SELECT count(*) FROM task_links l JOIN tasks t ON t.id=l.task_id WHERE l.kind='worktree' AND coalesce(json_extract(l.detail,'$.owner'),t.owner_id)=? AND coalesce(l.state,'unknown')<>'removed' "
        "AND (l.computer_id IS NULL OR EXISTS (SELECT 1 FROM runners r WHERE r.id=l.computer_id AND r.revoked_at IS NULL))",
        (task['owner_id'],),
    ).fetchone()[0]
    if count >= LIMIT and brief:
        raise Problem('worktree_limit', f'This bot already has {LIMIT} worktrees.', 409, extra={'limit': LIMIT})
    if count >= LIMIT:
        held = holdings(c, task['owner_id'])
        # Worded so a bot never removes a worktree by hand: finished ones free themselves.
        detail = f'This bot already has {LIMIT} worktrees.'
        merge = [w['path'] for w in held if w['clear'] == 'merge_ready']
        freeing = [w['path'] for w in held if w['clear'] in ('merged', 'closed', 'task_finished') and not w.get('kept')]
        kept = [f"{w['path']} ({w['kept']})" for w in held if w.get('kept')]
        if merge:
            detail += ' Merge these approved pull requests: ' + '; '.join(merge) + '.'
        if freeing:
            detail += (
                ' These are finished and free themselves once you are idle; do not remove them: '
                + '; '.join(freeing)
                + '.'
            )
        if kept:
            detail += ' Kept for the reason given; save or discard that work: ' + '; '.join(kept) + '.'
        if not (merge or freeing or kept):
            # Nothing frees itself, and nothing is removed to make room: name the oldest idle ones to clean up.
            idle = [f"{w['path']} ({w['task']})" for w in sorted(held, key=lambda w: w['updated_at'] or '')[:3]]
            detail += ' Clean one up before making another. Oldest idle: ' + '; '.join(idle) + '.'
        raise Problem('worktree_limit', detail, 409, extra={'worktrees': held, 'limit': LIMIT})
    if existing:
        detail = json.loads(existing['detail'] or '{}')
        if retired(c, existing['computer_id']):
            if not readiness_document(assigned['readiness']).get('worktree_recovery'):
                raise Problem('computer_update', 'Update this computer to bring back work from a retired computer', 409)
            if attaching:
                raise Problem('worktree_path', 'Use add to bring back work from a retired computer', 409)
            _recovery(existing, detail)
        else:
            # A recovered tree later released here follows the ordinary local reuse rules.
            detail.pop('recovery', None)
        _reallocate(c, existing, detail, assigned['id'], task['owner_id'], attaching)
        return {
            'link_id': existing['id'],
            'branch': existing['branch'],
            'path': existing['path'],
            'state': 'pending',
            'checkout_state': 'attached_pending' if attaching else 'queued',
            'setup_pending': not attaching,
            'expected_head': None,
            'checkout_target': None,
            'expected_base': None,
            **{
                k: detail[k]
                for k in ('recovery', 'retired_worktree', 'retired_worktrees', 'recovery_note')
                if k in detail
            },
        }
    slug = slugify(task['title'])[:50] or 'task'
    branch = branch or (None if attaching else f'tico/{short}-{slug}{suffix}')
    if branch is not None and (
        not re.fullmatch(r'[A-Za-z0-9_./-]+', branch)
        or branch.startswith('-')
        or '..' in branch
        or '@{' in branch
        or branch.endswith(('/', '.', '.lock'))
        or '//' in branch
    ):
        raise Problem('worktree_branch', 'Invalid worktree branch', 422)
    link = uuid.uuid4().hex
    now = H.now()
    c.execute(
        "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,repo,branch,computer_id,path,updated_at) VALUES(?,?,'worktree',?,?,'pending',?,?,?,?,?,?,?)",
        (
            link,
            task['id'],
            'worktree:' + link,
            repo or 'Worktree',
            who.actor,
            now,
            repo,
            branch,
            assigned['id'],
            path,
            now,
        ),
    )
    c.execute(
        'UPDATE task_links SET detail=? WHERE id=?',
        (
            json.dumps(
                {
                    'owner': task['owner_id'],
                    'checkout_state': 'attached_pending' if attaching else 'queued',
                    'setup_pending': not attaching,
                    'record_changed': now,
                }
            ),
            link,
        ),
    )
    return {
        'link_id': link,
        'branch': branch,
        'path': path,
        'state': 'pending',
        'checkout_state': 'attached_pending' if attaching else 'queued',
        'setup_pending': not attaching,
        'expected_head': None,
        'checkout_target': None,
        'expected_base': None,
    }


def _check(c, who, tid, auth):
    validate_identity(c, who)
    task_id = auth.resolve_task(c, who, tid)
    row = auth.task(c, who, task_id)
    H._writer(c, who.actor, task_id=task_id)
    human = who.role == 'owner' or who.role == 'human' and H.can_move(c, who.actor)
    if not H.is_bot(row['owner_id']) or not (human or H.task_represents(c, who.actor, row['owner_id'])):
        raise Problem(
            'forbidden', "Only the task's owner bot, its managers or a human mover manages its worktrees", 403
        )
    return row


router = api_routing.router()


@router.post('/api/v2/tasks/{tid}/worktrees')
def create(request: Request, tid: str, body: Create, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        task = _check(c, who, tid, auth)
        try:
            return provision(c, who, task, body.repo, default_org=store.settings.github_owner)
        except Problem as problem:
            # The bot's own turn at its limit: the wait is kept (backend/worktree_waits.py) with the refusal, so
            # it is returned rather than raised, which would roll it back; a retry with the same key replays it.
            wait = waits.record(c, who, task, body.repo, problem)
            if not wait:
                raise
            return {'_worktree_wait': waits.refusal(problem, wait)}

    result = mutate(request, body, work)
    if isinstance(result, dict) and '_worktree_wait' in result:
        refused = result['_worktree_wait']
        raise Problem(
            'worktree_limit',
            refused['detail'],
            409,
            extra={'worktrees': refused['worktrees'], 'limit': LIMIT, 'wait': refused['wait']},
        )
    return result


@router.post('/api/v2/tasks/{tid}/worktrees/attach')
def attach(request: Request, tid: str, body: Attach, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        task = _check(c, who, tid, auth)
        path = relative(body.path)
        repo = body.repo
        return provision(c, who, task, repo, path, body.branch, default_org=store.settings.github_owner)

    return mutate(request, body, work)


@router.patch('/api/v2/tasks/{tid}/links/{link_id}')
def update(request: Request, tid: str, link_id: str, body: Update, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        validate_identity(c, who)
        task_id = auth.resolve_task(c, who, tid) if who.role != 'runner' else tid
        link = c.execute(
            "SELECT * FROM task_links WHERE id=? AND task_id=? AND kind='worktree'", (link_id, task_id)
        ).fetchone()
        if not link:
            raise Problem('not_found', 'No such task worktree', 404)
        if who.role == 'runner':
            if link['computer_id'] != who.runner_id:
                raise Problem('forbidden', 'Worktree belongs to another computer', 403)
        else:
            _check(c, who, tid, auth)
            if who.role != 'bot' or link['computer_id'] != who.runner_id:
                raise Problem('forbidden', 'The computer or owner bot confirms its worktree', 403)
        if body.computer_id and body.computer_id != who.runner_id:
            raise Problem('forbidden', 'Cannot attach on another computer', 403)
        detail = json.loads(link['detail'] or '{}')
        if body.recovery_branch_missing:
            recovery = detail.get('recovery') or {}
            if (
                not recovery.get('fallback_branch')
                or detail.get('checkout_state') != 'queued'
                or any(detail.get(key) for key in IDENTITY)
            ):
                raise Problem('worktree_branch', 'Only a queued recovery can start a new branch', 409)
            detail['recovery_note'] = (
                'No pushed work could be recovered from origin. Starting a new branch from the default branch.'
            )
            if link['branch'] != recovery['fallback_branch']:
                H._task_event(
                    c,
                    task_id,
                    H.TICO_ACTOR,
                    'link',
                    link['branch'],
                    recovery['fallback_branch'],
                    detail['recovery_note'],
                )
            c.execute('UPDATE task_links SET branch=? WHERE id=?', (recovery['fallback_branch'], link_id))
        checkout_state = body.checkout_state if body.checkout_state is not None else detail.get('checkout_state')
        setup_pending = body.setup_pending if body.setup_pending is not None else detail.get('setup_pending', False)
        legacy_restore_report = (
            who.role == 'runner'
            and body.state == 'present'
            and body.checkout_state is None
            and body.setup_pending is True
            and link['state'] == 'pending'
            and link['added_by'].startswith('human:')
            and detail.get('checkout_state') in (None, 'queued')
        )
        # A runner from before checkout records adds a worktree, then reports it present with only its path
        # (and runs setup itself, reporting setup_pending after). Accept that one report on the link it just
        # added, still queued, as legacy_present with setup still pending; it never certifies a ready checkout.
        # The same old clients also attach an existing tree (bare present on an attached_pending link; attach runs
        # no setup) and close both add and attach with one more bare present, which confirms what is recorded.
        bare_present = (
            body.state == 'present'
            and body.checkout_state is None
            and body.setup_pending is None
            and body.expected_head is None
            and body.checkout_target is None
            and body.expected_base is None
            and (who.role == 'runner' or link['added_by'] == who.actor)
        )
        legacy_add_report = bare_present and link['state'] == 'pending' and detail.get('checkout_state') == 'queued'
        legacy_attach_report = (
            bare_present and link['state'] == 'pending' and detail.get('checkout_state') == 'attached_pending'
        )
        legacy_confirm = (
            bare_present and link['state'] == 'present' and detail.get('checkout_state') == 'legacy_present'
        )
        if (
            body.state == 'present'
            and (
                checkout_state != 'ready'
                or setup_pending
                or not body.expected_head
                or not body.checkout_target
                or not body.expected_base
            )
            and not (legacy_restore_report or legacy_add_report or legacy_attach_report or legacy_confirm)
        ):
            raise Problem(
                'worktree_not_ready', 'Checkout and setup must complete before a worktree is reported present', 409
            )
        if body.cleanup and who.role != 'runner':
            raise Problem('forbidden', 'Only the computer reports cleanup', 403)
        if body.preserved_locally:
            if not body.cleanup or body.state != 'removed' or H.task(c, task_id)['status'] not in CLOSED:
                raise Problem('worktree_cleanup', 'Local preservation requires cleanup of a finished task', 409)
            detail['preserved_locally'] = True
            detail['release_reason'] = 'repository history changed; checkout kept on its computer'
            for key in (
                'restore_on_reopen',
                'cleanup_requested',
                'cleanup_attempts',
                'cleanup_retry_at',
                'cleanup_gave_up',
            ):
                detail.pop(key, None)
        if body.cleanup and body.state == 'removed':
            if link['state'] != 'removed':
                released_event(c, dict(link), detail)
            detail['removed_by'] = 'cleanup'
        elif body.state == 'removed':
            detail.pop('restore_on_reopen', None)
            detail['removed_by'] = who.actor
            detail.pop('cleanup_requested', None)
        if legacy_restore_report:
            # Released 0.2.x runners report a restored human worktree as present while
            # setup_pending, without the newer checkout proof fields. Accept that legacy
            # receipt so the runner stops repeating restore, but preserve the incomplete
            # setup state and do not manufacture a completion marker.
            for key in ('checkout_state', 'expected_head', 'checkout_target', 'expected_base'):
                detail.pop(key, None)
            detail['legacy_restore_pending'] = True
        if legacy_add_report or legacy_attach_report:
            for key in ('expected_head', 'checkout_target', 'expected_base'):
                detail.pop(key, None)
            detail.update(checkout_state='legacy_present', setup_pending=legacy_add_report)
        if body.setup_pending is not None:
            detail['setup_pending'] = body.setup_pending
        if body.checkout_state is not None:
            detail['checkout_state'] = body.checkout_state
        if body.expected_head is not None:
            detail['expected_head'] = body.expected_head
        if body.checkout_target is not None:
            detail['checkout_target'] = body.checkout_target
        if body.expected_base is not None:
            detail['expected_base'] = body.expected_base
        if body.skipped_files is not None:
            detail['skipped_files'] = [str(name)[:1000] for name in body.skipped_files]
        for key in ('snapshot_skipped', 'restore_source'):
            if getattr(body, key) is not None:
                detail[key] = getattr(body, key)
        if not current_error(body.state or link['state'], detail):
            detail.pop('error', None)  # a successful setup supersedes the failed action before it
        if body.checkout_state is not None or body.state in ('present', 'removed'):
            detail.pop('pending_expired', None)  # the retry is making progress again
        fields = body.model_dump(
            exclude_none=True,
            exclude={
                'cleanup',
                'preserved_locally',
                'recovery_branch_missing',
                'setup_pending',
                'checkout_state',
                'expected_head',
                'checkout_target',
                'expected_base',
                'skipped_files',
                'snapshot_skipped',
                'restore_source',
            },
        )
        now = detail['record_changed'] = H.now()
        fields['detail'] = json.dumps(detail)
        if 'path' in fields:
            fields['path'] = relative(fields['path'])
            if fields['path'] != link['path']:
                raise Problem('worktree_path', 'Attach a new worktree to change its path', 409)
        if 'branch' in fields and fields['branch'] != link['branch']:
            raise Problem('worktree_branch', 'Attach a new worktree to change its branch', 409)
        fields['updated_at'] = now
        c.execute(
            'UPDATE task_links SET ' + ','.join(k + '=?' for k in fields) + ' WHERE id=?',
            (*fields.values(), link_id),
        )
        if body.cleanup and body.state == 'removed' and link['state'] != 'removed':
            carry_over(c, link_id, who.runner_id)
        # A worktree set up, failed or removed may be what a waiting task needs, or the place it waits for.
        owner = detail.get('owner') or H.task(c, task_id)['owner_id']
        waits.serve(c, [owner], store.settings.github_owner)
        # Only a computer or its bot changes a link here: the answer keeps the runner wire's names (backend/runner_wire.py).
        return runner_wire.worktree(dict(c.execute('SELECT * FROM task_links WHERE id=?', (link_id,)).fetchone()))

    return mutate(request, body, work)


@router.post('/api/v2/runners/me/worktrees/{link_id}/token')
def token(request: Request, link_id: str, deps: Injected):
    store = deps.store
    who = request.state.identity
    with store.read() as c:
        validate_identity(c, who)
        if who.role != 'runner':
            raise Problem('forbidden', 'A registered computer is required', 403)
        link = next((r for r in inventory(c, who.runner_id) if r['id'] == link_id), None)
        if not link:
            raise Problem('not_found', 'No worktree on this computer', 404)
        if not link['repo']:
            raise Problem('worktree_repo', 'Repository not identified yet', 409)
        assigned = home_computer(c, H.actor_id(link['owner_id'])) == who.runner_id
        detail = json.loads(link['detail'] or '{}')
        closed = link['task_status'] in CLOSED or link['bot_state'] == 'archived' or detail.get('delete_requested')
        prs = [
            r[0] for r in c.execute("SELECT state FROM task_links WHERE task_id=? AND kind='pr'", (link['task_id'],))
        ]
        removing = link['state'] != 'removed' and (
            closed
            and (all(state in PR_FINISHED for state in prs) or detail.get('delete_requested'))
            or detail.get('release_requested')
        )
        restoring = not closed and restore_requested(link, detail)
        removing = removing or bool(
            link['state'] != 'removed' and detail.get('cleanup_requested') and saved_away(c, link, who.runner_id)
        )
        if not assigned and not (removing or restoring):
            raise Problem('forbidden', 'No worktree action on this computer', 403)
        service: "GitHubApp" = request.app.state.github_app
        connection = service.row(c)
        if not connection:
            return {'configured': False, 'token': None}
        grants = R.access(c, H.actor_id(link['owner_id']), connection['org'])['effective']
        if not any(r['full_name'].lower() == link['repo'].lower() and r['access'] == 'write' for r in grants):
            raise Problem('forbidden', 'This bot needs write access to save its worktree', 403)
    value, expires = service.mint(  # pyright: ignore[reportAssignmentType] - untyped GitHubApp.mint: a pair unless include_cache_status
        [link['repo']], {'contents': 'write', 'metadata': 'read'}
    )
    return {'token': value, 'expires_at': expires}


@router.post('/api/v2/runners/me/session-tasks')
async def session_tasks(request: Request, body: SessionTasks, deps: Injected):
    """The status of each task a bot's session checkout on this computer is kept for (runner-rs/src/sessions.rs),
    so the computer can take away the checkouts of finished tasks between turns, and idle ones over the cap or on a low
    disk. A task this computer ran no turn of that bot for, in that task's lane, is answered only when it is finished,
    the bot is assigned here, and the bot owns it or had a turn in that lane elsewhere; its owner is not said. Any other
    is left out."""
    return await anyio.to_thread.run_sync(
        answering_json(_session_tasks), request, body, deps, limiter=request.app.state.runner_threads
    )


def _session_tasks(request: Request, body: SessionTasks, deps: Injected):
    store = deps.store
    who = request.state.identity
    with store.read() as c:
        validate_identity(c, who)
        if who.role != 'runner':
            raise Problem('forbidden', 'A registered computer is required', 403)
        out = []
        for item in body.sessions:
            # The owner and when that bot's last turn in the lane ended (a running one: when it started) let a
            # low disk take away idle worktrees of open tasks, other bots' tasks first (runner-rs/src/disk_clean.rs).
            row = c.execute(
                "SELECT t.status, t.owner_id, (SELECT MAX(COALESCE(a.finished_at, a.started_at, a.created_at)) "
                "FROM attempts a WHERE a.runner_id=? AND a.bot_id=? AND a.lane=?) AS last_turn_at, "
                "EXISTS(SELECT 1 FROM assignments s WHERE s.bot=? AND s.runner_id=?) AND (t.owner_id=? OR "
                "EXISTS(SELECT 1 FROM attempts b WHERE b.bot_id=? AND b.lane=?)) AS own "
                "FROM tasks t WHERE t.id=?",
                (
                    *(who.runner_id, item.bot, 'task:' + item.task),
                    *(item.bot, who.runner_id, 'bot:' + item.bot),
                    *(item.bot, 'task:' + item.task, item.task),
                ),
            ).fetchone()
            # A computer registered again keeps its checkouts, but its earlier turns are under its old registration.
            if row and (row['last_turn_at'] or (row['status'] in CLOSED and row['own'])):
                out.append(
                    {
                        'bot': item.bot,
                        'task': item.task,
                        'status': row['status'],
                        'owner': (row['owner_id'] or '') if row['last_turn_at'] else '',
                        'last_turn_at': row['last_turn_at'] or '',
                    }
                )
        return {'sessions': out}


@router.get('/api/v2/runners/me/worktrees')
async def listing(request: Request, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_listing), request, deps, limiter=request.app.state.runner_threads
    )


def _listing(request: Request, deps: Injected):
    store = deps.store
    who = request.state.identity
    with store.read() as c:
        validate_identity(c, who)
        if who.role != 'runner':
            raise Problem('forbidden', 'A registered computer is required', 403)
        return {'worktrees': [runner_wire.worktree(row) for row in inventory(c, who.runner_id)]}
