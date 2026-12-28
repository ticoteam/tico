"""Quarantine stops preserve their cause. A run is judged as a computer's reported restart is: its work waits in the queue
until the bot is active, with a note to check what it already did, unless a consumed approval, a fallback's unknown
work or a named outside action holds it for review, never run again by itself when the quarantine lifts."""

from contextlib import closing, contextmanager
import sqlite3

import pytest

from backend import run_diagnostics, task_quarantine
from backend.store import H
from backend.tests.helpers.api import claim, expire, get, post, ready, setup_attempt  # noqa: F401 (api: the fixture)
from backend.tests.helpers.execution_review import aged, job_state, sweep
from backend.tests.helpers.held_runs import agent_ops

LOST = "Computer lost or heartbeat stopped"
HELD = "held for review instead of running again"
REVIEW = H.HELD_REVIEW_TITLE.format(bot='ops')


@pytest.fixture
def quarantine_clock(monkeypatch):
    # Keep the cooldown on one UTC day while the API client's event loop uses real time.
    monkeypatch.setattr(H, "now", lambda: "2026-10-26T12:00:00.000000Z")


def working(api, *, start=True, safe=False):
    """ops mid-turn: started, and it has used a shell (the kind of run the sweep holds when it is cut off), or, `safe`,
    only read on a host that reports each call (the kind it runs again by itself)."""
    agent_ops(api)
    machine, message, attempt = setup_attempt(api)
    if start:
        post(api, f"attempts/{attempt['id']}/started", {'thread_id': 'quarantined'}, machine['token'])
        post(
            api,
            f"attempts/{attempt['id']}/events",
            {
                'events': [
                    {'seq': 1, 'kind': 'status', 'payload': {'state': 'active', 'tool_events': True}},
                    {'seq': 2, 'kind': 'tool', 'payload': {'name': 'Read' if safe else 'shell'}},
                    {
                        'seq': 3,
                        'kind': 'message',
                        'payload': {'text': 'Reading the files.' if safe else 'Opening the pull request.'},
                    },
                ]
            },
            machine['token'],
        )
    return machine, message, attempt


def review(api):
    """Agent Ops's open review of ops's held runs: its body, and the comments naming runs held after it was filed."""
    with api.app.state.store.read() as c:
        task = c.execute("SELECT id,body FROM tasks WHERE title=? AND status='open'", (REVIEW,)).fetchone()
        if not task:
            return None
        said = [r[0] for r in c.execute("SELECT body FROM messages WHERE json_extract(refs,'$.task')=?", (task['id'],))]
        return "\n".join([task['body'] or '', *said])


def told(api, conversation_id):
    """Tico's newest notice to ops in the room: the bot reads it with the room in its next run; no person's chat shows
    it."""
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT kind, body FROM messages WHERE conversation_id=? AND sender_id=? AND recipient_id='bot:ops' "
            "ORDER BY rowid DESC LIMIT 1",
            (conversation_id, H.TICO_ACTOR),
        ).fetchone()
    return dict(row)


def lift(api):
    with api.app.state.store.transaction() as c:
        H.status_set(c, 'human:ana', 'ops', state='active', reason='Resume after reviewing the stop.')


def quarantine(api, reason="10 refusals today", context=None):
    with api.app.state.store.transaction() as c:
        H.quarantine(c, 'ops', reason, context=context)


def end_reason(api, attempt):
    with api.app.state.store.read() as c:
        return run_diagnostics.metadata(c, attempt['id'])['end_reason']


def test_a_quarantine_stops_a_turn_that_used_a_shell_and_requeues_it_with_a_note_when_it_lifts(api, quarantine_clock):
    """A shell is no outside action by itself, so the run goes back in the queue as a restart's does, not held. Its
    resume note says a quarantine stopped it and to check what it already did before repeating anything."""
    machine, message, attempt = working(api)
    quarantine(api)
    line = "Quarantined: 10 refusals today, resumes about 13:00 UTC"
    # The renewal is answered, not refused: a Stop carrying the quarantine's reason.
    renewed = post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    assert renewed['stop'] is True and renewed['stop_reason'] == line
    # The turn's own calls keep working until it hands in, so nothing reads as a lost lease.
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {'events': [{'seq': 4, 'kind': 'message', 'payload': {'text': 'Stopping here.'}}]},
        machine['token'],
    )
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 4}, machine['token'])
    assert end_reason(api, attempt) == line and LOST not in end_reason(api, attempt)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (attempt['id'],)).fetchone()[0] == 'interrupted'
        assert H.bot(c, 'ops')['state'] == 'quarantined'
    # Queued, not uncertain and not canceled, and nothing held for review.
    assert job_state(api, attempt['job_id']) == 'queued'
    notice = told(api, message['conversation_id'])
    assert notice['kind'] == 'notice' and notice['body'].startswith(line)
    assert 'goes back in the queue and runs again when the quarantine lifts' in notice['body']
    assert get(api, 'bots/ops/execution-review')['jobs'] == [] and sweep(api) == [] and review(api) is None
    # Not while quarantined: the claim only hands work to an active bot.
    ready(api, machine, ['ops'])
    assert claim(api, machine) is None
    lift(api)
    ready(api, machine, ['ops'])
    resumed = claim(api, machine)
    assert resumed['job_id'] == attempt['job_id']
    body = resumed['message']['body']
    assert 'interrupted at' in body and 'by a quarantine' in body and 'Check what already happened first' in body


