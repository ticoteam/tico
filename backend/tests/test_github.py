"""The repository webhook keeps a task's pull request links current; it never moves the task."""

import hashlib
import itertools
import json
import uuid
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from backend import github as G
from backend import hubdb as H
from backend.app import create_app
from backend.config import Settings
from backend.item_sources import github as GS
from backend.store import encode
from backend.tests.helpers import engine as X
from backend.tests.helpers.github import (
    PR,
    _app,
    _branch_pr,
    _burst,
    _prs,
    _reconciler,
    _status,
    _suite,
    api,
    get,
    headers,
    hook,
    post,
    pr_event,
)


def merged(title, url):
    """The one wake a merge gives the bot whose open task has the pull request (github._merge_wakes)."""
    return f"{title} merged: {url}. Carry this task on: say it is done, or close it."


def test_a_bad_signature_is_refused_and_an_unset_secret_hides_the_path(api, tmp_path):
    hook(api, "ping", {"zen": "x"}, secret="wrong", expected=403)
    assert hook(api, "ping", {"zen": "x"}) == {"ok": True}
    bare = create_app(Settings(db_path=tmp_path / "other.db"))
    with TestClient(bare) as client:
        r = client.post(G.PATH, content=b"{}", headers={"X-Hub-Signature-256": "sha256=00", "X-GitHub-Event": "ping"})
        assert r.status_code == 404


def test_a_pull_request_never_moves_its_task_through_merge_and_deploy(api):
    """A PR on a task is information: opened, merged and deployed, the task keeps its status and stage."""
    plain = post(api, "tasks", {"owner": "cpo", "title": "Ship the pricing page", "body": "x", "links": [PR]})
    custom = post(api, "tasks", {"owner": "cpo", "title": "Ship the pricing copy", "body": "x", "links": [PR]})
    with api.app.state.store.transaction() as c:  # a legacy product-lane row used to move; nothing does now
        c.execute("UPDATE tasks SET lane='product' WHERE id=?", (plain["id"],))
    before = {t["id"]: (t["status"], t["stage"]["id"]) for t in (plain, custom)}

    def unmoved():
        for tid, (status, stage) in before.items():
            task = get(api, "tasks/" + tid)["task"]
            assert (task["status"], task["stage"]["id"]) == (status, stage)
        return [get(api, "tasks/" + tid)["task"]["links"][0] for tid in before]

    opened = hook(api, "pull_request", pr_event("opened"))
    assert "moved" not in opened and all(l["state"] == "open" for l in unmoved())
    hook(
        api,
        "pull_request",
        pr_event("closed", merged=True, merge_commit_sha="abc123", merged_at="2026-09-18T20:00:00Z"),
    )
    assert all(l["state"] == "merged" and l["pr_sha"] == "abc123" for l in unmoved())

    # main moves on: the merge commit, then a later commit that the next release is built from
    pushed = hook(
        api,
        "push",
        {
            "ref": "refs/heads/main",
            "repository": {"full_name": "ticoteam/tico", "default_branch": "main"},
            "commits": [{"id": "abc123"}, {"id": "def456"}],
            "head_commit": {"id": "def456"},
        },
    )
    assert pushed["commits"] == 2 and pushed["shipped"] == []
    api.app.state.store.settings.release_commit = "def456"
    with api.app.state.store.transaction() as c:
        assert sorted(G.ship_deployed(c, api.app.state.store.settings)) == sorted(before)
        assert c.execute("SELECT count(*) FROM events WHERE action='github.shipped'").fetchone()[0] == 2
    assert all(l["state"] == "shipped" for l in unmoved())
    # a tag push or a published release moves nothing; a release only wakes tasks waiting for it (test_milestone_waits)
    hook(api, "push", {"ref": "refs/tags/v1.2.3", "repository": {"full_name": "ticoteam/tico"}, "after": "d" * 40})
    assert (
        hook(
            api,
            "release",
            {
                "action": "published",
                "repository": {"full_name": "ticoteam/tico"},
                "release": {"tag_name": "v1.2.3", "target_commitish": "d" * 40},
            },
        )["woken"]
        == []
    )
    unmoved()


def test_many_prs_roll_up_worst_state(api):
    second = PR.replace('/412', '/413')
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship both pieces', 'body': 'x', 'links': [PR, second]})
    hook(api, 'pull_request', pr_event('opened', draft=True, head={'sha': 'head1'}))
    draft = get(api, 'tasks/' + task['id'])['task']
    assert draft['links'][0]['state'] == 'draft' and draft['pr_state'] == 'open'
    hook(api, 'pull_request', pr_event('ready_for_review', head={'sha': 'head1'}))
    hook(api, 'pull_request', pr_event('closed', merged=True, merge_commit_sha='abc123'))
    detail = get(api, 'tasks/' + task['id'])['task']
    assert detail['pr_state'] == 'open'
    assert detail['links'][0]['repo'] == 'ticoteam/tico' and detail['links'][0]['number'] == 412
    hook(api, 'pull_request', pr_event('synchronize', html_url=second, mergeable=False, number=413))
    assert get(api, 'tasks/' + task['id'])['task']['pr_state'] == 'conflict'
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {'name': 'Unit tests', 'conclusion': 'failure', 'pull_requests': [{'number': 413}]},
        },
    )
    assert get(api, 'tasks/' + task['id'])['task']['pr_state'] == 'failing'
    hook(
        api,
        'pull_request_review',
        {'action': 'submitted', 'pull_request': {'html_url': second}, 'review': {'state': 'changes_requested'}},
    )
    hook(api, 'pull_request_review_comment', {'action': 'created', 'pull_request': {'html_url': second}})
    links = get(api, 'tasks/' + task['id'] + '/links')['links']
    assert links[1]['review_state'] == 'changes_requested' and links[1]['pending_comments'] == 1
    hook(api, 'pull_request', pr_event('closed', html_url=second))
    assert get(api, 'tasks/' + task['id'])['task']['status'] == task['status']
    response = api.delete('/api/v2/tasks/' + task['id'] + '/links/' + links[1]['id'], headers=headers())
    assert response.status_code == 200 and len(response.json()['links']) == 1
    assert get(api, 'tasks/' + task['id'])['task']['status'] == task['status']


def test_an_idle_github_sync_takes_no_write_lock_and_a_due_burst_still_flushes(api, monkeypatch):
    # GitHub sync polls every 10 s: with no burst due and the once-only recompute done it reads, and writes nothing.
    from backend import heartbeat as HB
    from backend import repositories as R

    for name in (
        'refresh_deployed_tasks',
        'refresh_pending_checks',
        'refresh_queue_removals',
        'refresh_conflicts',
        'refresh_finished_task_prs',
        'reconcile_worktree_prs',
    ):
        monkeypatch.setattr(G, name, lambda app: None)
    store = api.app.state.store
    ctx = SimpleNamespace(app=api.app, store=store)
    HB.github_sync(ctx)  # the first poll runs the once-only recompute
    real, writes = store.transaction, []

    def counting(*args, **kwargs):
        writes.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(store, 'transaction', counting)
    with real() as c:  # a burst not due yet, and a key past the prefix's range
        R.save_metadata(c, 'github-task-wake:t-later', {'due': H.shift(H.now(), minutes=5), 'items': ['x']})
        R.save_metadata(c, 'github-task-wakeful', {'due': ''})
    HB.github_sync(ctx)
    assert writes == []
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Repair checks', 'body': 'x', 'links': [PR]})
    hook(
        api,
        'pull_request_review_comment',
        {'action': 'created', 'pull_request': {'html_url': PR}, 'comment': {'id': 1, 'user': {'login': 'sam'}}},
    )
    with store.read() as c:
        assert G.wakes_due(c)
    writes.clear()
    HB.github_sync(ctx)
    assert len(writes) == 1, "the due burst's flush only"
    with store.read() as c:
        assert not G.wakes_due(c)
        assert not R.metadata(c, 'github-task-wake:' + task['id'])
        assert R.metadata(c, 'github-task-wake:t-later')


def test_webhook_burst_is_durable_and_sends_one_specific_wake(api):
    from backend import repositories as R

    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Repair checks', 'body': 'x', 'links': [PR]})
    with api.app.state.store.transaction() as c:
        before = c.execute('SELECT count(*) FROM messages').fetchone()[0]
    for n in (1, 2):
        hook(
            api,
            'pull_request_review_comment',
            {'action': 'created', 'pull_request': {'html_url': PR}, 'comment': {'id': n, 'user': {'login': 'sam'}}},
        )
    with api.app.state.store.transaction() as c:
        key = 'github-task-wake:' + task['id']
        burst = R.metadata(c, key)
        assert len(burst['items']) == 2
        # News about a task's PR is its owner's turn: no notice wait, and GitHub adds no second debounce (#546).
        assert G.flush_wakes(c) == [task['id']]
        assert G.flush_wakes(c) == []
        assert c.execute('SELECT count(*) FROM messages').fetchone()[0] == before + 1
        message = c.execute('SELECT body FROM messages ORDER BY created_at DESC LIMIT 1').fetchone()[0]
        assert '2 review comments' in message and 'tico#412' in message
        job = c.execute("SELECT held,wake_preset FROM jobs WHERE bot_id='cpo' ORDER BY rowid DESC LIMIT 1").fetchone()
        assert not job['held'] and job['wake_preset'] is None  # starts at once; no preset is recorded


def test_each_merged_pr_ships_once_the_release_contains_it(api):
    second = PR.replace('/412', '/413')
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship several changes', 'body': 'x', 'links': [PR, second]})
    hook(api, 'pull_request', pr_event('closed', merged=True, merge_commit_sha='first'))
    hook(api, 'pull_request', pr_event('closed', html_url=second, merged=True, merge_commit_sha='second'))
    api.app.state.store.settings.release_commit = 'first'
    with api.app.state.store.transaction() as c:
        assert G.ship_deployed(c, api.app.state.store.settings) == [task['id']]
        assert [l['state'] for l in H.task_links(c, task['id'])] == ['shipped', 'merged']
        G.push(
            c,
            {
                'ref': 'refs/heads/main',
                'repository': {'full_name': 'ticoteam/tico'},
                'commits': [{'id': 'first'}, {'id': 'second'}],
            },
        )
        api.app.state.store.settings.release_commit = 'second'
        assert G.ship_deployed(c, api.app.state.store.settings) == [task['id']]
        assert all(l['state'] == 'shipped' for l in H.task_links(c, task['id']))
        assert H.task(c, task['id'])['status'] == task['status']


def test_reviewer_who_pushes_is_not_the_bot_and_changes_requests_always_wake(api):
    from backend.repositories import metadata

    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Handle reviewer feedback', 'body': 'x', 'links': [PR]})
    payload = pr_event('synchronize', head={'sha': 'cur'}, user={'login': 'engineer[bot]'})
    payload['sender'] = {'login': 'engineer[bot]'}
    hook(api, 'pull_request', payload)
    # Author identity remains available even when a comment payload omits the PR author.
    hook(
        api,
        'pull_request_review_comment',
        {
            'action': 'created',
            'pull_request': {'html_url': PR},
            'comment': {'id': 1, 'user': {'login': 'engineer[bot]'}},
        },
    )
    with api.app.state.store.read() as c:
        assert not metadata(c, 'github-task-wake:' + task['id'])
    payload['pull_request']['head']['sha'] = 'next'
    payload['sender'] = {'login': 'sam'}
    hook(api, 'pull_request', payload)
    with api.app.state.store.read() as c:
        assert 'head_login' not in H._json(H.task_links(c, task['id'])[0]['detail'], {})
    hook(
        api,
        'pull_request_review_comment',
        {'action': 'created', 'pull_request': {'html_url': PR}, 'comment': {'id': 2, 'user': {'login': 'sam'}}},
    )
    with api.app.state.store.transaction() as c:
        assert metadata(c, 'github-task-wake:' + task['id'])['items']
        c.execute("DELETE FROM registry_metadata WHERE key=?", ('github-task-wake:' + task['id'],))
    hook(
        api,
        'pull_request_review',
        {
            'action': 'submitted',
            'pull_request': payload['pull_request'],
            'review': {'id': 9, 'state': 'commented', 'user': {'login': 'sam'}},
        },
    )
    with api.app.state.store.transaction() as c:
        assert 'Review commented' in metadata(c, 'github-task-wake:' + task['id'])['items'][0]
        c.execute("DELETE FROM registry_metadata WHERE key=?", ('github-task-wake:' + task['id'],))
    for n, login in enumerate(['sam', 'reviewer[bot]']):
        hook(
            api,
            'pull_request_review',
            {
                'action': 'submitted',
                'pull_request': payload['pull_request'],
                'review': {'id': n + 10, 'state': 'changes_requested', 'user': {'login': login}},
            },
        )
        with api.app.state.store.transaction() as c:
            burst = metadata(c, 'github-task-wake:' + task['id'])
            # A person's change request wakes; an App's is a note for the next run.
            assert 'changes requested' in (burst.get('items') or burst['notes'])[0] and bool(burst.get('items')) == (
                login == 'sam'
            )
            c.execute("DELETE FROM registry_metadata WHERE key=?", ('github-task-wake:' + task['id'],))
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO github_app(id,app_id,slug,client_id,org,administration,ciphertext,nonce,created_at,created_by) "
            "VALUES('app',1,'example-app','client','ticoteam',0,X'00',X'00',?,?)",
            (H.now(), 'human:ana'),
        )
    hook(
        api,
        'pull_request_review_comment',
        {
            'action': 'created',
            'pull_request': {'html_url': PR},
            'comment': {
                'id': 44,
                'user': {'login': 'token-login'},
                'performed_via_github_app': {'slug': 'example-app'},
            },
        },
    )
    with api.app.state.store.read() as c:
        assert not metadata(c, 'github-task-wake:' + task['id'])


def test_a_pr_outside_the_app_org_is_a_plain_link(api):
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship tracked work', 'body': 'x', 'links': [PR]})
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO github_app(id,app_id,slug,client_id,org,administration,ciphertext,nonce,created_at,created_by) "
            "VALUES('app',1,'example-app','client','ticoteam',0,X'00',X'00',?,?)",
            (H.now(), 'human:ana'),
        )
    links = post(api, 'tasks/' + task['id'] + '/links', {'url': 'https://github.com/outside/service/pull/2'})['links']
    assert links[-1]['kind'] == 'url'


def test_background_refresh_keeps_newer_webhook_state(api, monkeypatch):
    from types import SimpleNamespace
    import threading

    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Keep newest PR facts', 'body': 'x', 'links': [PR]})
    service = api.app.state.github_app
    with service.store.transaction() as c:
        c.execute(
            "INSERT INTO repositories(full_name,reachable,enabled,added_by,updated_at) VALUES(?,1,1,?,?)",
            ('ticoteam/tico', 'human:ana', H.now()),
        )
    monkeypatch.setattr(service, 'row', lambda c=None: {'slug': 'test-app', 'org': 'ticoteam'})
    monkeypatch.setattr(service, 'mint', lambda *args: ('test-token', 'later'))

    def fetch(method, path, **kw):
        with service.store.transaction() as c:
            G.pull_request(c, pr_event('closed', merged=True))
        return SimpleNamespace(status_code=200, json=lambda: {'state': 'open'})

    monkeypatch.setattr(service, '_call', fetch)
    G.refresh_task_prs(service, task['id'])
    for worker in threading.enumerate():
        if worker.name == 'tico-pr-refresh':
            worker.join(2)
    assert not service.pr_refresh_running
    with service.store.read() as c:
        assert H.task_links(c, task['id'])[0]['state'] == 'merged'


def test_a_task_read_reads_a_link_waiting_for_approval_afresh(api, monkeypatch):
    """The task-read refresh moves the link's updated_at, so the periodic read never reaches a link it touches: it must
    read a link waiting for approval afresh itself, or a missed webhook after the approval leaves it there."""
    import threading

    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait for approval', 'body': 'x', 'links': [PR]})
    service = api.app.state.github_app
    with service.store.transaction() as c:
        c.execute(
            "INSERT INTO repositories(full_name,reachable,enabled,added_by,updated_at) VALUES(?,1,1,?,?)",
            ('ticoteam/tico', 'human:ana', H.now()),
        )
        c.execute(
            "UPDATE task_links SET checks='approval', detail=? WHERE task_id=? AND kind='pr'",
            (json.dumps({'head_sha': 'h1', 'checks': {'build': 'approval'}}), task['id']),
        )
    monkeypatch.setattr(service, 'row', lambda c=None: {'slug': 'test-app', 'org': 'ticoteam'})
    monkeypatch.setattr(service, 'mint', lambda *args: ('test-token', 'later'))
    monkeypatch.setattr(
        service,
        '_call',
        lambda method, path, **kw: SimpleNamespace(
            status_code=200, json=lambda: {'state': 'open', 'head': {'sha': 'h1'}}
        ),
    )
    read = []
    monkeypatch.setattr(G, '_fresh_checks', lambda service, repo, head, *_: read.append(head) or {'build': 'passing'})
    G.refresh_task_prs(service, task['id'])
    for worker in threading.enumerate():
        if worker.name == 'tico-pr-refresh':
            worker.join(2)
    assert read == ['h1']


