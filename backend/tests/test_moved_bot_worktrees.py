"""A bot moved to another computer while its old one stays live: the old computer saves and hands over the checkouts
it left there, and the task's held turn starts on the new one (task #6829, synthetic)."""

import json
import uuid

import pytest

from backend import hubdb as H, worktrees as W
from backend.auth import Identity
from backend.models import WorktreeStatus
from backend.tests.helpers.github_app import api, auth, gh  # noqa: F401
from backend.tests.helpers.worktrees import end, give, prepared, post  # noqa: F401

READY = {'schema_version': 1, 'bots': {}, 'worktrees': True, 'worktree_waits': True, 'worktree_recovery': True}
OLD = Identity('runner:r1', 'runner', runner_id='r1')
NEW = Identity('runner:r2', 'runner', runner_id='r2')


def checkout_on_r1(api, tid):
    """The bot's checkout on r1: one commit not pushed, one file not committed."""
    link = post(api, f'tasks/{tid}/worktrees', {'repo': 'Acme/product'}, 'bot-test').json()
    detail = {
        'owner': 'bot:cmo',
        'checkout_state': 'ready',
        'setup_pending': False,
        'expected_head': 'a' * 40,
        'checkout_target': 'refs/heads/' + link['branch'],
        'expected_base': 'b' * 64,
        'last_commit': 'c' * 40,
        'pushed': 'a' * 40,
        'ahead': 1,
        'dirty_files': 1,
    }
    with api.app_state.store.transaction() as c:
        c.execute(
            "UPDATE task_links SET computer_id='r1',state='present',detail=? WHERE id=?",
            (json.dumps(detail), link['link_id']),
        )
        c.execute("UPDATE attempts SET state='completed' WHERE id='a1'")  # no turn of the bot runs on r1 now
    return link


