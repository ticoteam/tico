"""A held run always has someone on it, shows on Health after two hours, and its task's queued work joins its resumed
turn (Dev 543: on Oct 23 the stall check closed Agent Ops's review of two held DevOps runs and nobody looked for 2.5 days,
while Review 1 verdicts queued behind held runs on their tasks). A held run is not held for good: after HELD_REVIEW_HOURS
unreviewed it resumes once, and a resumed try held again ends quietly."""

import json

import pytest

from backend.store import H
from backend import bot_settings as BS
from backend import task_privacy as privacy
from backend.auth import Identity
from backend import execution
from backend.tests.helpers.api import (  # noqa: F401 (api: the fixture)
    assign,
    claim,
    expire,
    get,
    headers,
    post,
    ready,
    runner,
    setup_attempt,
)
from backend.tests.helpers.execution_review import (
    aged,
    interrupted,
    job_state,
    restarted_mid_turn,
    rival,
    stop_partway,
    sweep,
)
from backend.tests.helpers.held_runs import agent_ops, held, task_held

TITLE = "Review ops's stopped runs held for a check"


def reviews(api):
    with api.app.state.store.read() as c:
        return [
            {**dict(r), "body": H.task_words(c, r["id"])}  # what Tico gave Agent Ops: its instructions
            for r in c.execute("SELECT id,status,created_at FROM tasks WHERE title=? ORDER BY rowid", (TITLE,))
        ]


def backdate(api, task_id, minutes):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET created_at=? WHERE id=?", (H.shift(H.now(), minutes=-minutes), task_id))


@pytest.mark.parametrize('how', ['closed', 'done'])
def test_a_held_run_whose_review_task_was_closed_reopens_it_on_the_next_sweep(api, how):
    """Acceptance 8. The hold used to be raised once per run: a closed review left the run with nobody on it."""
    machine, message, attempt = held(api)
    [first] = reviews(api)
    assert first['status'] == 'open' and 'merge pull request' in first['body']
    assert sweep(api) == [] and len(reviews(api)) == 1  # one open review per bot, not one per sweep
    backdate(api, first['id'], 60)
    with api.app.state.store.transaction() as c:
        if how == 'closed':
            H.task_close(c, H.TICO_ACTOR, first['id'], 'Closed by the stall check: Agent Ops cannot diagnose itself.')
        else:
            H.task_done(c, H.bot_actor(H.FLEET_MAINTAINER), first['id'], 'Looked.', H.task(c, first['id'])['version'])
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    [second] = reviews(api)
    assert second['id'] == first['id'] and second['status'] == 'open'
    assert 'merge pull request' in second['body']
    assert message['body'] not in second['body']  # the request's words stay in their own chat
    # Decided: nothing is held, so a closed review stays closed.
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'dismiss',
            'note': 'The report was already sent; nothing to repeat.',
            'acknowledge_uncertain_effects': True,
        },
    )
    with api.app.state.store.transaction() as c:
        if H.task(c, second['id'])['status'] == 'open':  # the dismissal may already have finished it
            H.task_close(c, H.TICO_ACTOR, second['id'], 'Settled.')
    backdate(api, second['id'], 60)
    [ended] = [r['status'] for r in reviews(api)]
    sweep(api)
    assert ended in ('closed', 'done') and [r['status'] for r in reviews(api)] == [ended]


def test_a_review_closed_soon_after_it_was_filed_reopens_on_the_next_sweep(api):
    machine, message, attempt = held(api)
    [first] = reviews(api)
    with api.app.state.store.transaction() as c:
        H.task_done(c, H.bot_actor(H.FLEET_MAINTAINER), first['id'], 'Looked.', H.task(c, first['id'])['version'])
    sweep(api)
    assert [(r['id'], r['status']) for r in reviews(api)] == [(first['id'], 'open')]


def held_again(api, machine):
    """A second run of ops, on a task, stops partway after a shell call and is held."""
    post(api, 'tasks', {'owner': 'ops', 'title': 'Ship the export', 'message': 'Build it and open the PR.'})
    ready(api, machine, ['ops'])
    attempt = claim(api, machine)
    stop_partway(api, machine, attempt, 'held-again')
    aged(api, attempt['id'])
    sweep(api)
    assert job_state(api, attempt['job_id']) == 'uncertain'
    return attempt


def naming(api, review_id, job_id):
    """The review's comments that name `job_id`."""
    with api.app.state.store.read() as c:
        return [m for m in H.task_comments(c, review_id) if job_id in str(m.get('body') or '')]


def test_a_run_held_while_a_review_is_open_is_named_on_that_review_once(api):
    """Later held runs remain visible on the existing review without repeated comments."""
    machine, message, first = held(api)
    [review] = reviews(api)
    assert first['job_id'] in review['body']
    second = held_again(api, machine)
    assert len(reviews(api)) == 1  # still the one open review
    [comment] = naming(api, review['id'], second['job_id'])
    assert comment['sender_id'] == H.TICO_ACTOR and 'used Bash' in comment['body']
    assert first['job_id'] not in comment['body']  # the first run is already in the review's instructions
    sweep(api)
    sweep(api)
    assert len(naming(api, review['id'], second['job_id'])) == 1  # named once, not on every sweep
    assert naming(api, review['id'], first['job_id']) == []