def test_a_quarantine_stopped_turn_with_a_named_merge_is_held_for_review(api, quarantine_clock):
    """A merge may already have happened, so lifting the quarantine must not run it a second time: its job is held, and
    Agent Ops's review names the merge."""
    machine, message, attempt = working(api)
    quarantine(api)
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            'events': [
                {
                    'seq': 4,
                    'kind': 'tool',
                    'payload': {'name': 'Bash', 'status': 'started', 'summary': 'gh pr merge 42 --squash'},
                }
            ]
        },
        machine['token'],
    )
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 4}, machine['token'])
    assert job_state(api, attempt['job_id']) == 'uncertain'
    notice = told(api, message['conversation_id'])
    assert HELD in notice['body'] and 'runs again when the quarantine lifts' not in notice['body']
    aged(api, attempt['id'])
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    assert attempt['job_id'] in review(api) and 'used merge pull request' in review(api)
    lift(api)
    ready(api, machine, ['ops'])
    assert claim(api, machine) is None


def test_a_quarantine_stopped_shell_run_held_before_this_rule_is_resumed_by_the_sweep(api, quarantine_clock):
    """A run a quarantine held before requeues judged it this way is resumed by the sweep, once it is old enough, with
    the same note, so it does not wait for Agent Ops."""
    machine, message, attempt = working(api)
    quarantine(api)
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 3}, machine['token'])
    with api.app.state.store.transaction() as c:
        # The job as it stood before this rule: held uncertain, with no decision.
        c.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (attempt['job_id'],))
        c.execute("DELETE FROM job_recovery WHERE job_id=?", (attempt['job_id'],))
    aged(api, attempt['id'])
    assert [d['state'] for d in sweep(api)] == ['queued']
    lift(api)
    ready(api, machine, ['ops'])
    body = claim(api, machine)['message']['body']
    assert 'by a quarantine' in body and 'Check what already happened first' in body


def test_a_quarantine_stopped_turn_that_only_read_runs_again_when_it_lifts(api, quarantine_clock):
    machine, message, attempt = working(api, safe=True)
    quarantine(api)
    line = "Quarantined: 10 refusals today, resumes about 13:00 UTC"
    assert post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])['stop_reason'] == line
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 3}, machine['token'])
    assert end_reason(api, attempt) == line
    # Back in the queue, never uncertain, and nothing held for review.
    assert job_state(api, attempt['job_id']) == 'queued'
    assert get(api, 'bots/ops/execution-review')['jobs'] == []
    notice = told(api, message['conversation_id'])
    assert notice['kind'] == 'notice' and notice['body'].startswith(line)
    assert 'goes back in the queue and runs again when the quarantine lifts' in notice['body']
    assert sweep(api) == [] and review(api) is None
    # Not while quarantined: the claim only hands work to an active bot.
    ready(api, machine, ['ops'])
    assert claim(api, machine) is None
    lift(api)
    ready(api, machine, ['ops'])
    assert claim(api, machine)['job_id'] == attempt['job_id']


def test_a_quarantine_stopped_turn_on_a_host_that_does_not_report_its_calls_requeues(api):
    """Its silence proves nothing and names no outside action, so, as on a restart, it runs again when the quarantine
    lifts (`requeues`)."""
    machine, message, attempt = working(api, start=False)
    post(api, f"attempts/{attempt['id']}/started", {'thread_id': 'quarantined'}, machine['token'])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {'events': [{'seq': 1, 'kind': 'message', 'payload': {'text': 'Looking.'}}]},
        machine['token'],
    )
    quarantine(api)
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 1}, machine['token'])
    assert job_state(api, attempt['job_id']) == 'queued'
    assert get(api, 'bots/ops/execution-review')['jobs'] == []