def test_computed_pr_news_never_counts_as_task_activity(api, monkeypatch):
    """GitHub's first computed mergeability, from the task-read refresh or a webhook, is not a change to a task: its
    updated_at stays put, and a read refresh of an open PR leaves no history. A merge read by refresh leaves one history
    row and still no activity; a merge webhook is the control that does move its task."""
    import threading

    old = '2026-10-25T11:00:00.000000Z'
    open_task, done_task = (
        post(api, 'tasks', {'owner': 'cpo', 'title': title, 'body': 'x', 'links': [PR]})
        for title in ('Build export', 'Ship export')
    )
    service = api.app.state.github_app
    with service.store.transaction() as c:
        c.execute(
            "INSERT INTO repositories(full_name,reachable,enabled,added_by,updated_at) VALUES(?,1,1,?,?)",
            ('ticoteam/tico', 'human:ana', H.now()),
        )
        G.pull_request(c, pr_event('synchronize', head={'sha': 'head', 'ref': 'export'}, state='open'))
        H.task_update(c, 'human:ana', done_task['id'], status='done')
        for task in (open_task, done_task):
            c.execute("UPDATE tasks SET updated_at=?,done_at=? WHERE id=?", (old, old, task['id']))
            c.execute(
                "UPDATE history_events SET created_at=? WHERE subject_type='task' AND subject_id=?", (old, task['id'])
            )
    pr = {
        'state': 'open',
        'merged': False,
        'draft': False,
        'mergeable': True,
        'head': {'sha': 'head', 'ref': 'export'},
        'merge_commit_sha': None,
        'merged_at': None,
    }
    monkeypatch.setattr(service, 'row', lambda c=None: {'slug': 'example-app', 'org': 'ticoteam'})
    monkeypatch.setattr(service, 'mint', lambda *a, **kw: ('synthetic-token', 'later'))
    monkeypatch.setattr(
        service,
        '_call',
        lambda method, path, **kw: SimpleNamespace(
            status_code=200 if '/pulls/' in path else 404, json=lambda: dict(pr)
        ),
    )

    def read_refresh(task):
        service.pr_refresh_cache = {}  # each read refreshes afresh, not from the last read's answer
        get(api, 'tasks/' + task['id'])
        for worker in threading.enumerate():
            if worker.name == 'tico-pr-refresh':
                worker.join(5)
        assert not service.pr_refresh_running

    def github_history(c, task):
        return c.execute(
            "SELECT new, note FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='github' "
            "AND created_at>? ORDER BY rowid",
            (task['id'], old),
        ).fetchall()

    read_refresh(open_task)  # an open PR read afresh: GitHub's computed mergeability is its only news
    with service.store.read() as c:
        for task in (open_task, done_task):
            link = H.task_links(c, task['id'])[0]
            assert (link['state'], link['mergeable']) == ('open', 'clean')
            assert H.task(c, task['id'])['updated_at'] == old and not github_history(c, task)
    pr.update(state='closed', merged=True, merge_commit_sha='merge', merged_at=H.now())
    read_refresh(done_task)
    with service.store.read() as c:
        assert H.task_links(c, done_task['id'])[0]['state'] == 'merged'
        assert H.task(c, done_task['id'])['updated_at'] == old
        history = github_history(c, done_task)
        assert len(history) == 1 and 'merged' in history[0]['new'] and 'GitHub' in history[0]['note']
    other = PR.rsplit('/', 1)[0] + '/413'
    merging = post(api, 'tasks', {'owner': 'cpo', 'title': 'Merge export', 'body': 'x', 'links': [other]})
    with service.store.transaction() as c:
        G.pull_request(c, pr_event('synchronize', html_url=other, head={'sha': 'head2', 'ref': 'export2'}))
        c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (old, merging['id']))
        G.pull_request(c, pr_event('opened', html_url=other, head={'sha': 'head2', 'ref': 'export2'}, mergeable=False))
        assert H.task_links(c, merging['id'])[0]['mergeable'] == 'conflict'
        assert H.task(c, merging['id'])['updated_at'] == old
        G.pull_request(c, pr_event('closed', html_url=other, merged=True))
        assert H.task(c, merging['id'])['updated_at'] != old
        assert any('merged' in row['new'] for row in github_history(c, merging))


def test_new_head_clears_stale_conflict_and_deduplicates_per_head(api):
    from backend.repositories import metadata

    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Fix merge conflict', 'body': 'x', 'links': [PR]})

    def clear_wake():
        with api.app.state.store.transaction() as c:
            items = metadata(c, 'github-task-wake:' + task['id']).get('items', [])
            c.execute("DELETE FROM registry_metadata WHERE key=?", ('github-task-wake:' + task['id'],))
            return items

    hook(api, 'pull_request', pr_event('synchronize', mergeable=False, head={'sha': 'a'}))
    assert clear_wake()
    hook(api, 'pull_request', pr_event('synchronize', mergeable=None, head={'sha': 'b'}))
    link = get(api, 'tasks/' + task['id'])['task']['links'][0]
    assert link['mergeable'] == 'unknown' and not clear_wake()
    hook(api, 'pull_request', pr_event('synchronize', mergeable=False, head={'sha': 'b'}))
    assert clear_wake()
    hook(api, 'pull_request', pr_event('synchronize', mergeable=None, head={'sha': 'b'}))
    with api.app.state.store.transaction() as c:
        G.pull_request(c, pr_event('refresh', mergeable=False, head={'sha': 'b'}))
    assert not clear_wake()
    with api.app.state.store.transaction() as c:
        G.pull_request(c, pr_event('refresh', mergeable=True, head={'sha': 'b'}))
        assert 'conflict_head' not in H._json(H.task_links(c, task['id'])[0]['detail'], {})
    assert get(api, 'tasks/' + task['id'])['task']['pr_state'] == 'open'
    hook(api, 'pull_request', pr_event('synchronize', mergeable=False, head={'sha': 'b'}))
    assert clear_wake()


def test_grouped_wakes_retry_bad_rows_and_send_open_tasks(api, monkeypatch):
    from backend.repositories import save_metadata

    tasks = [
        post(api, "tasks", {"owner": "cpo", "title": title, "body": "Review work"})
        for title in ("Broken notice", "Open task", "Finished task")
    ]
    store = api.app.state.store
    with store.transaction() as c:
        for task in tasks:
            save_metadata(
                c, "github-task-wake:" + task["id"], {"due": H.shift(H.now(), seconds=-1), "items": ["Checks failed"]}
            )
        H.task_done(c, "human:ana", tasks[2]["id"], "Finished.")
    from backend import task_engine as E

    tell = E.tell_owner

    def broken(c, task_id, *args, **kwargs):
        if task_id == tasks[0]["id"]:
            H.event(c, H.TICO_ACTOR, "wake.partial", task_id)
            raise RuntimeError("bad conversation")
        return tell(c, task_id, *args, **kwargs)

    monkeypatch.setattr(E, "tell_owner", broken)
    with store.transaction() as c:
        assert G.flush_wakes(c) == [tasks[1]["id"]]
    with store.read() as c:
        assert [r[0] for r in c.execute("SELECT key FROM registry_metadata WHERE key LIKE 'github-task-wake:%'")] == [
            "github-task-wake:" + tasks[0]["id"]
        ]
        assert not c.execute("SELECT 1 FROM events WHERE action='wake.partial'").fetchone()
    monkeypatch.setattr(E, "tell_owner", tell)
    with store.transaction() as c:
        assert G.flush_wakes(c) == [tasks[0]["id"]]


def test_a_review_request_puts_the_person_in_the_configured_role(api):
    assert post(api, "humans/ana", {"github": "@Ana-Dev"})["github"] == "ana-dev"
    task = post(api, "tasks", {"owner": "cpo", "title": "Ship the pricing page", "body": "x", "links": [PR]})
    asked = {**pr_event("review_requested"), "requested_reviewer": {"login": "Ana-Dev"}}
    roles = lambda: get(api, "tasks/" + task["id"])["task"].get("roles") or {}

    hook(api, "pull_request", asked)  # no role configured: roles stay generic and untouched
    assert roles() == {}
    api.app.state.store.settings.github_review_role = "reviewer"
    hook(api, "pull_request", asked)
    assert roles() == {"reviewer": ["human:ana"]}
    hook(api, "pull_request", {**asked, "action": "review_request_removed"})
    assert roles().get("reviewer", []) == []
    # A refresh adds whoever is still asked, and never takes off someone who already reviewed.
    hook(api, "pull_request", pr_event("opened", requested_reviewers=[{"login": "ana-dev"}, {"login": "stranger"}]))
    assert roles() == {"reviewer": ["human:ana"]}
    hook(api, "pull_request", pr_event("synchronize", requested_reviewers=[]))
    assert roles() == {"reviewer": ["human:ana"]}
    # Two people never share a login; one a roster already shares (written before the check) names nobody.
    with api.app.state.store.transaction() as c:
        people = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        people["people"].append({"id": "bo", "email": "bo@acme.example"})
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(people),))
        H.sync_registry(c, {}, people)
    post(api, "humans/bo", {"github": "ANA-dev"}, expected=409)
    with api.app.state.store.transaction() as c:
        people["people"][-1]["github"] = "ana-dev"
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(people),))
    hook(api, "pull_request", asked)
    assert roles() == {"reviewer": ["human:ana"]}


def _arm(api, task_id, armed=True, url=PR):
    return post(api, 'tasks/' + task_id + '/links', {'url': url, 'wake_once': armed})['links']


def test_wake_once_fires_once_when_every_suite_finishes_and_never_moves_the_task(api):
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on CI', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _suite(api, 'github-actions', 'completed', 'success')
    # Unarmed, the head's one result is queued all the same; backend/rules.py decides whether it wakes or is a note.
    assert _burst(api, task['id']) == [f"Checks finished on tico#412: passed {PR}/checks at {'a' * 12}"]
    links = _arm(api, task['id'])
    assert json.loads(links[0]['detail'])['wake_once']['by'] == 'human:ana'
    assert _arm(api, task['id']) == links  # arming twice changes nothing
    # A single run, or one suite while another still runs, is not the end of the checks.
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'name': 'Unit tests',
                'conclusion': 'success',
                'head_sha': 'a' * 40,
                'pull_requests': [{'number': 412}],
            },
        },
    )
    _suite(api, 'github-actions', 'in_progress')
    _suite(api, 'vercel', 'completed', 'success')
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'name': 'Deploy preview',
                'status': 'in_progress',
                'conclusion': None,
                'head_sha': 'a' * 40,
                'pull_requests': [{'number': 412}],
            },
        },
    )
    _suite(api, 'github-actions', 'completed', 'failure')  # a failing check alone says nothing: one is still pending
    assert len(_burst(api, task['id'])) == 1 and 'passed' in _burst(api, task['id'])[0]
    # The last pending run finishing after the suites have is the end of the checks.
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'name': 'Deploy preview',
                'status': 'completed',
                'conclusion': 'success',
                'head_sha': 'a' * 40,
                'pull_requests': [{'number': 412}],
            },
        },
    )
    _suite(api, 'github-actions', 'completed', 'failure')  # a redelivery
    # The result that was still waiting to be sent is replaced, so one head gives one wake.
    assert _burst(api, task['id']) == [
        f"Checks finished on tico#412: failed (github-actions) {PR}/checks at {'a' * 12}"
    ]
    detail = json.loads(get(api, 'tasks/' + task['id'] + '/links')['links'][0]['detail'])
    assert 'wake_once' not in detail and detail['wake_once_fired']['item'].startswith('Checks finished')
    assert get(api, 'tasks/' + task['id'])['task']['status'] == task['status']


def test_wake_once_on_a_commit_status_that_finishes_last_names_it_when_it_fails(api):
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on CI', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _arm(api, task['id'])
    _status(api, 'ci/legacy', 'pending')
    _suite(api, 'github-actions', 'completed', 'success')  # a status is still pending: not finished
    _status(api, 'ci/other', 'success')  # never seen pending: one of many, not the last
    assert _burst(api, task['id']) == []
    _status(api, 'ci/legacy', 'failure')
    _status(api, 'ci/legacy', 'failure')  # a redelivery
    assert _burst(api, task['id']) == [f"Checks finished on tico#412: failed (ci/legacy) {PR}/checks at {'a' * 12}"]
    detail = json.loads(get(api, 'tasks/' + task['id'] + '/links')['links'][0]['detail'])
    assert 'wake_once' not in detail


RUN_IDS = itertools.count(1000)  # GitHub gives each new check run a higher id, a job started again too


def _at(second):
    """GitHub's time on these tests' clock, where check run n starts and ends at second n."""
    return f'2026-12-28T{second // 3600:02}:{second // 60 % 60:02}:{second % 60:02}Z'


def _run(api, name, suite, status, conclusion=None, sha='a' * 40, suite_status='in_progress', id=0):
    id = next(RUN_IDS) if id == 0 else id
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'id': id,
                'name': name,
                'status': status,
                'conclusion': conclusion,
                'completed_at': _at(id or 20) if conclusion else None,
                'head_sha': sha,
                'app': {'slug': 'github-actions'},
                'check_suite': {'id': suite, 'status': suite_status},
                'pull_requests': [{'number': 412}],
            },
        },
    )


def _workflow(api, suite, conclusion, workflow=7, sha='a' * 40, name='CI'):
    run = {'name': name, 'workflow_id': workflow, 'check_suite_id': suite, 'event': 'pull_request', 'head_sha': sha}
    run |= {'status': 'completed', 'conclusion': conclusion, 'pull_requests': [{'number': 412}]}
    hook(
        api, 'workflow_run', {'action': 'completed', 'repository': {'full_name': 'ticoteam/tico'}, 'workflow_run': run}
    )


def test_a_run_cancelled_by_its_concurrency_group_is_not_a_failed_check(api):
    """Nov 12 stress run, I38: GitHub cancelled a duplicate workflow run (its concurrency group) and the owner was told
    the checks failed, so it pushed an empty commit. A cancelled suite superseded by a newer run of the same workflow
    (a newer suite of its App with a check run of the same name) is left out; a cancel with nothing after it says so
    plainly. A failed or timed-out check is still a failure."""
    assert [G._check_state(r) for r in ('cancelled', 'stale', 'failure', 'timed_out')] == [
        'cancelled',
        'cancelled',
        'failing',
        'failing',
    ]
    two = {'suite:github-actions#1': 'cancelled', 'suite:github-actions#2': 'passing'}
    same = {'suite:github-actions#1': ['test'], 'suite:github-actions#2': ['test']}
    assert G._overall(two, same) == 'pending'  # two workflows can share a job name: not known yet
    assert G._overall({**two, 'suite:github-actions#2': 'pending'}, same) == 'pending'
    other = {key.replace('github-actions', 'circleci'): value for key, value in two.items()}
    assert G._overall(other, {key: ['test'] for key in other}) == 'passing'
    # Another workflow of the same App, or a suite whose runs were never seen, supersedes nothing.
    assert G._overall(two, {'suite:github-actions#1': ['test'], 'suite:github-actions#2': ['lint']}) == 'cancelled'
    assert G._overall(two) == 'cancelled'
    assert G._overall({'suite:github-actions#1': 'cancelled', 'lint': 'failing'}) == 'failing'
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Duplicate CI', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _suite(api, 'github-actions', 'queued', id=2)  # the newer run starts and cancels the older one
    _run(api, 'test', 1, 'completed', 'cancelled', suite_status='completed')
    _suite(api, 'github-actions', 'completed', 'cancelled', id=1)
    _run(api, 'test', 2, 'in_progress')
    _run(api, 'test', 2, 'completed', 'success')
    assert _burst(api, task['id']) == []
    _suite(api, 'github-actions', 'completed', 'success', id=2)
    assert _burst(api, task['id']) == []  # which workflow suite 2 is of is not known yet
    gh = _github(
        {1: 'cancelled', 2: 'success'}, [(60001, 1, 'cancelled', 'test'), (60002, 2, 'success', 'test')], {2: 1}
    )
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    with api.app.state.store.transaction() as c:
        found = json.loads(link['detail'])[G.CANCELLED]
        G.apply_checks(c, link['id'], 'a' * 40, G.read_checks(gh, {}, 'ticoteam/tico', 'a' * 40, found))
    assert _burst(api, task['id']) == [f"Checks finished on tico#412: passed {PR}/checks at {'a' * 12}"]
    # A new commit: workflow CI is cancelled and never re-run, workflow Lint (a newer suite of the same App) passes.
    hook(api, 'pull_request', pr_event('synchronize', head={'sha': 'b' * 40}))
    b = 'b' * 40
    _suite(api, 'github-actions', 'queued', sha=b, id=4)
    _run(api, 'test', 3, 'completed', 'cancelled', sha=b, suite_status='completed')
    _suite(api, 'github-actions', 'completed', 'cancelled', sha=b, id=3)
    _run(api, 'lint', 4, 'completed', 'success', sha=b)
    _suite(api, 'github-actions', 'completed', 'success', sha=b, id=4)
    assert _burst(api, task['id'])[-1] == (
        f"Checks finished on tico#412: cancelled, not failed (test, github-actions); re-run them, there is no code to "
        f"fix "
        f"{PR}/checks at {'b' * 12}"
    )
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert link['checks'] == 'cancelled'