def test_a_review_closed_while_its_runs_are_held_is_opened_again_naming_each_of_them(api):
    machine, message, first = held(api)
    second = held_again(api, machine)
    [review] = reviews(api)
    with api.app.state.store.transaction() as c:
        H.task_close(c, H.TICO_ACTOR, review['id'], 'Closed by the stall check: Agent Ops cannot diagnose itself.')
    backdate(api, review['id'], 60)
    sweep(api)
    [again] = [r for r in reviews(api) if r['status'] == 'open']
    assert again['id'] == review['id']
    named = again['body'] + ' '.join(
        m['body'] for m in naming(api, again['id'], first['job_id']) + naming(api, again['id'], second['job_id'])
    )
    assert first['job_id'] in named and second['job_id'] in named


def test_a_bot_renamed_while_its_review_is_open_gets_no_second_review(api):
    """The title carries the slug, so a lookup by title missed after a rename and Agent Ops got a second task for the bot."""
    machine, message, first = held(api)
    [review] = reviews(api)
    with api.app.state.store.transaction() as c:
        H.rename_bot(c, 'ops', 'ops-renamed')
    with api.app.state.store.transaction() as c:
        job = c.execute("SELECT * FROM jobs WHERE id=?", (first['job_id'],)).fetchone()
        another = {**dict(job), 'id': 'job-after-the-rename'}
        msg = H.message(c, message['id'])
        api.app.state.execution._hand_to_maintainer(c, another, msg, None, ['Bash'])
    assert [r['id'] for r in reviews(api)] == [review['id']]
    assert naming(api, review['id'], 'job-after-the-rename')


def test_the_lookup_for_a_bots_open_review_leaves_finished_tasks_unread(api):
    """Every sweep asks inside its write for each held run, and Agent Ops keeps every task Tico ever filed to it."""
    agent_ops(api)
    owner = H.bot_actor(H.FLEET_MAINTAINER)

    def filed(c, bot, done=True):
        body = "Read its runs.\n\n" + H.BOT_REVIEW_ID.format(id=bot)
        title = H.HELD_REVIEW_TITLE.format(bot=bot)
        made = H.task_create(c, H.TICO_ACTOR, title, body, owner, deduplicate=False, lint=False)["id"]
        if done:
            H.task_close(c, H.TICO_ACTOR, made, "Settled.")
        return made

    with api.app.state.store.transaction() as c:
        assert H.last_bot_review(c, "ops", owner, H.HELD_REVIEW_TITLE, "ops") is None
        finished = [filed(c, "ops") for _ in range(2)]
        for n, tid in enumerate(finished):
            c.execute("UPDATE tasks SET created_at=? WHERE id=?", (H.shift(H.now(), minutes=n - 90), tid))
        for _ in range(51):  # a whole page of newer ones about another bot
            filed(c, "other")
        assert H.bot_review_tasks(c, "ops", owner, H.HELD_REVIEW_TITLE, "ops") == []
        last = H.last_bot_review(c, "ops", owner, H.HELD_REVIEW_TITLE, "ops")
        assert (last["id"], last["status"]) == (finished[1], "closed"), "the newest finished one, to reopen"
        still_open = filed(c, "ops", done=False)
        assert [t["id"] for t in H.bot_review_tasks(c, "ops", owner, H.HELD_REVIEW_TITLE, "ops")] == [still_open]
        assert H.last_bot_review(c, "ops", owner, H.HELD_REVIEW_TITLE, "ops")["id"] == still_open


def test_the_next_bot_to_take_a_renamed_bots_slug_gets_a_review_of_its_own(api):
    """The two bots' reviews share a title, and the id in their instructions tells them apart."""
    machine, message, first = held(api)
    execution, maintainer = api.app.state.execution, H.bot_actor(H.FLEET_MAINTAINER)
    with api.app.state.store.transaction() as c:
        job, msg = (
            dict(c.execute("SELECT * FROM jobs WHERE id=?", (first['job_id'],)).fetchone()),
            H.message(c, message['id']),
        )
        c.execute("INSERT INTO bots(id, slug, display_name, state) VALUES('b-old', 'acme-ops', 'Old', 'active')")
        execution._hand_to_maintainer(c, {**job, 'id': 'job-old', 'bot_id': 'b-old'}, msg, None, ['Bash'])
        H.rename_bot(c, 'b-old', 'acme-support')
        c.execute("INSERT INTO bots(id, slug, display_name, state) VALUES('b-new', 'acme-ops', 'New', 'active')")
        execution._hand_to_maintainer(c, {**job, 'id': 'job-new', 'bot_id': 'b-new'}, msg, None, ['Bash'])
        rows = [
            {**dict(r), "body": H.task_words(c, r["id"])}
            for r in c.execute(
                "SELECT id,title FROM tasks WHERE owner_id=? AND title LIKE '%acme-ops%' ORDER BY rowid",
                (maintainer,),
            )
        ]
    assert len(rows) == 2 and 'job-old' in rows[0]['body'] and 'job-new' in rows[1]['body']


