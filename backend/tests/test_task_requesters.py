"""Who asked for a task (backend/task_publication.py): its requesters, and who may read and change them."""

from backend.tests.helpers.tasks_board import api, get, headers, post  # noqa: F401


def test_requester_contacts_follow_task_privacy_and_teammates_can_remove_themselves(api):
    private = post(
        api, 'tasks', {'owner': 'cpo', 'title': 'Review private feedback', 'body': 'Sensitive', 'private': True}
    )
    post(api, 'tasks/' + private['id'] + '/requesters', {'email': 'sensitive@acme.example'})
    get(api, 'tasks/' + private['id'] + '/requesters', token='ben-test', expected=404)
    from backend.tests.helpers.sql import query as sql_query

    result = sql_query(api, 'SELECT * FROM task_requesters', token='ben-test')
    assert 'sensitive@acme.example' not in str(result)
    result = sql_query(api, 'SELECT * FROM task_requesters')
    assert 'token_hash' not in str(result)
    task = post(api, 'tasks', {'owner': 'cpo', 'title': 'Improve editing', 'body': 'Feedback'})
    external = post(
        api,
        'tasks/' + task['id'] + '/requesters',
        {'email': 'customer@acme.example', 'name': 'Customer', 'source': 'meeting'},
    )
    from backend.tests.helpers.mcp import call

    failed, result = call(
        api, 'tico_task_requester_save', {'id': task['id'], 'requester_id': external['id'], 'important': True}
    )
    assert not failed, result
    changed = get(api, 'tasks/' + task['id'] + '/requesters')['requesters'][0]
    assert changed['important'] and changed['email'] == 'customer@acme.example'
    assert changed['name'] == 'Customer' and changed['source'] == 'meeting'
    post(api, 'tasks/' + task['id'] + '/requesters/' + external['id'], {}, expected=422)
    post(api, 'tasks/' + task['id'] + '/requesters/' + external['id'] + '/delete', {})
    sized = post(api, 'tasks/' + task['id'], {'version': task['version'], 'size': 7.5})
    assert get(api, 'tasks/' + task['id'])['task']['size'] == 7.5
    post(api, 'tasks/' + task['id'], {'version': sized['version'], 'size': None})
    assert get(api, 'tasks/' + task['id'])['task']['size'] is None
    own = post(api, 'tasks/' + task['id'] + '/requesters', {'actor': 'human:priya'}, token='priya-test')
    with api.app.state.store.read() as c:
        assert not c.execute(
            'SELECT 1 FROM idempotency WHERE instr(response,?)>0', (own['requester_token'],)
        ).fetchone()
    post(api, 'tasks/' + task['id'] + '/requesters/' + own['id'] + '/delete', {}, token='priya-test')
    assert get(api, 'tasks/' + task['id'] + '/requesters')['requester_count'] == 0


def test_a_reader_sees_only_what_they_may_read_and_only_editors_publish(api):
    shared = post(api, 'tasks', {'owner': 'cpo', 'title': 'Add exports'})
    secret = post(api, 'tasks', {'owner': 'cpo', 'title': 'Add payroll', 'private': True})
    secret = secret.get('task', secret)  # the task, or the task beside a warning when its first stage gives one
    post(api, f"tasks/{secret['id']}/requesters", {'email': 'cfo@acme.example', 'organization': 'Initech'})
    get(api, f"tasks/{secret['id']}/requesters", token='priya-test', expected=404)

    # Public text and requesters are set by those who may change the task, never by a reader alone.
    public = {'version': shared['version'], 'visibility': 'public', 'public_title': 'Exports'}
    post(api, 'tasks/' + shared['id'], public, token='priya-test', expected=403)
    post(api, f"tasks/{shared['id']}/requesters", {'email': 'x@acme.example'}, token='priya-test', expected=403)

    def seen():
        task = get(api, 'tasks/' + shared['id'], token='priya-test')['task']
        return task['visibility'], task['public_title'], task['public_summary']

    assert seen()[0] == 'private'
    post(api, 'tasks/' + shared['id'], public)
    row = seen()
    assert row[:2] == ('public', 'Exports')
    for fields in (
        {'visibility': 'private'},
        {'public_title': 'New public title'},
        {'public_summary': 'New summary'},
    ):
        post(api, 'tasks/' + shared['id'], fields, token='priya-test', expected=403)
    assert seen() == row