def test_a_replacing_run_still_going_holds_its_failed_job_on_the_link(api):
    """A read found suite 2 replacing a red run and still going (`REPLACING`): the webhooks of its jobs, a failed one
    too, leave the link pending until the suite itself ends; another workflow's failure still shows."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Run CI again', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    link_id = get(api, 'tasks/' + task['id'] + '/links')['links'][0]['id']

    def state():
        return get(api, 'tasks/' + task['id'] + '/links')['links'][0]['checks']

    with api.app.state.store.transaction() as c:
        read = G.ReadChecks({'suite:github-actions#2': G.REPLACING}, {}, {})
        assert G.apply_checks(c, link_id, 'a' * 40, read) == 'pending'
    for n in range(G.SUITE_RUN_NAMES):
        _run(api, f'build {n}', 2, 'completed', 'success')
    _run(api, 'integration', 2, 'in_progress')
    _run(api, 'lint', 2, 'completed', 'failure')
    assert state() == 'pending'
    _run(api, 'docs', 3, 'completed', 'failure')
    assert state() == 'failing'
    _run(api, 'docs', 3, 'completed', 'success')
    for result, seen in [
        ('failure', 'failing'),
        ('success', 'pending'),
    ]:  # a commit status with a job's name is its own
        status = {'context': 'lint', 'state': result, 'sha': 'a' * 40, 'repository': {'full_name': 'ticoteam/tico'}}
        hook(api, 'status', status)
        _run(api, 'lint', 2, 'completed', 'failure')
        assert state() == seen
    _suite(api, 'github-actions', 'completed', 'success', id=3)
    assert state() == 'pending'
    _run(api, 'integration', 2, 'completed', 'success')
    assert state() == 'pending'
    status = {'context': 'integration', 'state': 'failure', 'sha': 'a' * 40}
    hook(api, 'status', {**status, 'repository': {'full_name': 'ticoteam/tico'}})
    _suite(api, 'github-actions', 'completed', 'failure', id=2)
    assert state() == 'failing'  # the passed job `integration` does not cover the failed status of that name
    assert _burst(api, task['id']) == [
        f"Checks finished on tico#412: failed (github-actions, integration, lint) {PR}/checks at {'a' * 12}"
    ]


def test_a_job_and_a_commit_status_of_one_name_never_answer_for_each_other(api):
    """A job's webhook delivered after its suite ended leaves a failed status of the same name failed, and back."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Two called lint', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))

    def status(state):
        body = {'context': 'lint', 'state': state, 'sha': 'a' * 40}
        hook(api, 'status', {**body, 'repository': {'full_name': 'ticoteam/tico'}})
        return get(api, 'tasks/' + task['id'] + '/links')['links'][0]

    status('pending')
    assert status('success')['checks'] == 'passing'
    assert G._overall({'status:lint': 'passing'}, required=['lint']) == 'passing'  # a status can be a required check
    assert G._overall({'status:lint': 'passing'}, required=['test']) == 'pending'
    _run(api, 'lint', 2, 'in_progress')
    _suite(api, 'github-actions', 'completed', 'success', id=2)
    status('failure')
    _run(api, 'lint', 2, 'completed', 'success', suite_status='completed')
    assert get(api, 'tasks/' + task['id'] + '/links')['links'][0]['checks'] == 'failing'
    assert status('success')['checks'] == 'passing'


def test_a_job_named_like_a_commit_status_key_never_answers_for_that_status(api):
    """A passing job called `status:lint` arrives after the commit status `lint` failed: the link stays failed."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'A job called status:lint', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    body = {'context': 'lint', 'state': 'failure', 'sha': 'a' * 40}
    hook(api, 'status', {**body, 'repository': {'full_name': 'ticoteam/tico'}})
    _run(api, 'status:lint', 2, 'completed', 'success', suite_status='completed')
    _suite(api, 'github-actions', 'completed', 'success', id=2)
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert link['checks'] == 'failing'
    stored = json.loads(link['detail'])['checks']
    assert (stored['status:lint'], stored['job:status:lint']) == ('failing', 'passing')
    assert G._overall({'job:status:lint': 'passing'}, required=['status:lint']) == 'passing'
    assert G._job_key('job:status:lint') != G._job_key('status:lint')  # nor does a job for another job


def test_a_commit_status_named_like_another_status_s_key_leaves_that_status_alone(api):
    """The commit status `lint` failed, then one whose context is `status:lint` passed: both stay, and the link stays
    failed. Moving a status stored under its plain name takes no job's red result with it either."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'A status called status:lint', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))

    def status(context, state):
        body = {'context': context, 'state': state, 'sha': 'a' * 40}
        hook(api, 'status', {**body, 'repository': {'full_name': 'ticoteam/tico'}})
        link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
        return link['checks'], json.loads(link['detail'])['checks']

    status('lint', 'pending')
    assert status('status:lint', 'success')[0] == 'pending'  # nor does it end the wait for a status still running
    status('lint', 'failure')
    state, stored = status('status:lint', 'success')
    assert state == 'failing'
    assert stored == {'status:lint': 'failing', 'status:status:lint': 'passing'}
    _run(api, 'lint', 2, 'completed', 'failure', suite_status='completed')
    state, stored = status('lint', 'success')
    assert (state, stored['lint'], stored['status:lint']) == ('failing', 'failing', 'passing')
    link_id = get(api, 'tasks/' + task['id'] + '/links')['links'][0]['id']
    # A link stored before, whose job `test` is not among its suite's names.
    with api.app.state.store.transaction() as c:
        old = json.dumps({'head_sha': 'a' * 40, 'checks': {'test': 'failing', 'suite:github-actions#2': 'passing'}})
        c.execute('UPDATE task_links SET detail=? WHERE id=?', (old, link_id))
    state, stored = status('test', 'success')
    assert (state, stored['test'], stored['status:test']) == ('failing', 'failing', 'passing')


SUITE_2 = 'suite:github-actions#2'
OLD_LINKS = {  # what an older link holds (kind, name, state), its suite's jobs, and another check's pass
    'a status called status:lint, then the status lint': (('status', 'status:lint', 'failing'), {}, ('status', 'lint')),
    'the same, beside a job of that name': (
        ('status', 'status:lint', 'failing'),
        {SUITE_2: ['status:lint']},
        ('status', 'lint'),
    ),
    'the same, then the job of that name': (
        ('status', 'status:lint', 'failing'),
        {SUITE_2: ['status:lint']},
        ('job', 'status:lint'),
    ),
    'the status lint, then a job called lint': (('status', 'lint', 'failing'), {}, ('job', 'lint')),
    'the status lint, then the status status:lint': (('status', 'lint', 'failing'), {}, ('status', 'status:lint')),
    'a failed status called workflow:lint': (('status', 'workflow:lint', 'failing'), {}, ('workflow', 'lint')),
    'a failed status called as the suite is': (('status', SUITE_2, 'failing'), {}, ('suite', SUITE_2)),
    'a pending status called workflow:lint': (('status', 'workflow:lint', 'pending'), {}, ('workflow', 'lint')),
    'a cancelled job called workflow:lint': (('job', 'workflow:lint', 'cancelled'), {}, ('workflow', 'lint')),
    'a job called workflow:lint waiting for approval': (('job', 'workflow:lint', 'approval'), {}, ('workflow', 'lint')),
    'a pending status lint, then a job called lint': (('status', 'lint', 'pending'), {}, ('job', 'lint')),
    'a pending job lint, then the status lint': (('job', 'lint', 'pending'), {}, ('status', 'lint')),
}


LEARNED_FIRST = (
    'a status called status:lint, then the status lint',
    'a pending status called workflow:lint',
    'a cancelled job called workflow:lint',
)


@pytest.mark.parametrize(
    ('case', 'recheck'), [*((case, False) for case in OLD_LINKS), *((case, True) for case in LEARNED_FIRST)]
)
def test_an_older_link_keeps_what_has_not_passed_until_a_read_settles_whose_it_is(api, monkeypatch, case, recheck):
    """An older link's key does not say which kind of check it is, so no other check's pass clears what is failed,
    pending or cancelled there, nor says the checks passed: not before a read, and not while GitHub gives none or only a
    part. Learning which checks are required settles nothing either. The read tells the two apart, and then the check's
    own pass clears it."""
    (kind, name, waits), names, other = OLD_LINKS[case]
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'An older link', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}, base={'ref': 'main', 'sha': 'b' * 40}))
    store = api.app.state.store
    key_of = {'job': G._job_key, 'status': G._status_key, 'workflow': 'workflow:{}'.format, 'suite': str}

    def link():
        return get(api, 'tasks/' + task['id'] + '/links')['links'][0]

    def passes(kind, name):
        if kind == 'workflow':
            _workflow(api, 2, 'success', name=name)
        elif kind == 'suite':
            _suite(api, 'github-actions', 'completed', 'success', id=2)
        elif kind == 'job':
            _run(api, name, 2, 'completed', 'success', suite_status='completed')
        else:
            body = {'context': name, 'state': 'success', 'sha': 'a' * 40}
            hook(api, 'status', {**body, 'repository': {'full_name': 'ticoteam/tico'}})

    def refresh(answer):
        monkeypatch.setattr(G, '_fresh_checks', answer)
        with store.transaction() as c:
            c.execute(
                'INSERT OR IGNORE INTO repositories(id,full_name,enabled,reachable) VALUES(?,?,1,1)',
                ('r', 'ticoteam/tico'),
            )
            c.execute('UPDATE task_links SET updated_at=? WHERE id=?', (H.shift(H.now(), hours=-1), link()['id']))
        G._pending_reads.clear()
        G.refresh_pending_checks(SimpleNamespace(store=store, row=lambda c: {'org': 'ticoteam'}))

    def refused(*_):
        raise G.GitHubRefused('GitHub answered HTTP 502')

    def said_passed():
        return [line for line in _burst(api, task['id']) if ': passed' in line]

    old = {'head_sha': 'a' * 40, 'checks': {SUITE_2: 'passing', 'docs': 'passing', name: waits}, 'suite_runs': names}
    with store.transaction() as c:
        c.execute('UPDATE task_links SET checks=?,detail=? WHERE id=?', (waits, json.dumps(old), link()['id']))
    if recheck:
        rules = {'state': 'open', 'head_sha': 'a' * 40, 'base_ref': 'main', 'required_checks': ['docs']}
        with store.transaction() as c:
            GS.save_and_settle(c, 'ticoteam/tico', 412, rules, GS.version_now())
            assert G._required(c, link()) == ('docs',)
        detail = json.loads(link()['detail'])
        assert detail['merge_gate'] == 'none'  # the link was judged again
        assert (detail['checks'], G.OWN_KEYS in detail) == (old['checks'], False)
    passes(*other)
    assert (link()['checks'], said_passed()) == (waits, [])
    for answer in (refused, lambda *_: None):
        refresh(answer)
        assert (link()['checks'], said_passed()) == (waits, [])
    now = {key_of[kind](name): waits, key_of[other[0]](other[1]): 'passing', SUITE_2: 'passing', 'docs': 'passing'}
    refresh(lambda *_: G.ReadChecks(now, {}, {}, {key_of[kind](name): [SUITE_2, 1]} if kind == 'job' else {}))
    assert (link()['checks'], json.loads(link()['detail'])['checks'], said_passed()) == (waits, now, [])
    passes(kind, name)
    if waits == 'cancelled':
        return  # a full read alone clears that (`CANCELLED`)
    assert link()['checks'] == 'passing'
    assert len(said_passed()) == (waits != 'failing')  # a failed check that then passes tells no one by itself


def test_an_older_link_holds_no_red_merge_gate_and_names_a_held_failure_once(api):
    """Tico's own gate is red on every head not yet queued, so an older link that keeps its failures keeps none of the
    gate or its suite; a failure it does keep is told by the check's name."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'An older gate', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    link_id = get(api, 'tasks/' + task['id'] + '/links')['links'][0]['id']

    def docs_pass_beside(checks):
        gate = {'tico/merge-ok': 'failing', 'suite:example-app#9': 'failing'}
        old = {
            'head_sha': 'a' * 40,
            'checks': {**gate, **checks},
            'suite_runs': {'suite:example-app#9': ['tico/merge-ok']},
        }
        with api.app.state.store.transaction() as c:
            c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps(old), link_id))
        _run(api, 'docs', 2, 'in_progress')
        _run(api, 'docs', 2, 'completed', 'success', suite_status='completed')
        _suite(api, 'github-actions', 'completed', 'success', id=2)
        return get(api, 'tasks/' + task['id'] + '/links')['links'][0]['checks']

    assert docs_pass_beside({}) == 'passing'
    assert docs_pass_beside({'lint': 'failing'}) == 'failing'
    assert f"Checks finished on tico#412: failed (lint) {PR}/checks at {'a' * 12}" in _burst(api, task['id'])


@pytest.fixture
def full_link(api, monkeypatch):
    """A link and what its tests do with it: `read` stores a full read, `seen` is what it then shows and the last it said,
    `finishes` every result it said, in order."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Many checks', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}, base={'ref': 'main', 'sha': 'b' * 40}))
    link_id = get(api, 'tasks/' + task['id'] + '/links')['links'][0]['id']

    finishes, items, queue = [], [], G.queue_checks_done

    def queued(c, task, head, result, item, armed):
        finishes.append(result)
        items.append(item)
        queue(c, task, head, result, item, armed)

    monkeypatch.setattr(G, 'queue_checks_done', queued)

    def require(*names):
        rules = {'state': 'open', 'head_sha': 'a' * 40, 'base_ref': 'main', 'required_checks': list(names)}
        with api.app.state.store.transaction() as c:
            GS.save_and_settle(c, 'ticoteam/tico', 412, rules, GS.version_now())

    def read(checks, suite_runs=None, suite=2):  # `suite`: the one a read found the jobs that have not passed in
        whose = {name: [f'suite:github-actions#{suite}', next(RUN_IDS)] for name in checks}
        with api.app.state.store.transaction() as c:
            G.apply_checks(c, link_id, 'a' * 40, G.ReadChecks(checks, suite_runs or {}, {}, whose))

    def quiet(minutes):
        """Nothing was heard of the link for so long."""
        with api.app.state.store.transaction() as c:
            c.execute(
                'INSERT OR IGNORE INTO repositories(id,full_name,enabled,reachable) VALUES(?,?,1,1)',
                ('r', 'ticoteam/tico'),
            )
            then = H.shift(H.now(), seconds=-int(minutes * 60))
            c.execute('UPDATE task_links SET updated_at=? WHERE id=?', (then, link_id))

    def background():
        G.refresh_pending_checks(SimpleNamespace(store=api.app.state.store, row=lambda c: {'org': 'ticoteam'}))

    def refresh(answer):
        """The background read, with `answer` for what GitHub gives it."""
        monkeypatch.setattr(G, '_fresh_checks', answer)
        quiet(60)
        G._pending_reads.clear()
        background()

    def github(suites, runs, workflows=None, refused=False, hidden=()):
        """The background read, with GitHub as `_github` says."""
        gh = _github(suites, runs, workflows, refused, hidden)
        refresh(lambda service, repo, head, *cancelled: G.read_checks(gh, {}, repo, head, *cancelled))

    def detail(**changed):
        with api.app.state.store.transaction() as c:
            stored = json.loads(c.execute('SELECT detail FROM task_links WHERE id=?', (link_id,)).fetchone()[0])
            c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps({**stored, **changed}), link_id))
        return stored

    def seen():
        said = [line.split(': ', 1)[1].split()[0].strip(',') for line in _burst(api, task['id'])]
        return get(api, 'tasks/' + task['id'] + '/links')['links'][0]['checks'], said

    return SimpleNamespace(
        read=read,
        detail=detail,
        seen=seen,
        require=require,
        finishes=finishes,
        items=items,
        refresh=refresh,
        github=github,
        quiet=quiet,
        background=background,
    )


MANY = {f'job {n}': 'passing' for n in range(G.CHECKS_KEPT)}


def test_a_superseded_cancelled_suite_does_not_hold_a_link_that_stores_a_part_of_its_checks(api, full_link):
    """The newer suite that answers for a cancelled one can be among the checks left out: the cancelled one goes too."""
    suites = {'suite:circleci#1': 'cancelled', 'suite:circleci#2': 'passing'}
    full_link.read({**suites, **MANY}, {key: ['test'] for key in suites})
    assert full_link.seen() == ('passing', ['passed'])
    _workflow(api, 3, 'success', name='docs')
    assert full_link.seen() == ('passing', ['passed'])
    assert 'checks_dropped' not in full_link.detail()


def _passes(api, name, suite, id=0):
    _run(api, name, suite, 'completed', 'success', suite_status='completed', id=id)


def _cancelled(api, name, suite, id):
    _run(api, name, suite, 'completed', 'cancelled', suite_status='completed', id=id)


@pytest.mark.parametrize('docs', ['passing', 'skipped', None])
def test_a_required_pass_is_kept_beside_as_many_unresolved_checks_as_a_link_stores(api, full_link, docs):
    """A hundred jobs still going fill the stored copy. The required check that had passed stays too, so their own passes
    finish the head once with no other read; one that never ran, or was skipped, still holds it."""
    full_link.require('docs')
    full_link.read({**({'docs': docs} if docs else {}), **dict.fromkeys(MANY, 'pending')})
    assert full_link.seen() == ('pending', [])
    for name in MANY:
        _passes(api, name, 2)
    said = ('passing', ['pass']) if docs == 'passing' else ('pending', [])
    assert (full_link.seen()[0], full_link.finishes) == said


def _refused(*_):
    raise G.GitHubRefused('GitHub answered HTTP 502')


def _not_passed(full_link, *states):
    """The link shows no pass and has said none."""
    assert (full_link.seen()[0] in states, 'pass' in full_link.finishes) == (True, False), full_link.seen()


def _passed_once(full_link, *github):
    """A read of GitHub as it is now settles the link: it passes and says so once, however often it is read."""
    for _ in range(2):
        full_link.github(*github)
        assert (full_link.seen()[0], full_link.finishes.count('pass')) == ('passing', 1)
    assert not {G.CANCELLED, G.READ_ASKED} & set(full_link.detail())