def test_a_held_private_run_has_an_open_operator_review_when_agent_ops_cannot_read_it(api):
    """Criterion 12. Access failure names the boundary and goes to the authorized operator, not a guessed retry."""
    machine, attempt, task_id, other_id = task_held(api, private=True)
    with api.app.state.store.read() as c:
        agent_ops_identity = privacy.actor(Identity('bot:' + H.FLEET_MAINTAINER, 'bot'))
        message = H.message(c, attempt['message']['id'])
        assert not privacy.message_readable(c, agent_ops_identity, message)
        operator = c.execute("SELECT owner_id FROM bot_config WHERE bot='ops'").fetchone()[0]
        display_name = H.bot(c, 'ops')['display_name']
        title = H.HELD_OPERATOR_REVIEW_TITLE.format(display_name=display_name)
    with api.app.state.store.transaction() as c:
        existing = H.task_create(
            c,
            H.TICO_ACTOR,
            title,
            'Please review the unresolved stopped runs.',
            'human:' + operator,
            private=True,
            lint=False,
        )
    aged(api, attempt['id'])
    assert sweep(api) == []
    with api.app.state.store.read() as c:
        reviews = [
            {**dict(r), "body": H.task_words(c, r["id"])}
            for r in c.execute("SELECT id,status FROM tasks WHERE title=? AND owner_id=?", (title, 'human:' + operator))
        ]
        agent_ops_reviews = c.execute(
            "SELECT count(*) FROM tasks WHERE title=? AND status IN ('open','doing','waiting','review','ready')",
            (TITLE,),
        ).fetchone()[0]
    assert len(reviews) == 1 and reviews[0]['id'] == existing['id'] and reviews[0]['status'] == 'open'
    assert "only the bot's owner or operator" in reviews[0]['body']
    assert 'Agent Ops has made no recovery decision' in reviews[0]['body']
    assert agent_ops_reviews == 0
    assert 'Bot: ops.' in reviews[0]['body']


def stopped_two_hours(api, attempt_id, minutes=121):
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE attempts SET finished_at=? WHERE id=?', (H.shift(H.now(), minutes=-minutes), attempt_id))


def uncertain_issue(api, token='ana-test'):
    return next(i for i in get(api, 'operations', token=token)['issues'] if i['kind'] == 'uncertain_work')


def test_a_held_run_left_two_hours_without_a_decision_is_on_health_not_in_the_status_dot(api):
    """Acceptance 9."""
    machine, message, attempt = held(api)
    stopped_two_hours(api, attempt['id'], minutes=119)
    early = uncertain_issue(api)
    assert 'saved 1 stopped run for later' in early['title'] and early['needs_person'] is False
    assert not [ch for ch in get(api, 'health')['checks'] if ch['id'] == 'stopped_runs']
    stopped_two_hours(api, attempt['id'])
    issue = uncertain_issue(api)  # Ana operates ops: Health shows it, Agent Ops reviews it
    assert issue['title'] == 'ops has 1 stopped run waiting 2 h'
    assert issue['needs_person'] is False and issue['action'] == 'review' and issue['severity'] == 'error'
    assert issue['detail'].startswith('Nobody has decided it yet.')
    [check] = [ch for ch in get(api, 'health')['checks'] if ch['id'] == 'stopped_runs']
    assert [item['text'] for item in check['items']] == ['ops: 1 stopped run waiting 2 h']
    assert check['items'][0]['bot'] == 'ops' and check['status'] == 'warn'
    # Ben reads ops but does not operate it: Health and Settings name it for him too, and nothing is asked of him.
    ben = uncertain_issue(api, 'ben-test')
    assert ben['title'] == 'ops has 1 stopped run waiting 2 h' and ben['needs_person'] is False
    assert [ch for ch in get(api, 'health', token='ben-test')['checks'] if ch['id'] == 'stopped_runs']
    # A saved decision is a review: it is no longer "nobody decided".
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'dismiss',
            'note': 'The report was already sent; nothing to repeat.',
            'acknowledge_uncertain_effects': True,
        },
    )
    assert not [i for i in get(api, 'operations')['issues'] if i['kind'] == 'uncertain_work']
    assert not [ch for ch in get(api, 'health')['checks'] if ch['id'] == 'stopped_runs']


def test_a_saved_choice_waiting_for_a_live_lane_is_not_counted_as_unreviewed(api):
    """A deferred resume/dismiss is already reviewed even while its job remains uncertain (Dev 545 boundary)."""
    machine, message, attempt = interrupted(api)
    rival(api, machine, attempt)
    result = post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'resume',
            'note': 'Reviewed; continue after the other run ends.',
            'acknowledge_uncertain_effects': True,
        },
    )
    assert result == {'job_id': attempt['job_id'], 'state': 'uncertain', 'deferred': True}
    assert job_state(api, attempt['job_id']) == 'uncertain'
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE attempts SET finished_at=? WHERE id=?', (H.shift(H.now(), minutes=-121), attempt['id']))
    issue = uncertain_issue(api)
    assert 'waiting 2 h' not in issue['title'] and issue['needs_person'] is False
    assert 'saved 1 stopped run for later' in issue['title']
    assert not [ch for ch in get(api, 'health')['checks'] if ch['id'] == 'stopped_runs']


def test_a_saved_task_choice_with_queued_work_waits_for_the_live_lane_without_asking_again(api):
    """A saved choice is reviewed even when same-task work remains fenced behind its busy lane (Review 1)."""
    from backend.tests.helpers.execution_review import rival

    machine, attempt, task_id, _ = task_held(api)
    rival(api, machine, attempt)
    result = post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'resume',
            'note': 'Reviewed; continue after the other run ends.',
            'acknowledge_uncertain_effects': True,
        },
    )
    assert result == {'job_id': attempt['job_id'], 'state': 'uncertain', 'deferred': True}
    assert len([job for job in queued_on(api, task_id) if job['id'] != attempt['job_id']]) == 1
    issue = uncertain_issue(api)
    assert issue['needs_person'] is False
    assert 'saved 1 stopped run for later' in issue['title']
    assert 'Choose Try again or Don\'t retry' not in issue['detail']
    assert not issue.get('held_back')


