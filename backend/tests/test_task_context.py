"""Task context is bounded metadata, filtered by the caller's ordinary source permissions."""

import json

from backend import blobs, threads
from backend.modules.channels.calls import meetings
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, restrict, runner  # noqa: F401
from backend.tests.helpers.cards import page as seed_page
from backend.tests.helpers.files import turn
from backend.tests.helpers.meeting_items import record
from backend.tests.helpers.meeting_task_links import link, task
from backend.tests.helpers.mcp import call
from backend.tests.helpers.pages import page


def pin(api, tid, fid, token='ana-test'):
    """Put the page on the task as a related page: a task is no pin place (backend/cards.py)."""
    post(api, 'pages/' + fid + '/links', {'target': 'task:' + tid, 'role': 'related'}, token=token)


def attach(api, mid):
    live = post(api, 'live-meetings', {'title': 'Project meeting', 'visibility': 'private'})['id']
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE live_meetings SET imported_meeting_id=? WHERE id=?', (mid, live))
        c.execute(
            "INSERT INTO live_meeting_bots(meeting_id,bot,joined_by,joined_at) VALUES(?,'ops','human:ana',?)",
            (live, H.now()),
        )
    return live


def test_context_is_bounded_metadata_newest_first_and_claims_include_it(api):
    t = task(api, owner='bot:ops', private=False)
    with api.app.state.store.transaction() as c:
        for i in range(12):
            mid = f'meeting-{i:02}'
            meetings.snapshot(
                {
                    'id': mid,
                    'kind': 'meeting',
                    'private': False,
                    'title': 'M' * 400,
                    'started': f'2026-10-{i + 1:02}',
                    'owner': 'ana@acme.example',
                },
                transcript='Never include this transcript',
                notes='Never include these notes',
                conn=c,
            )
            c.execute(
                "INSERT INTO meeting_task_links VALUES(?,?,?,'linked','human:ana',?)",
                (H.new_id(), mid, t['id'], H.now()),
            )
    page_ids = []
    for i in range(12):
        fid = seed_page(api, 'ops', title='P' * 400, task=t['id'])
        page_ids.append(fid)
        content = f'<html><body>Never include page {i}</body></html>'.encode()
        digest = api.app.state.blobs.put(content, 'text/html')
        with api.app.state.store.transaction() as c:
            asset = blobs.register(c, Identity('bot:ops', 'bot'), digest, len(content), 'context.html', 'text/html')
            c.execute(
                "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
                "VALUES(?,1,?,?,?,'context.html','text/html','bot:ops',?)",
                (fid, asset['id'], digest, len(content), f'2026-10-{i + 1:02}T12:00:00Z'),
            )
            c.execute('UPDATE bot_files SET current_version=1 WHERE id=?', (fid,))
    result = get(api, 'tasks/' + t['id'] + '/context')
    assert len(result['pages']) == len(result['meetings']) == 10
    assert [r['id'] for r in result['pages']] == page_ids[:1:-1]
    assert [r['id'] for r in result['meetings']] == [f'meeting-{i:02}' for i in range(11, 1, -1)]
    assert all(len(r['title']) == 200 for rows in (result['pages'], result['meetings']) for r in rows)
    assert all(
        set(r) == {'id', 'title', 'version', 'updated_at', 'links', 'writers', 'may_write'} for r in result['pages']
    )
    assert all(set(r) == {'id', 'title', 'date'} for r in result['meetings'])
    assert 'Never include' not in json.dumps(result)
    assert len(json.dumps(result).encode()) < 24000
    machine = runner(api)
    assign(api, machine, 'ops')
    ready(api, machine, ['ops'])
    attempt = claim(api, machine, 'ops')

    def core(value):
        if isinstance(value, dict):
            return {k: core(v) for k, v in value.items() if k not in ('actors', 'actor_name')}
        return [core(v) for v in value] if isinstance(value, list) else value

    assert core(attempt['task_context']) == core(result)
    assert get(api, 'tasks/' + t['id'][:8] + '/context', attempt['token']) == result
    error, mcp = call(api, 'tico_task_context', {'id': t['id']}, token=attempt['token'])
    assert not error and core(mcp) == core(result)
    with api.app.state.store.transaction() as c:
        restrict(c, 'ops', people=['ana'])
    get(api, 'tasks/' + t['id'] + '/context', 'cara-test', expected=404)