@pytest.mark.parametrize('by_read', [False, True], ids=['its own pass', 'a full read'])
def test_another_workflow_s_job_of_the_same_name_never_clears_a_failed_one(api, full_link, by_read):
    """Workflows A (suite 1) and B (suite 2) each have a job `lint`. B's pass, delivered again or after A's result is
    delivered again, does not answer for A's; A's own pass or a full read does."""
    full_link.require('lint', 'docs')
    _passes(api, 'docs', 3)
    for _ in range(2):
        _run(api, 'lint', 1, 'completed', 'failure', suite_status='completed')
        for _ in range(2):
            _passes(api, 'lint', 2)
            assert (full_link.seen()[0], full_link.finishes) == ('failing', [])
    for answer in (_refused, lambda *_: None):
        full_link.refresh(answer)
        assert (full_link.seen()[0], full_link.finishes) == ('failing', [])
    if by_read:
        full_link.read({'lint': 'passing', 'docs': 'passing'}, suite=1)
        assert (full_link.seen()[0], full_link.finishes) == ('passing', ['pass'])
    for _ in range(2):
        _passes(api, 'lint', 1)
        _passes(api, 'lint', 2)
    assert full_link.seen()[0] == 'passing'
    assert full_link.finishes == (['pass'] if by_read else [])  # a failed job's pass alone tells no one


def _github(suites, runs, workflows=None, refused=False, hidden=()):
    """GitHub with `suites` {id: conclusion, or (conclusion, attempt, when it started)} on the head and `runs` (id,
    suite, conclusion, name or `lint`), each run a job of its suite's current attempt; None is still going. Each suite
    is a workflow of its own unless `workflows` {suite: workflow} says. `refused`: Tico may not read workflow runs.
    `hidden`: the check runs that GitHub's list of them does not have yet."""

    def row(id, conclusion, **more):
        status = 'completed' if conclusion else 'in_progress'
        return {'id': id, 'status': status, 'conclusion': conclusion, 'app': {'slug': 'github-actions'}, **more}

    jobs = [
        row(n, c, name=(name or ['lint'])[0], check_suite={'id': suite}, completed_at=c and _at(n))
        for n, suite, c, *name in runs
    ]
    listed, workflow_runs, answers = [], [], {}
    for n, suite in suites.items():
        conclusion, attempt, started = suite if isinstance(suite, tuple) else (suite, 1, n)
        own = [job for job in jobs if job['check_suite']['id'] == n]
        updated = _at(max([started, *(job['id'] for job in own)]))
        listed.append(row(n, conclusion, updated_at=updated))
        more = {'run_attempt': attempt, 'run_started_at': _at(started), 'updated_at': updated}
        workflow_runs.append(row(n, conclusion, workflow_id=(workflows or {}).get(n, n), check_suite_id=n, **more))
        answers[f'/{n}/attempts/{attempt}/jobs'] = {'jobs': own}
    # GitHub lists the latest check run of each name in a suite, however many the attempt has.
    latest = {(job['check_suite']['id'], job['name']): job for job in sorted(jobs, key=lambda job: job['id'])}
    answers |= {
        '/check-suites': {'check_suites': listed},
        '/check-runs': {'check_runs': [job for job in latest.values() if job['id'] not in hidden]},
        '/status': {'statuses': []},
        '/actions/runs': {'workflow_runs': workflow_runs},
    }

    def call(method, path, headers=None, params=None):
        status = 403 if refused and '/actions/' in path else 200
        ((field, rows),) = next(v for k, v in answers.items() if path.endswith(k)).items()
        at = (params['page'] - 1) * params['per_page']
        body = {field: rows[at : at + params['per_page']]}
        return SimpleNamespace(status_code=status, headers={}, text='', json=lambda: body)

    return SimpleNamespace(_call=call, mint=lambda *a: ('t', None))


DOCS = (5, 3, 'success', 'docs')  # another workflow's job, which passed


def test_an_independent_job_of_the_same_name_in_one_suite_clears_no_cancellation(api, full_link):
    """One attempt of workflow 1 has two jobs called `lint`: 20 cancelled, and 25, which passes. Neither the news of 25
    nor a read clears 20, also when GitHub's check lists show 25 alone and say that the suite passed."""
    _passes(api, 'docs', 3, 5)
    _cancelled(api, 'lint', 1, 20)
    _passes(api, 'lint', 1, 25)
    _not_passed(full_link, 'pending', 'cancelled')
    _suite(api, 'github-actions', 'completed', 'success', id=3)
    for conclusion in ('success', 'cancelled'):
        full_link.github({1: conclusion, 3: 'success'}, [(20, 1, 'cancelled'), (25, 1, 'success'), DOCS])
        _not_passed(full_link, 'pending', 'cancelled')
    full_link.github({1: ('success', 2, 30), 3: 'success'}, [(31, 1, 'success'), (32, 1, 'success'), DOCS])
    assert (full_link.seen()[0], full_link.finishes[-1]) == ('passing', 'pass')


def test_a_cancellation_beyond_what_a_link_stores_outlasts_an_older_passing_read(api, full_link):
    """A hundred jobs are still going when `lint` (run 20) is cancelled. They pass, and GitHub's lists still have
    attempt 1 of `lint` (run 10), which passed: the cancellation stays. Attempt 3's pass settles it."""
    going = [(100 + n, 2, None, name) for n, name in enumerate(MANY)]
    full_link.github({1: None, 2: None}, [(10, 1, None), *going])
    _cancelled(api, 'lint', 1, 20)
    for name in MANY:
        _passes(api, name, 2)
    _suite(api, 'github-actions', 'completed', 'success', id=2)
    _not_passed(full_link, 'pending', 'cancelled')
    passed = [(100 + n, 2, 'success', name) for n, name in enumerate(MANY)]
    for _ in range(2):
        full_link.github({1: 'success', 2: 'success'}, [(10, 1, 'success'), *passed])
        _not_passed(full_link, 'pending', 'cancelled')
    full_link.github({1: ('success', 3, 30), 2: 'success'}, [(31, 1, 'success'), *passed])
    assert (full_link.seen()[0], full_link.finishes[-1]) == ('passing', 'pass')


def test_a_read_that_still_lists_the_cancelled_run_as_going_does_not_clear_it(api, full_link):
    """Workflow 1's `lint` (run 20) is cancelled; workflow 2's passed. GitHub's check runs still say 20 is going, while
    its suites and its workflow runs, one replacing the other or not, say everything passed."""
    _cancelled(api, 'lint', 1, 20)
    _passes(api, 'lint', 2, 25)
    for workflows in ({}, {2: 1}):
        for _ in range(2):
            full_link.github({1: 'success', 2: 'success'}, [(20, 1, None), (25, 2, 'success')], workflows)
            _suite(api, 'github-actions', 'completed', 'success', id=2)
            _not_passed(full_link, 'pending', 'cancelled')
    full_link.github({1: ('success', 2, 30), 2: 'success'}, [(31, 1, 'success'), (25, 2, 'success')])
    assert (full_link.seen()[0], full_link.finishes[-1]) == ('passing', 'pass')


def test_only_a_read_that_proves_the_later_attempt_passed_clears_a_cancellation(api, full_link):
    """Attempt 2 of suite 1 cancelled `lint` (run 20), and workflow 2 has a `lint` that passed. Late news of attempt 1
    (run 10), attempt 3's own pass (run 31) and reads that fail or are behind leave the link not passed. The read that
    has attempt 3 settles it, once."""
    full_link.require('lint', 'docs')
    _passes(api, 'docs', 3, 5)
    _cancelled(api, 'lint', 1, 20)
    assert full_link.seen()[0] == 'cancelled'
    _passes(api, 'lint', 1, 10)
    assert full_link.seen()[0] == 'cancelled'  # older: no sign of a recovery
    for name, suite, id in [('lint', 2, 15), ('lint', 1, None), ('lint', 1, 31)]:
        _passes(api, name, suite, id)
        _suite(api, 'github-actions', 'completed', 'success', id=suite)
        _not_passed(full_link, 'pending')
    for answer in (_refused, lambda *_: None):
        full_link.refresh(answer)
        _not_passed(full_link, 'pending')
    others = [(15, 2, 'success'), DOCS]
    now = {1: ('success', 3, 30), 2: 'success', 3: 'success'}
    behind = [
        ({**now, 1: ('success', 1, 1)}, [(10, 1, 'success'), *others]),  # attempt 1, which passed
        ({**now, 1: ('success', 1, 1)}, [(31, 1, 'success'), *others]),  # the runs are behind the checks
        (now, [(10, 1, 'success'), *others]),  # the checks are behind the runs
        (now, others),
        ({2: 'success', 3: 'success'}, others),  # the suite is not listed
    ]
    for suites, runs in behind:
        full_link.github(suites, runs)
        _not_passed(full_link, 'pending')
    for refused, hidden in [(True, ()), (False, (31,))]:  # its runs may not be read; its check run is not listed yet
        full_link.github(now, [(31, 1, 'success'), *others], None, refused, hidden)
        _not_passed(full_link, 'pending')
    _passed_once(full_link, now, [(31, 1, 'success'), *others])


@pytest.mark.parametrize(('then', 'state'), [(None, 'pending'), ('failure', 'failing'), ('skipped', 'pending')])
@pytest.mark.parametrize('suite', [1, 2], ids=['started again', 'a newer run'])
def test_a_later_run_that_has_not_passed_keeps_the_cancellation(api, full_link, then, state, suite):
    """Run 1 was cancelled and then started again, or a newer run of its workflow came: while that one is still going,
    failed or skipped its job, its pass heard later says nothing until a read has it."""
    _cancelled(api, 'lint', 1, 20)
    later = {1: 'cancelled', 2: (then, 1, 30)} if suite == 2 else {1: (then, 2, 30)}
    old = [(20, 1, 'cancelled')] if suite == 2 else []
    for _ in range(2):
        full_link.github(later, [(31, suite, then), *old], {2: 1})
        _not_passed(full_link, state, 'cancelled')
        assert 'cancelled' not in full_link.finishes  # nothing for the owner to run again
    _passes(api, 'lint', suite, 41)
    _suite(api, 'github-actions', 'completed', 'success', id=suite)
    _not_passed(full_link, 'pending')
    _passed_once(full_link, {**later, suite: ('success', 3, 40)}, [(41, suite, 'success'), *old], {2: 1})


def test_a_read_that_finds_a_newer_run_of_the_workflow_clears_what_it_replaced(api, full_link):
    """Run 2 replaced run 1, whose cancelled jobs, one of them not in run 2, go with it. Workflow 3's cancelled `lint`
    stays until its own run passes."""
    for name, suite, id in [('lint', 1, 20), ('full-tests', 1, 21), ('lint', 3, 22)]:
        _cancelled(api, name, suite, id)
    old = [(20, 1, 'cancelled'), (21, 1, 'cancelled', 'full-tests')]
    runs = [(25, 2, 'success'), *old]
    for third in [('success', (10, 3, 'success')), ('cancelled', (22, 3, 'cancelled'))]:  # first a list that is behind
        full_link.github({1: 'cancelled', 2: 'success', 3: third[0]}, [*runs, third[1]], {2: 1})
        assert (full_link.seen()[0], full_link.finishes) == ('cancelled', ['cancelled'])
        assert list(full_link.detail()[G.CANCELLED]) == ['suite:github-actions#3']
    assert ': cancelled, not failed (lint); ' in full_link.items[0]
    now = {1: 'cancelled', 2: 'success', 3: ('success', 2, 30)}
    _passed_once(full_link, now, [*runs, (31, 3, 'success')], {2: 1})


@pytest.mark.parametrize(
    ('run_1', 'run_2', 'passes'),
    [
        (('cancelled', 1, 1), ('success', 1, 2), True),  # run 2 started, then run 1 was cancelled
        (('cancelled', 1, 1), ('success', 1, 30), True),
        (('success', 1, 1), ('success', 1, 30), True),  # run 2 came after the cancellation, whatever run 1's row says
        (('success', 1, 1), ('success', 1, 2), False),  # run 1 as it was before it was started again and cancelled
        (('cancelled', 2, 19), ('success', 1, 2), False),  # started again after run 2
    ],
)
def test_a_newer_run_answers_only_for_a_cancellation_it_came_after(api, full_link, run_1, run_2, passes):
    _cancelled(api, 'lint', 1, 20)
    conclusion, attempt, started = run_1
    jobs = [(20 if conclusion == 'cancelled' else 1, 1, conclusion)]
    after = 31 if run_2[2] == 30 else 15
    full_link.github({1: run_1, 2: run_2}, [*jobs, (after, 2, 'success')], {2: 1})
    assert (full_link.seen()[0] == 'passing', 'pass' in full_link.finishes) == (passes, passes)
    assert (G.CANCELLED in full_link.detail()) == (not passes)


def test_a_suite_cancelled_before_any_job_waits_for_a_read_too(api, full_link):
    """Workflow run 1 is cancelled in the queue at second 20: no job of it is ever heard of."""
    _passes(api, 'docs', 3, 5)
    for _ in range(2):
        _suite(api, 'github-actions', 'completed', 'cancelled', id=1, updated_at=_at(20))
        _suite(api, 'github-actions', 'completed', 'success', id=1, updated_at=_at(15))
        _workflow(api, 1, 'success')
        _not_passed(full_link, 'pending')
    full_link.github({1: ('success', 1, 1), 3: 'success'}, [(10, 1, 'success'), DOCS])
    _not_passed(full_link, 'pending')
    _passed_once(full_link, {1: ('success', 2, 30), 3: 'success'}, [(31, 1, 'success'), DOCS])


def test_a_replacing_run_with_a_cancelled_job_waits_for_a_read_once_it_ends(api, full_link):
    """A read finds run 2 replacing run 1 and still going. Its `lint` is cancelled, attempt 1's news of it comes late,
    and the suite's end says passed."""
    full_link.github({1: 'cancelled', 2: None}, [(12, 2, None), (10, 1, 'cancelled')], {2: 1})
    _cancelled(api, 'lint', 2, 20)
    _passes(api, 'lint', 2, 12)
    assert full_link.seen()[0] == 'pending'
    _suite(api, 'github-actions', 'completed', 'success', id=2)
    _not_passed(full_link, 'pending')
    now = {1: 'cancelled', 2: ('success', 2, 30)}
    _passed_once(full_link, now, [(31, 2, 'success'), (10, 1, 'cancelled')], {2: 1})


def test_a_replaced_run_that_only_a_read_found_is_never_told_as_cancelled(api, full_link):
    """Run 2 has no job of the cancelled run 1's names, so its own news does not tell that it answers for run 1."""
    old = (10, 1, 'cancelled')
    full_link.github({1: 'cancelled', 2: None}, [(12, 2, None, 'smoke'), old], {2: 1})
    _passes(api, 'smoke', 2, 12)
    _suite(api, 'github-actions', 'completed', 'success', id=2)
    assert (full_link.seen()[0], full_link.finishes) == ('pending', [])
    _passed_once(full_link, {1: 'cancelled', 2: 'success'}, [(12, 2, 'success', 'smoke'), old], {2: 1})


def test_a_run_started_again_is_never_told_as_cancelled(api, full_link):
    """The owner armed the link to hear the run they started again. Its pass asks for a read, which says passed."""
    _cancelled(api, 'lint', 1, 20)
    _suite(api, 'github-actions', 'completed', 'cancelled', id=1, updated_at=_at(20))
    assert full_link.finishes == ['cancelled']
    full_link.detail(wake_once=True)
    _run(api, 'lint', 1, 'in_progress', id=31)
    _passes(api, 'lint', 1, 31)
    _suite(api, 'github-actions', 'completed', 'success', id=1, updated_at=_at(31))
    for _ in range(2):
        assert (full_link.seen()[0], full_link.finishes) == ('pending', ['cancelled'])
        _cancelled(api, 'lint', 1, 20)  # delivered again
    _passed_once(full_link, {1: ('success', 2, 30)}, [(31, 1, 'success')])


def test_a_failure_beside_a_cancellation_that_recovered_is_told_by_the_read(api, full_link):
    _cancelled(api, 'lint', 1, 20)
    _passes(api, 'lint', 1, 31)
    _run(api, 'docs', 3, 'completed', 'failure', suite_status='completed', id=5)
    _suite(api, 'github-actions', 'completed', 'failure', id=3)
    assert (full_link.seen()[0], full_link.finishes) == ('failing', [])
    for _ in range(2):
        full_link.github({1: ('success', 2, 30), 3: 'failure'}, [(31, 1, 'success'), (5, 3, 'failure', 'docs')])
        assert (full_link.seen()[0], full_link.finishes) == ('failing', ['fail'])