def test_a_quarantine_stopped_turn_that_used_up_an_approval_is_held(api):
    machine, message, attempt = working(api, safe=True)
    with api.app.state.store.transaction() as c:
        # An OK a person gave that the bot used during the run (backend/task_asks.py `use`): the send went out.
        c.execute(
            "INSERT INTO ok_grants(requirement_id,subject,asked_by_id,content_hash,created_at,ok_by_id,ok_at,used_by_id,"
            "used_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                'quarantine-send',
                'email_send:quarantine',
                'bot:ops',
                'h',
                H.now(),
                'human:ana',
                H.now(),
                'bot:ops',
                H.now(),
            ),
        )
    quarantine(api)
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 3}, machine['token'])
    assert job_state(api, attempt['job_id']) == 'uncertain'


def test_an_automatic_safety_quarantine_names_its_expiry_without_refused_words(api, quarantine_clock):
    machine, message, attempt = working(api, safe=True)
    quarantine(
        api,
        "escape: the task note reaches outside the hub: ghp_synthetic",
        context={"what": "task note", "found": "a GitHub token", "preview": "ghp_[masked]", "task": None},
    )
    renewed = post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    assert renewed['stop_reason'] == "Quarantined: the safety check stopped a task note, resumes about 13:00 UTC"
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 3}, machine['token'])
    assert end_reason(api, attempt) == renewed['stop_reason'] and 'ghp_' not in end_reason(api, attempt)
    assert job_state(api, attempt['job_id']) == 'queued'


def test_an_answer_finished_after_opening_a_pull_request_is_kept_on_the_run_and_held_for_review(api):
    """A finished answer from a quarantine-stopped run is never posted (a quarantined bot posts nothing). The run that
    merged a pull request (a named outside action) is held, not run again: the review shows the kept answer, so Agent Ops
    can see the work was done and dismiss it rather than merge a second time."""
    machine, message, attempt = working(api)
    quarantine(api)
    assert post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])['stop'] is True
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            'events': [
                {
                    'seq': 4,
                    'kind': 'tool',
                    'payload': {'name': 'Bash', 'status': 'started', 'summary': 'gh pr merge 42 --squash'},
                }
            ]
        },
        machine['token'],
    )
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {'outcome': 'completed', 'last_seq': 4, 'text': 'Merged the pull request.'},
        machine['token'],
    )
    with api.app.state.store.read() as c:
        row = c.execute("SELECT state,final_text FROM attempts WHERE id=?", (attempt['id'],)).fetchone()
    assert tuple(row) == ('interrupted', 'Merged the pull request.')
    assert job_state(api, attempt['job_id']) == 'uncertain'
    assert end_reason(api, attempt).startswith('Quarantined: ')
    assert not [
        m for m in get(api, f"conversations/{message['conversation_id']}/messages") if m['sender_id'] == 'bot:ops'
    ]
    aged(api, attempt['id'])
    assert sweep(api) == [] and attempt['job_id'] in review(api)
    lift(api)
    ready(api, machine, ['ops'])
    assert claim(api, machine) is None


def test_an_answer_finished_by_a_read_only_turn_is_kept_on_the_run_and_its_job_runs_again(api):
    machine, message, attempt = working(api, safe=True)
    quarantine(api)
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {'outcome': 'completed', 'last_seq': 3, 'text': 'Here is the summary.'},
        machine['token'],
    )
    with api.app.state.store.read() as c:
        row = c.execute("SELECT state,final_text FROM attempts WHERE id=?", (attempt['id'],)).fetchone()
    assert tuple(row) == ('interrupted', 'Here is the summary.')
    assert job_state(api, attempt['job_id']) == 'queued'
    assert not [
        m for m in get(api, f"conversations/{message['conversation_id']}/messages") if m['sender_id'] == 'bot:ops'
    ]


@contextmanager
def writer_busy(api):
    """Another writer holds the database's write lock, which a read never waits for."""
    with closing(sqlite3.connect(api.app.state.store.settings.db_path, isolation_level=None)) as c:
        c.execute('BEGIN IMMEDIATE')
        try:
            yield
        finally:
            c.execute('ROLLBACK')