def test_bot_uses_own_page_rights_during_task_work_without_task_reader_intersection(api):
    _, attempt = turn(api)
    t = task(api, owner='bot:ops', private=False)
    token = attempt['token']
    filed = seed_page(api, 'cpo', task=t['id'])
    limited = seed_page(api, 'cpo', task=t['id'])
    hidden = seed_page(api, 'cpo', task=t['id'])
    personal = page(api, attempt).json()['page']['file_id']
    pin(api, t['id'], personal, 'ben-test')
    shared_home = seed_page(api, 'ops')
    with api.app.state.store.transaction() as c:
        home = threads.home(c, 'bot:ops')
        c.execute(
            'UPDATE bot_files SET scope=?,conversation_id=? WHERE id=?',
            ('conversation:' + home['id'], home['id'], shared_home),
        )
    pin(api, t['id'], shared_home)
    linked = seed_page(api, 'ops')
    response = api.patch('/api/v2/files/' + linked, json={'task': t['id']}, headers=headers())
    assert response.status_code == 200, response.text
    pinned = seed_page(api, 'ops')
    private_task = task(api, title='Review the private budget', owner='bot:ops', private=True)
    private_page = seed_page(api, 'ops', task=private_task['id'])
    for fid in (pinned, private_page):
        pin(api, t['id'], fid)
    with api.app.state.store.transaction() as c:
        for fid, bots in ((limited, ['ops']), (hidden, ['finance'])):
            c.execute('UPDATE pages SET audience=? WHERE file_id=?', (encode({'bots': bots}), fid))
    before = get(api, 'tasks/' + t['id'] + '/context', token)
    shown = {p['id']: p for p in before['pages']}
    assert set(shown) == {filed, limited, personal, shared_home, linked, pinned, private_page}
    pin(api, private_task['id'], pinned)
    private_context = get(api, 'tasks/' + private_task['id'] + '/context', token)
    assert pinned in {p['id'] for p in private_context['pages']}
    before = get(api, 'tasks/' + t['id'] + '/context', token)  # the page's links now list the private task too
    # A task reader cannot read this source, but the bot can; the task does not change either grant.
    get(api, 'pages/' + limited, 'cara-test', expected=404)
    get(api, 'pages/' + limited, token)
    with api.app.state.store.transaction() as c:
        message = H.task_comment(c, 'human:ana', t['id'], 'Review this task', wake=False)
        c.execute('INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)', (attempt['id'], message['id']))
    assert get(api, 'tasks/' + t['id'] + '/context', token) == before
    get(api, 'pages/' + limited, token)
    get(api, 'pages/' + private_page, token)
    # A readable page need not be a task reference to remain readable during task work.
    outside = seed_page(api, 'ops')
    get(api, 'pages/' + outside, token)
    assert outside not in json.dumps(before)
    assert hidden not in json.dumps(before)
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE pages SET audience=? WHERE file_id=?', (encode({'bots': ['finance']}), limited))
        c.execute('UPDATE pages SET archived=1 WHERE file_id=?', (pinned,))
    after = get(api, 'tasks/' + t['id'] + '/context', token)
    assert {p['id'] for p in after['pages']} == {filed, personal, shared_home, linked, private_page}
    get(api, 'pages/' + limited, token, expected=404)
    with api.app.state.store.transaction() as c:
        restrict(c, 'ops', people=['ana'])
    restricted_home = get(api, 'tasks/' + t['id'] + '/context', token)
    assert shared_home in {p['id'] for p in restricted_home['pages']}