def test_a_queued_reset_deferral_does_not_create_a_held_review(api):
    """A known-empty retry deferred to the primary reset is queued work, not an unresolved held attempt (Dev 545)."""
    machine, message, attempt = restarted_mid_turn(api, [('Bash', None)])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (attempt['job_id'],))
    assert sweep(api) == []
    assert job_state(api, attempt['job_id']) == 'queued'
    assert reviews(api) == []
    assert not [ch for ch in get(api, 'health')['checks'] if ch['id'] == 'stopped_runs']


def task_held_many(api, count):
    machine, attempt, task_id, other_id = task_held(api)
    with api.app.state.store.transaction() as c:
        task = H.task(c, task_id)
        conversation = H.conversation(c, task['conversation_id'])
        for i in range(1, count):
            message = H._write_message(
                c, H.TICO_ACTOR, 'bot:ops', f'Subtask result {i}', conversation, 'say', {'task': task_id}, None, None
            )
            c.execute(
                "INSERT OR IGNORE INTO jobs(id,message_id,bot_id,state,created_at) VALUES(?,?,?,'queued',?)",
                (message['id'], message['id'], 'ops', message['created_at']),
            )
    return machine, attempt, task_id, other_id


def queued_on(api, task_id):
    from backend.execution import queued_task_sql

    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT j.id,j.state,j.attempt_id,m.body FROM jobs j JOIN messages m ON m.id=j.message_id "
                f"JOIN conversations cv ON cv.id=m.conversation_id WHERE j.bot_id='ops' AND {queued_task_sql()}=? "
                "ORDER BY m.rowid",
                (task_id,),
            )
        ]


@pytest.mark.parametrize('folds', [True])
@pytest.mark.parametrize('count', [1, 21])
def test_queued_work_behind_a_held_run_joins_its_resumed_turn(api, monkeypatch, folds, count):
    """Acceptance 10. `folds=False` is the removal control; all same-task jobs join, not just the first 20."""
    from backend import execution

    if not folds:
        monkeypatch.setattr(
            execution.Execution,
            'fold_behind',
            staticmethod(lambda c, row, aid, msg, task_id, followed, lanes, roots, lane: msg),
        )
    machine, attempt, task_id, other_id = task_held_many(api, count)
    assert len([j for j in queued_on(api, task_id) if j['id'] != attempt['job_id']]) == count
    ready(api, machine, ['ops'])
    resumed = post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'resume',
            'note': 'Nothing was pushed yet; carry on from the build.',
            'acknowledge_uncertain_effects': True,
        },
    )
    assert resumed['state'] == 'queued'
    turn = claim(api, machine)
    assert turn['job_id'] == attempt['job_id']
    body = turn['message']['body']
    behind = [j for j in queued_on(api, task_id) if j['id'] != attempt['job_id']]
    assert len(behind) == count
    if not folds:
        assert 'VERDICT: changes PR #12' not in body and {j['state'] for j in behind} == {'queued'}
        return
    assert 'Queued on this task while this run was held' in body
    assert 'VERDICT: changes PR #12 head ' + 'a' * 40 in body
    assert all(f'Subtask result {i}' in body for i in range(1, count))
    assert {(j['state'], j['attempt_id']) for j in behind} == {('input', turn['id'])}
    # The other task's comment keeps its own turn.
    others = queued_on(api, other_id)
    assert others and {j['state'] for j in others} == {'queued'}
    post(api, f"attempts/{turn['id']}/started", {'thread_id': 'held'}, machine['token'])
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {'outcome': 'completed', 'last_seq': 0, 'text': 'Took the verdict; fixing the export.'},
        machine['token'],
    )
    assert {j['state'] for j in queued_on(api, task_id)} == {'completed'}
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM events WHERE action='job.fold_behind' AND target=?", (turn['id'],)
            ).fetchone()[0]
            == 1
        )


def test_a_resumed_turn_takes_an_input_its_held_run_read_after_the_history_sweep_indexed_that_run(api):
    """Moving the input marks what read the held run as changed twice in one write (the move's event, then the input's
    own row). With the sweep's index of that run in place, a claim that fails here fails every time, and no bot on
    the computer starts a turn."""
    from backend import read_deps

    machine, attempt, task_id, _ = task_held(api)
    with api.app.state.store.transaction() as c:
        verdict = c.execute(
            "SELECT m.id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id='ops' "
            "AND j.state='queued' AND m.body LIKE 'VERDICT:%'"
        ).fetchone()[0]
        c.execute("INSERT INTO attempt_inputs VALUES(?,?,?)", (attempt['id'], verdict, H.now()))
    with api.app.state.store.read() as conn:
        read_deps.sweep(conn)
    ready(api, machine, ['ops'])
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'resume',
            'note': 'Nothing was pushed yet; carry on from the build.',
            'acknowledge_uncertain_effects': True,
        },
    )
    turn = claim(api, machine)
    assert 'VERDICT: changes PR #12' in turn['message']['body']
    with api.app.state.store.read() as c:
        assert (
            c.execute("SELECT attempt_id FROM attempt_inputs WHERE message_id=?", (verdict,)).fetchone()[0]
            == turn['id']
        )