def test_a_link_only_a_cancellation_holds_is_read_after_a_minute_and_then_every_ten(api, full_link, monkeypatch):
    """The link asks once nothing else is going. A read that settles nothing is not made again for ten minutes, unless
    the head's checks went on and it asks anew."""
    reads, clock = [], [0.0]
    monkeypatch.setattr(G, '_fresh_checks', lambda *_: reads.append(1))
    monkeypatch.setattr(G, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    G._pending_reads.clear()

    def read_after(minutes, clock_minutes):
        clock[0] = clock_minutes * 60.0
        full_link.quiet(minutes)
        reads.clear()
        full_link.background()
        return len(reads)

    _cancelled(api, 'lint', 1, 20)
    assert read_after(2, 0) == 0  # nothing says it recovered: read after ten quiet minutes as any other
    _run(api, 'docs', 3, 'in_progress')
    _passes(api, 'lint', 1, 31)
    assert (G.READ_ASKED in full_link.detail(), read_after(2, 1)) == (False, 0)
    _passes(api, 'docs', 3)
    _suite(api, 'github-actions', 'completed', 'success', id=1)
    _suite(api, 'github-actions', 'completed', 'success', id=3)
    assert [read_after(0.5, 2), read_after(1.5, 3), read_after(0.5, 4)] == [0, 1, 0]
    assert [read_after(1.5, 5), read_after(1.5, 14)] == [0, 1]  # news in between, at minute 4, asks for no other
    _run(api, 'docs', 3, 'in_progress')
    _passes(api, 'docs', 3)
    _suite(api, 'github-actions', 'completed', 'success', id=3)
    assert read_after(1.5, 15) == 1


def test_another_app_s_cancelled_check_is_settled_by_that_check_run_alone(api, full_link):
    """A service other than GitHub Actions has no attempts to prove a later check run by."""
    app = {'app': {'slug': 'circleci'}}
    key = 'suite:circleci#1'
    suite = {'id': 1, 'conclusion': 'success', 'updated_at': _at(30), **app}
    entry = {'at': _at(20), 'runs': {'20': 'test'}}

    def recovered(id=20, conclusion='success', suite=suite, entry=entry):
        run = {'id': id, 'name': 'test', 'status': 'completed', 'conclusion': conclusion, 'check_suite': {'id': 1}}
        return G._recovered(key, entry, [suite], [GS.run_check({**run, **app}, '')], [], None)

    assert recovered()
    assert not recovered(id=25)
    assert not recovered(conclusion='skipped')
    assert not recovered(suite={**suite, 'updated_at': _at(15)})
    assert not recovered(suite={**suite, 'conclusion': 'cancelled'})
    assert not recovered(entry={**entry, 'more': True})
    assert not recovered(entry={**entry, 'at': ''})


def test_another_app_s_newer_run_still_answers_for_its_cancelled_suite(api, full_link):
    checks = {'suite:circleci#1': 'cancelled', 'suite:circleci#2': 'passing', 'test': 'passing'}
    names = {key: ['test'] for key in checks if key != 'test'}
    job = G._held_key('suite:circleci#1', 1, 'test')
    assert G._overall({**checks, job: 'failing'}, names) == 'passing'
    assert G._overall(G._kept({job: 'failing', **checks, **MANY}, names)) == 'passing'
    assert G._overall({**checks, job: 'cancelled'}, names) == 'cancelled'  # a cancelled job waits for a full read
    assert G._overall({**checks, job: 'failing'}) == 'failing'


def test_more_cancellations_than_a_link_keeps_still_hold_it():
    """In one suite the last ones are kept, which are what a later attempt is told by; past a hundred suites one entry
    that no read settles stands for the rest."""
    found = {}
    for n in range(1, G.SUITE_RUN_NAMES + 6):
        G._note_cancelled(found, SUITE_2, _at(n), {n: f'job {n}'})
    entry = found[SUITE_2]
    assert (len(entry['runs']), max(map(int, entry['runs'])), entry['at'], entry['more']) == (20, 25, _at(25), True)
    for n in range(100, 100 + G.CHECKS_KEPT + 5):
        G._note_cancelled(found, f'suite:github-actions#{n}', _at(n))
    assert len(found) == G.CHECKS_KEPT + 1
    assert not G._recovered('', found[''], [], [], [], None)
    assert G._overall(G._with_cancelled({'lint': 'passing'}, {'': found['']})) == 'cancelled'


def test_a_new_commit_starts_with_no_cancellation(api, full_link):
    _cancelled(api, 'lint', 1, 20)
    _passes(api, 'lint', 1, 31)
    assert {G.CANCELLED, G.READ_ASKED} <= set(full_link.detail())
    hook(api, 'pull_request', pr_event('synchronize', head={'sha': 'b' * 40}))
    assert not {G.CANCELLED, G.READ_ASKED, G.JOB_SUITES} & set(full_link.detail())


def test_a_replacing_run_s_job_leaves_another_workflow_s_approval_of_that_name(api, full_link):
    for suite, seen in [(1, 'approval'), (2, 'pending')]:  # 2: its own job, approved, goes on
        full_link.read({'lint': 'approval', 'docs': 'passing', SUITE_2: G.REPLACING}, suite=suite)
        _run(api, 'lint', 2, 'in_progress')
        assert full_link.seen()[0] == seen


def test_tico_s_own_gate_is_never_held_as_a_check(api, full_link):
    _passes(api, 'docs', 2)
    _merge_ok(api, 'failure', suite=8)
    _merge_ok(api, 'success', suite=9)
    assert full_link.seen()[0] == 'passing'


def test_an_older_link_s_cancelled_check_outlasts_more_news_than_a_link_stores():
    """What an older link held is never among the checks a link leaves out."""
    checks = {'old:lint': 'cancelled', **{f'job {n}': 'passing' for n in range(G.CHECKS_KEPT + 20)}}
    kept = G._kept(checks)
    assert (len(kept), G._overall(kept)) == (G.CHECKS_KEPT, 'cancelled')


def test_a_read_that_finds_an_older_link_unchanged_still_settles_whose_failure_it_holds(api):
    """The key `status:lint` is the same before and after the read; from then on it is the status `lint`'s alone."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Read once', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    link_id = get(api, 'tasks/' + task['id'] + '/links')['links'][0]['id']
    checks = {'status:lint': 'failing'}
    with api.app.state.store.transaction() as c:
        old = json.dumps({'head_sha': 'a' * 40, 'checks': checks, 'merge_gate': G._merge_gate(checks)})
        c.execute("UPDATE task_links SET checks='failing',detail=? WHERE id=?", (old, link_id))
        assert G.apply_checks(c, link_id, 'a' * 40, G.ReadChecks(checks, {}, {})) == 'failing'
    body = {'context': 'lint', 'state': 'success', 'sha': 'a' * 40}
    hook(api, 'status', {**body, 'repository': {'full_name': 'ticoteam/tico'}})
    assert get(api, 'tasks/' + task['id'] + '/links')['links'][0]['checks'] == 'passing'


def test_a_fresh_read_ties_a_cancelled_suite_to_its_workflow_by_its_runs(api):
    """The background re-read (`read_checks`, `apply_checks`) leaves a cancelled suite out only when a newer suite is a
    run of the same workflow, whatever its jobs are called."""

    def read(workflow, cancelled=None):
        answers = {
            '/check-suites': {
                'check_suites': [
                    {'id': 1, 'status': 'completed', 'conclusion': 'cancelled', 'app': {'slug': 'github-actions'}},
                    {'id': 2, 'status': 'completed', 'conclusion': 'success', 'app': {'slug': 'github-actions'}},
                ]
            },
            '/check-runs': {
                'check_runs': [
                    {
                        'id': 11,
                        'name': 'test',
                        'status': 'completed',
                        'conclusion': 'cancelled',
                        'completed_at': _at(11),
                        'check_suite': {'id': 1},
                        'app': {'slug': 'github-actions'},
                    },
                    {
                        'id': 12,
                        'name': 'test',
                        'status': 'completed',
                        'conclusion': 'success',
                        'check_suite': {'id': 2},
                        'app': {'slug': 'github-actions'},
                    },
                ]
            },
            '/status': {'statuses': []},
            '/actions/runs/2/attempts/1/jobs': {'jobs': [{'id': 12, 'name': 'test'}]},
            '/actions/runs': {
                'workflow_runs': [
                    {
                        'id': 1,
                        'workflow_id': 1,
                        'check_suite_id': 1,
                        'status': 'completed',
                        'conclusion': 'cancelled',
                        'updated_at': _at(11),
                    },
                    {
                        'id': 2,
                        'workflow_id': workflow,
                        'check_suite_id': 2,
                        'status': 'completed',
                        'conclusion': 'success',
                    },
                ]
            },
        }

        def call(method, path, headers=None, params=None):
            body = next(v for k, v in answers.items() if path.endswith(k))
            return SimpleNamespace(status_code=200, json=lambda: body)

        gh = SimpleNamespace(_call=call, mint=lambda *a: ('t', None))
        return G.read_checks(gh, {}, 'ticoteam/tico', 'a' * 40, cancelled)

    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Re-read CI', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    link_id = get(api, 'tasks/' + task['id'] + '/links')['links'][0]['id']
    assert read(2).job_suites == {'test': [SUITE_2, 12]}
    with api.app.state.store.transaction() as c:
        assert G.apply_checks(c, link_id, 'a' * 40, read(2)) == 'cancelled'  # another workflow: CI never ran
        stored = json.loads(c.execute('SELECT detail FROM task_links WHERE id=?', (link_id,)).fetchone()[0])
        assert (
            G.apply_checks(c, link_id, 'a' * 40, read(1, stored[G.CANCELLED])) == 'passing'
        )  # CI re-run in a newer suite


def _merge_ok(api, conclusion, suite=9, sha='a' * 40):
    """Tico's own `tico/merge-ok` run, posted completed by the company's App (`AppGitHub.post_check`)."""
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'name': 'tico/merge-ok',
                'status': 'completed',
                'conclusion': conclusion,
                'head_sha': sha,
                'app': {'slug': 'example-app'},
                'check_suite': {'id': suite, 'status': 'completed'},
                'pull_requests': [{'number': 412}],
            },
        },
    )


def test_ticos_own_merge_gate_is_not_a_ci_check(api):
    """Nov 13: a task listed its PR as checks failing when the only red check was `tico/merge-ok` ("Not queued by
    Tico"), Tico's own gate, red because the task had not reached Merge. Bots read it as broken CI and re-ran it. The
    gate and its App's suite are left out of a head's checks state and of what a finished head names; a real failure
    beside it still fails, and a head with nothing but the gate is not green."""
    gate = {'suite:example-app#9': ['tico/merge-ok']}
    ci = {'python': 'passing', 'suite:github-actions#1': 'passing'}
    assert G._overall({**ci, 'tico/merge-ok': 'failing', 'suite:example-app#9': 'failing'}, gate) == 'passing'
    assert G._overall({**ci, 'tico/merge-ok': 'failing'}) == 'passing'
    assert G._overall({**ci, 'python': 'failing', 'tico/merge-ok': 'passing'}, gate) == 'failing'
    assert G._overall({'tico/merge-ok': 'passing', 'suite:example-app#9': 'passing'}, gate) == 'pending'
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Gate is not CI', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _run(api, 'python', 1, 'completed', 'success', suite_status='completed')
    _suite(api, 'github-actions', 'completed', 'success', id=1)
    assert _burst(api, task['id']) == [f"Checks finished on tico#412: passed {PR}/checks at {'a' * 12}"]
    # The company App's suite can report before its run: it is still the gate's.
    _suite(api, 'example-app', 'completed', 'failure', id=9)
    _merge_ok(api, 'failure')
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert link['checks'] == 'passing'
    assert all('failed' not in item for item in _burst(api, task['id']))
    # A fresh read from GitHub decides the same.
    answers = {
        '/check-suites': {
            'check_suites': [
                {'id': 1, 'status': 'completed', 'conclusion': 'success', 'app': {'slug': 'github-actions'}},
                {'id': 9, 'status': 'completed', 'conclusion': 'failure', 'app': {'slug': 'example-app'}},
            ]
        },
        '/check-runs': {
            'check_runs': [
                {
                    'name': 'python',
                    'status': 'completed',
                    'conclusion': 'success',
                    'check_suite': {'id': 1},
                    'app': {'slug': 'github-actions'},
                },
                {
                    'name': 'tico/merge-ok',
                    'status': 'completed',
                    'conclusion': 'failure',
                    'check_suite': {'id': 9},
                    'app': {'slug': 'example-app'},
                },
            ]
        },
        '/status': {'statuses': []},
    }

    def call(method, path, headers=None, params=None):
        body = next(v for k, v in answers.items() if path.endswith(k))
        return SimpleNamespace(status_code=200, json=lambda: body)

    read = G.read_checks(SimpleNamespace(_call=call), {}, 'ticoteam/tico', 'a' * 40)
    with api.app.state.store.transaction() as c:
        assert G.apply_checks(c, link['id'], 'a' * 40, read) == 'passing'


def _detail(link):
    return link['detail'] if isinstance(link['detail'], dict) else json.loads(link['detail'] or '{}')


def test_the_merge_gate_is_kept_on_the_link_apart_from_the_checks(api):
    """#426: the task's PR line shows Tico's gate as its own grey chip, so the link keeps where the gate stands:
    waiting while it is red (not queued by Tico), signed off once the Merge stage passed it, none before it ran."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Gate on the link', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _run(api, 'python', 1, 'completed', 'success', suite_status='completed')
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert _detail(link)['merge_gate'] == 'none'
    _merge_ok(api, 'failure')
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert (link['checks'], _detail(link)['merge_gate']) == ('passing', 'waiting')
    _merge_ok(api, 'success', suite=10)
    assert _detail(get(api, 'tasks/' + task['id'] + '/links')['links'][0])['merge_gate'] == 'signed_off'
    # A fresh read from GitHub keeps it too, even when the checks state itself does not change.
    with api.app.state.store.transaction() as c:
        state = G.apply_checks(c, link['id'], 'a' * 40, {'python': 'passing', 'tico/merge-ok': 'failing'})
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert (state, _detail(link)['merge_gate']) == ('passing', 'waiting')
    # A read whose checks match the stored copy still rewrites a stale gate; a gate run still going is waiting too.
    stale = {**_detail(link), 'merge_gate': 'signed_off'}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE task_links SET detail=? WHERE id=?", (json.dumps(stale), link['id']))
        G.apply_checks(c, link['id'], 'a' * 40, dict(stale['checks']))
        assert (
            _detail(dict(c.execute("SELECT detail FROM task_links WHERE id=?", (link['id'],)).fetchone()))['merge_gate']
            == 'waiting'
        )
        G.apply_checks(c, link['id'], 'a' * 40, {**stale['checks'], 'tico/merge-ok': 'pending'})
        assert (
            _detail(dict(c.execute("SELECT detail FROM task_links WHERE id=?", (link['id'],)).fetchone()))['merge_gate']
            == 'waiting'
        )
    # A sign-off belongs to its head: a push of a new head clears it until that head's gate is seen.
    _merge_ok(api, 'success', suite=11)
    hook(api, 'pull_request', pr_event('synchronize', head={'sha': 'b' * 40}))
    assert 'merge_gate' not in _detail(get(api, 'tasks/' + task['id'] + '/links')['links'][0])


def test_links_left_failing_only_for_the_gate_are_recomputed_once_and_wake_nobody(api):
    """Nov 13 on rc.30: three open PRs still read "failing" after the gate was left out of the state: every real check
    passed, only `tico/merge-ok` and the company App's suite were red, and a failed link with no pending check is never
    read again. One pass rebuilds each open link's state from its stored copy, the App's suite counted as the gate's
    even with no run names stored; a real failure stays failing; nothing is woken, and it runs once."""
    _app(api)
    gate_only = post(api, 'tasks', {'owner': 'cpo', 'title': 'Gate only', 'body': 'x', 'links': [PR]})
    real = post(
        api, 'tasks', {'owner': 'cpo', 'title': 'Real failure', 'body': 'x', 'links': [PR.replace('412', '413')]}
    )
    stored = {
        gate_only['id']: {
            'python': 'passing',
            'suite:github-actions#1': 'passing',
            'tico/merge-ok': 'failing',
            'suite:example-app#9': 'failing',
        },
        real['id']: {
            'python': 'failing',
            'suite:github-actions#1': 'failing',
            'tico/merge-ok': 'failing',
            'suite:example-app#9': 'failing',
        },
    }
    with api.app.state.store.transaction() as c:
        for task_id, checks in stored.items():
            c.execute(
                "UPDATE task_links SET state='open',checks='failing',detail=? WHERE task_id=? AND kind='pr'",
                (json.dumps({'head_sha': 'a' * 40, 'checks': checks}), task_id),
            )
    # The GitHub heartbeat step is what runs it on a live install.
    from backend import heartbeat as HB

    HB.github_sync(SimpleNamespace(app=api.app, store=api.app.state.store))
    with api.app.state.store.transaction() as c:
        assert G.recompute_stored_checks(c) is None
    gate_link = get(api, 'tasks/' + gate_only['id'] + '/links')['links'][0]
    real_link = get(api, 'tasks/' + real['id'] + '/links')['links'][0]
    assert (gate_link['checks'], _detail(gate_link)['merge_gate']) == ('passing', 'waiting')
    assert (real_link['checks'], _detail(real_link)['merge_gate']) == ('failing', 'waiting')
    assert _burst(api, gate_only['id']) == [] and _burst(api, real['id']) == []


def test_a_queued_gate_suite_does_not_hold_a_green_head_unfinished(api):
    """GitHub queues a suite of the company App on every head, and it never runs unless the Merge stage posts the
    gate. Left out of the state, it must be left out of "still going" too, or a green head reads passing but never
    finishes: no "Checks finished", and nothing waiting on the checks is woken."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Gate queued', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _suite(api, 'example-app', 'queued', id=9)
    _suite(api, 'github-actions', 'queued', id=1)
    _run(api, 'python', 1, 'in_progress')
    _run(api, 'python', 1, 'completed', 'success', suite_status='completed')
    _suite(api, 'github-actions', 'completed', 'success', id=1)
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert link['checks'] == 'passing'
    assert _burst(api, task['id']) == [f"Checks finished on tico#412: passed {PR}/checks at {'a' * 12}"]


def test_an_all_skipped_head_reads_pending_never_green(api):
    """A draft pull request's run skips every job; nothing on main requires a check, so a head whose every check was
    skipped has not been checked. It reads pending and finishes nothing; one real pass beside the skips is green."""
    assert G._overall({'suite:github-actions#1': 'skipped', 'plan': 'skipped'}) == 'pending'
    assert G._overall({'plan': 'skipped', 'static': 'passing'}) == 'passing'
    assert G._overall({'plan': 'skipped', 'static': 'failing'}) == 'failing'
    assert G._check_state('skipped') == 'skipped' and G._check_state('neutral') == 'passing'
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Draft CI', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'name': 'plan',
                'status': 'in_progress',
                'conclusion': None,
                'head_sha': 'a' * 40,
                'pull_requests': [{'number': 412}],
            },
        },
    )
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'name': 'plan',
                'status': 'completed',
                'conclusion': 'skipped',
                'head_sha': 'a' * 40,
                'pull_requests': [{'number': 412}],
            },
        },
    )
    _suite(api, 'github-actions', 'completed', 'skipped', id=1)
    link = get(api, 'tasks/' + task['id'] + '/links')['links'][0]
    assert link['checks'] == 'pending' and _burst(api, task['id']) == []
    assert json.loads(link['detail'])['checks'] == {'plan': 'skipped', 'suite:github-actions#1': 'skipped'}
    hook(
        api,
        'check_run',
        {
            'repository': {'full_name': 'ticoteam/tico'},
            'check_run': {
                'name': 'python',
                'status': 'completed',
                'conclusion': 'success',
                'head_sha': 'a' * 40,
                'pull_requests': [{'number': 412}],
            },
        },
    )
    assert get(api, 'tasks/' + task['id'] + '/links')['links'][0]['checks'] == 'passing'


def test_wake_once_holds_while_a_finished_runs_own_suite_still_runs(api):
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on CI', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _arm(api, task['id'])

    def run(name, status, conclusion=None, suite='in_progress', id=2):
        hook(
            api,
            'check_run',
            {
                'repository': {'full_name': 'ticoteam/tico'},
                'check_run': {
                    'name': name,
                    'status': status,
                    'conclusion': conclusion,
                    'head_sha': 'a' * 40,
                    'app': {'slug': 'github-actions'},
                    'check_suite': {'id': id, 'status': suite, 'app': {'slug': 'github-actions'}},
                    'pull_requests': [{'number': 412}],
                },
            },
        )

    run('build', 'in_progress')
    _suite(api, 'vercel', 'completed', 'success')
    _suite(api, 'github-actions', 'completed', 'failure', id=1)  # another workflow, its own suite
    run('build', 'completed', 'success')  # its workflow has more jobs to come
    run('deploy', 'completed', 'failure')
    assert _burst(api, task['id']) == []  # no single check is news
    _suite(api, 'github-actions', 'completed', 'failure', id=2)
    assert _burst(api, task['id']) == [
        f"Checks finished on tico#412: failed (github-actions, deploy) {PR}/checks at {'a' * 12}"
    ]
    run('deploy', 'completed', 'failure')  # delivered late: does not reopen its suite
    detail = json.loads(get(api, 'tasks/' + task['id'] + '/links')['links'][0]['detail'])
    assert detail['checks']['suite:github-actions#2'] == 'failing'
    # A re-run on the same commit keeps its suite id; its runs reopen the suite until it completes again.
    _arm(api, task['id'])
    before = _burst(api, task['id'])
    run('build', 'in_progress')
    run('deploy', 'queued')
    run('build', 'completed', 'success')
    run('deploy', 'completed', 'success')
    assert _burst(api, task['id']) == before
    _suite(api, 'github-actions', 'completed', 'success', id=2)
    assert _burst(api, task['id']) == [
        f"Checks finished on tico#412: failed (github-actions) {PR}/checks at {'a' * 12}"
    ]


def test_wake_once_on_a_review_a_ship_or_a_merge_that_cannot_ship(api):
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on review', 'body': 'x', 'links': [PR]})
    _arm(api, task['id'])
    review = {
        'action': 'submitted',
        'pull_request': {'html_url': PR},
        'repository': {'full_name': 'ticoteam/tico'},
        'review': {'id': 7, 'state': 'approved', 'user': {'login': 'ana'}, 'html_url': PR + '#pullrequestreview-7'},
    }
    hook(api, 'pull_request_review', review)
    hook(api, 'pull_request_review', {**review, 'review': {**review['review'], 'id': 8}})  # disarmed: quiet
    assert _burst(api, task['id']) == [f'Review approved on tico#412 by ana {PR}#pullrequestreview-7']
    # Armed again: a merge in the release repository waits for the release that ships it.
    assert 'wake_once' not in json.loads(_arm(api, task['id'], armed=False)[0]['detail'])
    shipping = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on the release', 'body': 'x', 'links': [PR]})
    late = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on the release too', 'body': 'x', 'links': [PR]})
    _arm(api, shipping['id'])
    hook(api, 'pull_request', pr_event('closed', merged=True, merge_commit_sha='b' * 40))
    assert _burst(api, shipping['id']) == [merged('tico#412', PR)]  # the merge's own wake; the ship waits
    # Merged in the release repository and waiting to ship: arming it now is still allowed.
    assert json.loads(_arm(api, late['id'])[0]['detail'])['wake_once']['by'] == 'human:ana'
    api.app.state.store.settings.release_commit = 'b' * 40
    with api.app.state.store.transaction() as c:
        assert shipping['id'] in G.ship_deployed(c, api.app.state.store.settings)
        assert G.ship_deployed(c, api.app.state.store.settings) == []
        assert H.task(c, shipping['id'])['status'] == shipping['status']
    assert _burst(api, shipping['id']) == [
        merged('tico#412', PR),
        f"Shipped: tico#412 is in the running release {'b' * 12} {PR}",
    ]
    assert _burst(api, late['id']) == _burst(api, shipping['id'])
    # A merge anywhere else never ships, so it is the last result.
    other = 'https://github.com/ticoteam/site/pull/9'
    elsewhere = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on the site', 'body': 'x', 'links': [other]})
    _arm(api, elsewhere['id'], url=other)
    hook(api, 'pull_request', pr_event('closed', html_url=other, merged=True, merge_commit_sha='c' * 40))
    # One wake per merge per task: the merge's own, saying no shipped wake follows.
    assert _burst(api, elsewhere['id']) == [
        merged('site#9', other) + " It is not in the repository Tico releases, so no shipped wake follows."
    ]
    # Arming it again has nothing left to wake on, and neither has a shipped PR.
    r = api.post(
        '/api/v2/tasks/' + elsewhere['id'] + '/links', json={'url': other, 'wake_once': True}, headers=headers()
    )
    assert r.status_code >= 400 and 'no result is left' in r.text
    r = api.post('/api/v2/tasks/' + shipping['id'] + '/links', json={'url': PR, 'wake_once': True}, headers=headers())
    assert r.status_code >= 400 and 'shipped' in r.text


def test_a_pr_linked_again_in_another_case_is_the_same_link(api):
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Wait on CI', 'body': 'x', 'links': [PR]})
    for url in ('https://github.com/TicoTeam/Tico/pull/412', PR + '/'):
        links = _arm(api, task['id'], url=url)
        assert [link['url'] for link in links] == [PR]
        assert json.loads(links[0]['detail'])['wake_once']['by'] == 'human:ana'
        links = _arm(api, task['id'], armed=False, url=url)
        assert len(links) == 1 and 'wake_once' not in json.loads(links[0]['detail'])
    mixed = 'https://github.com/TICOTEAM/TICO/pull/412'
    other = post(api, 'tasks', {'owner': 'cpo', 'title': 'Another task on it', 'body': 'x', 'links': [mixed]})
    assert [link['url'] for link in _arm(api, other['id'])] == [mixed]  # stored mixed case, linked lowercase
    # A duplicate left by an older install is still disarmed through its own URL.
    with api.app.state.store.transaction() as c:
        H.task_link(c, 'human:ana', task['id'], PR, wake_once=True)
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,repo,number,detail) "
            "VALUES('dup',?,'pr',?,'tico#412','open','human:ana',?,'TicoTeam/Tico',412,?)",
            (
                task['id'],
                'https://github.com/TicoTeam/Tico/pull/412',
                H.now(),
                json.dumps({'wake_once': {'by': 'human:ana'}}),
            ),
        )
    links = {
        link['id']: link for link in _arm(api, task['id'], armed=False, url='https://github.com/TicoTeam/Tico/pull/412')
    }
    assert 'wake_once' not in json.loads(links['dup']['detail'])
    assert 'wake_once' in json.loads(next(v for k, v in links.items() if k != 'dup')['detail'])


class FakeHistory:
    """A small repository GitHub answers for: each commit is its parents, its whole tree and the renames it made."""

    def __init__(self):
        self.commits, self.blobs, self.calls = {}, {}, []

    def commit(self, name, parents, tree, renames=None):
        sha = hashlib.sha1(name.encode()).hexdigest()
        for text in tree.values():
            self.blobs[hashlib.sha1(text.encode()).hexdigest()] = text
        self.commits[sha] = (list(parents), dict(tree), dict(renames or {}))
        return sha

    def tree(self, sha, **changes):
        """A commit's tree with paths changed (a value) or deleted (None); `__` in a name stands for `/`."""
        tree = dict(self.commits[sha][1])
        for path, text in changes.items():
            path = path.replace("__", "/").replace("_dot_", ".")
            tree.pop(path) if text is None else tree.__setitem__(path, text)
        return tree

    def ancestors(self, sha):
        seen, todo = set(), [sha]
        while todo:
            if (one := todo.pop()) not in seen:
                seen.add(one)
                todo += self.commits[one][0]
        return seen

    def files(self, old, new, renames=()):
        import difflib

        def entry(before, after, path, **extra):
            patch = "\n".join(
                list(difflib.unified_diff((before or "").splitlines(), (after or "").splitlines(), lineterm=""))[2:]
            )
            return {
                "filename": path,
                "patch": patch,
                **extra,
                "sha": hashlib.sha1((after if after is not None else before).encode()).hexdigest(),
            }

        out = [
            entry(old[was], new[path], path, status="renamed", previous_filename=was)
            for path, was in dict(renames).items()
        ]
        for path in sorted(set(old) | set(new)):
            if old.get(path) == new.get(path) or path in dict(renames) or path in dict(renames).values():
                continue
            status = "added" if path not in old else "removed" if path not in new else "modified"
            out.append(entry(old.get(path), new.get(path), path, status=status))
        return out

    def call(self, method, path, params=None, headers=None):
        import base64
        from urllib.parse import unquote

        assert method == "GET" and headers == {"Authorization": "Bearer test-token"}
        self.calls.append(path)
        rest = path.removeprefix("/repos/ticoteam/tico/")
        reply = lambda body, status=200: SimpleNamespace(status_code=status, json=lambda: body)
        kind, _, arg = rest.partition("/")
        if kind == "compare":
            base, head = arg.split("...")
            ahead = base in self.ancestors(head)
            return reply(
                {
                    "status": "identical" if base == head else "ahead" if ahead else "diverged",
                    "base_commit": {"sha": base},
                    "merge_base_commit": {"sha": base if ahead else None},
                    "files": self.files(self.commits[base][1], self.commits[head][1]),
                }
            )
        if kind == "commits":
            parents, tree, renames = self.commits[arg]
            return reply(
                {
                    "parents": [{"sha": p} for p in parents],
                    "files": self.files(self.commits[parents[0]][1] if parents else {}, tree, renames),
                }
            )
        if kind == "contents":
            text = self.commits[params["ref"]][1].get(unquote(arg))
            return reply(
                {"sha": hashlib.sha1(text.encode()).hexdigest()} if text is not None else {},
                200 if text is not None else 404,
            )
        if kind == "git" and arg.startswith("blobs/"):
            return reply({"content": base64.b64encode(self.blobs[arg[6:]].encode()).decode(), "encoding": "base64"})
        raise AssertionError(path)


def _refresh_release(api, monkeypatch, history, release):
    import threading

    service = api.app.state.github_app
    history.calls = []
    monkeypatch.setattr(service, '_call', history.call)
    monkeypatch.setattr(service, 'mint', lambda *args, **kw: ('test-token', 'later'))
    api.app.state.store.settings.release_commit = release
    service.deploy_refresh_next = 0
    G.refresh_deployed_tasks(service)
    for worker in threading.enumerate():
        if worker.name == 'tico-deploy-refresh':
            worker.join(5)
    assert not service.deploy_refresh_running


def test_a_release_that_reverts_a_merged_pr_does_not_ship_it(api, monkeypatch):
    """Dev 127: #818 merged, the release branch reverted it after QA failed, and the release was tagged on that revert.
    Ancestry says the merge is in the release; its change is not, so no Shipped notice and the ticket stays put."""
    _app(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO repositories(full_name,reachable,enabled,added_by,updated_at) VALUES(?,1,1,?,?)",
            ('ticoteam/tico', 'human:ana', H.now()),
        )
    tasks = {}
    for n in range(412, 418):
        url = PR.replace('/412', f'/{n}')
        tasks[n] = post(
            api,
            'tasks',
            {
                'owner': 'cpo',
                'title': f'Change {n}',
                'body': 'x',
                'links': [url],
            },
        )
        _arm(api, tasks[n]['id'], url=url)

    code = "export function refresh() {\n  poll(120000);\n}\n"
    live = "export function refresh() {\n  poll(120000);\n  onStatusEvent(event => moveDesk(event.bot));\n}\n"
    audit = "def a():\n    audit_event()\n    return 1\n\n\ndef b():\n    return 2\n"
    h = FakeHistory()
    base = h.commit(
        'base',
        [],
        {
            'ui/app/refresh.ts': code,
            'ui/app/pricing.js': 'price = 10\n',
            'app/flag.py': 'x=1\n',
            'app/loop.py': 'for item in items:\n    work(item)\ndone()\n',
            'app/audit.py': audit,
            'app/old.py': 'def price():\n    return 10\n',
        },
    )
    merges = {}

    def merge(n, parent, **changes):
        merges[n] = h.commit(f'#{n}', [parent], h.tree(parent, **changes), changes.pop('renames', None))
        hook(
            api,
            'pull_request',
            pr_event('closed', html_url=PR.replace('/412', f'/{n}'), merged=True, merge_commit_sha=merges[n]),
        )
        return merges[n]

    # 412 the live desks (product and test); 413 kept; 414 a two-character edit; 415 indentation only;
    # 416 adds a line that already exists elsewhere in the file; 417 renames a file and edits it.
    last = merge(
        412,
        base,
        ui__app__refresh_dot_js=live,
        ui__tests__overview_live_dot_cjs='assert desk moved at once\n',
    )
    last = merge(413, last, ui__app__pricing_dot_js='price = 12 per seat\n')
    last = merge(414, last, app__flag_dot_py='x=2\n')
    last = merge(415, last, app__loop_dot_py='for item in items:\n    work(item)\n    done()\n')
    last = merge(416, last, app__audit_dot_py=audit.replace('    return 2', '    audit_event()\n    return 2'))
    merges[417] = last = h.commit(
        '#417',
        [last],
        h.tree(last, app__old_dot_py=None, app__new_dot_py='def price():\n    return 20\n'),
        {'app/new.py': 'app/old.py'},
    )
    hook(
        api, 'pull_request', pr_event('closed', html_url=PR.replace('/412', '/417'), merged=True, merge_commit_sha=last)
    )
    # The cut drops 416's pre-existing call, keeping the one 416 added.
    cut = h.commit(
        'cut',
        [last],
        h.tree(
            last,
            app__audit_dot_py=audit.replace('    audit_event()\n    return 1', '    return 1').replace(
                '    return 2', '    audit_event()\n    return 2'
            ),
        ),
    )
    revert = h.commit(
        'revert',
        [cut],
        h.tree(
            cut,
            ui__app__refresh_dot_js=code,
            ui__tests__overview_live_dot_cjs=None,
            app__flag_dot_py='x=1\n',
            app__loop_dot_py='for item in items:\n    work(item)\ndone()\n',
            app__new_dot_py=None,
            app__old_dot_py='def price():\n    return 10\n',
        ),
    )
    # main's push records put every merge before the release: push order alone would ship them all
    hook(
        api,
        'push',
        {
            'ref': 'refs/heads/main',
            'repository': {'full_name': 'ticoteam/tico', 'default_branch': 'main'},
            'commits': [{'id': sha} for sha in [*merges.values(), cut, revert]],
        },
    )
    api.app.state.store.settings.release_commit = revert
    with api.app.state.store.transaction() as c:
        assert G.ship_deployed(c, api.app.state.store.settings) == []

    _refresh_release(api, monkeypatch, h, revert)
    shipped = {413, 416}
    with api.app.state.store.read() as c:
        for n, task in tasks.items():
            assert [l['state'] for l in H.task_links(c, task['id'])] == ['shipped' if n in shipped else 'merged'], n
        assert sorted(
            r['target'] for r in c.execute("SELECT target FROM events WHERE action='github.shipped'")
        ) == sorted(tasks[n]['id'] for n in shipped)
    for n, task in tasks.items():
        url = PR.replace('/412', f'/{n}')
        assert _burst(api, task['id']) == [merged(f'tico#{n}', url)] + (
            [f"Shipped: tico#{n} is in the running release {revert[:12]} {url}"] if n in shipped else []
        ), n
        assert get(api, 'tasks/' + task['id'])['task']['stage']['id'] == task['stage']['id']
    # A revert is fixed history: the next pass asks GitHub nothing more about it.
    _refresh_release(api, monkeypatch, h, revert)
    assert h.calls == []

    # Re-applied in a later release, the same pull request ships then.
    again = h.commit('reapply #412', [revert], h.tree(revert, ui__app__refresh_dot_js=live))
    _refresh_release(api, monkeypatch, h, again)
    assert _burst(api, tasks[412]['id']) == [
        merged('tico#412', PR),
        f"Shipped: tico#412 is in the running release {again[:12]} {PR}",
    ]


def test_change_kept_reads_a_merge_commit_against_main_and_ignores_cut_tests():
    h = FakeHistory()
    get = lambda path, **params: G._read(SimpleNamespace(_call=h.call), 'test-token', path, params)
    code = "def price():\n    return 10\n"
    base = h.commit('base', [], {'app/price.py': code, 'docs/a.md': 'Plain words here\n'})
    branch = h.commit(
        'branch',
        [base],
        {
            'app/price.py': code + "    # per seat from now on\n",
            'app/tests/test_price.py': 'assert price() == 10\n',
            'docs/a.md': 'Plain words here\n',
        },
    )
    side = h.commit('side', [base], {**h.commits[base][1], 'docs/a.md': 'Other words entirely\n'})
    merge = h.commit('merge', [side, branch], {**h.commits[branch][1], 'docs/a.md': 'Other words entirely\n'})
    # A release that cuts the pull request's tests still ships its product change.
    cut = h.commit('cut tests', [merge], {k: v for k, v in h.commits[merge][1].items() if 'tests/' not in k})
    assert G.change_kept(get, 'ticoteam/tico', merge, cut) is True
    # Reverting the merge commit (against main, its first parent) undoes it; the other side's change stays.
    revert = h.commit('revert', [cut], {**h.commits[cut][1], 'app/price.py': code})
    assert G.change_kept(get, 'ticoteam/tico', merge, revert) is False


def _worktree(api, task_id, repo, branch, state='present', **detail):
    with api.app.state.store.transaction() as c:
        link = uuid.uuid4().hex
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,repo,branch,path,updated_at,"
            "detail) VALUES(?,?,'worktree',?,?,?,'bot:cpo',?,?,?,?,?,?)",
            (
                link,
                task_id,
                'worktree:' + link,
                repo,
                state,
                H.now(),
                repo,
                branch,
                f'tasks/{task_id[:8]}/{repo.replace("/", "__")}',
                H.now(),
                json.dumps({'owner': 'bot:cpo', **detail}),
            ),
        )
    return link


def _worktree_detail(api, link):
    with api.app.state.store.read() as c:
        return json.loads(c.execute("SELECT detail FROM task_links WHERE id=?", (link,)).fetchone()[0])


def test_opened_non_engineering_pr_does_not_need_creation_qa(api):
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Planning notes', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    assert not _prs(api, task['id'])[412]['detail'].get('qa_default_pending')


def test_a_pr_from_a_worktree_branch_registers_itself_on_both_repos_and_never_from_a_fork(api):
    """A bot that opens a PR and never links it still gets the link its worktree's release waits on."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Gateway key per install', 'body': 'x'})
    branch = f"tico/{task['id'][:8]}-gateway-key-per-install"
    _worktree(api, task['id'], 'ticoteam/tico', branch)
    _worktree(api, task['id'], 'ticoteam/tico-services', branch)
    _worktree(api, task['id'], 'otherorg/tico', branch)
    other = post(api, 'tasks', {'owner': 'cpo', 'title': 'Unrelated', 'body': 'x'})
    _worktree(api, other['id'], 'ticoteam/tico', f"tico/{other['id'][:8]}-unrelated")

    # Never from a fork, a head repository GitHub does not name, or another organization than the App's.
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(984, branch, head_repo='someone/tico')})
    gone = _branch_pr(984, branch)
    gone['head']['repo'] = None
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': gone})
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(5, branch, 'otherorg/tico')})
    assert _prs(api, task['id']) == {}
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(984, branch)})
    hook(
        api,
        'pull_request',
        {
            'action': 'closed',
            'pull_request': _branch_pr(
                16, branch, 'ticoteam/tico-services', state='closed', merged=True, merge_commit_sha='c' * 40
            ),
        },
    )
    prs = {(l['repo'], l['number']): l for l in _prs(api, task['id']).values()}
    assert set(prs) == {('ticoteam/tico', 984), ('ticoteam/tico-services', 16)}
    assert prs[('ticoteam/tico', 984)]['state'] == 'open' and prs[('ticoteam/tico-services', 16)]['state'] == 'merged'
    assert all(l['added_by'] == 'keeper' and l['branch'] == branch for l in prs.values())
    assert _prs(api, other['id']) == {}
    # Registered once: later events on the same PR update that link, and registering wakes nobody.
    hook(api, 'pull_request', {'action': 'synchronize', 'pull_request': _branch_pr(984, branch)})
    assert len(_prs(api, task['id'])) == 2
    assert _burst(api, task['id']) == [merged('tico-services#16', 'https://github.com/ticoteam/tico-services/pull/16')]


def test_reconcile_heals_stale_and_unregistered_prs_on_a_closed_task_nobody_reads(api, monkeypatch):
    _app(api)
    task = post(
        api,
        'tasks',
        {
            'owner': 'cpo',
            'title': 'Org chart order',
            'body': 'x',
            'links': ['https://github.com/ticoteam/tico/pull/746'],
        },
    )
    branch = f"tico/{task['id'][:8]}-org-chart-order"
    _worktree(api, task['id'], 'ticoteam/tico', branch)
    _worktree(api, task['id'], 'ticoteam/tico', 'tico/' + task['id'][:8] + '-fix-forward')
    pushed = 'tico/' + task['id'][:8] + '-first-push'
    _worktree(api, task['id'], 'ticoteam/tico', pushed)
    # The first push asks for a draft PR; the push itself (and the checks it starts) is never held back.
    assert (
        hook(
            api,
            'push',
            {
                'ref': 'refs/heads/' + pushed,
                'repository': {'full_name': 'ticoteam/tico'},
                'after': 'f' * 40,
                'head_commit': {'id': 'f' * 40},
            },
        )['commits']
        == 0
    )
    calls = []

    def fetch(method, path, headers=None, params=None, json=None):
        calls.append((method, path))
        if method == 'POST':
            assert json['head'] == pushed and json['draft'] is True and json['title'] == 'Org chart order'
            return SimpleNamespace(status_code=201, json=lambda: _branch_pr(991, pushed, draft=True))
        if path.endswith('/pulls/746'):
            return SimpleNamespace(
                status_code=200,
                json=lambda: _branch_pr(746, branch, state='closed', merged=True, merge_commit_sha='d' * 40),
            )
        if '/compare/' in path:
            # Only the pushed branch has commits of its own; a branch nobody pushed is not on GitHub.
            return (
                SimpleNamespace(status_code=200, json=lambda: {'ahead_by': 1})
                if path.endswith(quote(pushed, safe=''))
                else SimpleNamespace(status_code=404, json=lambda: {})
            )
        if params and params['head'] == 'ticoteam:tico/' + task['id'][:8] + '-fix-forward':
            return SimpleNamespace(status_code=200, json=lambda: [_branch_pr(990, params['head'].split(':')[1])])
        return SimpleNamespace(status_code=200, json=lambda: [])

    service, run = _reconciler(api, monkeypatch, fetch)
    with service.store.transaction() as c:
        H.task_close(c, "human:ana", task['id'], "Not needed.")
    run()
    prs = _prs(api, task['id'])
    assert prs[746]['state'] == 'merged' and prs[990]['state'] == 'open' and prs[990]['added_by'] == 'keeper'
    assert prs[991]['state'] == 'draft' and prs[991]['branch'] == pushed
    assert [c for c in calls if c[0] == 'POST'] == [('POST', '/repos/ticoteam/tico/pulls')]
    # Bounded: a second pass inside three minutes reads nothing.
    before = len(calls)
    run()
    assert len(calls) == before and not service.worktree_reconcile_running


def test_reconcile_shares_its_reads_so_a_branch_behind_twenty_open_prs_still_gets_its_draft(api, monkeypatch):
    """Twenty open PRs never take every read: a worktree branch whose push webhook was missed is found on GitHub
    and drafted in the same pass, a never-pushed one gets nothing, and each is asked again on its own schedule."""
    _app(api)
    busy = post(
        api,
        'tasks',
        {
            'owner': 'cpo',
            'title': 'Busy',
            'body': 'x',
            'links': [f'https://github.com/ticoteam/tico/pull/{n}' for n in range(100, 120)],
        },
    )
    _worktree(api, busy['id'], 'ticoteam/tico', f"tico/{busy['id'][:8]}-busy")
    missed = post(api, 'tasks', {'owner': 'cpo', 'title': 'Missed push', 'body': 'x'})
    branch = f"tico/{missed['id'][:8]}-missed-push"
    # Only the computer's report says the work is on GitHub: a new head with nothing unpushed.
    tree = _worktree(api, missed['id'], 'ticoteam/tico', branch, expected_head='a' * 40, last_commit='e' * 40, ahead=0)
    idle = post(api, 'tasks', {'owner': 'cpo', 'title': 'Never pushed', 'body': 'x'})
    _worktree(api, idle['id'], 'ticoteam/tico', f"tico/{idle['id'][:8]}-never-pushed")
    calls = []

    def fetch(method, path, headers=None, params=None, json=None):
        calls.append((method, path))
        if method == 'POST':
            assert json['head'] == branch
            return SimpleNamespace(status_code=201, json=lambda: _branch_pr(200, branch, draft=True))
        if '/compare/' in path:
            return (
                SimpleNamespace(status_code=200, json=lambda: {'ahead_by': 2})
                if path.endswith(quote(branch, safe=''))
                else SimpleNamespace(status_code=404, json=lambda: {})
            )
        if '/pulls/' in path:
            return SimpleNamespace(status_code=200, json=lambda: _branch_pr(int(path.rsplit('/', 1)[1]), 'feature'))
        return SimpleNamespace(status_code=200, json=lambda: [])

    service, run = _reconciler(api, monkeypatch, fetch)
    with service.store.transaction() as c:
        c.execute(
            "UPDATE task_links SET updated_at=? WHERE task_id=? AND kind='pr'",
            ('2026-01-01T00:00:00.000000Z', busy['id']),
        )
    run()
    assert _prs(api, missed['id'])[200]['state'] == 'draft' and _prs(api, idle['id']) == {}
    assert [c for c in calls if c[0] == 'POST'] == [('POST', '/repos/ticoteam/tico/pulls')]
    read = [int(p.rsplit('/', 1)[1]) for m, p in calls if '/pulls/' in p]
    assert len(read) == 17 and _worktree_detail(api, tree)['remote']['ahead'] == 2
    cache = service.worktree_reconcile_cache
    schedule = {
        'pr' if key[0] == 'pr' else key[2].split('-', 1)[1]: round(e['next'] - e['last']) for key, e in cache.items()
    }
    assert schedule == {'pr': 180, 'busy': 900, 'never-pushed': 900, 'missed-push': 180}
    # The next pass reads the three PRs the first one had no room for and the new draft, nothing it read already.
    calls.clear()
    service.worktree_reconcile_next = 0
    run()
    assert sorted(int(p.rsplit('/', 1)[1]) for m, p in calls if '/pulls/' in p) == sorted(
        set(range(100, 120)) - set(read)
    ) + [200]


def test_a_webhook_during_branch_discovery_keeps_its_newer_facts(api, monkeypatch):
    """A webhook that registers and merges the PR while the pass is still reading the branch wins over the older
    open state the read brings back."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Race', 'body': 'x'})
    branch = f"tico/{task['id'][:8]}-race"
    _worktree(api, task['id'], 'ticoteam/tico', branch)
    other = post(api, 'tasks', {'owner': 'cpo', 'title': 'Same branch', 'body': 'x'})
    _worktree(api, other['id'], 'ticoteam/tico', branch)

    def fetch(method, path, headers=None, params=None, json=None):
        assert method == 'GET' and params['head'] == 'ticoteam:' + branch
        with api.app.state.store.transaction() as c:
            G.pull_request(
                c,
                {
                    'action': 'closed',
                    'pull_request': _branch_pr(
                        7,
                        branch,
                        state='closed',
                        merged=True,
                        merge_commit_sha='c' * 40,
                        head={'ref': branch, 'sha': 'n' * 40, 'repo': {'full_name': 'ticoteam/tico'}},
                    ),
                },
            )
        return SimpleNamespace(status_code=200, json=lambda: [_branch_pr(7, branch)])

    _, run = _reconciler(api, monkeypatch, fetch)
    run()
    for task_id in (task['id'], other['id']):
        link = _prs(api, task_id)[7]
        assert link['state'] == 'merged' and link['detail']['head_sha'] == 'n' * 40


def test_draft_failures_stay_visible_until_the_branch_pr_is_linked(api, monkeypatch):
    """A refused token, no answer, and a draft opened but not linked each leave a reason on the tree, and finding
    the PR by any path clears it. Synthetic: no real GitHub call."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Faults', 'body': 'x'})
    branch = f"tico/{task['id'][:8]}-faults"
    tree = _worktree(api, task['id'], 'ticoteam/tico', branch)
    hook(
        api,
        'push',
        {
            'ref': 'refs/heads/' + branch,
            'repository': {'full_name': 'ticoteam/tico'},
            'after': 'f' * 40,
            'head_commit': {'id': 'f' * 40},
        },
    )
    fault = {'mint': True, 'post': None, 'listed': []}

    def mint(repos, permissions):
        if permissions.get('pull_requests') == 'write' and fault['mint']:
            raise RuntimeError('permission refused')
        return 'test-token', 'later'

    def fetch(method, path, headers=None, params=None, json=None):
        if method == 'POST':
            if fault['post']:
                raise fault['post']
            return SimpleNamespace(status_code=201, json=lambda: _branch_pr(8, branch, draft=True))
        if '/compare/' in path:
            return SimpleNamespace(status_code=200, json=lambda: {'ahead_by': 1})
        return SimpleNamespace(status_code=200, json=lambda: fault['listed'])

    _, run = _reconciler(api, monkeypatch, fetch, mint)
    run()
    assert _worktree_detail(api, tree)['pr_error'].endswith('failed (no GitHub token for it)')
    fault.update(mint=False, post=ConnectionError('reset'))
    run(fresh=True)
    assert _worktree_detail(api, tree)['pr_error'].endswith('failed (GitHub did not answer)')
    fault['post'] = None
    real = G.pull_request
    monkeypatch.setattr(G, 'pull_request', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('database locked')))
    run(fresh=True)
    assert 'linking it to the task failed' in _worktree_detail(api, tree)['pr_error'] and _prs(api, task['id']) == {}
    monkeypatch.setattr(G, 'pull_request', real)
    fault['listed'] = [_branch_pr(8, branch, draft=True)]
    run(fresh=True)
    assert _prs(api, task['id'])[8]['state'] == 'draft' and 'pr_error' not in _worktree_detail(api, tree)


@pytest.mark.parametrize('tico_first', [False, True])
def test_a_bot_pr_racing_tico_s_draft_settles_on_the_earliest_and_the_other_closes_quietly(
    api, monkeypatch, tico_first
):
    """GitHub accepted a bot's `gh pr create` and Tico's draft on one head in the same second. Tico reads the branch
    again after its draft, keeps the earliest, closes the later one with a note, and the task keeps one link; the
    later one's late webhooks never link it again and its close wakes nobody. Synthetic: no real GitHub call."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Race', 'body': 'x'})
    branch = f"tico/{task['id'][:8]}-race"
    _worktree(api, task['id'], 'ticoteam/tico', branch)
    hook(
        api,
        'push',
        {
            'ref': 'refs/heads/' + branch,
            'repository': {'full_name': 'ticoteam/tico'},
            'after': 'f' * 40,
            'head_commit': {'id': 'f' * 40},
        },
    )
    mine, bots = (3399, 3400) if tico_first else (3400, 3399)
    later = max(mine, bots)
    calls = []

    def fetch(method, path, headers=None, params=None, json=None):
        calls.append((method, path, json))
        if method == 'POST' and path.endswith('/pulls'):
            # Both webhooks land while Tico's request is still out.
            for n in (bots, mine):
                hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(n, branch, draft=True)})
            return SimpleNamespace(status_code=201, json=lambda: _branch_pr(mine, branch, draft=True))
        if method in ('POST', 'PATCH'):
            return SimpleNamespace(status_code=200 if method == 'PATCH' else 201, json=lambda: {})
        if '/compare/' in path:
            return SimpleNamespace(status_code=200, json=lambda: {'ahead_by': 1})
        if params and params.get('state') == 'open':
            return SimpleNamespace(status_code=200, json=lambda: [_branch_pr(n, branch) for n in (3400, 3399)])
        return SimpleNamespace(status_code=200, json=lambda: [])

    _, run = _reconciler(api, monkeypatch, fetch)
    run()
    assert list(_prs(api, task['id'])) == [3399]
    closes = [(m, p, j) for m, p, j in calls if m == 'PATCH' or '/issues/' in p]
    assert [(m, p) for m, p, _ in closes] == [
        ('POST', f'/repos/ticoteam/tico/issues/{later}/comments'),
        ('PATCH', f'/repos/ticoteam/tico/pulls/{later}'),
    ]
    assert '#3399' in closes[0][2]['body'] and closes[1][2] == {'state': 'closed'}
    # The later one's late webhooks: the open one never links again, and its close is no news to the task.
    hook(api, 'pull_request', {'action': 'synchronize', 'pull_request': _branch_pr(later, branch)})
    hook(api, 'pull_request', {'action': 'closed', 'pull_request': _branch_pr(later, branch, state='closed')})
    assert list(_prs(api, task['id'])) == [3399] and _burst(api, task['id']) == []