def move_bot_to_r2(api, bot='cmo'):
    """A person moves the bot to a new computer, r2; r1 stays registered and keeps reporting."""
    with api.app_state.store.transaction() as c:
        if not c.execute("SELECT 1 FROM runners WHERE id='r2'").fetchone():
            row = dict(c.execute("SELECT * FROM runners WHERE id='r1'").fetchone())
            row.update(id='r2', token_hash='r2-token')
            c.execute(f"INSERT INTO runners({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
            c.execute("UPDATE runner_states SET readiness=? WHERE runner_id='r2'", (json.dumps(READY),))
        c.execute('UPDATE assignments SET runner_id=? WHERE bot=?', ('r2', bot))


def beat(c, reports=()):
    return W.heartbeat(c, OLD, [WorktreeStatus(**r) for r in reports], True)


def link_row(c, link_id):
    row = dict(c.execute('SELECT * FROM task_links WHERE id=?', (link_id,)).fetchone())
    return row, json.loads(row['detail'] or '{}')


def test_a_moved_bots_checkout_is_saved_on_its_live_old_computer_then_set_up_on_the_new_one(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        # Today: the turn waits for r1, where the bot no longer runs.
        assert W.worktree_homes(c, 'cmo', tid) == {'r1'}
        actions = beat(c)
        row, detail = link_row(c, link['link_id'])
    # r1 is asked to save and remove it: unpushed commits go to the open task's branch, not only to a wip/ copy.
    action = next(a for a in actions if a['link_id'] == link['link_id'])
    assert action['action'] == 'remove' and not action['task_closed'] and not action.get('release')
    assert detail['left_behind'] == 'r2' and detail['cleanup_requested']
    # r1 may push for a bot that no longer runs there, only to save this checkout.
    response = post(api, f'runners/me/worktrees/{link["link_id"]}/token', {}, 'runner-test')
    assert response.status_code == 200, response.text
    # Until r1 has saved it, the turn stays held there: nothing is set up on r2 from an unsaved checkout.
    with api.app_state.store.transaction() as c:
        assert W.worktree_homes(c, 'cmo', tid) == {'r1'}
        beat(c, [{'link_id': link['link_id'], 'state': 'removed', 'branch': None}])
        row, detail = link_row(c, link['link_id'])
        # Saved and removed on r1: the same recovery a replaced computer gets is queued on r2.
        assert row['computer_id'] == 'r2' and row['state'] == 'pending'
        assert detail['checkout_state'] == 'queued' and detail['recovery']['branch'] == link['branch']
        assert detail['retired_worktree']['computer_id'] == 'r1'
        assert not any(detail.get(k) for k in (*W.REMOVAL, 'left_behind', 'removed_by'))
        assert W.preparable(c, row, detail)
        # The held turn now belongs on r2, where the bot runs.
        assert W.worktree_homes(c, 'cmo', tid) == {'r2'}
        # r1 is asked nothing more about it.
        assert not [a for a in beat(c) if a['link_id'] == link['link_id']]
        # r2 is asked to set it up from what r1 saved (runner-rs recover_retired restores the branch and the newer
        # wip/ copy, tested there).
        asked = W.heartbeat(c, NEW, [], True)
        assert [a['action'] for a in asked if a['link_id'] == link['link_id']] == ['prepare']
    # r2 reports it set up.
    api.app_state.store.settings.test_identities['runner-r2'] = NEW
    ready = api.patch(
        f'/api/v2/tasks/{tid}/links/{link["link_id"]}',
        json={
            'state': 'present',
            'checkout_state': 'ready',
            'setup_pending': False,
            'expected_head': 'a' * 40,
            'checkout_target': 'refs/heads/' + link['branch'],
            'expected_base': 'b' * 64,
        },
        headers={**auth('runner-r2'), 'Idempotency-Key': uuid.uuid4().hex},
    )
    assert ready.status_code == 200, ready.text
    with api.app_state.store.transaction() as c:
        row, detail = link_row(c, link['link_id'])
        assert row['computer_id'] == 'r2' and row['state'] == 'present' and detail['checkout_state'] == 'ready'
        # The held turn starts on r2 with the checkout: its home is r2 and a claimed turn there carries it.
        assert W.worktree_homes(c, 'cmo', tid) == {'r2'}
        assert [t['repo'] for t in W.attached(c, tid, 'r2', 'cmo')] == ['Acme/product']


@pytest.mark.parametrize('why', ['done', 'given'])
def test_a_moved_bots_checkout_of_a_finished_or_handed_over_task_is_saved_and_not_set_up_again(prepared, why):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        if why == 'done':
            end(c, tid, 'done')
        else:
            give(c, tid, 'bot:cpo')
        actions = beat(c)
    action = next(a for a in actions if a['link_id'] == link['link_id'])
    assert action['action'] == 'remove'
    assert post(api, f'runners/me/worktrees/{link["link_id"]}/token', {}, 'runner-test').status_code == 200
    with api.app_state.store.transaction() as c:
        beat(c, [{'link_id': link['link_id'], 'state': 'removed', 'branch': None}])
        row, _ = link_row(c, link['link_id'])
        assert row['computer_id'] == 'r1' and row['state'] == 'removed'
        assert W.worktree_homes(c, 'cmo', tid) == set()


def test_a_checkout_the_old_computer_cannot_save_stays_there_with_its_error(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    failed = 'Worktree action failed; history kept. Check repository access, network, disk space and permissions'
    with api.app_state.store.transaction() as c:
        beat(c)
        beat(c, [{'link_id': link['link_id'], 'state': 'present', 'branch': link['branch'], 'error': failed}])
        row, detail = link_row(c, link['link_id'])
        # Nothing is removed or set up elsewhere unsaved: the turn stays held on r1 and the error is kept.
        assert row['computer_id'] == 'r1' and row['state'] == 'present'
        assert detail['error'] == failed and detail['left_behind'] == 'r2'
        assert W.worktree_homes(c, 'cmo', tid) == {'r1'}


def test_a_bot_on_this_computer_or_assigned_nowhere_keeps_its_checkouts(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    with api.app_state.store.transaction() as c:
        assert not [a for a in beat(c) if a['link_id'] == link['link_id']]  # still runs on r1
        c.execute("DELETE FROM assignments WHERE bot='cmo'")  # paused, not moved: nowhere to carry it to
        assert not [a for a in beat(c) if a['link_id'] == link['link_id']]
        _, detail = link_row(c, link['link_id'])
        assert 'left_behind' not in detail
    assert post(api, f'runners/me/worktrees/{link["link_id"]}/token', {}, 'runner-test').status_code == 403


@pytest.mark.parametrize('task', ['open', 'done'])
@pytest.mark.parametrize('marked', [False, True], ids=['before-the-move', 'marked-by-an-earlier-release'])
def test_a_left_behind_checkout_gets_fresh_tries_after_cleanup_gave_up_before_the_move(prepared, task, marked):
    """Earlier refusals (here a finished task's 'kept: ignored files', or the old token refusal) had used up the
    checkout's cleanup tries before the move. Once it is left behind, its save-and-remove is a new job: it is asked
    again, and r1 gets the token for it (task #7027; on the Shared cloud machine these sat given up since 28 Nov)."""
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    with api.app_state.store.transaction() as c:
        row, detail = link_row(c, link['link_id'])
        detail.update(
            cleanup_requested=True,
            release_reason='task finished',
            error='Worktree action failed; history kept. No worktree action on this computer',
            cleanup_attempts=W.CLEANUP_TRIES,
            cleanup_retry_at='2026-11-28T16:09:57.813796Z',
            cleanup_gave_up=True,
        )
        if marked:  # the first release marked it left behind, then gave up at once on the old count
            detail['left_behind'] = 'r2'
        c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps(detail), link['link_id']))
        if task == 'done':
            end(c, tid, 'done')
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        actions = beat(c)
        _, detail = link_row(c, link['link_id'])
    assert [a['action'] for a in actions if a['link_id'] == link['link_id']] == ['remove']
    assert detail['left_behind'] == 'r2' and not detail.get('cleanup_gave_up')
    assert detail['cleanup_attempts'] == 1  # this try counts; the ones before the move do not
    response = post(api, f'runners/me/worktrees/{link["link_id"]}/token', {}, 'runner-test')
    assert response.status_code == 200, response.text
    # The fresh count is kept: a refusal now backs off and gives up as any other cleanup does.
    with api.app_state.store.transaction() as c:
        assert not [a for a in beat(c) if a['link_id'] == link['link_id']]  # waiting for its retry time
        _, detail = link_row(c, link['link_id'])
        assert detail['cleanup_attempts'] == 1


def test_a_left_behind_checkout_given_up_on_an_older_runner_gets_fresh_tries_once_it_is_updated(prepared):
    """The server is updated before the old computer: its older runner still refuses (here 'kept: ignored files')
    until the new tries run out. The runner update that removes such a tree must be asked again (task #7027)."""
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        beat(c)
        row, detail = link_row(c, link['link_id'])
        detail.update(
            error='Worktree action failed; history kept. kept: ignored files',
            cleanup_attempts=W.CLEANUP_TRIES,
            cleanup_retry_at='2026-12-08T22:00:00Z',
        )
        c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps(detail), link['link_id']))
        assert [a['action'] for a in beat(c) if a['link_id'] == link['link_id']] == ['remove']
        _, detail = link_row(c, link['link_id'])
        assert detail['cleanup_attempts'] == W.CLEANUP_TRIES and detail['cleanup_retry_at'] > H.now()
        assert not [a for a in beat(c) if a['link_id'] == link['link_id']]
        c.execute("UPDATE runner_states SET version='2' WHERE runner_id='r1'")
        actions = beat(c)
        _, detail = link_row(c, link['link_id'])
    assert [a['action'] for a in actions if a['link_id'] == link['link_id']] == ['remove']
    assert not detail.get('cleanup_gave_up') and detail['cleanup_attempts'] == 1