def test_a_folded_input_another_run_already_read_keeps_that_runs_task(api):
    """A message the held run read before it stopped moves to the resumed turn; the held run must still close when
    the task later turns private, as it does when inputs() moves a deferred input."""
    machine, attempt, task_id, _ = task_held(api)
    with api.app.state.store.transaction() as c:
        verdict = c.execute(
            "SELECT m.id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id='ops' "
            "AND j.state='queued' AND m.body LIKE 'VERDICT:%'"
        ).fetchone()[0]
        c.execute("INSERT INTO attempt_inputs VALUES(?,?,?)", (attempt['id'], verdict, H.now()))
    ready(api, machine, ['ops'])
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'resume',
            'note': 'Nothing was pushed yet; carry on from the build.',
            'acknowledge_uncertain_effects': True,
        },
    )
    turn = claim(api, machine)
    assert turn['id'] != attempt['id'] and 'VERDICT: changes PR #12' in turn['message']['body']
    with api.app.state.store.transaction() as c:
        assert (
            c.execute("SELECT attempt_id FROM attempt_inputs WHERE message_id=?", (verdict,)).fetchone()[0]
            == turn['id']
        )
        moved = c.execute(
            "SELECT count(*) FROM events WHERE action=? AND target=?", (privacy.INPUT_MOVED, attempt['id'])
        ).fetchone()[0]
        assert moved == 1
        assert task_id in privacy.attempt_tasks(c, attempt['id'])


def test_two_requests_folded_into_one_stopped_run_are_one_run_on_needs_you_and_health(api):
    """Two requests that rode on one interrupted run are two jobs but one run: one line with its title once, and one
    count wherever runs are counted (Needs you, the two-hour check on Health)."""
    from backend.tests.helpers.execution_review import busy_folded_run, stopped_issue

    jobs = busy_folded_run(api)
    [attempt_id] = {job['run_id'] for job in jobs}
    issue = stopped_issue(api)
    assert issue['title'].endswith('has 1 stopped run holding up work')
    [run] = issue['runs']
    assert run['title'] == 'Ship the receipts fix' and len(run['jobs']) == 2
    stopped_two_hours(api, attempt_id)
    [check] = [ch for ch in get(api, 'health')['checks'] if ch['id'] == 'stopped_runs']
    assert [item['text'] for item in check['items']] == ['ops: 1 stopped run waiting 2 h']
    late = stopped_issue(api)  # the queued follow-up still waits on it
    assert late['title'] == 'ops has 1 stopped run holding up work'
    assert late['runs'][0]['title'] == 'Ship the receipts fix'


def restart_mid_merge(api, machine, attempt):
    """ops's run merged a pull request from a shell, then the computer restarted: held, a named outside action."""
    post(api, f"attempts/{attempt['id']}/started", {'thread_id': 'merging'}, machine['token'])
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {
            'events': [
                {'seq': 1, 'kind': 'status', 'payload': {'state': 'active', 'tool_events': True}},
                {
                    'seq': 2,
                    'kind': 'tool',
                    'payload': {
                        'tool': 'Bash',
                        'status': 'started',
                        'item_id': 'b1',
                        'summary': 'gh pr merge 42 --squash',
                    },
                },
                {'seq': 3, 'kind': 'tool', 'payload': {'tool': 'Bash', 'status': 'completed', 'item_id': 'b1'}},
            ]
        },
        machine['token'],
    )
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {'outcome': 'interrupted', 'last_seq': 3, 'text': 'Runner restarted during execution'},
        machine['token'],
    )
    assert job_state(api, attempt['job_id']) == 'uncertain'


def held_on_task(api, title='Ship the export'):
    """The same held run, on a task of ops rather than in a chat."""
    agent_ops(api)
    machine = runner(api, 'ana')
    assign(api, machine, 'ops')
    ready(api, machine, ['ops'])
    post(api, 'tasks', {'owner': 'ops', 'title': title, 'body': 'Build it and open the PR.'})
    attempt = claim(api, machine)
    restart_mid_merge(api, machine, attempt)
    with api.app.state.store.read() as c:
        task_id = c.execute("SELECT id FROM tasks WHERE title=?", (title,)).fetchone()[0]
    return machine, attempt, task_id