@pytest.mark.parametrize('own_work', [False, True])
def test_a_worktree_branch_pushed_at_the_tasks_open_pr_head_gets_no_draft(api, monkeypatch, own_work):
    """The Release Owner rebased the task's PR (on a branch of the Builder's own name) from its own worktree: the PR's
    branch and the worktree's branch were pushed at one commit, and the worktree branch got a second, draft PR. A
    branch whose work is all in an open PR of the same task gets none; one with work of its own still does."""
    _app(api)
    pr = 'https://github.com/ticoteam/tico/pull/3391'
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Phone buttons', 'body': 'x', 'links': [pr]})
    theirs, canonical = f"tico/{task['id'][:8]}-prop-add", f"tico/{task['id'][:8]}-phone-buttons"
    if own_work:  # a PR whose head no webhook has told yet is read
        assert not _prs(api, task['id'])[3391]['detail'].get('head_sha')
    else:
        hook(api, 'pull_request', {'action': 'synchronize', 'pull_request': _branch_pr(3391, theirs)})
    _worktree(api, task['id'], 'ticoteam/tico', canonical)
    hook(
        api,
        'push',
        {
            'ref': 'refs/heads/' + canonical,
            'repository': {'full_name': 'ticoteam/tico'},
            'after': 'b' * 40,
            'head_commit': {'id': 'b' * 40},
        },
    )
    calls = []

    def fetch(method, path, headers=None, params=None, json=None):
        calls.append((method, path))
        if method == 'POST':
            return SimpleNamespace(status_code=201, json=lambda: _branch_pr(3421, canonical, draft=True))
        if path.endswith('/pulls/3391'):
            return SimpleNamespace(status_code=200, json=lambda: _branch_pr(3391, theirs))
        if '/compare/' in path:
            beyond_pr = path.split('/compare/')[1].startswith('b' * 40)
            return SimpleNamespace(status_code=200, json=lambda: {'ahead_by': int(own_work or not beyond_pr)})
        return SimpleNamespace(status_code=200, json=lambda: [])

    _, run = _reconciler(api, monkeypatch, fetch)
    run()
    posts = [c for c in calls if c[0] == 'POST']
    assert ('GET', f"/repos/ticoteam/tico/compare/{'b' * 40}...{quote(canonical, safe='')}") in calls
    if own_work:
        assert posts == [('POST', '/repos/ticoteam/tico/pulls')] and sorted(_prs(api, task['id'])) == [3391, 3421]
    else:
        assert posts == [] and list(_prs(api, task['id'])) == [3391]


