"""A bot moved to another computer while its old one stays live: a turn queued on its task is held for the checkout on
the old computer, and starts on the new one once the old computer has saved and removed it, told to bring the checkout
back there first (task #7027, synthetic)."""

import json

from backend import worktrees as W
from backend.auth import Identity
from backend.models import WorktreeStatus
from backend.store import H
from backend.tests.helpers.api import assign, claim, post, ready, runner  # noqa: F401  (api is a fixture)
from backend.tests.helpers.task_lanes import RUNNER_CAPABILITIES
from backend import bot_settings as BS
from backend.enqueue import enqueue_stored

CAPABLE = {'schema_version': 1, 'worktrees': True, 'worktree_waits': True, 'worktree_recovery': True}


def beat(api, machine, reports=()):
    """`machine`'s worktree heartbeat: the actions it is asked, after its `reports`."""
    who = Identity('runner:' + machine['runner_id'], 'runner', runner_id=machine['runner_id'])
    with api.app.state.store.transaction() as c:
        return W.heartbeat(c, who, [WorktreeStatus(**r) for r in reports], True)


def test_a_turn_held_for_a_moved_bots_checkout_starts_on_its_new_computer_once_the_old_one_saved_it(api):
    store = api.app.state.store
    with store.transaction() as c:
        BS.write(c, 'ops', {**BS.read(c, 'ops'), 'session': 'task'})
    old = runner(api)
    assign(api, old, 'ops')
    ready(api, old, ['ops'], RUNNER_CAPABILITIES)
    with store.transaction() as c:
        made = H.task_create(c, 'human:ana', 'Build the report', 'Build it.', 'bot:ops', lint=False)
        task, owner = made['id'], made['owner_id']
    first = claim(api, old)
    assert first['task']['id'] == task
    with store.transaction() as c:
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,state,added_by,created_at,repo,branch,computer_id,path,detail) "
            "VALUES('tree',?,'worktree','worktree:tree','present',?,?,'Acme/product','tico/report',?,"
            "'tasks/report/product',?)",
            (
                task,
                owner,
                H.now(),
                old['runner_id'],
                json.dumps({'owner': owner, 'checkout_state': 'ready', 'ahead': 1, 'dirty_files': 1}),
            ),
        )
    post(api, f"attempts/{first['id']}/started", {'thread_id': 'first-thread'}, old['token'])
    post(api, f"attempts/{first['id']}/complete", {'outcome': 'completed', 'last_seq': 0}, old['token'])

    # The bot moves; its old computer stays registered and live. Tico queues the bot's next turn on the task.
    new = runner(api, label='Builder (cloud)')
    assign(api, new, 'ops', generation=first['generation'])
    ready(api, new, ['ops'], RUNNER_CAPABILITIES)
    with store.transaction() as c:
        # It reports the worktree features (runner-rs readiness.rs) beside its bot's readiness.
        bots = {H.resolve_bot(c, 'ops')['id']: {'ready': True}}
        c.execute(
            'UPDATE runner_states SET readiness=? WHERE runner_id=?',
            (json.dumps({**CAPABLE, 'bots': bots}), new['runner_id']),
        )
        # Tico's next turn on the task, as the stage engine queues it: a task_turn notice to the owner.
        notice = c.execute(
            'SELECT m.* FROM messages m JOIN jobs j ON j.message_id=m.id JOIN attempts a ON a.job_id=j.id WHERE a.id=?',
            (first['id'],),
        ).fetchone()
        c.execute(
            'INSERT INTO messages(id,sender_id,recipient_id,kind,body,conversation_id,refs,created_at) '
            "VALUES('next-turn',?,?,?,?,?,?,?)",
            (
                notice['sender_id'],
                notice['recipient_id'],
                notice['kind'],
                'Your turn.',
                notice['conversation_id'],
                notice['refs'],
                H.now(),
            ),
        )
        enqueue_stored(c, 'next-turn')
        assert c.execute("SELECT state FROM jobs WHERE message_id='next-turn'").fetchone()[0] == 'queued'
    assert claim(api, new) is None  # held: the checkout is on the old computer (worktree_home)
    with store.read() as c:
        assert W.worktree_homes(c, H.actor_id(owner), task) == {old['runner_id']}

    # The old computer is asked to save and remove it, and reports it removed.
    assert [a['action'] for a in beat(api, old) if a['link_id'] == 'tree'] == ['remove']
    beat(api, old, [{'link_id': 'tree', 'state': 'removed', 'branch': None}])

    # Saved and removed there: the held turn starts on the new computer by itself, and tells the bot to bring the
    # checkout back there first (the retired-computer recovery: the task branch, or the newer wip/ copy the old
    # computer pushed, runner-rs recover_retired).
    turn = claim(api, new)
    assert turn and turn['task']['id'] == task
    [note] = turn['task']['worktree_recovery']
    assert 'Acme/product, branch tico/report' in note and f'tico task worktree add Acme/product --task {task}' in note
    with store.read() as c:
        assert W.worktree_homes(c, H.actor_id(owner), task) == {new['runner_id']}