def decision_of(api, job_id):
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT detail FROM events WHERE action='job.auto_reconcile' AND target=? ORDER BY rowid", (job_id,)
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def test_a_held_bash_run_resumes_after_four_hours_with_the_check_first_note(api):
    """Part 2. Unreviewed for HELD_REVIEW_HOURS, the held run resumes on its own, the way an update cut does, and its
    Agent Ops review closes because nothing is held any more."""
    machine, message, attempt = held(api)
    [review] = reviews(api)
    assert review['status'] == 'open'
    stopped_two_hours(api, attempt['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['queued']
    [decision] = decision_of(api, attempt['job_id'])
    assert decision['cause'] == 'held' and decision['decision'] == 'resume'
    assert reviews(api)[0]['status'] == 'done'
    ready(api, machine, ['ops'])
    body = claim(api, machine)['message']['body']
    assert 'Check what already happened first' in body and 'merge pull request' in body


def test_a_held_run_under_four_hours_stays_held(api):
    machine, message, attempt = held(api)
    stopped_two_hours(api, attempt['id'], minutes=239)
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    assert reviews(api)[0]['status'] == 'open' and decision_of(api, attempt['job_id']) == []


def test_a_held_run_on_a_finished_task_is_dismissed(api):
    """A task done, closed or declined dismisses its held run at once, as before; it does not wait for the four hours."""
    machine, attempt, task_id = held_on_task(api)
    aged(api, attempt['id'])
    with api.app.state.store.transaction() as c:
        H.task_done(c, H.TICO_ACTOR, task_id, 'Finished by hand.')
    assert [d['state'] for d in sweep(api)] == ['canceled']
    [decision] = decision_of(api, attempt['job_id'])
    assert decision['decision'] == 'dismiss' and 'already done' in decision['note']


def test_a_resumed_try_held_again_ends_quietly_with_a_note_on_its_task(api):
    """Resuming is offered once. The resumed try ends uncertain too: it waits out the four hours like any held run,
    then ends quietly, with a note on the task and no Agent Ops task about the stopped runs."""
    machine, attempt, task_id = held_on_task(api)
    stopped_two_hours(api, attempt['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['queued']
    ready(api, machine, ['ops'])
    again = claim(api, machine)
    assert again['job_id'] == attempt['job_id'] and 'merge pull request' in again['message']['body']
    restart_mid_merge(api, machine, again)
    stopped_two_hours(api, again['id'], minutes=60)
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'  # held, not yet a third try
    stopped_two_hours(api, again['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['canceled']
    assert [d['decision'] for d in decision_of(api, attempt['job_id'])] == ['resume', 'dismiss']
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM messages WHERE body LIKE 'Ended quietly:%'").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM tasks WHERE title LIKE 'Find why %'").fetchone()[0] == 0


def test_the_resumed_try_held_again_waits_the_same_four_hours_before_it_ends(api):
    """Invariant 5 (E-1 route-level settlement), the second hold's wait. The first eligible unreviewed hold resumed
    after four hours; its resumed try is cut off again and reported through the completion route. That second hold
    waits exactly HELD_REVIEW_HOURS too: still held a minute short of it, ended quietly (dismissed, never a third
    try) a minute past it, with the first hold's own boundary pinned by test_a_held_run_under_four_hours_stays_held."""
    assert execution.HELD_REVIEW_HOURS == 4
    machine, attempt, _ = held_on_task(api)
    stopped_two_hours(api, attempt['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['queued']
    ready(api, machine, ['ops'])
    again = claim(api, machine)
    assert again['job_id'] == attempt['job_id'] and again['id'] != attempt['id']
    restart_mid_merge(api, machine, again)
    stopped_two_hours(api, again['id'], minutes=239)
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    assert [d['decision'] for d in decision_of(api, attempt['job_id'])] == ['resume']
    stopped_two_hours(api, again['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['canceled']
    assert [(d['cause'], d['decision']) for d in decision_of(api, attempt['job_id'])] == [
        ('held', 'resume'),
        ('held', 'dismiss'),
    ]
    ready(api, machine, ['ops'])
    assert claim(api, machine) is None


def test_agent_ops_lists_and_reconciles_a_held_run_on_a_private_task_without_its_words(api):
    """Part 1. Agent Ops, as itself, lists another bot's held run and clears it, though the task is private to Ana. The run
    arrives without its words: no task, request, output or tool calls, as reconcile_job has always allowed."""
    agent_ops(api)
    machine = runner(api, 'ana')
    assign(api, machine, 'ops')
    ready(api, machine, ['ops'])
    post(api, 'tasks', {'owner': 'ops', 'title': 'CEO permission findings', 'body': 'Private work.', 'private': True})
    attempt = claim(api, machine)
    stop_partway(api, machine, attempt, 'private')
    aged(api, attempt['id'])
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    with api.app.state.store.transaction() as c:
        BS.write(c, 'botops', {'name': 'botops', 'runtime': 'fake', 'status': 'active'})
        c.execute("INSERT OR IGNORE INTO bot_config(bot,owner_id) VALUES('botops','ana')")
    agent_ops_machine = runner(api, 'ana', label='Agent Ops Mac')
    assign(api, agent_ops_machine, 'botops')
    ready(api, agent_ops_machine, ['botops'])
    post(api, 'chat/botops', {'text': 'Review the held runs.'}, token='ana-test')
    agent_ops_turn = claim(api, agent_ops_machine, 'botops')
    [review] = get(api, 'bots/ops/execution-review', token=agent_ops_turn['token'])['jobs']
    assert review['id'] == attempt['job_id'] and review['readable'] is False
    assert review['task'] is None and review['request'] == '' and review['output'] == [] and review['tools'] == []
    assert review['acted'] == ['Bash']
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'dismiss',
            'note': 'The shell step already ran; do not repeat it.',
            'acknowledge_uncertain_effects': True,
        },
        token=agent_ops_turn['token'],
    )
    assert job_state(api, attempt['job_id']) == 'canceled'


def test_a_resumed_try_that_loses_its_lease_again_ends_quietly_after_four_hours(api):
    """Codex P1. A resumed try whose computer keeps the lease lost waits for it only HELD_REVIEW_HOURS; after that it ends
    quietly like any other held run, instead of waiting on its computer forever."""
    machine, message, attempt = held(api)
    stopped_two_hours(api, attempt['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['queued']
    ready(api, machine, ['ops'])
    again = claim(api, machine)
    assert again['job_id'] == attempt['job_id']
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": {'ops': True}, "capabilities": ['capacity_continue_v1']},
        token=machine['token'],
    )
    post(api, f"attempts/{again['id']}/started", {'thread_id': 'resumed-read'}, machine['token'])
    post(
        api,
        f"attempts/{again['id']}/events",
        {
            'events': [
                {'seq': 1, 'kind': 'status', 'payload': {'state': 'active', 'tool_events': True}},
                {
                    'seq': 2,
                    'kind': 'tool',
                    'payload': {'tool': 'Read', 'status': 'started', 'item_id': 'r1', 'summary': 'notes.md'},
                },
                {'seq': 3, 'kind': 'tool', 'payload': {'tool': 'Read', 'status': 'completed', 'item_id': 'r1'}},
            ]
        },
        machine['token'],
    )
    expire(api, again['id'])
    assert claim(api, machine) is None
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'  # waiting for its computer, under 4h
    stopped_two_hours(api, again['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['canceled']
    assert [d['decision'] for d in decision_of(api, attempt['job_id'])] == ['resume', 'dismiss']


def test_an_ordinary_lease_expiry_resumes_with_the_outside_action_it_held_on_named(api):
    """Codex P2. A run whose lease simply lapsed (no restart, no lease-loss continuation) that ran `gh pr merge` is held,
    and its resume after four hours names that merge to check first, not 'nothing was recorded'."""
    agent_ops(api)
    machine, message, attempt = restarted_mid_turn(api, [('Read', None), ('Bash', None)], reported=False)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE attempt_events SET payload=json_set(payload,'$.summary','gh pr merge 42 --squash') "
            "WHERE attempt_id=? AND kind='tool' AND json_extract(payload,'$.tool')='Bash' "
            "AND json_extract(payload,'$.status')='started'",
            (attempt['id'],),
        )
    aged(api, attempt['id'])
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    stopped_two_hours(api, attempt['id'], minutes=241)
    assert [d['state'] for d in sweep(api)] == ['queued']
    ready(api, machine, ['ops'])
    body = claim(api, machine)['message']['body']
    assert 'merge pull request' in body and 'No consumed approval or named irreversible outside action' not in body


def test_a_held_run_whose_source_message_was_deleted_is_listed_without_words_and_the_others_stay(api):
    """Codex P2. A deleted source message must not fail the whole review list: its run is listed without its words, and
    the other held runs are still there."""
    machine, message, gone = held(api)
    post(api, 'chat/ops', {'text': 'A second request.'})
    ready(api, machine, ['ops'])
    kept = claim(api, machine)
    restart_mid_merge(api, machine, kept)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), message['id']))
    jobs = {job['id']: job for job in get(api, 'bots/ops/execution-review')['jobs']}
    assert jobs[gone['job_id']]['readable'] is False and jobs[gone['job_id']]['request'] == ''
    assert jobs[kept['job_id']]['readable'] is True


def harness_dies(api, machine, attempt, thread):
    """The run's harness process is killed mid-turn after a shell call, as Drill C1 killed Builder's codex: the runner
    reports it interrupted with the process's exit (runner-rs execute.rs), not a restart and not a Stop."""
    post(api, f"attempts/{attempt['id']}/started", {'thread_id': thread}, machine['token'])
    events = [
        {'seq': 1, 'kind': 'status', 'payload': {'state': 'active', 'tool_events': True}},
        {'seq': 2, 'kind': 'tool', 'payload': {'tool': 'Bash', 'status': 'started', 'item_id': 'b1'}},
        {'seq': 3, 'kind': 'error', 'payload': {'error': 'codex exited', 'exit_code': 0, 'process_exit': True}},
    ]
    post(api, f"attempts/{attempt['id']}/events", {'events': events}, machine['token'])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {'outcome': 'interrupted', 'last_seq': 3, 'text': 'Execution interrupted'},
        machine['token'],
    )
    assert job_state(api, attempt['job_id']) == 'uncertain'


def test_a_run_whose_harness_was_killed_resumes_once_and_a_second_cut_off_holds_for_a_person(api):
    """Drill C1: killing Builder's codex mid-Build left the run 'interrupted / Process exited (exit code 0)', held and
    silent. Not the bot's choice: it runs again at once, told to check what is already done; a second in a row holds."""
    agent_ops(api)
    machine, message, attempt = setup_attempt(api)
    harness_dies(api, machine, attempt, 'killed')
    assert [d['state'] for d in sweep(api)] == ['queued']  # at once, no usual wait
    ready(api, machine, ['ops'])
    again = claim(api, machine)
    assert again['job_id'] == attempt['job_id']
    body = again['message']['body']
    assert 'Your last turn was cut off at' in body and 'its process exited (code 0)' in body
    assert 'Check what is already done (branch, PR, comments) before acting again' in body
    harness_dies(api, machine, again, 'killed')
    assert sweep(api) == [] and job_state(api, attempt['job_id']) == 'uncertain'
    with api.app.state.store.read() as c:
        held_event = c.execute(
            "SELECT detail FROM events WHERE action='job.held' AND target=?", (again['id'],)
        ).fetchone()
        assert 'cut off twice in a row' in json.loads(held_event[0])['reason']
        assert c.execute("SELECT 1 FROM tasks WHERE title=? AND status='open'", (TITLE,)).fetchone()
    [card] = get(api, 'bots/ops/execution-review')['jobs']
    assert card['stopped'] == 'twice' and 'cut off twice in a row' in card['reason']


def test_a_stop_is_never_read_as_a_killed_harness(api):
    """A person's Stop ends the run by their choice even when its process exit is reported: it is not resumed."""
    machine, message, attempt = setup_attempt(api)
    harness_dies(api, machine, attempt, 'stopped')
    with api.app.state.store.transaction() as c:
        assert execution.harness_died(c, attempt['id']) == 'its process exited (code 0)'
        c.execute("UPDATE attempts SET stop_requested_at=? WHERE id=?", (H.now(), attempt['id']))
        assert execution.harness_died(c, attempt['id']) is None


def test_run_now_on_a_task_whose_run_is_held_runs_it_again(api):
    """Drill C1: Run now answered 200 queued:false and started nothing, because the held run fenced the task's queued
    work. Pressed by the bot's operator, it now runs the held run again, accepting what it may repeat."""
    machine, attempt, task_id, other_id = task_held(api)
    r = api.post(f"/api/v2/tasks/{task_id}/run-now", json={}, headers=headers())
    assert r.status_code == 200 and r.json()['queued'] is True, r.text
    assert job_state(api, attempt['job_id']) == 'queued'
    with api.app.state.store.read() as c:
        rec = c.execute("SELECT * FROM job_recovery WHERE job_id=?", (attempt['job_id'],)).fetchone()
    assert rec['decision'] == 'resume' and rec['actor'].startswith('human:') and 'pressed Run now' in rec['note']
    ready(api, machine, ['ops'])
    body = claim(api, machine)['message']['body']
    assert 'pressed Run now to run it again' in body and 'Check what is already done' in body


def test_run_now_by_someone_who_may_not_decide_says_why_instead_of_queued_false(api):
    """A caller who may start the task but not decide on the held run gets the reason, not a silent queued:false."""
    machine, attempt, task_id, other_id = task_held(api)
    r = api.post(f"/api/v2/tasks/{task_id}/run-now", json={}, headers=headers('ben-test'))
    assert r.status_code == 409 and 'stopped partway' in r.text and 'operator or Agent Ops' in r.text
    assert job_state(api, attempt['job_id']) == 'uncertain'


def test_a_saved_choice_closes_the_operators_review_of_a_private_held_run(api):
    """FV-14 bug 6. A private held run's review goes to its operator (`_hand_to_operator`); once the choice is saved
    and nothing is held, that review closes like Agent Ops's would, instead of staying open on the operator's list."""
    machine, attempt, task_id, other_id = task_held(api, private=True)
    aged(api, attempt['id'])
    assert sweep(api) == []
    with api.app.state.store.read() as c:
        operator = 'human:' + c.execute("SELECT owner_id FROM bot_config WHERE bot='ops'").fetchone()[0]
        title = H.HELD_OPERATOR_REVIEW_TITLE.format(display_name=H.bot(c, 'ops')['display_name'])

    with api.app.state.store.transaction() as c:
        # A task the operator filed for themselves under the same title is theirs, never finished by Tico.
        own = H.task_create(c, operator, title, 'My own notes on the held run.', operator, private=True, lint=False)

    def statuses():
        with api.app.state.store.read() as c:
            return [
                r[0]
                for r in c.execute(
                    "SELECT status FROM tasks WHERE title=? AND owner_id=? AND requester_id=?",
                    (title, operator, H.TICO_ACTOR),
                )
            ]

    assert statuses() == ['open']
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'dismiss',
            'note': 'The shell step already ran; do not repeat it.',
            'acknowledge_uncertain_effects': True,
        },
    )
    assert job_state(api, attempt['job_id']) == 'canceled'
    assert statuses() == ['done']
    with api.app.state.store.read() as c:
        assert c.execute("SELECT status FROM tasks WHERE id=?", (own['id'],)).fetchone()[0] == 'open'


def test_deciding_the_held_runs_finishes_their_review_and_not_the_task_for_work_that_cannot_start(api):
    """Both tasks are Agent Ops's and name the bot's id. Closing the second also lets the work it holds start again."""
    from backend import bot_stops

    _, _, attempt = held(api)
    with api.app.state.store.transaction() as c:
        job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (attempt['job_id'],)).fetchone())
        cannot_start = bot_stops.cant_start(c, {**job, 'job_id': job['id'], 'task_id': None}, 'no checkout', 'Test Mac')
    [review] = reviews(api)
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            'run_id': attempt['id'],
            'decision': 'dismiss',
            'note': 'The pull request is merged; nothing to repeat.',
            'acknowledge_uncertain_effects': True,
        },
    )
    with api.app.state.store.read() as c:
        assert H.task(c, review['id'])['status'] == 'done'
        assert H.task(c, cannot_start)['status'] == 'open'