def test_health_names_the_task_whose_left_behind_checkout_cannot_be_saved(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    failed = 'Worktree action failed; history kept. Check repository access, network, disk space and permissions'
    from backend import maintenance_health

    with api.app_state.store.transaction() as c:
        beat(c)
        beat(c, [{'link_id': link['link_id'], 'state': 'present', 'branch': link['branch'], 'error': failed}])
        number = H.task(c, tid)['number']
        [finding] = [
            f for f in maintenance_health.findings(c, api.app_state.store.settings) if f['check_id'] == 'worktree_error'
        ]
    assert f'task #{number}: {failed}' in finding['detail']
    assert f'could not save task #{number} to GitHub' in finding['fix']


def test_a_removal_already_in_flight_when_the_bot_moves_still_hands_off_the_checkout(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    with api.app_state.store.transaction() as c:
        _, detail = link_row(c, link['link_id'])
        detail.update(cleanup_requested=True, release_requested=True)
        c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps(detail), link['link_id']))
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        beat(c, [{'link_id': link['link_id'], 'state': 'removed'}])
        row, detail = link_row(c, link['link_id'])
        assert row['state'] == 'pending' and row['computer_id'] == 'r2'
        assert detail['recovery']['branch'] == link['branch']


def reports_removed(api, tid, link):
    """r1 says at the task link endpoint that it saved and removed its copy, as it does before its next heartbeat."""
    return api.patch(
        f'/api/v2/tasks/{tid}/links/{link["link_id"]}',
        json={'state': 'removed', 'cleanup': True, 'setup_pending': False},
        headers={**auth('runner-test'), 'Idempotency-Key': uuid.uuid4().hex},
    )