def test_attached_bot_reads_saved_meeting_in_every_turn_until_removed(api):
    mid = record(api, {'private': True, 'notes': 'Owner decisions'})
    live = attach(api, mid)
    other = record(api, {'private': True})
    _, attempt = turn(api)
    t = task(api, owner='bot:ops', private=False)
    for rid in (mid, other):
        link(api, rid, [t['id']])
    token = attempt['token']
    assert get(api, 'meetings/transcript?id=' + mid, token)['notes'] == 'Owner decisions'
    assert [m['id'] for m in get(api, 'meetings/search', token)['results']] == [mid]
    context = get(api, 'tasks/' + t['id'] + '/context', token)
    assert [m['id'] for m in context['meetings']] == [mid]
    with api.app.state.store.transaction() as c:
        message = H.task_comment(c, 'human:ana', t['id'], 'Review this task', wake=False)
        c.execute('INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)', (attempt['id'], message['id']))
    assert get(api, 'tasks/' + t['id'] + '/context', token) == context
    get(api, 'meetings/transcript?id=' + mid, token)
    get(api, 'meetings/transcript?id=' + other, token, expected=404)
    with api.app.state.store.transaction() as c:
        # Who added the bot does not matter: being in the meeting is the permission.
        c.execute("UPDATE live_meeting_bots SET joined_by='human:ben' WHERE meeting_id=?", (live,))
    get(api, 'meetings/transcript?id=' + mid, token)
    assert [m['id'] for m in get(api, 'tasks/' + t['id'] + '/context', token)['meetings']] == [mid]
    with api.app.state.store.transaction() as c:
        c.execute('DELETE FROM live_meeting_bots WHERE meeting_id=?', (live,))
    get(api, 'meetings/transcript?id=' + mid, token, expected=404)
    assert not get(api, 'tasks/' + t['id'] + '/context', token)['meetings']


def test_claim_retry_rebuilds_metadata_with_current_own_access(api):
    t = task(api, owner='bot:ops', private=False)
    fid = seed_page(api, 'cpo', task=t['id'])
    mid = record(api, {'private': False})
    link(api, mid, [t['id']])
    machine = runner(api)
    assign(api, machine, 'ops')
    ready(api, machine, ['ops'])
    first = claim(api, machine, 'ops', key='context-claim')
    assert first['task_context']['pages'][0]['id'] == fid
    assert first['task_context']['meetings'][0]['id'] == mid
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE pages SET audience=? WHERE file_id=?', (encode({'bots': ['finance']}), fid))
        meetings.snapshot({**meetings.get(mid, c)['metadata'], 'private': True}, conn=c)
    replay = claim(api, machine, 'ops', key='context-claim')
    assert replay['id'] == first['id']
    assert replay['task_context'] == {'pages': [], 'meetings': []}
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE pages SET audience=NULL WHERE file_id=?', (fid,))
        meetings.snapshot({**meetings.get(mid, c)['metadata'], 'private': False}, conn=c)
    assert claim(api, machine, 'ops', key='context-claim')['task_context'] == first['task_context']


def test_notes_are_paged_without_repeating_them_at_transcript_offsets(api):
    mid = record(api, {'private': False, 'notes': 'First decision. Second decision.'})
    first = get(api, f'meetings/transcript?id={mid}&notes=true&limit=16')
    rest = get(api, f'meetings/transcript?id={mid}&notes=true&offset={first["next_offset"]}')
    assert first['text'] + rest['text'] == 'First decision. Second decision.'
    assert 'notes' not in rest
    transcript = get(api, f'meetings/transcript?id={mid}')
    assert transcript['notes'] == first['notes']
    transcript = get(api, f'meetings/transcript?id={mid}&offset=1')
    assert 'notes' not in transcript and 'decision' not in transcript['text']
    _, attempt = turn(api)
    error, notes = call(api, 'tico_meeting_read', {'id': mid, 'notes': True}, token=attempt['token'])
    assert not error and notes['text'] == first['notes']