def test_an_open_review_of_held_runs_keeps_no_other_kind_of_task_from_agent_ops(api):
    from backend import cloud_machine_health

    _, _, attempt = held(api)
    with api.app.state.store.transaction() as c:
        job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (attempt['job_id'],)).fetchone())
        for _ in range(2):  # one open task of each kind, not one per try
            cloud_machine_health.file_card(c, 'ops', 'no capacity', 0.0)
            api.app.state.execution._tell_maintainer(c, job, None)
        titles = [
            r['title']
            for r in c.execute(
                "SELECT title FROM tasks WHERE owner_id=? AND status='open' ORDER BY title",
                (H.bot_actor(H.FLEET_MAINTAINER),),
            )
        ]
    assert titles == ["Check ops's cloud machine", "Find why ops's runs keep stopping", TITLE]


def test_health_reads_no_held_run_of_a_bot_the_reader_may_not_read(api):
    """Health's stopped runs: a bot the reader may not read is left out before any of its runs' messages are read, and
    the rest are read by id, never as whole rows beside each job."""
    from types import SimpleNamespace

    from backend import health

    _, message, attempt = held(api)
    stopped_two_hours(api, attempt['id'])
    who = Identity('human:ana', 'human')
    store = api.app.state.store

    def stopped(may_read):
        auth = SimpleNamespace(
            FULL={'see': True, 'read': True, 'write': True},
            bot_accesses=lambda c, who, slugs: {slug: {'see': True, 'read': may_read} for slug in slugs},
        )
        seen = []
        with store.read_transaction() as c:
            c.set_trace_callback(seen.append)
            check = health._unreviewed_runs(c, who, auth)
            c.set_trace_callback(None)
        return check, seen

    hidden, seen = stopped(False)
    assert hidden is None
    assert not [sql for sql in seen if message['id'] in sql], seen
    shown, seen = stopped(True)
    assert [item['text'] for item in shown['items']] == ['ops: 1 stopped run waiting 2 h']
    assert not [sql for sql in seen if "j.state='uncertain'" in sql and 'm.*' in sql]