@pytest.mark.parametrize('held', ['bot', 'chat'])
def test_a_read_never_records_the_stop_and_the_next_renewal_does(api, held):
    machine, message, attempt = working(api)
    run = f"attempts/{attempt['id']}"
    if held == 'bot':
        quarantine(api)
    else:
        with api.app.state.store.transaction() as c:
            scope = "conversation:" + message['conversation_id']
            task_quarantine.hold(c, 'ops', scope, '10 refusals today', {'rule': 'test'})

    def stops():
        with api.app.state.store.read() as c:
            return c.execute(
                "SELECT count(*) FROM events WHERE action='attempt.stop' AND target=?", (attempt['id'],)
            ).fetchone()[0]

    with writer_busy(api):
        assert get(api, f"{run}/goal", machine['token']) == {'goal': None}
        assert get(api, f"{run}/skills", machine['token']) == {'skills': []}
        assert post(api, f"{run}/inputs", {}, machine['token'])['messages'] == []
    assert stops() == 0
    # Its lease is still fresh, which a read answers for a turn nothing stops.
    renewed = post(api, f"{run}/renew", {}, machine['token'])
    assert renewed['stop'] is True and renewed['stop_reason'].startswith('Quarantined: 10 refusals today')
    assert stops() == 1


def test_a_lapsed_turns_goal_is_read_without_bringing_the_lease_back(api):
    machine, message, attempt = working(api)
    expire(api, attempt['id'])
    claim(api, machine)
    with writer_busy(api):
        assert get(api, f"attempts/{attempt['id']}/goal", machine['token']) == {'goal': None}
    assert job_state(api, attempt['job_id']) == 'uncertain'
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    assert job_state(api, attempt['job_id']) == 'running'


def test_a_turn_still_waiting_to_start_is_stopped_the_same_way(api):
    machine, message, attempt = working(api, start=False)
    quarantine(api)
    assert post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])['stop'] is True
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 0}, machine['token'])
    assert job_state(api, attempt['job_id']) == 'queued'
    assert end_reason(api, attempt).startswith('Quarantined: 10 refusals today, resumes about ')


def test_a_stopped_read_only_turn_whose_computer_never_reported_back_goes_back_in_the_queue_not_to_review(api):
    machine, message, attempt = working(api, safe=True)
    quarantine(api)
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])  # it heard, then the computer went away
    expire(api, attempt['id'])
    assert claim(api, machine) is None  # the sweep lets the lease go
    assert job_state(api, attempt['job_id']) == 'queued'
    assert end_reason(api, attempt).startswith('Quarantined: 10 refusals today') and LOST not in end_reason(
        api, attempt
    )
    aged(api, attempt['id'])
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'queued'
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM tasks WHERE title=?", (H.HELD_REVIEW_TITLE.format(bot='ops'),)).fetchone()
    notice = told(api, message['conversation_id'])
    assert notice['body'].startswith('Quarantined: 10 refusals today')


def test_a_stopped_turn_that_used_a_shell_and_never_reported_back_is_held_for_review_not_dismissed(api):
    """The sweep dismisses a run a person stopped; a quarantine's Stop is not theirs, so its run is held instead."""
    machine, message, attempt = working(api)
    quarantine(api)
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            'events': [
                {
                    'seq': 4,
                    'kind': 'tool',
                    'payload': {'name': 'Bash', 'status': 'started', 'summary': 'gh pr merge 42 --squash'},
                }
            ]
        },
        machine['token'],
    )
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    expire(api, attempt['id'])
    assert claim(api, machine) is None
    assert job_state(api, attempt['job_id']) == 'uncertain'
    assert end_reason(api, attempt).startswith('Quarantined: 10 refusals today') and LOST not in end_reason(
        api, attempt
    )
    assert HELD in told(api, message['conversation_id'])['body']
    aged(api, attempt['id'])
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    assert attempt['job_id'] in review(api)
    # Its late answer is filed on the run; the job stays held rather than canceled by the Stop.
    lift(api)
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {'outcome': 'completed', 'last_seq': 4, 'text': 'Merged the pull request.'},
        machine['token'],
    )
    assert job_state(api, attempt['job_id']) == 'uncertain'


def test_a_real_lease_loss_with_no_quarantine_still_reads_as_a_lost_computer(api):
    """Guard: only a quarantine's Stop changes the account. A lease the server really let go, on an active bot, is
    refused as before, ends as a lost computer and is held for review."""
    machine, message, attempt = working(api)
    expire(api, attempt['id'])
    post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'], expected=409)
    assert claim(api, machine) is None
    assert LOST in end_reason(api, attempt)
    assert job_state(api, attempt['job_id']) == 'uncertain'


def test_a_quarantine_after_the_lease_already_lapsed_is_still_a_lost_computer(api):
    machine, message, attempt = working(api)
    expire(api, attempt['id'])
    quarantine(api)
    refused = post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'], expected=409)
    assert refused['error']['code'] == 'stale_lease'
    with api.app.state.store.read() as c:
        assert c.execute("SELECT stop_requested_at FROM attempts WHERE id=?", (attempt['id'],)).fetchone()[0] is None


