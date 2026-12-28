"""Busy-turns v3: synthetic workers, real transactional claims, no provider calls."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from backend import task_engine
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.attempt_contention import fleet
from backend.tests.helpers.runner_load import point
from backend.tests.helpers.start_places import memory, overload, waiters
from backend.tests.helpers.held_runs import no_start_wait


def sent_by(api, message_id, actor):
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE messages SET sender_id=? WHERE id=?', (actor, message_id))


def test_parked_logins_take_no_start_place_so_another_login_starts_and_claims_go_on(api):
    """37 logins parked on a shared login and 3 running on a 40-turn computer: the parked ones take no start place, so
    another login starts at once (free_turn stays ''), and its claim goes through below twice the limit (80)."""
    from backend import start_places
    from backend.views import free_turn

    computer = waiters(api)
    rid = computer['runner_id']
    assign(api, computer, 'finance')
    ready(api, computer, ['ops', 'finance'])
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runner_states SET capacity=40 WHERE runner_id=?', (rid,))
    post(api, 'chat/finance', {'text': 'Independent work on another login'})
    with api.app.state.store.read() as c:
        assert sum(start_places.live(c, rid).values()) == 40
        assert sum(start_places.held(c, rid).values()) == 3
        assert free_turn(c, 'ops', {'machine': {'runner_id': rid, 'label': 'Test Mac'}}) == ''
    attempt = claim(api, computer, 'finance')
    assert attempt is not None and attempt['bot'] == 'finance'


def test_two_ready_waiters_claim_last_start_place_atomically(api):
    """Spec 3: renewable delivery leases give neither waiter a start place."""
    computer = waiters(api, n=2, running=0)
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runner_states SET capacity=1 WHERE runner_id=?', (computer['runner_id'],))

    def reserve(i):
        return post(api, f'attempts/attempt-{i}/start-place', {}, computer['token'])

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(reserve, range(2)))
    assert sum(a['reserved'] for a in answers) == 1
    winner = next(i for i, a in enumerate(answers) if a['reserved'])
    post(api, f'attempts/attempt-{winner}/started', {'thread_id': 'synthetic-thread'}, computer['token'])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM attempts WHERE state='running'").fetchone()[0] == 1


def test_start_reservation_expires_despite_renewals_and_leaves_task_untouched(api, monkeypatch):
    """Spec 4: three minutes is a hard preparation deadline, not another renewable lease."""
    from backend.tests.helpers.task_lanes import task_bot, new_task

    computer = task_bot(api, lanes=True)
    task = new_task(api, "Work whose preparation times out")
    attempt = claim(api, computer)
    assert attempt['task']['id'] == task['id']
    store = api.app.state.store
    aid = attempt['id']
    now = H.now()
    with store.read() as c:
        before = [tuple(r) for r in c.execute('SELECT id,status,version,note,updated_at FROM tasks ORDER BY id')]
    for elapsed in (60, 120):
        monkeypatch.setattr(H, 'now', lambda elapsed=elapsed: H.shift(now, seconds=elapsed))
        post(api, f'attempts/{aid}/renew', {}, computer['token'])
    monkeypatch.setattr(H, 'now', lambda: H.shift(now, seconds=181))
    with store.transaction() as c:
        # Keep the delivery lease long: only the reservation has expired.
        c.execute('UPDATE attempts SET lease_until=? WHERE id=?', (H.shift(now, seconds=600), aid))
        from backend import start_places

        start_places.waiting(c, aid, 'shared login')
        assert aid in start_places.overdue(c)  # A late wait report cannot erase the deadline.
        api.app.state.execution.expire(c)
    with store.read() as c:
        assert c.execute('SELECT state FROM attempts WHERE id=?', (aid,)).fetchone()[0] == 'expired'
        assert c.execute('SELECT state FROM jobs WHERE id=?', (attempt['job_id'],)).fetchone()[0] == 'queued'
        assert [
            tuple(r) for r in c.execute('SELECT id,status,version,note,updated_at FROM tasks ORDER BY id')
        ] == before
    denied = api.post(
        f'/api/v2/attempts/{aid}/started', json={'thread_id': 'too-late'}, headers=headers(computer['token'])
    )
    assert denied.status_code == 409


@pytest.mark.parametrize('cpu,mem', [(95, 0.5), (20, 0.95)])
def test_overload_holds_only_new_starts_and_calm_load_resumes_them(api, cpu, mem):
    """Spec 14: the existing sampler's five-minute CPU/memory signal brakes this computer only."""
    import time

    computer = fleet(api, attempts=1, trees=0)
    assign(api, computer, 'finance')
    ready(api, computer, ['ops', 'finance'])
    sent_by(api, post(api, 'chat/finance', {'text': 'New work'})['id'], 'bot:ops')
    overload(api, computer, cpu=cpu, mem=mem)
    assert claim(api, computer, 'finance') is None
    machine = next(m for m in get(api, 'operations')['computers'] if m['id'] == computer['runner_id'])
    assert any(w['reason'] == 'computer busy' for w in machine['turn_counts']['waits'])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state,stop_requested_at FROM attempts WHERE id='attempt-0'").fetchone()[:] == (
            'running',
            None,
        )
    post(api, 'runners/performance', {'samples': [point(int(time.time()) // 60 * 60 + 1, cpu=20)]}, computer['token'])
    assert claim(api, computer, 'finance') is not None


def test_stop_on_waiter_is_final_even_after_capacity_returns(api):
    """Spec 12 on the candidate: Stop still wins when a waiter releases its computer place."""
    computer = waiters(api, n=1, running=0)
    post(api, 'bots/ops/stop', {'run_id': 'attempt-0'})
    answer = post(api, 'attempts/attempt-0/renew', {}, computer['token'])
    assert answer['stop'] is True
    denied = post(api, 'attempts/attempt-0/start-place', {}, computer['token'])
    assert denied['reserved'] is False and denied['stop'] is True
    post(api, 'attempts/attempt-0/complete', {'outcome': 'interrupted', 'text': '', 'last_seq': 1}, computer['token'])
    assert claim(api, computer, 'ops') is None
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE attempt_id='attempt-0'").fetchone()[0] == 'canceled'


def test_upgrade_gives_unstarted_runs_a_place_without_a_deadline(api):
    from backend import start_places

    computer = waiters(api, n=2, running=1)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM start_places")
        old = H.shift(H.now(), seconds=-7200)
        c.execute("UPDATE attempts SET created_at=?", (old,))
        start_places.restore_waits(c)
        assert start_places.overdue(c) == []  # An older worker never agreed to a hard preparation deadline.
        assert sum(start_places.held(c, computer['runner_id']).values()) == 3
        counts = start_places.summary(c, computer['runner_id'], api.app.state.store.settings)
        assert counts['running'] == 1 and counts['waiting'] == 0


def test_repeated_overdue_starts_stop_at_the_pre_start_retry_limit(api, monkeypatch):
    from backend import execution
    from backend.tests.helpers.api import setup_attempt

    monkeypatch.setattr(execution, 'PRE_START_TRIES', 2)
    no_start_wait(monkeypatch)  # a lapse's wait before the next try is not what this test is about
    machine, message, first = setup_attempt(api)
    store = api.app.state.store
    attempt = first
    for i in range(2):
        with store.transaction() as c:
            c.execute(
                'UPDATE start_places SET start_until=? WHERE attempt_id=?',
                (H.shift(H.now(), seconds=-1), attempt['id']),
            )
            # Expiry is caused only by the hard start window, with a fresh delivery lease.
            c.execute('UPDATE attempts SET lease_until=? WHERE id=?', (H.shift(H.now(), seconds=600), attempt['id']))
            api.app.state.execution.expire(c)
        ready(api, machine, ['ops'])
        attempt = claim(api, machine)
        if i == 0:
            assert attempt['job_id'] == first['job_id']
    assert attempt is None
    with store.read() as c:
        assert c.execute('SELECT state FROM jobs WHERE id=?', (first['job_id'],)).fetchone()[0] == 'failed'
    replies = get(api, f"conversations/{message['conversation_id']}/messages")
    assert [m['body'] for m in replies if m['sender_id'] == 'bot:ops'] == [
        "Your ops couldn't start on Test Mac; check that Computer"
    ]


def test_legacy_runner_preparation_survives_upgrade_and_three_minutes(api, monkeypatch):
    from backend import start_places
    from backend.tests.helpers.api import runner

    computer = runner(api)
    assign(api, computer, 'ops')
    assert ready(api, computer, ['ops'])['start_places'] is True
    post(api, 'chat/ops', {'text': 'Work claimed by a worker before start-place support'})
    # Its old claim omits the opt-in even on a new server.
    old = post(api, 'jobs/claim', {}, computer['token'])['attempt']
    assert 'start_reservation_seconds' not in old
    now = H.now()
    monkeypatch.setattr(H, 'now', lambda: H.shift(now, seconds=181))
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE attempts SET lease_until=? WHERE id=?', (H.shift(H.now(), seconds=600), old['id']))
        start_places.restore_waits(c)
        assert start_places.overdue(c) == []
        assert sum(start_places.held(c, computer['runner_id']).values()) == 1
        api.app.state.execution.expire(c)
    post(api, f"attempts/{old['id']}/started", {'thread_id': 'legacy-thread'}, computer['token'])
    post(api, f"attempts/{old['id']}/complete", {'outcome': 'completed', 'text': '', 'last_seq': 0}, computer['token'])
    post(api, 'chat/ops', {'text': 'The upgraded worker now opts in'})
    ready(api, computer, ['ops'])
    from backend.tests.helpers.api import settled

    settled(api, computer)  # The worker kept heartbeating throughout the simulated preparation.
    fresh = claim(api, computer)
    assert fresh['start_reservation_seconds'] == 180
    with api.app.state.store.read() as c:
        assert start_places.managed(c, fresh['id'])


def test_a_claim_says_when_it_granted_the_turns_start_place(api):
    """`start_reserved` tells the runner the claim granted the place (start_places.admit), so it does not ask
    start-place again a moment later; `started` still asks the same admission. A claim past the limit says nothing."""
    computer = runner(api)
    assign(api, computer, 'ops')
    assign(api, computer, 'finance')
    ready(api, computer, ['ops', 'finance'])
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runner_states SET capacity=1 WHERE runner_id=?', (computer['runner_id'],))
    post(api, 'chat/ops', {'text': 'Granted at its claim'})
    first = claim(api, computer, 'ops')
    assert first['start_reserved'] is True
    post(api, 'chat/finance', {'text': 'Claimed past the limit'})
    second = claim(api, computer, 'finance')
    assert second is not None and 'start_reserved' not in second
    assert post(api, f"attempts/{second['id']}/start-place", {}, computer['token'])['reserved'] is False
    # The kept place starts with no start-place ask in between.
    assert post(api, f"attempts/{first['id']}/started", {'thread_id': 'kept'}, computer['token'])['started']


def test_a_claim_without_start_places_is_not_told_its_place_was_granted(api):
    computer = runner(api)
    assign(api, computer, 'ops')
    ready(api, computer, ['ops'])
    post(api, 'chat/ops', {'text': 'An old runner'})
    old = post(api, 'jobs/claim', {'bot': 'ops'}, computer['token'])['attempt']
    assert old is not None and 'start_reserved' not in old


def test_legacy_wait_takes_one_of_the_two_claims_the_limit_allows_until_its_unchecked_start_finishes(api):
    """A worker without start-place support keeps its claim while it waits. Claims go on to twice the limit (2 here),
    so the wait leaves one claim for another bot and the start it has not confirmed releases nothing early."""
    from backend.tests.helpers.api import runner

    computer = runner(api)
    assign(api, computer, 'ops')
    assign(api, computer, 'finance')
    ready(api, computer, ['ops', 'finance'])
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runner_states SET capacity=1 WHERE runner_id=?', (computer['runner_id'],))
    post(api, 'chat/ops', {'text': 'Legacy work'})
    old = post(api, 'jobs/claim', {'bot': 'ops'}, computer['token'])['attempt']
    post(
        api,
        f"attempts/{old['id']}/events",
        {'events': [{'seq': 1, 'kind': 'status', 'payload': {'waiting': 'shared login', 'login': 'ChatGPT'}}]},
        computer['token'],
    )
    post(api, 'chat/finance', {'text': 'New protocol contender'})
    assert claim(api, computer, 'finance') is not None
    post(api, f"attempts/{old['id']}/started", {'thread_id': 'legacy'}, computer['token'])
    post(api, f"attempts/{old['id']}/complete", {'outcome': 'completed', 'text': '', 'last_seq': 1}, computer['token'])


def test_a_turn_waiting_for_a_docker_turn_user_gives_its_place_back(api):
    """A Gateway turn whose turn users are all busy waits like one at a busy login rather than failing at the server."""
    from backend import start_places
    from backend.tests.helpers.task_lanes import task_bot, new_task

    computer = task_bot(api, lanes=True)
    new_task(api, 'Work that waits for a turn user')
    aid = claim(api, computer)['id']
    post(api, f'attempts/{aid}/start-place', {'waiting': 'Docker turn user'}, computer['token'])
    with api.app.state.store.read() as c:
        assert start_places.is_waiting(c, aid)
    assert post(api, f'attempts/{aid}/start-place', {}, computer['token'])['reserved'] is True


def test_finished_task_stops_a_new_pre_start_wait_before_capacity_returns(api):
    from backend.tests.helpers.task_lanes import task_bot, new_task

    computer = task_bot(api, lanes=True)
    task = new_task(api, 'Work finished while its turn waits')
    attempt = claim(api, computer)
    aid = attempt['id']
    post(api, f'attempts/{aid}/start-place', {'waiting': 'pre-start requirements'}, computer['token'])
    from backend import start_places

    with api.app.state.store.read() as c:  # an installed runner's words, said as what they are (#3967)
        line = start_places.describe(start_places.summary(c, computer['runner_id'], api.app.state.store.settings))
    assert '1 waiting for its checkout to be prepared' in line and 'pre-start' not in line
    with api.app.state.store.transaction() as c:
        task_engine.move(c, task['id'], task_engine.DONE, 'human:ana', 'Finished by hand')
    assert post(api, f'attempts/{aid}/renew', {}, computer['token'])['stop'] is True
    # The grant and started endpoints must fence the race even without another renewal.
    assert post(api, f'attempts/{aid}/start-place', {}, computer['token']) == {'reserved': False, 'stop': True}
    post(api, f'attempts/{aid}/started', {'thread_id': 'must-not-start'}, computer['token'], expected=409)
    post(api, f'attempts/{aid}/complete', {'outcome': 'interrupted', 'text': '', 'last_seq': 0}, computer['token'])
    with api.app.state.store.read() as c:
        assert c.execute('SELECT state,started_at FROM attempts WHERE id=?', (aid,)).fetchone()[:] == (
            'interrupted',
            None,
        )
        assert c.execute('SELECT state FROM jobs WHERE id=?', (attempt['job_id'],)).fetchone()[0] == 'canceled'
        assert c.execute('SELECT status FROM tasks WHERE id=?', (task['id'],)).fetchone()[0] == 'done'


def test_shared_computer_counts_are_neutral_when_a_members_bot_list_is_empty(api):
    from backend.tests.helpers.api import restrict

    computer = waiters(api)
    with api.app.state.store.transaction() as c:
        restrict(c, 'ops', people=['ana'])
        c.execute('UPDATE runners SET accepts_member_bots=1 WHERE id=?', (computer['runner_id'],))
    row = next(x for x in get(api, 'computers', token='cara-test')['computers'] if x['id'] == computer['runner_id'])
    assert row['bots'] == []
    assert row['turn_counts']['waiting'] == 37 and row['turn_counts']['running'] == 3
    assert row['turn_counts']['waits'][0]['reason'] == 'shared login'
    for secret in ('ops', 'ChatGPT', 'task-', 'room-', 'ana'):
        assert secret not in str(row['turn_counts']) + row['turn_summary']


def test_delayed_managed_status_events_cannot_release_a_new_start_grant(api):
    computer = waiters(api, n=1, running=0)
    aid = 'attempt-0'
    grant = post(api, f'attempts/{aid}/start-place', {}, computer['token'])
    assert grant['reserved']
    post(
        api,
        f'attempts/{aid}/events',
        {'events': [{'seq': 2, 'kind': 'status', 'payload': {'waiting': 'late login wait', 'login': 'ChatGPT'}}]},
        computer['token'],
    )
    with api.app.state.store.read() as c:
        assert c.execute(
            'SELECT start_until,wait_reason,waiting_since FROM start_places WHERE attempt_id=?', (aid,)
        ).fetchone()[:] == (grant['start_until'], '', None)
    assert post(api, f'attempts/{aid}/started', {'thread_id': 'managed-grant'}, computer['token'])['started']


def test_overload_rechecks_even_a_previously_granted_start(api):
    computer = waiters(api, n=1, running=0)
    sent_by(api, 'message-0', H.TICO_ACTOR)
    grant = post(api, 'attempts/attempt-0/start-place', {}, computer['token'])
    assert grant['reserved']
    overload(api, computer)
    post(api, 'attempts/attempt-0/started', {'thread_id': 'braked'}, computer['token'], expected=409)
    assert post(api, 'attempts/attempt-0/start-place', {}, computer['token']) == {
        'reserved': False,
        'waiting': 'computer busy',
    }


def test_a_persons_own_message_starts_on_an_overloaded_computer_and_nothing_else_does(api):
    """Bots' own load held every start, a person's chat to a bot included, behind a hundred bot turns. A person's
    message still starts, ahead of the turns waiting there; a Tico notice (routine, sweep, rule wake) or a bot's
    message still waits."""
    computer = waiters(api, n=3, running=0)
    sent_by(api, 'message-0', H.TICO_ACTOR)
    sent_by(api, 'message-1', 'bot:finance')
    overload(api, computer)
    for i in (0, 1):
        assert post(api, f'attempts/attempt-{i}/start-place', {}, computer['token']) == {
            'reserved': False,
            'waiting': 'computer busy',
        }
    # attempt-2 answers a person and is claimed after the two now waiting "computer busy".
    assert post(api, 'attempts/attempt-2/start-place', {}, computer['token'])['reserved']
    assert post(api, 'attempts/attempt-2/started', {'thread_id': 'person'}, computer['token'])['started']


def test_a_persons_message_on_an_overloaded_computer_still_needs_a_free_turn(api):
    computer = waiters(api, n=1, running=1)
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runner_states SET capacity=1 WHERE runner_id=?', (computer['runner_id'],))
    overload(api, computer)
    assert post(api, 'attempts/attempt-0/start-place', {}, computer['token']) == {
        'reserved': False,
        'waiting': 'computer busy',
    }


def routine(api, n):
    """The first `n` synthetic attempts answer another bot, not a person."""
    for i in range(n):
        sent_by(api, f'message-{i}', 'bot:finance')


def limit(api, computer, turns):
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runners SET turns_at_once=? WHERE id=?', (turns, computer['runner_id']))


def counts(api, computer):
    from backend import start_places

    with api.app.state.store.read() as c:
        rid = computer['runner_id']
        return sum(start_places.held(c, rid).values()), sum(start_places.live(c, rid).values())


def finish(api, aid):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed' WHERE id=?", (aid,))
        c.execute("UPDATE jobs SET state='completed' WHERE attempt_id=?", (aid,))


def test_person_turn_starts_in_reserved_slot_within_hard_turn_limit(api):
    """Routine work on a computer of three holds two places and five of its six leases, so a person's message is both
    claimed and started at once. The hard limit still holds the next person's message, and routine work never takes
    the place back."""
    computer = waiters(api, n=3, running=2)
    routine(api, 5)
    limit(api, computer, 3)
    for bot in ('finance', 'cpo', 'doc-updater'):
        assign(api, computer, bot)
    ready(api, computer, ['ops', 'finance', 'cpo', 'doc-updater'])
    sent_by(api, post(api, 'chat/doc-updater', {'text': 'Older routine work'})['id'], 'bot:ops')
    assert counts(api, computer) == (2, 5)
    assert claim(api, computer) is None, 'routine work takes neither the last place nor the last lease'
    assert post(api, 'attempts/attempt-0/start-place', {}, computer['token'])['reserved'] is False

    post(api, 'chat/finance', {'text': 'Close the books'})
    person = claim(api, computer)
    assert person['bot'] == 'finance' and person['start_reserved']
    assert post(api, f"attempts/{person['id']}/started", {'thread_id': 'person'}, computer['token'])['started']
    assert counts(api, computer) == (3, 6)

    post(api, 'chat/cpo', {'text': 'Review the contract'})
    assert claim(api, computer) is None, 'the hard limits hold a person too'
    finish(api, 'attempt-0')
    second = claim(api, computer)
    assert second['bot'] == 'cpo' and not second.get('start_reserved')
    assert counts(api, computer) == (3, 6)

    # The first place to free is the waiting person's, though the routine turns were claimed first.
    finish(api, 'attempt-3')
    assert post(api, 'attempts/attempt-1/start-place', {}, computer['token'])['reserved'] is False
    assert post(api, f"attempts/{second['id']}/start-place", {}, computer['token'])['reserved']
    assert counts(api, computer)[0] == 3


def test_a_computer_of_one_turn_gives_its_first_freed_place_to_the_waiting_person(api):
    from backend import start_places

    computer = waiters(api, n=2, running=1)
    routine(api, 1)
    limit(api, computer, 1)
    for i in (0, 1):
        assert post(api, f'attempts/attempt-{i}/start-place', {}, computer['token'])['reserved'] is False
    finish(api, 'attempt-2')
    assert post(api, 'attempts/attempt-0/start-place', {}, computer['token'])['reserved'] is False
    assert post(api, 'attempts/attempt-1/start-place', {}, computer['token'])['reserved']
    finish(api, 'attempt-1')
    assert post(api, 'attempts/attempt-0/start-place', {}, computer['token'])['reserved'], 'routine work still runs'
    limits = {n: start_places.routine_limit({'capacity': 9, 'turns_at_once': n}) for n in (0, 1, 2, 40)}
    assert limits == {0: 0, 1: 1, 2: 1, 40: 39}


@pytest.mark.parametrize('hold', ['memory', 'paused', 'company'])
def test_the_place_kept_for_people_still_obeys_every_hold(api, hold):
    computer = waiters(api, n=0, running=2)
    routine(api, 2)
    limit(api, computer, 3)
    assign(api, computer, 'finance')
    ready(api, computer, ['ops', 'finance'])
    post(api, 'chat/finance', {'text': 'Close the books'})
    if hold == 'memory':
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE runners SET platform='linux' WHERE id=?", (computer['runner_id'],))
        memory(api, computer, 0.96)
    elif hold == 'paused':
        limit(api, computer, 0)
    else:
        from backend.tests.helpers.org_turns import one_person

        one_person(api)
        post(api, 'settings/turn-levels', {'warning_per_person': 1, 'stop_per_person': 2})
    assert claim(api, computer) is None
    if hold == 'memory':
        memory(api, computer, 0.3)
    elif hold == 'paused':
        limit(api, computer, 3)
    else:
        post(api, 'settings/turn-levels', {'warning_per_person': 8, 'stop_per_person': 9})
    assert claim(api, computer)['bot'] == 'finance'


def test_an_overloaded_computer_hands_out_a_persons_chat_but_not_a_bots_message(api):
    """The claim holds the queue on an overloaded computer, or one with turns waiting to start there, except for a
    person's own message: before, a person's chat never reached a start place to be let through."""
    computer = fleet(api, attempts=1, trees=0)
    for bot in ('finance', 'cpo'):
        assign(api, computer, bot)
    ready(api, computer, ['ops', 'finance', 'cpo'])
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runner_states SET capacity=5 WHERE runner_id=?', (computer['runner_id'],))
    sent_by(api, post(api, 'chat/cpo', {'text': 'Review the contract'})['id'], 'bot:ops')
    post(api, 'chat/finance', {'text': 'Close the books'})
    overload(api, computer)
    attempt = claim(api, computer)
    assert attempt is not None and attempt['bot'] == 'finance'
    assert post(api, f"attempts/{attempt['id']}/start-place", {}, computer['token'])['reserved']
    assert claim(api, computer) is None
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT j.state FROM jobs j JOIN messages m ON m.id=j.message_id WHERE m.sender_id='bot:ops'"
            ).fetchone()[0]
            == 'queued'
        )
    # A person's @mention in a thread with product-design reaches it as a Tico carrier, which counts as the person's.
    assign(api, computer, 'product-design')
    ready(api, computer, ['ops', 'finance', 'cpo', 'product-design'])
    thread = post(api, 'threads', {'title': 'Layout', 'members': ['bot:product-design']})
    asked = post(api, f"threads/{thread['id']}/messages", {'text': '@product-design can you check the layout?'})
    attempt = claim(api, computer)
    assert attempt is not None and attempt['bot'] == 'product-design'
    assert (attempt['message']['refs'] or {}).get('carries') == asked['id'], attempt['message']
    assert post(api, f"attempts/{attempt['id']}/start-place", {}, computer['token'])['reserved']


def test_a_persons_thread_message_to_a_bot_starts_before_the_bots_older_queued_work(api):
    """A person's @mention in a thread with a bot reaches the bot as a Tico carrier, which counts as the person's
    message. The claim takes it ahead of the bot's older queued work (a 1:1 DM message is the bot's direct job)."""
    machine = runner(api)
    assign(api, machine, 'ops')
    ready(api, machine, ['ops'])
    thread = post(api, 'threads', {'title': 'Books', 'members': ['bot:ops']})
    older = post(api, 'chat/ops', {'text': 'Older bot work'})
    sent_by(api, older['id'], 'bot:cpo')
    asked = post(api, f"threads/{thread['id']}/messages", {'text': '@ops close the books'})
    attempt = claim(api, machine)
    assert attempt is not None and attempt['bot'] == 'ops'
    assert (attempt['message']['refs'] or {}).get('carries') == asked['id'], attempt['message']


def waits_of(api, computer):
    machine = next(m for m in get(api, 'operations')['computers'] if m['id'] == computer['runner_id'])
    return machine['turn_counts']['waits']


def bot_waiting_for_finance(api, sender='bot:ops'):
    computer = fleet(api, attempts=1, trees=0)
    assign(api, computer, 'finance')
    ready(api, computer, ['ops', 'finance'])
    sent_by(api, post(api, 'chat/finance', {'text': 'New work'})['id'], sender)
    return computer


def test_memory_at_85_holds_new_starts_and_they_start_again_below_80(api):
    """Memory at 85% or more holds a bot's new start; between 80 and 85 the hold stays while a start waits on it."""
    computer = bot_waiting_for_finance(api)
    memory(api, computer, 0.86)
    assert claim(api, computer, 'finance') is None
    assert any(w['reason'] == 'computer busy: memory' for w in waits_of(api, computer))
    memory(api, computer, 0.82)
    assert claim(api, computer, 'finance') is None
    memory(api, computer, 0.79)
    assert claim(api, computer, 'finance') is not None


def test_memory_pressure_holds_a_persons_message_even_when_the_computer_is_overloaded(api):
    """Human priority must not start another process on a memory-starved computer."""
    computer = bot_waiting_for_finance(api, sender='human:ana')
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET platform='linux' WHERE id=?", (computer['runner_id'],))
    overload(api, computer, mem=0.96)
    assert claim(api, computer, 'finance') is None
    from backend.start_places import computer_hold

    with api.app.state.store.read() as c:
        assert computer_hold(c, computer['runner_id'], person=True)[0] == 'computer busy: memory'
    memory(api, computer, 0.82)
    assert claim(api, computer, 'finance') is None
    memory(api, computer, 0.79)
    assert claim(api, computer, 'finance') is not None


@pytest.mark.parametrize('allocated', [False, True])
def test_memory_pressure_revokes_only_a_persons_unallocated_start_place(api, allocated):
    """Memory holds an unused grant, while a real allocated process keeps its grant and starts."""
    computer = bot_waiting_for_finance(api, sender='human:ana')
    ready(api, computer, ['ops', 'finance'], capabilities=['harness_allocation_v1'])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET platform='linux' WHERE id=?", (computer['runner_id'],))
    attempt = claim(api, computer, 'finance')
    aid = attempt['id']
    memory(api, computer, 0.86)
    allocation = {'harness_allocated': True} if allocated else {}
    if allocated:
        # The Codex app-server now exists; the next sample includes that allocation's memory.
        assert post(api, f'attempts/{aid}/start-place', allocation, computer['token'])['reserved']
    response = api.post(
        f'/api/v2/attempts/{aid}/started',
        json={'thread_id': 'synthetic-thread', **allocation},
        headers=headers(computer['token']),
    )
    if allocated:
        assert response.status_code == 200 and response.json()['started']
        with api.app.state.store.read() as c:
            assert c.execute('SELECT state FROM attempts WHERE id=?', (aid,)).fetchone()[0] == 'running'
            assert c.execute('SELECT start_until FROM start_places WHERE attempt_id=?', (aid,)).fetchone()[0]
        return
    assert response.status_code == 409 and response.json()['error']['code'] == 'start_wait'
    # The refusal's own write is kept, before any start-place: the grant let go and the wait on record, and it is a
    # wait, not a refusal of this turn for good.
    from backend import execution

    with api.app.state.store.read() as c:
        kept = c.execute('SELECT start_until, wait_reason FROM start_places WHERE attempt_id=?', (aid,)).fetchone()
        assert kept[0] is None and kept[1] == 'computer busy: memory'
        assert not execution.start_refused(c, aid)
    place = post(api, f'attempts/{aid}/start-place', {}, computer['token'])
    assert not place['reserved'] and place['waiting'].startswith('computer busy: memory')
    with api.app.state.store.read() as c:
        assert c.execute('SELECT state FROM attempts WHERE id=?', (aid,)).fetchone()[0] == 'leased'
        assert c.execute('SELECT start_until FROM start_places WHERE attempt_id=?', (aid,)).fetchone()[0] is None
    memory(api, computer, 0.79)
    assert post(api, f'attempts/{aid}/start-place', {}, computer['token'])['reserved']
    assert post(api, f'attempts/{aid}/started', {'thread_id': 'synthetic-thread'}, computer['token'])['started']


@pytest.mark.parametrize('cpu,held', [(0, False), (95, True)])
def test_an_allocated_bot_bypasses_sustained_memory_but_retains_the_cpu_brake(api, cpu, held):
    computer = bot_waiting_for_finance(api, sender='bot:ops')
    attempt = claim(api, computer, 'finance')
    overload(api, computer, cpu=cpu, mem=0.96)
    place = post(api, f"attempts/{attempt['id']}/start-place", {'harness_allocated': True}, computer['token'])
    assert place['reserved'] is not held
    if held:
        assert place['waiting'] == 'computer busy'


@pytest.mark.parametrize('platform,held', [('darwin', False), ('linux', True), (None, False)])
def test_a_person_at_90_percent_memory_waits_only_on_linux(api, platform, held):
    computer = bot_waiting_for_finance(api, sender='human:ana')
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE runners SET platform=? WHERE id=?', (platform, computer['runner_id']))
    memory(api, computer, 0.90)
    attempt = claim(api, computer, 'finance')
    if held:
        assert attempt is None
        assert any(w['reason'] == 'computer busy: memory' for w in waits_of(api, computer))
    else:
        assert attempt is not None
        assert post(api, f"attempts/{attempt['id']}/started", {'thread_id': 'human-answer'}, computer['token'])[
            'started'
        ]


def test_memory_between_80_and_85_admits_a_start_when_none_waits(api):
    computer = bot_waiting_for_finance(api)
    memory(api, computer, 0.82)
    assert claim(api, computer, 'finance') is not None


def test_memory_psi_at_10_holds_new_starts_and_clears_below_5(api):
    """Linux PSI `some avg10` >= 10% holds starts even when MemAvailable is below 85%, clearing below 5%."""
    import time

    computer = bot_waiting_for_finance(api)

    def sample(mem, psi=None, offset=0):
        s = point(int(time.time()) // 60 * 60 + offset, cpu=10, mem=mem)
        if psi is not None:
            s['mem_psi'] = psi
        post(api, 'runners/performance', {'samples': [s]}, computer['token'])

    sample(0.70, psi=12.0, offset=1)
    assert claim(api, computer, 'finance') is None
    assert any(w['reason'] == 'computer busy: memory' for w in waits_of(api, computer))
    # Hysteresis: 7% stays held.
    sample(0.70, psi=7.0, offset=2)
    assert claim(api, computer, 'finance') is None
    # Below 5% releases.
    sample(0.70, psi=4.0, offset=3)
    assert claim(api, computer, 'finance') is not None


def test_memory_hold_transitions_from_mem_to_psi_and_clears_without_psi(api):
    """Memory and PSI latches track hysteresis independently without cross-contaminating each other."""
    import time

    computer = bot_waiting_for_finance(api)

    def sample(mem, psi=None, offset=0):
        s = point(int(time.time()) // 60 * 60 + offset, cpu=10, mem=mem)
        if psi is not None:
            s['mem_psi'] = psi
        post(api, 'runners/performance', {'samples': [s]}, computer['token'])

    # (1) High mem + low PSI, then mem drops to 82% while PSI spikes and clears: mem hold must remain active.
    sample(0.86, psi=0.0, offset=1)
    sample(0.82, psi=12.0, offset=2)
    sample(0.82, psi=3.0, offset=3)
    assert claim(api, computer, 'finance') is None
    # (2) Mem drops below 80% while PSI is 7% (never reached 10% after clearing): must not spuriously hold.
    sample(0.78, psi=7.0, offset=4)
    from backend.start_places import computer_hold

    with api.app.state.store.read() as c:
        assert computer_hold(c, computer['runner_id']) is None
    # (3) High mem + high PSI -> mem drops below 80% while PSI is 7%: PSI bit keeps it held.
    sample(0.86, psi=12.0, offset=5)
    sample(0.78, psi=7.0, offset=6)
    assert claim(api, computer, 'finance') is None
    # (4) Sample without mem_psi (e.g. legacy runner) clears PSI hold rather than wedging.
    sample(0.70, psi=None, offset=7)
    assert claim(api, computer, 'finance') is not None


def test_psi_hold_respects_person_platform_and_harness_allocated(api):
    """Server-side PSI hold blocks a person on Linux, skips darwin, and yields to harness_allocated=True."""
    import time
    from backend.start_places import computer_hold

    computer = bot_waiting_for_finance(api, sender='human:ana')
    s = point(int(time.time()) // 60 * 60 + 1, cpu=10, mem=0.70)
    s['mem_psi'] = 12.0
    post(api, 'runners/performance', {'samples': [s]}, computer['token'])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET platform='linux' WHERE id=?", (computer['runner_id'],))
    with api.app.state.store.read() as c:
        assert computer_hold(c, computer['runner_id'], person=True) == (
            'computer busy: memory',
            'computer busy: memory pressure',
        )
        assert computer_hold(c, computer['runner_id'], person=True, harness_allocated=True) is None
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET platform='darwin' WHERE id=?", (computer['runner_id'],))
    with api.app.state.store.read() as c:
        assert computer_hold(c, computer['runner_id'], person=True) is None


def test_a_computer_whose_sample_is_stale_refuses_bot_starts_and_admits_a_persons_message(api):
    """A frozen computer stops sampling; with diagnostics on its last sample is old and it admits no bot's start."""
    import time

    computer = bot_waiting_for_finance(api)
    memory(api, computer, 0.3, at=int(time.time()) // 60 * 60 - 300)
    assert claim(api, computer, 'finance') is None
    machine = next(m for m in get(api, 'operations')['computers'] if m['id'] == computer['runner_id'])
    assert any(w['reason'] == 'computer not reporting' for w in machine['turn_counts']['waits'])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET sender_id='human:chris' WHERE sender_id='bot:ops'")
    assert claim(api, computer, 'finance') is not None


@pytest.mark.parametrize('hold', ['memory', 'not reporting'])
@pytest.mark.parametrize('person', [False, True], ids=['bot-message', 'person-message'])
def test_company_waiter_honors_the_computers_hold_for_that_job(api, hold, person):
    import time

    from backend.tests.helpers.org_turns import one_person

    one_person(api)
    post(api, 'settings/turn-levels', {'warning_per_person': 1, 'stop_per_person': 2})
    older = waiters(api, n=0, running=2)
    younger = runner(api)
    for computer, bot in [(older, 'finance'), (younger, 'doc-updater')]:
        assign(api, computer, bot)
        ready(api, computer, [bot])
        post(api, 'chat/' + bot, {'text': 'Waiting for company capacity'})
        assert claim(api, computer, bot) is None
    store = api.app.state.store
    with store.transaction() as c:
        if not person:
            c.execute(
                "UPDATE messages SET sender_id='bot:ops' WHERE id IN (SELECT message_id FROM jobs WHERE bot_id='finance')"
            )
        c.execute(
            "UPDATE org_turn_waits SET created_at=? WHERE job_id IN (SELECT id FROM jobs WHERE bot_id='finance')",
            (H.shift(H.now(), minutes=-1),),
        )
        c.execute("UPDATE attempts SET state='completed' WHERE id='attempt-0'")
        c.execute("UPDATE jobs SET state='completed' WHERE attempt_id='attempt-0'")
    assert claim(api, younger, 'doc-updater') is None  # the older waiter goes first while its computer can start
    if hold == 'memory':
        memory(api, older, 0.9)
    else:
        memory(api, older, 0.3, at=int(time.time()) // 60 * 60 - 300)
    if person:
        assert claim(api, younger, 'doc-updater') is None
        assert claim(api, older, 'finance') is not None
    else:
        assert claim(api, younger, 'doc-updater') is not None


def test_stale_sample_admits_again_once_diagnostics_are_off(api):
    """Diagnostics off keeps the start rules as they were: a stale sample holds nothing."""
    import time

    computer = bot_waiting_for_finance(api)
    memory(api, computer, 0.3, at=int(time.time()) // 60 * 60 - 300)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET performance='off' WHERE id=?", (computer['runner_id'],))
    assert claim(api, computer, 'finance') is not None


def test_a_computer_that_never_reported_is_not_held(api):
    """Older runners never sent samples; holding them for silence would stop every start on them."""
    computer = bot_waiting_for_finance(api)
    assert claim(api, computer, 'finance') is not None


def batch(api, computer, readings):
    """One delivery of samples [(minute offset in seconds from now, memory fraction)], as the runner posts them."""
    import time

    now = int(time.time()) // 60 * 60
    post(
        api,
        'runners/performance',
        {'samples': [point(now + off, cpu=20, mem=mem) for off, mem in readings]},
        computer['token'],
    )


def test_a_batch_that_climbs_through_85_then_82_holds_from_clear(api):
    """A recovered delivery of readings is replayed in order: 86% then 82% holds, though the last one is in the band."""
    computer = bot_waiting_for_finance(api)
    batch(api, computer, [(-60, 0.86), (0, 0.82)])
    assert claim(api, computer, 'finance') is None


def test_a_batch_that_falls_to_79_then_rises_to_82_releases_a_held_computer(api):
    computer = bot_waiting_for_finance(api)
    import time

    now = int(time.time()) // 60 * 60
    memory(api, computer, 0.86, at=now - 120)
    batch(api, computer, [(-60, 0.79), (0, 0.82)])
    assert claim(api, computer, 'finance') is not None


def test_an_older_delivery_cannot_move_a_hold_set_by_a_newer_reading(api):
    """A late batch from before the newest stored reading is ignored, as the per-minute upsert already ignores it."""
    computer = bot_waiting_for_finance(api)
    memory(api, computer, 0.3)
    batch(api, computer, [(-300, 0.9)])
    assert claim(api, computer, 'finance') is not None


def test_build_limit_follows_the_computers_disk(api):
    """One build at once per 15 GB of reported disk, at least 2, never more than the turn limit; 4 without a report."""
    from backend import start_places
    from backend.store import encode

    def computer(disk=None, capacity=40, turns_at_once=None):
        doc = {'schema_version': 1, 'bots': {}}
        if disk is not None:
            doc['disk'] = {'total_bytes': disk, 'free_bytes': disk // 2}
        return {'capacity': capacity, 'turns_at_once': turns_at_once, 'capabilities': '[]', 'readiness': encode(doc)}

    assert start_places.build_limit(computer(51 * 10**9)) == 3
    assert start_places.build_limit(computer(157 * 10**9)) == 10
    assert start_places.build_limit(computer(10 * 10**9)) == 2
    assert start_places.build_limit(computer(None)) == 4
    assert start_places.build_limit(computer(51 * 10**9, turns_at_once=2)) == 2
    assert start_places.build_limit(computer(157 * 10**9, capacity=1)) == 1


def build_computer(api, disk=51 * 10**9):
    """A task-lane computer with 8 turns and a reported disk, so the build limit is 3 for a 51 GB disk."""
    from backend import runner_states
    from backend.store import encode, readiness_document
    from backend.tests.helpers.task_lanes import task_bot

    computer = task_bot(api, lanes=True)
    with api.app.state.store.transaction() as c:
        doc = readiness_document(
            c.execute('SELECT readiness FROM runners_with_state WHERE id=?', (computer['runner_id'],)).fetchone()[
                'readiness'
            ]
        )
        doc['disk'] = {'total_bytes': disk, 'free_bytes': disk // 2}
        runner_states.save(c, computer['runner_id'], readiness=encode(doc))
    return computer


def build_task(api, computer, title):
    """A task on this computer with a worktree link that is present: the signal that its turns are builds."""
    from backend.tests.helpers.task_lanes import new_task

    task = new_task(api, title)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,state,added_by,created_at,computer_id,path,detail) "
            "VALUES(?,?,'worktree',?,'present','bot:ops',?,?,?,'{}')",
            (
                'tree-' + task['id'],
                task['id'],
                'worktree:' + task['id'],
                H.now(),
                computer['runner_id'],
                'tasks/' + task['id'] + '/Acme__product',
            ),
        )
    return task


def test_the_fourth_build_waits_on_a_three_build_computer_while_a_repo_free_turn_starts_and_starts_once_a_build_ends(
    api,
):
    """The fourth build waits on a three-build computer while a turn with no repo work takes a place beside the builds;
    once a running build ends, the waiting build's next ask gets the slot and it runs."""
    from backend import start_places

    computer = build_computer(api)
    rid = computer['runner_id']
    for i in range(4):
        build_task(api, computer, f'Build {i}')
    builds = [claim(api, computer) for _ in range(4)]
    assert all(builds)
    with api.app.state.store.read() as c:
        assert (
            start_places.build_limit(c.execute('SELECT * FROM runners_with_state WHERE id=?', (rid,)).fetchone()) == 3
        )
        assert start_places.builds_held(c, rid) == 3
        assert start_places.is_build(c, builds[3]['id'])
    fourth = builds[3]['id']
    assert post(api, f'attempts/{fourth}/start-place', {}, computer['token']) == {
        'reserved': False,
        'waiting': 'builds at once',
    }
    machine = next(m for m in get(api, 'operations')['computers'] if m['id'] == rid)
    assert any(w['reason'] == 'builds at once' for w in machine['turn_counts']['waits'])
    assert 'waiting: builds at once' in machine['turn_summary']
    # A turn with no repo work is not held by the builds: it takes a place beside the three builds.
    post(api, 'chat/ops', {'text': 'Quick question, no repo'})
    chat = claim(api, computer)
    assert chat is not None and not chat.get('task')
    assert post(api, f"attempts/{chat['id']}/start-place", {}, computer['token'])['reserved'] is True
    # A build waiting for a slot starts once a running build ends.
    first = builds[0]['id']
    post(api, f'attempts/{first}/started', {'thread_id': 'build-1'}, computer['token'])
    post(api, f'attempts/{first}/complete', {'outcome': 'completed', 'text': '', 'last_seq': 0}, computer['token'])
    # The runner asks again while it waits; with one build finished the slot is free and the wait ends.
    assert post(api, f'attempts/{fourth}/start-place', {}, computer['token'])['reserved'] is True
    post(api, f'attempts/{fourth}/started', {'thread_id': 'build-4'}, computer['token'])
    with api.app.state.store.read() as c:
        assert c.execute('SELECT state FROM attempts WHERE id=?', (fourth,)).fetchone()[0] == 'running'


def test_turn_and_compute_jobs_share_host_ceiling(api):
    """Turns and Pool jobs share one memory limit: what the jobs were promised is not given to one more turn, nor the
    turns' share to one more job, however idle the computer looks."""
    from backend import compute_jobs as CJ
    from backend import start_places
    from backend.tests.helpers.pools import sample

    gb = 1024**3
    computer = waiters(api, n=3, running=0)
    rid, token = computer['runner_id'], computer['token']
    post(api, 'pools', {'name': 'Default'})
    post(api, 'pools/default/members', {'runner_id': rid})

    def beat(limit):
        says = {'plain': True, 'docker': False, 'work_bytes': limit}
        body = {'version': '2', 'platform': 'linux', 'capabilities': [CJ.CAPABILITY, CJ.PLAIN], 'capacity': 8}
        post(api, 'runners/heartbeat', {**body, 'readiness': {'schema_version': 1, 'compute': says}}, token=token)

    def reserve(i, **more):
        return post(api, f'attempts/attempt-{i}/start-place', more, token)

    beat(8 * gb)
    sample(api, computer, used=1)
    job = post(api, 'compute/jobs', {'command': 'true', 'memory_gb': 4, 'disk_gb': 1}, 'ana-test')
    assert job['state'] == 'running'
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE compute_jobs SET memory_gb=6 WHERE id=?', (job['id'],))
    assert [reserve(i)['reserved'] for i in (0, 1)] == [True, True]
    held = reserve(2)
    assert held == {'reserved': False, 'waiting': start_places.MEMORY_HOLD}
    assert reserve(2, harness_allocated=True)['reserved'], 'a process that already runs keeps its place'
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE compute_jobs SET memory_gb=1 WHERE id=?', (job['id'],))
    more = post(api, 'compute/jobs', {'command': 'true', 'memory_gb': 3, 'disk_gb': 1}, 'ana-test')
    assert more['state'] == 'running', 'three turns and four gigabytes of jobs fit in eight'
    last = post(api, 'compute/jobs', {'command': 'true', 'memory_gb': 2, 'disk_gb': 1}, 'ana-test')
    assert (last['state'], last['reason']) == ('queued', 'Waiting for memory on a computer')
    # A computer without the shared limit is held by its measured memory alone, as before.
    beat(None)
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE compute_jobs SET memory_gb=100 WHERE id=?', (job['id'],))
        runner = c.execute('SELECT * FROM runners_with_state WHERE id=?', (rid,)).fetchone()
        assert not start_places.crowded(c, runner)