def test_a_removal_reported_at_the_task_link_first_hands_the_checkout_on_once(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        assert [a['action'] for a in beat(c) if a['link_id'] == link['link_id']] == ['remove']
    assert reports_removed(api, tid, link).status_code == 200
    with api.app_state.store.transaction() as c:
        row, detail = link_row(c, link['link_id'])
        assert (row['computer_id'], row['state'], detail['checkout_state']) == ('r2', 'pending', 'queued')
        assert detail['recovery']['branch'] == link['branch']
        assert detail['retired_worktree']['computer_id'] == 'r1'
        # The heartbeat that follows says the same, and changes nothing.
        beat(c, [{'link_id': link['link_id'], 'state': 'removed', 'branch': None}])
        assert link_row(c, link['link_id']) == (row, detail)
    # So does the same report again from r1, which no longer has a say in it.
    assert reports_removed(api, tid, link).status_code == 403
    with api.app_state.store.transaction() as c:
        assert link_row(c, link['link_id']) == (row, detail)
        asked = W.heartbeat(c, NEW, [], True)
        assert [a['action'] for a in asked if a['link_id'] == link['link_id']] == ['prepare']
        released = c.execute("SELECT count(*) FROM events WHERE action='worktree.released'").fetchone()[0]
        assert released == 1


@pytest.mark.parametrize('why', ['done', 'given', 'paused', 'deleted'])
def test_a_removal_reported_at_the_task_link_sets_up_nothing_nobody_works_in(prepared, why):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        beat(c)
        if why == 'done':
            end(c, tid, 'done')
        elif why == 'given':
            give(c, tid, 'bot:cpo')
        elif why == 'paused':
            c.execute("DELETE FROM assignments WHERE bot='cmo'")
        else:
            _, detail = link_row(c, link['link_id'])
            detail['delete_requested'] = True
            c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps(detail), link['link_id']))
    assert reports_removed(api, tid, link).status_code == 200
    with api.app_state.store.transaction() as c:
        row, _ = link_row(c, link['link_id'])
        assert (row['computer_id'], row['state']) == ('r1', 'removed')


@pytest.mark.parametrize('by', ['task link', 'heartbeat'])
def test_a_bot_back_before_its_checkout_was_handed_on_gets_it_back(prepared, by):
    """r1 was past its last look at the server when the bot came back: the copy it removed is made again there."""
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        beat(c)
        c.execute("UPDATE assignments SET runner_id='r1' WHERE bot='cmo'")
        if by == 'heartbeat':
            beat(c, [{'link_id': link['link_id'], 'state': 'removed', 'branch': None}])
    if by == 'task link':
        assert reports_removed(api, tid, link).status_code == 200
    with api.app_state.store.transaction() as c:
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id='r1'", (json.dumps(READY),))
        row, detail = link_row(c, link['link_id'])
        assert (row['computer_id'], row['state'], detail['checkout_state']) == ('r1', 'pending', 'queued')
        assert detail['recovery']['branch'] == link['branch']
        assert [a['action'] for a in beat(c) if a['link_id'] == link['link_id']] == ['prepare']


