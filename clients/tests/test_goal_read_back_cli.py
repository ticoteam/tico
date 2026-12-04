"""CLI/MCP parity for server-written read-backs and the cited turned-down save; no live team state."""

import json

import pytest

from clients import hubcli, hubtools, remotecli
from clients.tico import APIError


class Api:
    def __init__(self, *a, **kw):
        self.calls = []

    def post(self, path, body, key=None):
        self.calls.append(('POST', path, body, key, False))
        return {
            'message_id': 'draft',
            'text': 'Server draft.\nTap Confirm below to save it; nothing is saved until you do.',
            'changes': [],
        }

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        self.calls.append((method, path, body, key, delegate))
        return {'goal': {'id': 'new-goal'}, 'kpi': {}, 'proposal': {}}

    def get(self, path, **kw):
        if path == 'config':  # the tool list asks which modules are off: none, on a server running Finance
            return {'features': {}}
        assert path == 'me'
        return {'actor': 'human:owner', 'role': 'owner'}


@pytest.fixture
def api(monkeypatch):
    api = Api()
    monkeypatch.setattr(remotecli, 'Client', lambda *a, **kw: api)
    monkeypatch.setenv('HUB_API_URL', 'https://synthetic.invalid/api/v2')
    monkeypatch.setenv('HUB_OPERATION_ID', 'synthetic-operation')
    return api


def test_read_back_cli_mcp_same_arguments_response_and_key(api):
    changes = [
        {'kind': 'goal_create', 'title': 'A goal', 'owner': 'company'},
        {'kind': 'suggestion', 'proposal_id': 'p', 'decision': 'reject'},
    ]
    result = remotecli.run(hubcli.parser().parse_args(['goal', 'read-back', json.dumps(changes)]))
    assert result == hubtools.goal_read_back(api, {'changes': changes, 'operation_id': 'synthetic-operation'})
    assert (
        api.calls[0] == api.calls[1] == ('POST', 'goals/read-back', {'changes': changes}, 'synthetic-operation', False)
    )
    assert result['message_id'] == 'draft'
    assert result['text'].endswith('Tap Confirm below to save it; nothing is saved until you do.')


@pytest.mark.parametrize('path', ['/api/v2/goals', '/api/v2/goals/{new}/why', '/api/v2/goals/g/kpis'])
def test_goal_save_sends_no_goal_change(api, path):
    """A goal change is saved by the owner's tap on its read-back's Confirm card, never by a cited save."""
    with pytest.raises(ValueError, match='turned-down'):
        hubtools.goal_save(api, {'method': 'POST', 'path': path, 'body': '{}', 'on_behalf_of': 'turn'})
    assert not api.calls


@pytest.mark.parametrize(
    'words,name',
    [
        (['goal', 'create', '--owner', 'company', '--title', 'Goal'], 'tico_goal_create'),
        (['goal', 'update', 'g', '--title', 'New title'], 'tico_goal_update'),
        (['kpi', 'create', 'Measure', '--goal', 'g'], 'tico_kpi_create'),
        (['proposal', 'decide', 'p', 'reject'], 'tico_proposal_decide'),
    ],
)
def test_named_writes_forward_cited_yes(api, words, name):
    # Stub the envelope for the uncited call as well.
    api.post = lambda path, body, key=None: api.call('POST', path, body, key)
    remotecli.run(hubcli.parser().parse_args([*words, '--on-behalf-of', 'owner-yes']))
    assert api.calls[-1][-1] == 'owner-yes'
    remotecli.run(hubcli.parser().parse_args(words))
    assert api.calls[-1][-1] is False
    assert 'on_behalf_of' in hubtools.BY_NAME[name]['inputSchema']['properties']
    assert 'assistant' in hubtools.offered_to(hubtools.BY_NAME[name])


def test_refusal_prints_reason_exits_nonzero_and_does_not_retry(api, capsys):
    def refuse(*a, **kw):
        api.calls.append('refused')
        raise APIError('not_agreed', 'The owner did not say yes; nothing was saved. Read it back again.', 403, False)

    api.post = refuse
    assert hubcli.main(['goal', 'create', '--owner', 'company', '--title', 'Goal']) == 2
    out = json.loads(capsys.readouterr().out)
    assert out['error'] == 'not_agreed'
    assert 'nothing was saved' in out['detail']
    assert api.calls == ['refused']


@pytest.mark.parametrize('changes', ['{}', '[]', '[1]'])
def test_bad_changes_do_not_reach_server(api, changes):
    with pytest.raises(ValueError):
        hubtools.goal_read_back(api, {'changes': changes})
    assert not api.calls


def test_mcp_discovery_call_refusal_and_missing_command(api):
    protocol = hubtools.Protocol(api, api_error=APIError, kind='assistant')

    def request(method, **params):
        return protocol.handle({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

    names = {t['name'] for t in request('tools/list')['result']['tools']}
    assert {'tico_goal_read_back', 'tico_goal_save'} <= names
    # Goals take no KPIs: the Assistant is offered no goal-KPI link, target or unlink.
    assert not {'tico_kpi_link', 'tico_kpi_target', 'tico_kpi_unlink'} & names
    changes = [{'kind': 'goal_create', 'owner': 'company', 'title': 'Goal'}]
    result = request('tools/call', name='tico_goal_read_back', arguments={'changes': changes})['result']
    assert not result['isError'] and result['structuredContent']['message_id'] == 'draft'
    assert request('tools/call', name='tico_goal_nonexistent', arguments={})['error']['message'].startswith(
        'Unknown tool:'
    )

    def refuse(*a, **kw):
        raise APIError('not_agreed', 'The owner did not say yes; nothing was saved.', 403, False)

    api.call = refuse
    result = request(
        'tools/call',
        name='tico_goal_save',
        arguments={'method': 'POST', 'path': '/api/v2/proposals/turned-down', 'body': '{}', 'on_behalf_of': 'turn'},
    )['result']
    assert result['isError'] and result['structuredContent']['error'] == 'not_agreed'
    assert result['structuredContent']['detail'] == 'The owner did not say yes; nothing was saved.'


def test_a_turned_down_suggestion_saves_through_the_same_cited_save(api):
    body = (
        '{"kind":"goal_kpi","goal_id":"g","payload":{"kpi":{"name":"Companies that tried Tico"}},"reason":"A number."}'
    )
    cli = ['goal', 'save', 'POST', '/api/v2/proposals/turned-down', body, '--on-behalf-of', 'turn']
    result = remotecli.run(hubcli.parser().parse_args(cli))
    assert result == hubtools.goal_save(
        api,
        {
            'method': 'POST',
            'path': '/api/v2/proposals/turned-down',
            'body': body,
            'on_behalf_of': 'turn',
            'operation_id': 'synthetic-operation',
        },
    )
    assert (
        api.calls[0]
        == api.calls[1]
        == ('POST', 'proposals/turned-down', json.loads(body), 'synthetic-operation', 'turn')
    )
    # A playbook cloned before the rename names the old path: it is taken, and sent as the canonical one.
    hubtools.goal_save(
        api,
        {'method': 'POST', 'path': '/api/v2/goal-proposals/turned-down', 'body': body, 'on_behalf_of': 'turn'},
    )
    assert api.calls[2][:2] == ('POST', 'proposals/turned-down')
    with pytest.raises(ValueError):
        hubtools.goal_save(
            api,
            {'method': 'POST', 'path': '/api/v2/proposals/x/turned-down', 'body': body, 'on_behalf_of': 'turn'},
        )