def test_two_live_prs_on_one_task_branch_settle_on_the_earliest_whichever_webhook_comes_first(api):
    """Webhooks alone, with no draft of Tico's: the later live PR on a task branch is unlinked when the earlier one
    arrives, a later one never joins, and a closed PR on another branch or a lone one still links as before."""
    _app(api)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Twice', 'body': 'x'})
    branch = f"tico/{task['id'][:8]}-twice"
    _worktree(api, task['id'], 'ticoteam/tico', branch)
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(21, branch)})
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(20, branch)})
    assert list(_prs(api, task['id'])) == [20]
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(22, branch)})
    hook(api, 'pull_request', {'action': 'reopened', 'pull_request': _branch_pr(21, branch)})
    assert list(_prs(api, task['id'])) == [20]
    # Closed and replaced on purpose: the closed link stays, the replacement links, and nothing is unlinked.
    hook(api, 'pull_request', {'action': 'closed', 'pull_request': _branch_pr(20, branch, state='closed')})
    hook(api, 'pull_request', {'action': 'opened', 'pull_request': _branch_pr(30, branch)})
    prs = _prs(api, task['id'])
    assert {n: l['state'] for n, l in prs.items()} == {20: 'closed', 30: 'open'}


def test_a_burst_wakes_only_a_bot_whose_turn_it_is_and_never_messages_a_person(api):
    """GitHub news goes through the engine's keyed wake: the bot owner on its turn gets one run; a bot whose task
    waits on a person gets the news as a note and no run; a person who owns the task is told nothing (it is in
    their Needs you)."""
    mine = post(api, 'tasks', {'owner': 'cpo', 'title': 'Repair checks', 'body': 'x', 'links': [PR]})
    asked = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ask first', 'body': 'x', 'links': [PR]})
    with api.app.state.store.transaction() as c:
        version = H.task(c, asked['id'])['version']
        shows = X.shown(c, bot='cpo')
        H.task_ask(c, 'bot:cpo', asked['id'], 'human:ana', 'OK the plan?', kind='ok', shows=shows, seen_version=version)
    theirs = post(api, 'tasks', {'owner': 'ana', 'title': 'Read the PR', 'body': 'x', 'links': [PR]})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
        before = c.execute('SELECT max(rowid) FROM messages').fetchone()[0]
    hook(
        api,
        'pull_request_review_comment',
        {'action': 'created', 'pull_request': {'html_url': PR}, 'comment': {'id': 1, 'user': {'login': 'sam'}}},
    )
    with api.app.state.store.transaction() as c:
        assert set(G.flush_wakes(c)) >= {mine['id'], asked['id']}
        rows = c.execute(
            "SELECT m.recipient_id, c.task_id, m.wake_key, json_extract(m.refs,'$.quiet'), "
            "(SELECT j.state FROM jobs j WHERE j.message_id=m.id) FROM messages m "
            'JOIN conversations c ON c.id=m.conversation_id WHERE m.rowid>? ORDER BY m.rowid',
            (before,),
        ).fetchall()
    by_task = {row[1]: row for row in rows}
    assert theirs['id'] not in by_task  # a person gets no message
    assert by_task[mine['id']][0] == 'bot:cpo' and by_task[mine['id']][4] == 'queued'
    assert by_task[mine['id']][2].startswith(f"{mine['id']}:")  # keyed: the engine holds its run to the turn
    assert by_task[asked['id']][3] == 1 and by_task[asked['id']][4] is None  # a note, no run
    assert len(rows) == 2


