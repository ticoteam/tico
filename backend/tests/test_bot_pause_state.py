"""A paused agent's state, as its card reads it, over disposable synthetic fixtures only."""

from backend import company_pause, holds
from backend.store import H
from backend.tests.helpers.api import get, post, restrict  # noqa: F401
from backend.tests.helpers.openapi_v2 import headers


def read(api, token='ana-test'):
    return api.get('/api/v2/bots/ops/pause-state', headers=headers(token))


def _pause_record_and_legacy_fallback(api):
    before = read(api).json()
    assert before['state'] == 'active' and before['can_control'] is True
    post(api, 'bots/ops/control', {'action': 'pause', 'expected_revision': before['revision']})
    paused = read(api).json()
    assert paused['state'] == 'paused'
    assert paused['paused_by']['name']
    assert paused['paused_by']['at'].endswith('Z')
    with api.app.state.store.read() as c:  # the pause is a hold on the bot, by the person who paused it
        hold = holds.get(c, holds.PAUSED, 'bot', 'ops')
        assert hold['created_by_id'] == 'human:ana' and paused['paused_by']['at'] == hold['created_at']
    with api.app.state.store.transaction() as c:  # a pause Tico opened names no person
        c.execute("UPDATE holds SET created_by_id=? WHERE id=?", (H.TICO_ACTOR, hold['id']))
    assert read(api).json()['paused_by'] is None
    with api.app.state.store.transaction() as c:
        company_pause.resume_bot(c, 'human:ana', 'ops')


def _only_readable_open_tasks_count_and_no_new_control_permission(api):
    post(api, 'tasks', {'owner': 'ops', 'title': 'Check visible work', 'body': 'Review the design.'})
    post(api, 'tasks', {'owner': 'ops', 'title': 'Check private work', 'body': 'Review the design.', 'private': True})
    mine = read(api, 'cara-test').json()
    assert mine['can_control'] is False and mine['open_tasks'] == 1
    post(api, 'bots/ops/control', {'action': 'pause', 'expected_revision': mine['revision']}, 'cara-test', expected=403)
    with api.app.state.store.transaction() as c:
        restrict(c, 'ops', see={'people': ['ana']}, read={'people': ['ana']}, write={'people': ['ana']})
    assert read(api, 'cara-test').status_code == 404


def test_the_pause_state_one_bot_one_company_story(api):
    _pause_record_and_legacy_fallback(api)
    _only_readable_open_tasks_count_and_no_new_control_permission(api)  # last: it restricts the bot


def test_pause_state_unknown_bot_returns_404(api):
    r = api.get('/api/v2/bots/nosuch-bot/pause-state', headers=headers('ana-test'))
    assert r.status_code == 404, r.text


def test_an_agent_that_does_not_exist_is_not_found(api):
    post(api, 'bots/nobody/control', {'action': 'pause', 'expected_revision': 1}, expected=404)