def test_a_person_stop_is_unchanged(api):
    machine, message, attempt = working(api)
    post(api, 'bots/ops/stop', {'run_id': attempt['id']})
    renewed = post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    assert renewed['stop'] is True and 'stop_reason' not in renewed
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 3}, machine['token'])
    assert job_state(api, attempt['job_id']) == 'canceled'
    assert end_reason(api, attempt).startswith('Canceled by ')


def test_all_running_turns_stop_each_judged_on_its_own_with_folded_inputs_following_their_turn(api):
    from backend.tests.helpers.task_lanes import new_task, task_bot

    machine = task_bot(api, lanes=True)
    task = new_task(api, 'Check the files')
    first = claim(api, machine)
    post(api, f"attempts/{first['id']}/started", {'thread_id': 'files'}, machine['token'])
    post(
        api,
        f"attempts/{first['id']}/events",
        {
            'events': [
                {'seq': 1, 'kind': 'status', 'payload': {'state': 'active', 'tool_events': True}},
                {
                    'seq': 2,
                    'kind': 'tool',
                    'payload': {'name': 'Bash', 'status': 'started', 'summary': 'gh pr merge 42 --squash'},
                },
            ]
        },
        machine['token'],
    )
    folded = post(api, f"tasks/{task['id']}/comments", {'text': 'Include the archive.', 'to': 'bot:ops'})['comment']
    inputs = post(api, f"attempts/{first['id']}/inputs", {}, machine['token'])['messages']
    assert [m['id'] for m in inputs] == [folded['id']]
    post(api, f"attempts/{first['id']}/inputs/{folded['id']}/ack", {}, machine['token'])
    attempts = [first]
    for title in ['Check the export', 'Check the archive']:
        post(api, 'tasks', {'owner': 'ops', 'title': title, 'body': 'Check the saved files.'})
        attempt = claim(api, machine)
        assert attempt is not None
        post(api, f"attempts/{attempt['id']}/started", {'thread_id': title}, machine['token'])
        post(
            api,
            f"attempts/{attempt['id']}/events",
            {'events': [{'seq': 1, 'kind': 'status', 'payload': {'state': 'active', 'tool_events': True}}]},
            machine['token'],
        )
        attempts.append(attempt)
    quarantine(api)
    for attempt in attempts:
        response = post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
        assert response['stop'] and response['stop_reason'].startswith('Quarantined: ')
        post(
            api,
            f"attempts/{attempt['id']}/complete",
            {'outcome': 'interrupted', 'last_seq': 2 if attempt == first else 1},
            machine['token'],
        )
        assert job_state(api, attempt['job_id']) == ('uncertain' if attempt == first else 'queued')
    with api.app.state.store.read() as c:
        # The comment folded into the turn that used a shell is held with it: that turn may already have acted on it.
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (folded['id'],)).fetchone()[0] == 'uncertain'
        assert not c.execute("SELECT 1 FROM attempts WHERE state IN ('running','leased','expired')").fetchone()
        assert [
            r[0]
            for r in c.execute(
                "SELECT j.id FROM jobs j JOIN attempts a ON a.id=j.attempt_id WHERE j.state='uncertain' AND a.id<>?",
                (first['id'],),
            )
        ] == []


def test_a_restart_that_interrupts_stops_the_computers_turns_and_requeues_them_and_a_plain_one_stops_none(api):
    machine, message, attempt = working(api)
    runner = machine['runner_id']
    assert post(api, f'computers/{runner}/restart', {})['interrupted'] == 0
    assert not post(api, f"attempts/{attempt['id']}/renew", {}, machine['token']).get('stop')

    done = post(api, f'computers/{runner}/restart', {'interrupt': True})
    assert done['requested'] is True and done['interrupted'] == 1
    renewed = post(api, f"attempts/{attempt['id']}/renew", {}, machine['token'])
    assert renewed['stop'] is True and renewed['stop_reason'] == 'The computer was restarted'
    post(api, f"attempts/{attempt['id']}/complete", {'outcome': 'interrupted', 'last_seq': 3}, machine['token'])
    assert job_state(api, attempt['job_id']) == 'queued'
    assert 'goes back in the queue and starts again' in told(api, message['conversation_id'])['body']
    ready(api, machine, ['ops'])
    resumed = claim(api, machine)
    assert resumed['job_id'] == attempt['job_id'] and 'a restart' in resumed['message']['body']