def test_a_bot_that_moves_on_before_its_checkout_is_set_up_has_it_follow(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    move_bot_to_r2(api)
    with api.app_state.store.transaction() as c:
        beat(c)
        beat(c, [{'link_id': link['link_id'], 'state': 'removed', 'branch': None}])
        _, before = link_row(c, link['link_id'])
        c.execute("UPDATE assignments SET runner_id='r1' WHERE bot='cmo'")
        W.heartbeat(c, NEW, [], True)  # r2 has nothing of it on disk yet
        row, detail = link_row(c, link['link_id'])
        assert (row['computer_id'], row['state'], detail['checkout_state']) == ('r1', 'pending', 'queued')
        # What r1 published still has to be in whatever is set up.
        assert detail['recovery']['published_heads'] == before['recovery']['published_heads'] != []


@pytest.mark.parametrize('task', ['open', 'done'])
def test_an_archived_bots_checkout_gets_fresh_tries_is_saved_and_removed_and_set_up_nowhere(prepared, task):
    """An archived bot has no assignment, so its checkout is not left behind for a computer it moved to; yet nobody
    works in it again. Before, its finished task's removal kept refusing ('kept: ignored files') until it gave up, and
    the checkout and its one unsaved line stayed on the Shared cloud machine for good. It is handled like a left-behind
    checkout of a finished task: fresh tries once, r1 saves it, keeps its ignored files aside and removes it, and it is
    set up on no computer (task #7448)."""
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    with api.app_state.store.transaction() as c:
        row, detail = link_row(c, link['link_id'])
        detail.update(
            cleanup_requested=True,
            release_reason='task finished',
            error='Worktree action failed; history kept. kept: ignored files',
            cleanup_attempts=W.CLEANUP_TRIES,
            cleanup_retry_at='2026-12-09T02:20:00Z',
            cleanup_gave_up=True,
        )
        c.execute('UPDATE task_links SET detail=? WHERE id=?', (json.dumps(detail), link['link_id']))
        if task == 'done':
            end(c, tid, 'done')
        c.execute("UPDATE bots SET state='archived' WHERE slug='cmo'")
        c.execute("DELETE FROM assignments WHERE bot='cmo'")
        actions = beat(c)
        _, detail = link_row(c, link['link_id'])
    action = [a for a in actions if a['link_id'] == link['link_id']]
    assert [a['action'] for a in action] == ['remove'] and action[0]['task_closed']
    assert detail['left_behind'] == W.ARCHIVED  # the runner's moved-away path: saved, ignored files kept aside
    assert not detail.get('cleanup_gave_up') and detail['cleanup_attempts'] == 1
    response = post(api, f'runners/me/worktrees/{link["link_id"]}/token', {}, 'runner-test')
    assert response.status_code == 200, response.text
    with api.app_state.store.transaction() as c:
        beat(c, [{'link_id': link['link_id'], 'state': 'removed', 'branch': None}])
        row, _ = link_row(c, link['link_id'])
        assert row['computer_id'] == 'r1' and row['state'] == 'removed'
        assert W.worktree_homes(c, 'cmo', tid) == set()
        assert not W.carry_over(c, link['link_id'], 'r1')
        assert (
            c.execute(
                "SELECT count(*) FROM task_links WHERE task_id=? AND kind='worktree' AND state<>'removed'", (tid,)
            ).fetchone()[0]
            == 0
        )


def test_health_says_an_archived_bots_checkout_could_not_be_saved(prepared):
    api, tid, _ = prepared
    link = checkout_on_r1(api, tid)
    failed = 'Worktree action failed; history kept. Check repository access, network, disk space and permissions'
    from backend import maintenance_health

    with api.app_state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE slug='cmo'")
        c.execute("DELETE FROM assignments WHERE bot='cmo'")
        beat(c)
        beat(c, [{'link_id': link['link_id'], 'state': 'present', 'branch': link['branch'], 'error': failed}])
        number = H.task(c, tid)['number']
        [finding] = [
            f for f in maintenance_health.findings(c, api.app_state.store.settings) if f['check_id'] == 'worktree_error'
        ]
    assert f'was archived and this computer could not save task #{number} to GitHub' in finding['fix']