def _queue(api, task_id, action, reason=None, head='a' * 40, **over):
    """A merge-queue webhook for the task's PR at `head`. GitHub's dequeue `reason` rides on the top-level payload."""
    body = pr_event(action, head={'sha': head}, **over)
    if reason is not None:
        body['reason'] = reason
    return hook(api, 'pull_request', body)


def _sent(api):
    with api.app.state.store.transaction() as c:
        return G.flush_wakes(c)


def _github_pr(api, monkeypatch, **pr):
    """A fake GitHub for the maintenance pass's read of one pull request. `pr` sets what it says; `status` other than 200
    fails the read, and the dict can be changed between passes. Returns the service, the reads asked, and the fake."""
    seen = []
    fake = {'status': 200, 'state': 'open', 'merged': False, 'head': 'a' * 40, **pr}

    def fetch(method, path, headers=None, **kw):
        seen.append((method, path))
        body = {'state': fake['state'], 'merged': fake['merged'], 'head': {'sha': fake['head']}}
        return SimpleNamespace(status_code=fake['status'], json=lambda: body)

    service, _ = _reconciler(api, monkeypatch, fetch)
    return service, seen, fake


def test_a_merge_queue_removal_wakes_the_owner_once_when_github_still_has_the_pr_open(api, monkeypatch):
    """The webhook sends nothing for a removal that is not a merge. The maintenance pass reads the pull request, and if it
    is still open at the removed head the owner is woken once, with the reason and the head. A failed read waits for the
    next pass; a redelivery says nothing new; a removal after a re-enqueue is news. The reason is one GitHub may add
    later: any reason but a merge is a removal."""
    reason = 'SOME_REASON_GITHUB_ADDED_LATER'
    service, seen, fake = _github_pr(api, monkeypatch)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship the queued change', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _queue(api, task['id'], 'enqueued')
    with api.app.state.store.transaction() as c:
        queue = H._json(H.task_links(c, task['id'])[0]['detail'], {})['merge_queue']
        assert (queue['state'], queue['head']) == ('queued', 'a' * 40)
    _queue(api, task['id'], 'dequeued', reason)
    item = f"Removed from the merge queue ({reason}) at {'a' * 12}: fix and merge again"
    assert _burst(api, task['id']) == [] and seen == []
    fake['status'] = 500
    G.refresh_queue_removals(service)
    assert seen and _burst(api, task['id']) == []  # a failed read keeps the removal for the next pass
    fake['status'] = 200
    G.refresh_queue_removals(service)
    assert _burst(api, task['id']) == [item] and _sent(api) == [task['id']]
    with api.app.state.store.transaction() as c:
        assert item in c.execute('SELECT body FROM messages ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        pr = H.task_links(c, task['id'])[0]
        queue = H._json(pr['detail'], {})['merge_queue']
        assert queue['state'] == 'dequeued' and 'verify' not in queue
    reads = len(seen)
    G.refresh_queue_removals(service)
    assert len(seen) == reads  # nothing is marked: nothing is read
    _queue(api, task['id'], 'dequeued', reason)  # a redelivery of the same removal
    assert _burst(api, task['id']) == []
    _queue(api, task['id'], 'enqueued')
    _queue(api, task['id'], 'dequeued', reason)  # enqueued again, removed again
    G.refresh_queue_removals(service)
    assert _burst(api, task['id']) == [item]


def test_a_queue_merge_removal_that_arrives_before_closed_does_not_wake_the_owner(api, monkeypatch):
    """GitHub may send a queue merge's removal before the pull request's own closed event, with merged false and a success
    reason. That is not a removal: nothing is read and nothing is sent, and the closed event is what moves the ticket."""
    reason = 'ALREADY_MERGED'
    service, seen, _ = _github_pr(api, monkeypatch)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship the queued change', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _queue(api, task['id'], 'enqueued')
    _queue(api, task['id'], 'dequeued', reason)
    G.refresh_queue_removals(service)
    assert seen == [] and _burst(api, task['id']) == []
    with api.app.state.store.transaction() as c:
        queue = H._json(H.task_links(c, task['id'])[0]['detail'], {})['merge_queue']
    assert (queue['state'], queue['reason'], 'verify' in queue) == ('dequeued', reason, False)
    # A removal that arrives on a merged pull request is not news either, whatever its reason.
    _queue(api, task['id'], 'enqueued')
    _queue(api, task['id'], 'dequeued', 'CHECKS_FAILED', merged=True)
    G.refresh_queue_removals(service)
    assert seen == [] and _burst(api, task['id']) == [merged('tico#412', PR)]  # the merge's wake, not the removal's


def test_a_removal_for_a_pr_github_reads_as_merged_does_not_wake_the_owner(api, monkeypatch):
    """A removal for a reason that is not a merge, on a pull request that the maintenance read finds merged: the merge is
    news through its closed event, not through the removal. Nothing is sent, and the removal is settled with no second read."""
    service, seen, _ = _github_pr(api, monkeypatch, state='closed', merged=True)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship the queued change', 'body': 'x', 'links': [PR]})
    hook(api, 'pull_request', pr_event('opened', head={'sha': 'a' * 40}))
    _queue(api, task['id'], 'enqueued')
    _queue(api, task['id'], 'dequeued', 'CI_FAILURE')
    assert _burst(api, task['id']) == []
    G.refresh_queue_removals(service)
    assert seen and _burst(api, task['id']) == []
    with api.app.state.store.transaction() as c:
        queue = H._json(H.task_links(c, task['id'])[0]['detail'], {})['merge_queue']
    assert (queue['state'], queue['reason'], 'verify' in queue) == ('dequeued', 'CI_FAILURE', False)
    reads = len(seen)
    G.refresh_queue_removals(service)
    assert len(seen) == reads


def _done(api, task_id):
    with api.app.state.store.transaction() as c:
        H.task_done(c, "human:ana", task_id, "Done.")


def _merged(api):
    return hook(api, 'pull_request', pr_event('closed', merged=True, merge_commit_sha='c' * 40, merged_at=H.now()))


def _flush(api):
    """Send every PR burst now, as the scheduler does once each is due."""
    from backend import repositories as R

    with api.app.state.store.transaction() as c:
        for row in c.execute("SELECT key FROM registry_metadata WHERE key LIKE 'github-task-wake:%'").fetchall():
            R.save_metadata(c, row['key'], {**R.metadata(c, row['key']), 'due': H.shift(H.now(), seconds=-1)})
        return G.flush_wakes(c)


def test_a_merge_wakes_only_the_bot_whose_open_task_has_the_pull_request_and_only_once(api):
    """A merge wakes the bot's task once; a task a person owns and a done task with the same pull request stay quiet.
    A redelivered merge, a read refresh of it, and a stale event that reopens the PR before the same merge is read
    again never wake it a second time."""
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship checkout', 'body': 'x', 'links': [PR]})
    person = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship checkout by hand', 'body': 'x', 'links': [PR]})
    done = post(api, 'tasks', {'owner': 'cpo', 'title': 'Ship checkout earlier', 'body': 'x', 'links': [PR]})
    with api.app.state.store.transaction() as c:
        H.task_reassign(c, "human:ana", person['id'], "human:ana", "I will do it.")
    _done(api, done['id'])
    _merged(api)
    assert len(_burst(api, task['id'])) == 1 and 'merged' in _burst(api, task['id'])[0]
    assert _burst(api, person['id']) == [] and _burst(api, done['id']) == []
    assert _flush(api) == [task['id']]
    with api.app.state.store.transaction() as c:
        body = c.execute(
            'SELECT body FROM messages WHERE recipient_id=? ORDER BY rowid DESC LIMIT 1', (task['owner_id'],)
        ).fetchone()[0]
    assert 'Carry this task on' in body
    _merged(api)
    with api.app.state.store.transaction() as c:
        G.pull_request(
            c, pr_event('refresh', merged=True, merge_commit_sha='c' * 40, merged_at=H.now()), read_refresh=True
        )
    assert _burst(api, task['id']) == []
    assert _flush(api) == []
    # An older edit, delivered late, still says the PR is open: the link reopens, and the next merge reading is no news.
    hook(api, 'pull_request', pr_event('edited'))
    _merged(api)
    assert _burst(api, task['id']) == []
    assert _flush(api) == []


def test_a_published_release_tells_automations_once_and_names_no_task(api, monkeypatch):
    """`release.published` (event_catalog) fires once per release of the server's release repository: GitHub
    redelivering the webhook, a draft, a prerelease and another repository's release fire nothing."""
    from backend import automations
    from backend import event_catalog as CAT

    assert CAT.canonical("release.published") == "release.published"
    assert CAT.canonical("release_published") == "release.published"
    heard = []
    monkeypatch.setattr(
        automations,
        "on_event",
        lambda c, type_, subject, data, actor, access=None: heard.append((type_, subject, data())),
    )
    repo = "ticoteam/tico"
    api.app.state.store.settings.release_repo = repo

    def publish(tag, full_name=repo, draft=False):
        url = f"https://github.com/{full_name}/releases/tag/{tag}"
        rel = {"tag_name": tag, "draft": draft, "html_url": url}
        return hook(api, "release", {"action": "published", "repository": {"full_name": full_name}, "release": rel})

    publish("v1.4.0")
    publish("v1.4.0")  # GitHub redelivers
    publish("v1.5.0", draft=True)
    publish("v1.5.0-rc.1")
    publish("v9.0.0", full_name="ticoteam/site")
    releases = [h for h in heard if h[0] == "release.published"]
    url = f"https://github.com/{repo}/releases/tag/v1.4.0"
    assert releases == [("release.published", f"{repo}@v1.4.0", {"release": "v1.4.0", "repository": repo, "url": url})]


def test_comments_and_check_refresh_keep_a_task_edit_current(api):
    from backend.tests.helpers.api import post as bot_post
    from backend.tests.helpers.tasks_board import bot_token

    task = post(api, "tasks", {"owner": "cpo", "title": "Check the release draft", "body": "Review it.", "links": [PR]})
    tid = task["id"]
    path = f"tasks/{tid}"
    token = bot_token(api, "cpo")
    before = get(api, path)["task"]
    with api.app.state.store.read() as c:
        cursor = c.execute("SELECT max(seq) FROM changes").fetchone()[0]
    post(api, f"{path}/comments", {"text": "The release draft is ready to read."})
    hook(
        api,
        "check_run",
        {
            "repository": {"full_name": "ticoteam/tico"},
            "check_run": {"name": "Unit tests", "conclusion": "failure", "pull_requests": [{"number": 412}]},
        },
    )
    refreshed = get(api, path)["task"]
    assert refreshed["version"] == before["version"] and refreshed["pr_state"] == "failing"
    with api.app.state.store.read() as c:
        changes = c.execute("SELECT kind FROM changes WHERE seq>? AND topic='tasks' AND subject_id=?", (cursor, tid))
        assert {"update", "link"} <= {r[0] for r in changes}
    updated = bot_post(api, path, {"version": before["version"], "note": "Reviewing the draft."}, token=token)
    assert updated["note"] == "Reviewing the draft." and updated["version"] == before["version"] + 1
