"""A page audience narrows every file surface for humans and bots, including wider pins and byte routes. Copied labels,
archive provenance and digest reuse follow the page's current visibility, and a revoked grant (a removed person or
group, an archived bot, a counsel copy) leaves no way back in."""

import base64
import json

import pytest

from backend import (
    counsel,
    events,
    files,
    live_blocks,
    org_rules,
    task_asks,
    task_privacy,
    teammate_access,
    threads,
    visuals,
)
from backend import sql as S
from backend.auth import Identity, bot_reads_task
from backend.store import H
from backend.tests.helpers.api import (
    assign,
    claim,
    get,
    headers,
    post,
    put,
    ready,
    restrict,
    runner,
)
from backend.tests.helpers.assistant import room
from backend.tests.helpers.counsel import counsel_on, counsel_run, source, store_file
from backend.tests.helpers.file_reviews import answer as review_answer, approved, ask as review_ask
from backend.tests.helpers.events import live  # noqa: F401
from backend.tests.helpers.files import turn
from backend.tests.helpers.groups import send
from backend.tests.helpers.org_rules import as_bot, org
from backend.tests.helpers.page_audience_review4 import public_page
from backend.tests.helpers.page_audience import edit, promoted
from backend.tests.helpers.pages import HTML, page, read
from backend.tests.old_asks import with_refs
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401


def finance_token(api):
    _, attempt = turn(api, bot='finance')
    return attempt['token']


def sql(api, query, token):
    r = api.post('/api/v2/sql', json={'sql': query}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()['rows']


def test_null_preserves_visibility_and_only_managers_see_the_audience(api):
    fid, _ = promoted(api)
    assert read(api, fid, 'ben-test').json()['page']['audience'] == {
        'everyone': True,
        'people': [],
        'teams': [],
        'bots': [],
    }
    assert read(api, fid, 'ben-test').json()['page']['audience_mode'] == 'everyone'
    assert read(api, fid, 'cara-test').status_code == 200
    assert 'audience' not in read(api, fid, 'cara-test').json()['page']
    edit(api, fid, {'people': ['cara']}, token='cara-test', expected=403)
    assert read(api, fid, 'cara-test').status_code == 200
    edit(api, fid, {'people': ['cara']})
    assert 'audience' not in read(api, fid, 'cara-test').json()['page']
    assert 'audience' not in api.get('/api/v2/pages?ids=' + fid, headers=headers('cara-test')).json()['pages'][0]
    summary = api.get('/api/v2/pages?ids=' + fid, headers=headers('ben-test')).json()['pages'][0]
    assert 'audience' not in summary and summary['restricted']


def test_restriction_hides_lists_search_cards_pins_and_bytes_and_clearing_restores(api, monkeypatch):
    fid, attempt = promoted(api)
    api.app.state.store.settings.visual_origin = 'https://visuals.acme.example'
    src = read(api, fid, 'cara-test').json()['page']['src']
    assert api.get(src).status_code == 200
    post(api, 'pins', {'place': 'bot:ops', 'item': 'page:' + fid})
    assert fid in api.get('/api/v2/places/bot:ops', headers=headers('cara-test')).text
    edit(api, fid, {'people': ['ben']})
    for path in ('pages/' + fid, 'files/' + fid, 'files/' + fid + '/versions', 'files/' + fid + '/meta'):
        assert api.get('/api/v2/' + path, headers=headers('cara-test')).status_code == 404, path
    for path in ('pages', 'pages?ids=' + fid, 'files', 'files/search?q=deals', 'bots/ops/files', 'places/bot:ops'):
        r = api.get('/api/v2/' + path, headers=headers('cara-test'))
        assert r.status_code == 200, r.text
        assert fid not in r.text, path
        assert 'Audience secret' not in r.text, path
    assert api.get(src).status_code == 404
    with api.app.state.store.read() as c:
        bid = c.execute('SELECT blob_id FROM bot_file_versions WHERE file_id=?', (fid,)).fetchone()[0]
        from backend.media import blob_for
        from backend.store import Problem

        with pytest.raises(Problem):
            blob_for(c, api.app.state.auth, Identity('human:cara', 'human'), bid)
    # Even a ready shared hosted copy must never be used for a restricted page.
    from backend import tico_storage

    monkeypatch.setattr(tico_storage, 'visual_link', lambda *a: pytest.fail('restricted page used shared hosting'))
    manager_src = read(api, fid, 'ben-test').json()['page']['src']
    assert api.get(manager_src).status_code == 200
    assert read(api, fid, attempt['token']).status_code == 200
    assert read(api, fid, 'ana-test').status_code == 200
    monkeypatch.undo()
    edit(api, fid, None)
    assert read(api, fid, 'cara-test').status_code == 200
    assert api.get(src).status_code == 200


def test_task_pages_live_blocks_and_bot_context_do_not_bypass_audience(api):
    _, attempt = turn(api)
    tid = post(
        api, 'tasks', {'owner': 'ops', 'title': 'Shared work', 'body': 'Plan', 'private': False}, token='ben-test'
    )['id']
    fid = page(api, attempt, task=tid, title='Audience secret').json()['page']['file_id']
    outside = finance_token(api)
    assert read(api, fid, outside).status_code == 200
    assert read(api, fid, 'cara-test').status_code == 200
    edit(api, fid, {'people': ['ben']})
    for token in (outside, 'cara-test'):
        assert api.get('/api/v2/tasks/' + tid, headers=headers(token)).status_code == 200
        assert read(api, fid, token).status_code == 404
        for path in ('pages?task=' + tid, 'tasks/' + tid + '/files', 'files/search?q=deals'):
            r = api.get('/api/v2/' + path, headers=headers(token))
            assert r.status_code == 200, r.text
            assert fid not in r.text and 'Audience secret' not in r.text
        assert sql(api, f"SELECT id FROM bot_files WHERE id='{fid}'", token) == []
    with api.app.state.store.read() as c:
        from backend.files import comment_file
        from backend.store import Problem

        with pytest.raises(Problem):
            comment_file(c, api.app.state.auth, api.app.state.files, Identity('bot:finance', 'bot'), tid, fid, 1)

    with api.app.state.store.read() as c:
        for viewer in (Identity('human:cara', 'human'), Identity('bot:finance', 'bot')):
            filled = live_blocks.fill(
                f'<tico-files task="{tid}"></tico-files>', c, viewer, api.app.state.auth, api.app.state.files
            )
            assert fid not in filled and 'Audience secret' not in filled
        messages = [
            {'refs': {'attachments': [{'file_id': fid, 'version': 1, 'kind': 'page', 'title': 'Audience secret'}]}}
        ]
        shown = visuals.for_reader(api.app, api.app.state.store.settings, c, Identity('bot:finance', 'bot'), messages)
        assert 'Audience secret' not in str(shown) and shown[0]['refs']['attachments'][0]['removed']
    edit(api, fid, {'bots': ['finance']})
    assert read(api, fid, outside).status_code == 200
    assert read(api, fid, 'cara-test').status_code == 404


def test_nested_group_members_human_and_bot_match_the_shared_audience(api):
    send(api, 'POST', 'groups', {'name': 'Legal', 'add': {'people': ['cara']}})
    legal = next(g['id'] for g in get(api, 'groups') if g['name'] == 'Legal')
    send(api, 'POST', 'groups', {'name': 'Contracts', 'parent': legal, 'add': {'people': ['ben'], 'bots': ['finance']}})
    _, attempt = turn(api)
    tid = post(api, 'tasks', {'owner': 'ops', 'title': 'Shared work', 'body': 'Plan', 'private': False})['id']
    fid = page(api, attempt, task=tid).json()['page']['file_id']
    edit(api, fid, {'teams': [legal]})
    token = finance_token(api)
    for viewer in ('cara-test', 'ben-test', token):
        assert read(api, fid, viewer).status_code == 200
    send(api, 'PATCH', 'groups/' + legal, {'remove': {'people': ['cara']}})
    assert read(api, fid, 'cara-test').status_code == 404


def test_new_versions_keep_audience_and_publish_can_replace_or_clear_it(api):
    _, attempt = turn(api)
    tid = post(api, 'tasks', {'owner': 'ops', 'title': 'Shared work', 'body': 'Plan', 'private': False})['id']
    fid = page(api, attempt, task=tid).json()['page']['file_id']
    selected = edit(api, fid, {'people': ['ben']})['page']['audience']
    changed = page(api, attempt, task=tid, data=HTML + b'<p>new</p>')
    assert changed.status_code == 200, changed.text
    assert changed.json()['page']['audience'] == selected
    assert read(api, fid, 'cara-test').status_code == 404
    r = api.post(
        '/api/v2/pages',
        json={'name': 'weekly.html', 'task': tid, 'text': HTML.decode(), 'audience': {'people': ['cara']}},
        headers=headers(attempt['token']),
    )
    assert r.status_code == 200, r.text
    assert r.json()['page']['audience']['people'] == ['cara']
    r = api.post(
        '/api/v2/pages',
        json={'name': 'weekly.html', 'task': tid, 'text': HTML.decode(), 'audience': None},
        headers=headers(attempt['token']),
    )
    assert r.status_code == 403, r.text
    # A human maintainer can clear explicit access back to inherited (or open it explicitly).
    cleared = edit(api, fid, None)
    assert cleared['page']['audience'] is None
    assert read(api, fid, 'cara-test').status_code == 200


def test_access_changes_record_old_and_new_but_readers_never_get_the_names(api):
    fid, _ = promoted(api)
    with api.app.state.store.read() as c:
        before = c.execute('SELECT coalesce(max(seq),0) FROM changes').fetchone()[0]
    edit(api, fid, {'people': ['cara']})
    with api.app.state.store.read() as c:
        activity = c.execute(
            "SELECT detail FROM bot_file_activity WHERE file_id=? AND action='page.access_changed'", (fid,)
        ).fetchone()
        event = dict(
            c.execute("SELECT * FROM events WHERE target=? AND action='page.access_changed'", (fid,)).fetchone()
        )
        assert json.loads(activity[0]) == json.loads(event['detail'])
        assert json.loads(event['detail'])['before'] == {'everyone': True, 'people': [], 'teams': [], 'bots': []}
        assert json.loads(event['detail'])['after']['people'] == ['cara']
    with api.app.state.store.read() as c:
        sent, cursor, reset, more = events.read(
            c, api.app.state.auth, Identity('human:cara', 'human'), before, topics=('bots',)
        )
        assert reset and not sent
    assert (
        sql(api, f"SELECT detail FROM events WHERE target='{fid}' AND action='page.access_changed'", 'cara-test') == []
    )
    assert (
        len(sql(api, f"SELECT detail FROM events WHERE target='{fid}' AND action='page.access_changed'", 'ben-test'))
        == 1
    )
    assert (
        sql(
            api,
            f"SELECT detail FROM bot_file_activity WHERE file_id='{fid}' AND action='page.access_changed'",
            'cara-test',
        )
        == []
    )
    assert (
        len(
            sql(
                api,
                f"SELECT detail FROM bot_file_activity WHERE file_id='{fid}' AND action='page.access_changed'",
                'ben-test',
            )
        )
        == 1
    )
    removed = api.delete('/api/v2/files/' + fid, headers=headers('ana-test'))
    assert removed.status_code == 200, removed.text
    assert (
        sql(api, f"SELECT detail FROM events WHERE target='{fid}' AND action='page.access_changed'", 'cara-test') == []
    )


def test_audience_does_not_grant_inherited_access_or_constrain_managers(api):
    _, attempt = turn(api)
    fid = page(api, attempt).json()['page']['file_id']
    # New pages in a private DM snapshot the DM's participants into Listed; outsiders cannot see them until shared.
    assert read(api, fid, 'cara-test').status_code == 404
    # A human page maintainer owns the page's explicit audience and can share it with Cara directly.
    edit(api, fid, {'people': ['cara']})
    assert read(api, fid, 'cara-test').status_code == 200
    assert read(api, fid, 'ben-test').status_code == 200
    assert read(api, fid, attempt['token']).status_code == 200
    assert sql(api, f"SELECT id FROM bot_files WHERE id='{fid}'", 'ben-test') == [[fid]]
    assert (
        len(sql(api, f"SELECT detail FROM events WHERE target='{fid}' AND action='page.access_changed'", 'ben-test'))
        == 1
    )
    edit(api, fid, {'everyone': False})
    assert read(api, fid, 'cara-test').status_code == 404
    assert read(api, fid, 'ben-test').status_code == 200
    assert read(api, fid, attempt['token']).status_code == 200


def test_a_person_above_the_maintainer_can_see_and_change_the_audience(api):
    fid, _ = promoted(api)
    edit(api, fid, {'everyone': False})
    assert read(api, fid, 'cara-test').status_code == 404
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:cara' WHERE bot='ops'")
    shown = read(api, fid, 'cara-test')
    assert shown.status_code == 200 and shown.json()['can_manage']
    edit(api, fid, None, token='cara-test')


def test_counsel_cannot_copy_a_restricted_page_into_its_task_context(api, monkeypatch):
    from backend import counsel
    from backend.store import Problem

    fid, _ = promoted(api)
    edit(api, fid, {'people': ['ben']})
    monkeypatch.setattr(counsel, 'available', lambda c: True)
    with pytest.raises(Problem) as refused:
        counsel.prepare(
            api.app.state.store,
            api.app.state.auth,
            Identity('human:ben', 'human', 'ben@acme.example'),
            api.app.state.blobs,
            counsel.RuleRead(file_id=fid, source_id='acme'),
        )
    assert refused.value.status == 403


def test_linking_a_restricted_page_to_a_readable_task_never_widens_it(api):
    fid, _ = promoted(api)
    tid = post(api, 'tasks', {'owner': 'ops', 'title': 'Linked work', 'body': 'Plan', 'private': False})['id']
    post(api, 'pages/' + fid + '/links', {'target': 'task:' + tid, 'role': 'related'})
    assert fid in api.get('/api/v2/pages?task=' + tid, headers=headers('cara-test')).text
    edit(api, fid, {'people': ['ben']})
    for path in ('pages?task=' + tid, 'files?task=' + tid):
        response = api.get('/api/v2/' + path, headers=headers('cara-test'))
        assert response.status_code == 200, response.text
        assert fid not in response.text
    assert read(api, fid, 'cara-test').status_code == 404
    post(api, 'pages/' + fid + '/links', {'target': 'task:' + tid, 'role': 'related'}, token='cara-test', expected=404)
    edit(api, fid, None)
    assert fid in api.get('/api/v2/pages?task=' + tid, headers=headers('cara-test')).text


def test_counsel_read_grant_cannot_validate_a_quote_outside_the_page_audience(api, monkeypatch):
    from backend import counsel
    from backend.store import H, Problem

    fid, _ = promoted(api)
    edit(api, fid, {'people': ['ben']})
    monkeypatch.setattr(counsel, 'run_read', lambda c, who: {'file_id': fid, 'version': 1})
    monkeypatch.setattr(counsel, 'version_text', lambda *a: pytest.fail('read a page outside the audience'))
    with api.app.state.store.read() as c:
        with pytest.raises(Problem) as refused:
            counsel.check_cite(
                c,
                api.app.state.auth,
                Identity('bot:' + H.RULES_OWNER, 'bot', attempt_id='read-turn'),
                api.app.state.blobs,
                {'file_id': fid, 'version': 1, 'quote': 'Pipeline grew'},
            )
    assert refused.value.status == 404


def test_bot_co_ownership_does_not_disclose_page_audience_history(api):
    fid, _ = promoted(api)
    edit(api, fid, {'people': ['ben']})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET bot_owners=? WHERE bot='ops'", (json.dumps(['cara']),))
    assert read(api, fid, 'cara-test').status_code == 404
    assert (
        sql(api, f"SELECT detail FROM events WHERE target='{fid}' AND action='page.access_changed'", 'cara-test') == []
    )


# Copied text, runner context and metadata stay revoked across edits, deletion and retries.
def assert_placeholder(value, label, fid):
    text = json.dumps(value)
    assert label in text, text
    for secret in (fid, "Audience secret", "weekly.html", '"size"'):
        assert secret not in text, (secret, text)


def test_counsel_edit_then_narrow_scrubs_history_comments_results_and_sse(api):
    org(api)
    counsel_on(api)
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["cara"], "bots": [H.RULES_OWNER]})
    tid = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="cara-test")["task_id"]
    task = get(api, "tasks/" + tid, token="cara-test")["task"]
    original = task["request"]["text"]  # what Cara asked: the task's first message, the document fenced in it
    assert "42 deals" in original
    changed = {
        "note": "The document says 42 deals.",
        "version": task["version"],
    }
    post(api, "tasks/" + tid, changed, token="cara-test", key="edit-page-copy")
    machine, attempt = counsel_run(api)
    aid = attempt["id"]
    with api.app.state.store.transaction() as c:  # what its run said on the task (a comment from before the turn's end)
        H.task_comment(c, "bot:" + attempt["bot"], tid, "The document reports 42 deals.", wake=False)
    output = [
        {"seq": 1, "kind": "message", "payload": {"text": original}},
        {"seq": 2, "kind": "delta", "payload": {"text": original}},
    ]
    post(api, f"attempts/{aid}/events", {"events": output}, token=machine["token"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET checkpoint=? WHERE id=?", (original, tid))
        c.execute(
            "UPDATE attempts SET result=?,final_text=?,summary=? WHERE id=?",
            (json.dumps({"text": original, "outcome": "completed"}), original, original, aid),
        )
        receipt = c.execute(
            "SELECT key FROM idempotency WHERE operation='/api/v2/jobs/claim' "
            "AND json_extract(response,'$.attempt.id')=?",
            (aid,),
        ).fetchone()[0]
        c.execute(
            "UPDATE idempotency SET response=json_set(response,'$.attempt.deferred',?,'$.attempt.task.resume_json',?) "
            "WHERE operation='/api/v2/jobs/claim' AND key=?",
            (original, json.dumps({"text": original}), receipt),
        )
        before = events.latest(c)
    edit(api, fid, {"people": ["cara"]})
    result = get(api, "tasks/" + tid, token="cara-test")
    assert result["task"]["request"]["text"] == counsel.REMOVED_PAGE
    assert result["events"] and "42 deals" not in json.dumps(result)
    replay = post(api, "tasks/" + tid, changed, token="cara-test", key="edit-page-copy")
    assert "42 deals" not in json.dumps(replay)
    replay = post(api, "jobs/claim", {"bot": None, "start_places": True}, token=machine["token"], key=receipt)
    assert "42 deals" not in json.dumps(replay)
    with api.app.state.store.read() as c:
        delivered, cursor, reset, _ = events.read(
            c,
            api.app.state.auth,
            Identity("human:cara", "human", "cara@acme.example"),
            before,
            topics=("tasks", "messages", "runs"),
        )
        assert reset and not delivered  # SSE tells the client to discard its old snapshot.
        for table, where, args in (
            ("history_events", "subject_type='task' AND subject_id=?", (tid,)),
            ("messages", "conversation_id=?", (result["task"]["conversation_id"],)),
            ("attempts", "id=?", (aid,)),
            ("attempt_events", "attempt_id=?", (aid,)),
        ):
            saved = [dict(r) for r in c.execute(f"SELECT * FROM {table} WHERE {where}", args)]
            assert "42 deals" not in json.dumps(saved), (table, saved)
    # Output already in flight must not restore the copied text after the transaction scrubbed it.
    post(api, f"attempts/{aid}/events", {"events": output}, token=machine["token"])
    post(
        api,
        f"attempts/{aid}/events",
        {"events": [{"seq": 3, "kind": "message", "payload": {"text": original}}]},
        token=machine["token"],
    )
    post(
        api,
        f"attempts/{aid}/complete",
        {"outcome": "completed", "last_seq": 3, "text": original},
        token=machine["token"],
    )
    assert "42 deals" not in json.dumps(get(api, "tasks/" + tid, token="cara-test"))
    with api.app.state.store.read() as c:
        delivered, _, reset, _ = events.read(
            c,
            api.app.state.auth,
            Identity("human:cara", "human", "cara@acme.example"),
            cursor,
            topics=("messages", "runs"),
        )
        assert not reset and "42 deals" not in json.dumps(delivered)


def test_archived_bot_matches_no_explicit_or_nested_group_audience_and_no_signed_url(api):
    legal = send(api, "POST", "groups", {"name": "Legal"})["id"]
    contracts = send(api, "POST", "groups", {"name": "Contracts", "parent": legal, "add": {"bots": ["finance"]}})["id"]
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["cara"], "teams": [legal]})
    api.app.state.store.settings.visual_origin = "https://visuals.acme.example"
    who = Identity("human:cara", "human", "cara@acme.example", task_actor="bot:finance")
    with api.app.state.store.read() as c:
        src = visuals.src_for(api.app, api.app.state.store.settings, c, who, fid, 1)
    assert src and api.get(src).status_code == 200
    with api.app.state.store.transaction() as c:
        from backend.settings_admin import archive_bot

        archive_bot(c, "human:ana", "finance")
    with api.app.state.store.read() as c:
        bot = Identity("bot:finance", "bot")
        for audience in ({"everyone": True}, {"bots": ["finance"]}, {"teams": [contracts]}, {"teams": [legal]}):
            assert not teammate_access.in_audience(c, bot, audience, api.app.state.auth)
        assert visuals.token_reader(c, api.app.state.auth, "bot:finance") is None
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        assert not files.file_visible(c, api.app.state.auth, who, row, {})
    assert api.get(src).status_code == 404


@pytest.mark.parametrize("retry", [False, True], ids=["claim", "cached-claim"])
def test_runner_claim_scrubs_message_history_and_stored_refs(api, retry):
    machine, attempt = turn(api)
    tid = post(api, "tasks", {"owner": "finance", "title": "Review the plan", "body": "Review", "private": False})["id"]
    fid = page(api, attempt, task=tid, title="Audience secret").json()["page"]["file_id"]
    with api.app.state.store.transaction() as c:
        cid = H.task(c, tid)["conversation_id"]
        # The wake the claim hands the bot: the first message after the task's request.
        row = c.execute(
            "SELECT id,refs FROM messages WHERE conversation_id=? AND json_extract(refs,'$.request') IS NULL "
            "ORDER BY rowid LIMIT 1",
            (cid,),
        ).fetchone()
        refs = H._json(row["refs"], {})
        refs["attachments"] = [
            {
                "file_id": fid,
                "ref": fid + "@1",
                "version": 1,
                "kind": "page",
                "title": "Audience secret",
                "name": "weekly.html",
                "size": 123,
            }
        ]
        refs["page"] = {"path": "#/page/" + fid, "title": "Audience secret"}
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps(refs), row["id"]))
    assign(api, machine, "finance")
    ready(api, machine, ["ops", "finance"])
    if retry:
        initial = claim(api, machine, "finance", key="page-ref-claim")
        assert fid in json.dumps(initial)
    edit(api, fid, {"people": ["ben"]})
    attempt = claim(api, machine, "finance", key="page-ref-claim")
    for value in (attempt["message"]["refs"], json.loads(attempt["message"]["refs_json"]), attempt["history"]):
        assert_placeholder(value, "A page you can't open", fid)
    assert json.loads(attempt["message"]["refs_json"]) == attempt["message"]["refs"]


def test_deleted_page_refs_stay_scrubbed_for_everyone_and_events_stay_denied(api):
    tid = post(api, "tasks", {"owner": "ops", "title": "Review attachment", "body": "Review", "private": False})["id"]
    _, attempt = turn(api, who="ana-test")
    fid = page(api, attempt, task=tid, title="Audience secret").json()["page"]["file_id"]
    comment = post(
        api, f"tasks/{tid}/comments", {"text": "Review this", "attachments": [fid + "@1"]}, token="ben-test"
    )["comment"]
    edit(api, fid, {"people": ["ben"]})
    who = Identity("human:cara", "human", "cara@acme.example")
    with api.app.state.store.transaction() as c:
        H.event(c, "human:ben", "message.visual", tid, {"file": fid, "version": 1, "kind": "page"})
        event = dict(
            c.execute(
                "SELECT * FROM events WHERE action='message.visual' AND target=? ORDER BY rowid DESC", (tid,)
            ).fetchone()
        )
        assert not files.page_event_readable(c, api.app.state.auth, who, tid, event["detail"])
    api.app.state.blobs._fresh.clear()
    deleted = api.delete("/api/v2/files/" + fid, headers=headers("ana-test"))
    assert deleted.status_code == 200, deleted.text
    for person in ("ana", "ben", "cara"):
        who = Identity("human:" + person, "owner" if person == "ana" else "human", person + "@acme.example")
        with api.app.state.store.read() as c:
            assert c.execute("SELECT deleted_at FROM pages WHERE file_id=?", (fid,)).fetchone()[0]
            refs = H.message(c, comment["id"])["refs"]
            assert_placeholder(files.readable_page_refs(c, api.app.state.auth, who, refs), "A deleted page", fid)
            shown = visuals.decorate(c, who, api.app.state.files, b"test", "", [{"refs": refs}])
            assert_placeholder(shown, "A deleted page", fid)
            assert not files.page_event_readable(c, api.app.state.auth, who, tid, event["detail"])
        query = f"SELECT detail FROM events WHERE target='{tid}' AND action='message.visual'"
        shown = api.post("/api/v2/sql", json={"sql": query}, headers=headers(person + "-test"))
        assert shown.status_code == 200 and shown.json()["rows"] == [], (person, shown.text)
        assert_placeholder(get(api, "messages/" + comment["id"], token=person + "-test"), "A deleted page", fid)


def test_assistant_page_links_use_the_shared_recognizer_on_all_transports(api):
    fid, _ = promoted(api)
    assistant_room = room(api, "cara-test")["room_id"]
    message = post(
        api,
        "assistant/messages",
        {"text": "Review this page", "page": {"path": "#/page/" + fid, "title": "Audience secret"}},
        token="cara-test",
    )["message"]
    edit(api, fid, {"people": ["ben"]})
    who = Identity("human:cara", "human", "cara@acme.example")
    forms = [
        fid,
        fid + "@1",
        "page:" + fid,
        "#/page/" + fid,
        "https://acme.example/app/#/page/" + fid,
        "https://acme.example/#/page/" + fid + "?version=1",
        "/api/v2/pages/" + fid,
    ]
    with api.app.state.store.read() as c:
        for value in forms:
            assert files.page_references(value) == {fid}
            assert_placeholder(
                files.readable_page_refs(
                    c, api.app.state.auth, who, {"page": {"path": value, "title": "Audience secret"}}
                ),
                "A page you can't open",
                fid,
            )
        timeline = threads.timeline(c, threads.Viewer(api.app.state.auth, who), assistant_room)
        assert_placeholder(timeline, "A page you can't open", fid)
    with api.app.state.store.transaction() as c:
        before = events.latest(c)
        c.execute("UPDATE messages SET body='Review this page now',revision=revision+1 WHERE id=?", (message["id"],))
    shared = events.Hydrated()
    for actor in ("cara", "ben", "cara"):
        viewer = Identity("human:" + actor, "human", actor + "@acme.example")
        with api.app.state.store.read() as c:
            delivered, _, reset, _ = events.read(
                c, api.app.state.auth, viewer, before, topics=("messages",), shared=shared
            )
        if actor == "cara":
            assert not reset
            assert_placeholder(delivered, "A page you can't open", fid)
    assert_placeholder(get(api, "messages/" + message["id"], token="cara-test"), "A page you can't open", fid)
    machine = runner(api)
    assign(api, machine, "assistant")
    ready(api, machine, ["assistant"])
    attempt = claim(api, machine, "assistant")
    assert_placeholder(attempt["message"], "A page you can't open", fid)
    assert_placeholder(attempt["history"], "A page you can't open", fid)


def test_pin_positions_are_dense_and_headers_do_not_name_hidden_items(api):
    _, attempt = turn(api)
    ids = []
    for i in range(3):
        fid = page(api, attempt, name=f"pinned-{i}.html", title=f"Pinned page {i}").json()["page"]["file_id"]
        response = api.patch("/api/v2/files/" + fid, json={"promote": True}, headers=headers("ben-test"))
        assert response.status_code == 200, response.text
        edit(api, fid, {"everyone": True})
        ids.append(fid)
    for fid in ids:
        post(api, "pins", {"place": "bot:ops", "item": "page:" + fid})
    edit(api, ids[1], {"people": ["ben"]})
    response = api.get("/api/v2/places/bot:ops", headers=headers("cara-test"))
    assert response.status_code == 200, response.text
    pins = response.json()["pins"]
    assert [p["position"] for p in pins] == [4, 5]  # after the four built-ins, counting only what Cara sees
    assert [p["item"] for p in pins] == ["page:" + ids[0], "page:" + ids[2]]
    assert ids[1] not in response.text
    assert "hidden" not in str(response.headers).lower()
    names = [part.strip().split(";", 1)[0] for part in response.headers["server-timing"].split(",")]
    edit(api, ids[1], None)
    restored = api.get("/api/v2/places/bot:ops", headers=headers("cara-test"))
    assert [p["position"] for p in restored.json()["pins"]] == [4, 5, 6]
    assert names == [part.strip().split(";", 1)[0] for part in restored.headers["server-timing"].split(",")]


# Page provenance survives deletion, revocation, legacy blob records and denied scan boundaries.
def test_deletion_retains_denials_for_counsel_copies_and_citations(api):
    org(api)
    counsel_on(api)
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["cara"], "bots": [H.RULES_OWNER]})
    tid = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="cara-test")["task_id"]
    cite = {"file_id": fid, "version": 1, "quote": "Pipeline grew to 42 deals."}
    outsider = Identity("bot:finance", "bot")
    with api.app.state.store.read() as c:
        assert not H.task_private_readable(c, outsider.actor, H.task(c, tid))
        assert org_rules._cite(c, api.app.state.auth, outsider, cite) == {"hidden": True}
    response = api.delete("/api/v2/files/" + fid, headers=headers())
    assert response.status_code == 200, response.text
    with api.app.state.store.read() as c:
        tombstone = c.execute("SELECT * FROM pages WHERE file_id=?", (fid,)).fetchone()
        assert tombstone["deleted_at"] and json.loads(tombstone["audience"])["people"] == ["cara"]
        assert not c.execute("SELECT 1 FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()
        assert fid in {r["file_id"] for r in counsel.page_copies(c).values()}
        assert H.task(c, tid)["body"] == counsel.REMOVED_PAGE
        assert not H.task_private_readable(c, outsider.actor, H.task(c, tid))
        for viewer in (outsider, Identity("human:cara", "human"), Identity("human:ana", "owner")):
            assert not counsel.page_copy_readable(c, counsel.page_copies(c)[tid], viewer)
            assert org_rules._cite(c, api.app.state.auth, viewer, cite) == {"removed": True, "label": "A deleted page"}
            assert files.readable_page_refs(c, api.app.state.auth, viewer, cite) == {
                "removed": True,
                "label": "A deleted page",
            }
    denied = api.get("/api/v2/tasks/" + tid, headers=headers("cara-test"))
    assert denied.status_code == 404 and "42 deals" not in denied.text


def test_native_and_runner_gate_recheck_askers_inherited_read(api):
    org(api)
    counsel_on(api)
    fid, _ = promoted(api)
    # Pre-migration inherited page (audience IS NULL) keeps live container checks on Rules Owner copies too.
    edit(api, fid, None)
    tid = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="cara-test")["task_id"]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ben"]}, write={"everyone": True})
    with api.app.state.store.read() as c:
        task = H.task(c, tid)
        assert "42 deals" in H.task_words(c, tid)  # Queued text must be gated even before any scrubber runs.
        copied = counsel.page_copies(c)[tid]
        assert not counsel.page_copy_readable(c, copied, auth=api.app.state.auth)
        assert not counsel.page_copy_readable(c, copied)
        assert not H.task_private_readable(c, "bot:" + H.RULES_OWNER, task)
        assert not bot_reads_task(c, "bot:" + H.RULES_OWNER, task)
    denied = api.get("/api/v2/tasks/" + tid, headers=headers("counsel-test"))
    assert denied.status_code in (403, 404) and "42 deals" not in denied.text


def test_same_name_outsider_upload_creates_separate_file(api):
    _, attempt = turn(api)
    tid = post(api, "tasks", {"owner": "ops", "title": "Shared review", "body": "Review", "private": False})["id"]
    fid = page(api, attempt, task=tid, title="Audience secret").json()["page"]["file_id"]
    with api.app.state.store.read() as c:
        original = dict(c.execute("SELECT * FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone())
    edit(api, fid, {"people": ["ben"]})
    made = post(api, f"tasks/{tid}/files", {"name": "weekly.html", "text": "An independent upload"}, token="cara-test")
    assert made["file_id"] != fid and made["version"] == 1 and fid not in json.dumps(made)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT current_version FROM bot_files WHERE id=?", (fid,)).fetchone()[0] == 1
        assert dict(c.execute("SELECT * FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()) == original


def test_raw_task_attachments_and_blob_history_are_scrubbed_after_narrowing(api):
    _, attempt = turn(api)
    tid = post(api, "tasks", {"owner": "ops", "title": "Shared review", "body": "Review", "private": False})["id"]
    fid = page(api, attempt, task=tid, title="Audience secret").json()["page"]["file_id"]
    question = post(api, f"tasks/{tid}/comments", {"text": "Review", "attachments": [fid + "@1"]})["comment"]
    with api.app.state.store.transaction() as c:
        version = c.execute("SELECT * FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()
        blob = dict(c.execute("SELECT * FROM blobs WHERE id=?", (version["blob_id"],)).fetchone())
        c.execute("INSERT OR IGNORE INTO task_assets VALUES(?,?)", (tid, blob["id"]))
        from backend.files import file_added

        file_added(c, Identity("bot:ops", "bot"), tid, blob, 1)
    edit(api, fid, {"people": ["ben"]})
    for path in ("tasks/" + tid, "tasks", "tasks/" + tid + "/comments", "messages/" + question["id"]):
        result = get(api, path, token="cara-test")
        for secret in (fid, blob["id"], "Audience secret", "weekly.html", version["digest"]):
            assert secret not in json.dumps(result), (path, secret, result)
    with api.app.state.store.read() as c:
        who = Identity("human:cara", "human", "cara@acme.example")
        record = dict(
            c.execute(
                "SELECT * FROM events WHERE action='task.file' AND target=? ORDER BY rowid DESC", (tid,)
            ).fetchone()
        )
        assert not files.page_event_readable(c, api.app.state.auth, who, tid, record["detail"])
    query = f"SELECT detail FROM events WHERE target='{tid}' AND action='task.file'"
    shown = api.post("/api/v2/sql", json={"sql": query}, headers=headers("cara-test"))
    assert shown.status_code == 200 and shown.json()["rows"] == [], shown.text
    with api.app.state.store.read() as c:
        for identity in (
            blob["id"],
            blob["id"] + "@1",
            fid + "@1",
            "/api/v2/files/" + blob["id"],
            "/api/v2/files/" + fid + "/versions/1",
            "/api/v2/files/" + blob["id"] + "/thumb?v=1",
            "/api/v2/files/" + fid + "/poster?v=1",
            version["digest"],
        ):
            assert files.page_references(identity, c) == {fid}
    query = "SELECT * FROM history_events WHERE subject_id='" + tid + "' AND kind='file'"
    assert post(api, "sql", {"sql": query}, token="cara-test")["rows"] == []


def test_encrypted_cursor_passes_five_thousand_hidden_rows(api):
    fid, _ = promoted(api)
    stamp = "2099-09-09T09:09:09.999999Z"
    with api.app.state.store.transaction() as c:
        for number in range(5000):
            hidden = "file-" + format(number, "024x")
            c.execute(
                "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,first_activity_at,last_activity_at) "
                "VALUES(?,'ops','bot',?,'Hidden folio','page','text/html','tico_blob',1,?,?)",
                (hidden, hidden, stamp, stamp),
            )
            c.execute(
                "INSERT INTO pages(file_id,audience,created_at,updated_at) VALUES(?,?,?,?)",
                (hidden, json.dumps({"people": ["ben"]}), stamp, stamp),
            )
    for endpoint in ("files", "pages"):
        first = get(api, endpoint, token="cara-test")
        assert first[endpoint] == [] and first["has_more"], endpoint
        raw = base64.urlsafe_b64decode(first["next_cursor"])
        assert b"file-" not in raw and stamp.encode() not in raw, endpoint
        second = get(api, endpoint + "?cursor=" + first["next_cursor"], token="cara-test")
        assert fid in json.dumps(second[endpoint]) and not second["has_more"], endpoint
        invalid = first["next_cursor"][:-8] + "AAAAAAAA"
        refused = api.get("/api/v2/" + endpoint, params={"cursor": invalid}, headers=headers("cara-test"))
        assert refused.status_code == 422, endpoint


@pytest.mark.slow
@pytest.mark.parametrize("disabled_guard", [None])
def test_restricted_page_leak_matrix_across_stored_shapes_transports_and_deletion(
    api, live, monkeypatch, disabled_guard
):
    """One canary follows every persisted attachment form through both outsider identities and a real SSE socket."""
    from backend.tests.helpers.api import assign, ready, runner
    from backend.tests.helpers.assistant import room
    from backend.tests.helpers.events import ready as stream_ready
    from backend.tests.helpers.file_reviews import answer as review_answer
    from backend.tests.helpers.file_reviews import approved
    from backend.tests.helpers.file_reviews import ask as review_ask

    org(api)
    counsel_on(api)
    reader = post(api, "access/humans", {"name": "Reader", "email": "reader@acme.example"})
    assert reader["person"] == "reader"
    api.app.state.store.settings.test_identities["reader-test"] = Identity(
        "human:reader", "human", "reader@acme.example"
    )
    _, attempt = turn(api)
    tid = post(
        api,
        "tasks",
        {"owner": "finance", "title": "Review folios", "body": "Review", "private": False},
        token="ops-test",
    )["id"]
    name, title = "canary-folio-private.html", "Canary folio confidential"
    document = b"<html><body><p>Canary confidential quote.</p></body></html>"
    made = page(api, attempt, task=tid, name=name, title=title, data=document)
    assert made.status_code == 200, made.text
    fid = made.json()["page"]["file_id"]
    ordinary = page(api, attempt, task=tid, name="ordinary.html", title="Ordinary folio", data=HTML).json()["page"][
        "file_id"
    ]
    comment = post(
        api, f"tasks/{tid}/comments", {"text": "Review the folio", "attachments": [fid + "@1"]}, token="cara-test"
    )["comment"]
    assistant = post(
        api,
        "assistant/messages",
        {"text": "Review folio", "page": {"path": "#/page/" + fid, "title": title}},
        token="cara-test",
    )["message"]
    assistant_room = room(api, "cara-test")["room_id"]
    post(api, "pins", {"place": "bot:ops", "item": "page:" + fid})
    read_task = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="reader-test")["task_id"]
    rule = post(
        api,
        "rules",
        {
            "kind": "external",
            "text": "Check the folio before publishing.",
            "who": {"everyone": True},
            "source_id": source(api),
            "cite": {"file_id": fid, "version": 1, "quote": "Canary confidential quote."},
        },
    )
    rid = rule["id"]
    # The copy is company-visible so its task boundary cannot mask the page audience guard.
    read_version = get(api, "tasks/" + read_task, token="reader-test")["task"]["version"]
    post(api, "tasks/" + read_task, {"version": read_version, "private": False}, token="reader-test")
    assert "Canary confidential quote." in json.dumps(get(api, "tasks/" + read_task, token="cara-test"))
    # A bound OK of the folio, asked of the reader: its preview names the file, so it follows the page's audience. It
    # shows only to the OK's parties (task_asks.may_see): the reader sees it; Cara, who reads the task, never does.
    file_ok = review_ask(api, "ops-test", [{"file": fid}], on="reader", parent=tid, question="Is the folio ready?")
    review_answer(api, file_ok, "Approve", token="reader-test")
    assert fid in json.dumps(get(api, "oks/" + file_ok["requirement_id"], token="reader-test"))
    get(api, "oks/" + file_ok["requirement_id"], token="cara-test", expected=404)
    assert fid in json.dumps(get(api, f"tasks/{tid}/comments", token="cara-test"))
    # Version uploads and blob archives use the same production writers as the task's Files panel.
    uploaded = post(api, f"tasks/{tid}/files", {"name": name, "text": document.decode() + "<p>Revised</p>"})
    assert uploaded["file_id"] == fid and uploaded["version"] == 2
    with api.app.state.store.read() as c:
        version = dict(c.execute("SELECT * FROM bot_file_versions WHERE file_id=? AND version=1", (fid,)).fetchone())
        second_blob = c.execute(
            "SELECT blob_id FROM bot_file_versions WHERE file_id=? AND version=2", (fid,)
        ).fetchone()[0]
        bid = version["blob_id"]
        cid = H.task(c, tid)["conversation_id"]
        canary_size = version["size"]
        secrets = (
            fid,
            bid,
            second_blob,
            title,
            name,
            fid + "@1",
            version["digest"],
            version["source_digest"],
            "Canary confidential quote.",
        )
    api.app.state.store.settings.visual_origin = "https://visuals.acme.example"
    signed = get(api, "pages/" + fid, token="cara-test")["page"]["src"]
    assert api.get(signed).status_code == 200
    # Before restriction all these are ordinary task references, including the no-audience control page.
    for token in ("cara-test", "finance-test", "reader-test", "ben-test"):
        assert fid in json.dumps(get(api, "pages/" + fid, token=token))
        assert ordinary in json.dumps(get(api, "pages/" + ordinary, token=token))
    edit(api, fid, {"people": ["reader"], "bots": [H.RULES_OWNER]})
    for token in ("reader-test", "ben-test", attempt["token"]):
        assert fid in json.dumps(get(api, "pages/" + fid, token=token))
    archived = api.patch("/api/v2/files/" + second_blob, json={"archived": True}, headers=headers())
    assert archived.status_code == 200, archived.text
    machine = runner(api)
    assign(api, machine, "finance")
    ready(api, machine, ["finance"])
    # Finish the assignment notice so the measured runs start from comments and can receive steering inputs.
    warmup = post(
        api, "jobs/claim", {"bot": "finance", "start_places": True}, token=machine["token"], key="matrix-assignment"
    )["attempt"]
    if warmup:
        post(api, f"attempts/{warmup['id']}/started", {"thread_id": "matrix-warmup"}, token=machine["token"])
        post(
            api,
            f"attempts/{warmup['id']}/complete",
            {"outcome": "completed", "text": "Ready to review", "last_seq": 0},
            token=machine["token"],
        )
    post(api, f"tasks/{tid}/comments", {"text": "Start the review", "delivery": "steer", "to": "bot:finance"})
    failures = []
    claimed_ids = []
    if disabled_guard == "audience":
        monkeypatch.setattr(files, "page_audience_visible", lambda *args, **kwargs: True)

    def clean(label, value):
        serialized = json.dumps(value, default=str)
        found = [secret for secret in secrets if secret and secret in serialized]

        # A short document's byte count can occur inside unrelated ids and timestamps.
        def exposes_size(part):
            if isinstance(part, dict):
                return any(
                    str(k).lower() in ("size", "bytes", "content-length")
                    and str(v) == str(canary_size)
                    or exposes_size(v)
                    for k, v in part.items()
                )
            if isinstance(part, list):
                return any(exposes_size(v) for v in part)
            if isinstance(part, str) and part.startswith(("{", "[")):
                return exposes_size(H._json(part, None))
            return False

        if exposes_size(value):
            found.append("size=" + str(canary_size))
        if found:
            failures.append((label, found))

    def response(label, result):
        if result.status_code not in (200, 403, 404):
            failures.append((label, result.status_code, result.text))
        clean(label, {"body": result.text, "headers": dict(result.headers)})

    common = [
        "pages",
        "pages?ids=" + fid,
        "pages?task=" + tid,
        "pages/" + fid,
        "files",
        "files?kind=page",
        "files?task=" + tid,
        "files/search?q=Canary",
        "files/search?q=Canary&kind=page",
        "bots/ops/files",
        "tasks",
        "tasks?owner=finance",
        "tasks/" + tid,
        "tasks/" + read_task,
        "tasks/" + tid + "/files",
        "tasks/" + tid + "/comments",
        "tasks/" + tid + "/answers",
        "tasks/" + tid + "/tree",
        "oks/" + file_ok["requirement_id"],
        "tasks/" + tid + "/links",
        "places/bot:ops",
        "messages/" + comment["id"],
        "messages/" + assistant["id"],
        "conversations",
        "conversations/" + cid + "/messages",
        "conversations/" + cid + "/outline",
        "threads",
        "threads/search?q=Review",
        "threads/search?q=Canary",
        "context/search?q=Canary",
        "rule-holds",
        "threads/" + cid,
        "threads/" + cid + "/timeline",
        "threads/" + cid + "/members",
        "rules?status=any",
        "rules/" + rid,
        "rules/counts",
        "bots/ops/rules",
        "bots/finance/rules",
        "audit",
        "needs-you",
        "needs-you/summary",
        "updates",
        "inbox",
        "status",
        "live/brief",
        "bots/ops/history",
        "bots/finance/history",
        "bots/ops/turns",
        "bots/finance/turns",
        "threads/catch-up",
        "threads/rail",
        "threads/browse",
        "threads/home/bot:finance",
    ]
    for ident in (fid, bid):
        common.extend(
            "files/" + ident + suffix
            for suffix in ("", "/meta", "/versions", "/versions/1", "/activity", "/thumb", "/poster")
        )
    sql_queries = [
        "SELECT * FROM " + table
        for table in (
            "bot_files",
            "bot_file_versions",
            "blobs",
            "messages",
            "events",
            "history_events",
            "task_assets",
            "task_file_reviews",
        )
    ]
    for deleted in (False, True):
        if deleted:
            removed = api.delete("/api/v2/files/" + fid, headers=headers())
            assert removed.status_code == 200, removed.text
        state = "deleted" if deleted else "restricted"
        for token, who in (
            ("cara-test", Identity("human:cara", "human", "cara@acme.example")),
            ("finance-test", Identity("bot:finance", "bot", agent="test")),
        ):
            for path in common:
                response(state + ":" + token + ":" + path, api.get("/api/v2/" + path, headers=headers(token)))
            for ident in (fid, bid):
                for suffix in ("", "/versions/1", "/thumb", "/poster"):
                    result = api.head("/api/v2/files/" + ident + suffix, headers=headers(token))
                    if result.status_code not in (403, 404, 405):
                        failures.append((state + ":HEAD:" + token + ":" + suffix, ["HTTP " + str(result.status_code)]))
                    clean(state + ":HEAD:" + token + ":" + suffix, dict(result.headers))
            for query in sql_queries:
                response(
                    state + ":" + token + ":" + query,
                    api.post("/api/v2/sql", json={"sql": query}, headers=headers(token)),
                )
            response(
                state + ":claim rejected:" + token, api.post("/api/v2/jobs/claim", json={}, headers=headers(token))
            )
            if token == "cara-test":
                for path in ("assistant", "assistant/decisions", "threads/" + assistant_room + "/timeline"):
                    response(state + ":" + path, api.get("/api/v2/" + path, headers=headers(token)))
            # A new committed message exercises task/list/message hydration on the same event stream as the app.
            with api.app.state.store.read() as c:
                before = events.latest(c)
            marker = post(api, f"tasks/{tid}/comments", {"text": "Visibility marker " + state})["comment"]["id"]
            wanted = "messages,threads" if who.role == "bot" else "tasks,messages,bots,runs"
            stream = live(token, "?topics=" + wanted + "&after=" + str(before))
            assert stream.status == 200
            stream_ready(stream)
            stream.until(lambda frame: frame["event"] == "messages" and frame["data"].get("id") == marker)
            clean(state + ":SSE:" + token, {"frames": stream.seen, "headers": stream.response.getheaders()})
            stream.close()
            with api.app.state.store.read() as c:
                delivered, _, _, _ = events.read(
                    c, api.app.state.auth, who, before, topics=("messages", "bots", "runs")
                )
                clean(state + ":events.read:" + token, delivered)
            assert ordinary in json.dumps(get(api, "pages/" + ordinary, token=token))
        response(state + ":signed visual", api.get(signed))
        claimed = api.post(
            "/api/v2/jobs/claim",
            json={"bot": "finance", "start_places": True},
            headers=headers(machine["token"], "matrix-claim-" + state),
        )
        response(state + ":runner claim", claimed)
        active = claimed.json().get("attempt")
        assert active and active["id"] not in claimed_ids, claimed.text
        aid = active["id"]
        claimed_ids.append(aid)
        post(api, f"attempts/{aid}/started", {"thread_id": "matrix-" + state}, token=machine["token"])
        steer = post(
            api,
            f"tasks/{tid}/comments",
            {
                "text": "Check remaining attachments",
                "attachments": [(ordinary if deleted else fid) + "@1"],
                "delivery": "steer",
                "to": "bot:finance",
            },
        )["comment"]["id"]
        inputs = api.post(f"/api/v2/attempts/{aid}/inputs", json={}, headers=headers(machine["token"]))
        response(state + ":attempt inputs", inputs)
        assert inputs.status_code == 200 and steer in [m["id"] for m in inputs.json()["messages"]], inputs.text
        post(
            api,
            f"attempts/{aid}/complete",
            {"outcome": "completed", "text": "Checked", "last_seq": 0},
            token=machine["token"],
        )
        if not deleted:
            post(
                api,
                f"tasks/{tid}/comments",
                {"text": "Continue review after deletion", "delivery": "steer", "to": "bot:finance"},
            )
    if disabled_guard:
        assert any(isinstance(found, list) and set(found) & set(secrets) for _, found, *rest in failures), (
            "The matrix did not detect removal of " + disabled_guard
        )
        if disabled_guard == "audience":
            assert any(
                isinstance(found, list) and "tasks/" + read_task in label and "Canary confidential quote." in found
                for label, found, *rest in failures
            ), failures
    else:
        assert not failures, json.dumps(failures, indent=2)
    # Recreate exactly the original bytes in the same task: its live review stays answerable.
    monkeypatch.undo()
    recreated = page(api, attempt, task=tid, name=name, title="Replacement folio", data=document)
    assert recreated.status_code == 200, recreated.text
    replacement = recreated.json()["page"]["file_id"]
    assert replacement != fid
    # The bot has one ask on the task (C15): it withdraws the given, unused OK of the deleted folio before asking again.
    withdrawn = api.request(
        "DELETE",
        f"/api/v2/tasks/{tid}/asks/{file_ok['requirement_id']}",
        json={"why": "The folio was deleted"},
        headers=headers("ops-test"),
    )
    assert withdrawn.status_code == 200, withdrawn.text
    remake = review_ask(api, "ops-test", [{"file": replacement}], on="ana", parent=tid, question="Is it ready?")
    review_answer(api, remake, "Approve")
    assert approved(api, "ana-test", file=replacement)["approved"] is True


def test_same_name_upload_never_adopts_deleted_page_bytes_retained_by_a_meeting(api):
    _, attempt = turn(api)
    tid = post(api, "tasks", {"owner": "ops", "title": "Retained review", "body": "Review", "private": False})["id"]
    fid = page(api, attempt, task=tid).json()["page"]["file_id"]
    with api.app.state.store.transaction() as c:
        bid = c.execute("SELECT blob_id FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()[0]
        c.execute("INSERT OR IGNORE INTO task_assets VALUES(?,?)", (tid, bid))
        meeting = H.new_id()
        c.execute(
            "INSERT INTO meetings(id,title,owner,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (meeting, "Retained source", "human:ben", '{}', H.now(), H.now()),
        )
        c.execute("INSERT INTO media_assets(meeting_id,blob_id,kind) VALUES(?,?,'attachment')", (meeting, bid))
    edit(api, fid, {"people": ["ben"]})
    assert api.delete("/api/v2/files/" + fid, headers=headers()).status_code == 200
    with api.app.state.store.read() as c:
        assert c.execute("SELECT 1 FROM blobs WHERE id=?", (bid,)).fetchone()
        assert not c.execute("SELECT 1 FROM bot_file_versions WHERE blob_id=?", (bid,)).fetchone()
    made = post(
        api, f"tasks/{tid}/files", {"name": "weekly.html", "text": "Independent replacement"}, token="cara-test"
    )
    assert made["version"] == 1 and made["file_id"] not in (fid, bid)
    assert fid not in json.dumps(made) and bid not in json.dumps(made)
    with api.app.state.store.read() as c:
        versions = c.execute("SELECT blob_id FROM bot_file_versions WHERE file_id=?", (made["file_id"],)).fetchall()
        assert len(versions) == 1 and versions[0][0] != bid


def test_pre_tombstone_deleted_html_never_reopens_saved_copies_or_citations(api):
    org(api)
    counsel_on(api)
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["cara"], "bots": [H.RULES_OWNER]})
    tid = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="cara-test")["task_id"]
    with api.app.state.store.read() as c:
        original = H.task(c, tid)["body"]
    assert api.delete("/api/v2/files/" + fid, headers=headers()).status_code == 200
    # The shape left by releases that removed the pages row and retained the copied task body.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM page_identities WHERE file_id=?", (fid,))
        c.execute("DELETE FROM pages WHERE file_id=?", (fid,))
        c.execute("UPDATE tasks SET body=? WHERE id=?", (original, tid))
    assert api.get("/api/v2/tasks/" + tid, headers=headers("cara-test")).status_code == 404
    with api.app.state.store.read() as c:
        assert not H.task_private_readable(c, "bot:finance", H.task(c, tid))
        cite = {"file_id": fid, "version": 1, "quote": "Pipeline grew to 42 deals."}
        for viewer in (Identity("human:cara", "human"), Identity("human:ana", "owner")):
            assert org_rules._cite(c, api.app.state.auth, viewer, cite) == {"removed": True, "label": "A deleted page"}
            assert files.readable_page_refs(c, api.app.state.auth, viewer, cite) == {
                "removed": True,
                "label": "A deleted page",
            }


def test_postal_scan_read_override_never_widens_a_page_audience(api, monkeypatch):
    from backend.modules.channels.mail import postal_mail

    org(api)
    _, attempt = turn(api)
    tid = post(api, "tasks", {"owner": "ops", "title": "Shared scan", "body": "Review", "private": False})["id"]
    fid = page(api, attempt, task=tid, title="Audience secret").json()["page"]["file_id"]
    edit(api, fid, {"people": ["ben"]})
    monkeypatch.setattr(postal_mail, "scan_access", lambda *args: True)
    for token in ("cara-test", "finance-test"):
        for suffix in ("", "?v=1", "/versions/1", "/meta"):
            response = api.get("/api/v2/files/" + fid + suffix, headers=headers(token))
            assert response.status_code == 404, response.text
            assert fid not in response.text and "Audience secret" not in response.text
    assert api.get("/api/v2/files/" + fid, headers=headers("ben-test")).status_code == 200


def test_blob_archive_history_keeps_the_page_id_for_old_filename(api):
    tid, attempt, fid = public_page(api)
    uploaded = page(api, attempt, page=fid, data=HTML + b"<p>Second version</p>").json()["page"]
    assert uploaded["file_id"] == fid and uploaded["version"] == 2
    with api.app.state.store.transaction() as c:
        bid = c.execute("SELECT blob_id FROM bot_file_versions WHERE file_id=? AND version=2", (fid,)).fetchone()[0]
        # A legacy task attachment can still refer to a page version by its blob id.
        c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES (?,?)", (tid, bid))
    assert (
        api.patch("/api/v2/files/" + fid, json={"title": "Renamed confidential draft"}, headers=headers()).status_code
        == 200
    )
    edit(api, fid, {"people": ["ben"]})
    archived = api.patch("/api/v2/files/" + bid, json={"archived": True}, headers=headers())
    assert archived.status_code == 200, archived.text
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT * FROM history_events WHERE subject_id=? AND kind='file' AND old='weekly.html'", (tid,)
        ).fetchone()
        assert json.loads(row["data"])["page_files"] == [fid]
    for token in ("cara-test", "finance-test"):
        assert "weekly.html" not in json.dumps(get(api, "tasks/" + tid, token=token)["events"])
        assert (
            post(
                api,
                "sql",
                {"sql": f"SELECT * FROM history_events WHERE subject_id='{tid}' AND kind='file'"},
                token=token,
            )["rows"]
            == []
        )


@pytest.mark.parametrize("ordinary", [False, True])
def test_identical_recreation_can_be_opened_and_reviewed(api, ordinary):
    tid, attempt, fid = public_page(api)
    edit(api, fid, {"people": ["ben"]})
    assert api.delete("/api/v2/files/" + fid, headers=headers()).status_code == 200
    if ordinary:
        new = post(api, f"tasks/{tid}/files", {"name": "replacement.txt", "text": HTML.decode()})["file_id"]
    else:
        recreated = page(api, attempt, task=tid, title="Replacement")
        assert recreated.status_code == 200, recreated.text
        new = recreated.json()["page"]["file_id"]
        assert get(api, "pages/" + new)["page"]["file_id"] == new
    assert new != fid
    made = review_ask(api, "ops-test", [{"file": new}], on="ana", parent=tid)
    review_answer(api, made, "Approve")
    assert approved(api, "ana-test", file=new)["approved"] is True
    with api.app.state.store.read() as c:
        viewer = Identity("human:ana", "owner")
        assert task_asks.grant(c, made["requirement_id"])["subject"] == f"file:{new}@1"
        assert not files.page_ref_denials(c, api.app.state.auth, viewer, {"file": new})
        assert files.page_ref_denials(c, api.app.state.auth, viewer, fid) == {fid: "A deleted page"}


@pytest.mark.parametrize("pinned", [False, True])
def test_legacy_exact_title_labels_are_task_local_and_survive_title_purge(api, pinned):
    tid, _, fid = public_page(api)
    if pinned:
        tid = post(api, "tasks", {"owner": "ops", "title": "Pinned draft", "body": "Review", "private": False})["id"]
        with api.app.state.store.transaction() as c:  # a pin from before a task was no place (backend/cards.py)
            c.execute(
                "INSERT INTO pins(id,place,item,position,size,made_by,created_at) "
                "VALUES('old-pin',?,?,0,'medium','human:ana','2026-01-01')",
                ("task:" + tid, "page:" + fid),
            )
    # Old comments that carry a question (read as history; nothing writes one now), seeded as an old file holds them.
    questions = [
        {
            "id": "verdict",
            "header": "Review",
            "question": "Pick one",
            "options": [{"label": "Confidential draft"}, {"label": "Other"}],
            "multi": False,
        }
    ]
    comment = post(api, f"tasks/{tid}/comments", {"text": "Pick one"})["comment"]
    unrelated = post(api, "tasks", {"owner": "ops", "title": "Unrelated", "body": "Review", "private": False})["id"]
    other = post(api, f"tasks/{unrelated}/comments", {"text": "Pick one"})["comment"]
    with api.app.state.store.transaction() as c:
        with_refs(c, comment["id"], questions=questions)
        with_refs(c, other["id"], questions=questions)
    edit(api, fid, {"people": ["ben"]})
    for deleted in (False, True):
        if deleted:
            assert api.delete("/api/v2/files/" + fid, headers=headers()).status_code == 200
        assert "Confidential draft" not in json.dumps(get(api, "tasks/" + tid, token="cara-test"))
        assert "Confidential draft" in json.dumps(get(api, "messages/" + other["id"], token="cara-test"))
        with api.app.state.store.read() as c:
            shown = files.readable_page_refs(
                c, api.app.state.auth, Identity("human:cara", "human"), H.message(c, comment["id"]), task_id=tid
            )
            assert "Confidential draft" not in json.dumps(shown)


@pytest.mark.parametrize("unread", [False, True])
def test_unlinking_a_legacy_task_pin_keeps_its_old_labels_hidden_and_takes_the_page_off_the_task(api, unread):
    """The related unlink drops a page's pin at a task from before a task was no place. That pin was how old exact-title
    labels on the task found the page, so they stay hidden from a reader who may not read it; the page leaves the task's
    files whether its writer unlinks it or someone who writes the task's pages but cannot read the page does."""
    from backend import page_links
    from backend.tests.helpers.cards import legacy_pin

    _, _, fid = public_page(api)
    tid = post(api, "tasks", {"owner": "ops", "title": "Pinned draft", "body": "Review", "private": False})["id"]
    legacy_pin(api, "task:" + tid, "page:" + fid)
    questions = [
        {"id": "verdict", "header": "Review", "question": "Pick one", "options": [{"label": "Confidential draft"}]}
    ]
    comment = post(api, f"tasks/{tid}/comments", {"text": "Pick one"})["comment"]
    with api.app.state.store.transaction() as c:
        with_refs(c, comment["id"], questions=questions)
    edit(api, fid, {"people": ["ben"]})
    assert "Confidential draft" not in json.dumps(get(api, "tasks/" + tid, token="cara-test"))
    token = "cara-test" if unread else "ana-test"
    gone = api.delete(
        f"/api/v2/pages/{fid}/links", params={"target": "task:" + tid, "role": "related"}, headers=headers(token)
    )
    assert gone.status_code == 200, gone.text
    if unread:
        assert gone.json() == {"page": None}
    with api.app.state.store.read() as c:
        listed = {r[0] for r in c.execute(page_links.TASK_FILE_IDS, (tid, "task:" + tid, "task:" + tid))}
        assert fid not in listed
        assert not c.execute("SELECT 1 FROM pins WHERE item=?", ("page:" + fid,)).fetchone()
    assert "Confidential draft" not in json.dumps(get(api, "tasks/" + tid, token="cara-test"))
    assert "Confidential draft" not in json.dumps(get(api, "messages/" + comment["id"], token="cara-test"))


def test_identical_content_in_another_task_resolves_its_own_live_review(api):
    _, attempt, fid = public_page(api)
    with api.app.state.store.read() as c:
        digest = c.execute("SELECT source_digest FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()[0]
    assert api.delete("/api/v2/files/" + fid, headers=headers()).status_code == 200
    tid = post(api, "tasks", {"owner": "ops", "title": "Independent review", "body": "Review", "private": False})["id"]
    made = page(api, attempt, task=tid, name="independent.html", title="Independent draft")
    assert made.status_code == 200, made.text
    new = made.json()["page"]["file_id"]
    question = review_ask(api, "ops-test", [{"file": new}], on="ana", parent=tid)
    review_answer(api, question, "Approve")
    assert approved(api, "ana-test", file=new)["approved"] is True
    with api.app.state.store.read() as c:
        # A bare saved digest has no independent live identity in the deleted page's task.
        assert files.page_ref_denials(c, api.app.state.auth, Identity("human:ana", "owner"), digest) == {
            fid: "A deleted page"
        }


@pytest.mark.parametrize("running", [False, True], ids=["queued", "running"])
@pytest.mark.parametrize("removed", ["asker", "counsel"])
def test_counsel_copy_revoked_after_ask(api, running, removed):
    org(api)
    counsel_on(api)
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["cara"], "bots": [H.RULES_OWNER]})
    task = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="cara-test")["task_id"]
    before = get(api, "tasks/" + task, token="cara-test")
    assert "42 deals" in before["task"]["request"]["text"]
    attempt = counsel_run(api)[1] if running else None
    edit(
        api,
        fid,
        {"people": [] if removed == "asker" else ["cara"], "bots": [] if removed == "counsel" else [H.RULES_OWNER]},
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT body FROM tasks WHERE id=?", (task,)).fetchone()[0] == counsel.REMOVED_PAGE
    if attempt is None:
        attempt = counsel_run(api)[1]
    response = api.get("/api/v2/tasks/" + task, headers=headers(attempt["token"]))
    assert response.status_code == 200, response.text
    assert counsel.REMOVED_PAGE in response.text and "42 deals" not in response.text
    assert api.get("/api/v2/files/" + fid, headers=headers(attempt["token"])).status_code in (403, 404)


def test_counsel_copy_is_rechecked_when_group_membership_changes(api):
    org(api)
    counsel_on(api)
    legal = send(api, "POST", "groups", {"name": "Legal", "add": {"people": ["cara"]}})["id"]
    fid, _ = promoted(api)
    edit(api, fid, {"teams": [legal], "bots": [H.RULES_OWNER]})
    task = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="cara-test")["task_id"]
    # Simulate an independent roster writer: the read gate must not rely on set_audience scrubbing alone.
    with api.app.state.store.transaction() as c:
        from backend import views

        roster = views.roster(c)
        roster["people"] = [dict(p, team="") if p["id"] == "cara" else p for p in roster["people"]]
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(roster),))
    with api.app.state.store.read() as c:
        assert not H.task_private_readable(c, "human:cara", H.task(c, task))
    assert api.get("/api/v2/tasks/" + task, headers=headers("cara-test")).status_code == 404
    assert post(api, "sql", {"sql": f"SELECT body FROM tasks WHERE id='{task}'"}, token="cara-test")["rows"] == []
    send(api, "PATCH", "groups/" + legal, {"add": {"people": ["cara"]}})
    send(api, "PATCH", "groups/" + legal, {"remove": {"people": ["cara"]}})
    with api.app.state.store.read() as c:
        assert c.execute("SELECT body FROM tasks WHERE id=?", (task,)).fetchone()[0] == counsel.REMOVED_PAGE


def test_native_copy_gate_preserves_autocommit_and_later_writes(api):
    org(api)
    counsel_on(api)
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["cara"], "bots": [H.RULES_OWNER]})
    tid = post(api, "rules/read", {"file_id": fid, "source_id": source(api)}, token="cara-test")["task_id"]
    c = H.connect(api.app.state.store.settings.db_path)
    try:
        for actor, allowed in (("human:cara", True), ("bot:finance", False)):
            assert not c.in_transaction
            assert H.task_private_readable(c, actor, H.task(c, tid)) is allowed
            assert not c.in_transaction
        c.execute("UPDATE tasks SET note='Native write survives close' WHERE id=?", (tid,))
    finally:
        c.close()
    with api.app.state.store.read() as c:
        assert c.execute("SELECT note FROM tasks WHERE id=?", (tid,)).fetchone()[0] == 'Native write survives close'


def test_visual_token_keeps_both_principals_and_rejects_legacy_tokens(api):
    fid, _ = promoted(api)
    api.app.state.store.settings.visual_origin = "https://visuals.acme.example"
    delegated = Identity("human:cara", "human", "cara@acme.example", task_actor="bot:finance")
    edit(api, fid, {"people": ["cara"], "bots": ["finance"]})
    with api.app.state.store.read() as c:
        src = visuals.src_for(api.app, api.app.state.store.settings, c, delegated, fid, 1)
    assert src and api.get(src).status_code == 200
    token = src.rsplit("/", 1)[1]
    assert visuals.read(api.app.state.visual_key, token, principals=True)[-1] == "bot:finance"
    edit(api, fid, {"people": ["cara"]})
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
        assert not files.file_visible(c, api.app.state.auth, delegated, row, {})
    assert api.get(src).status_code == 404
    edit(api, fid, {"people": ["cara"], "bots": ["finance"]})
    assert api.get(src).status_code == 200
    edit(api, fid, {"bots": ["finance"]})
    assert api.get(src).status_code == 404
    edit(api, fid, {"people": ["cara"]})
    # Five-field URLs cannot prove whether a bot was acting for this person.
    import hashlib
    import hmac
    import time

    key = api.app.state.visual_key
    body = visuals._b64(json.dumps(["human:cara", fid, 1, "", int(time.time()) + 60]).encode())
    legacy = body + "." + visuals._b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
    assert visuals.read(key, legacy, principals=True) is None
    assert api.get("https://visuals.acme.example/visuals/" + legacy).status_code == 404
    fresh = read(api, fid, "cara-test").json()["page"]["src"]
    assert fresh and api.get(fresh).status_code == 200
    assert len(json.loads(visuals._unb64(fresh.rsplit("/", 1)[-1].split(".")[0]))) == 6


def test_deleted_group_cannot_regain_grants_when_legal_is_recreated(api):
    legal = send(api, "POST", "groups", {"name": "Legal", "add": {"people": ["cara"]}})["id"]
    fid, _ = promoted(api)
    edit(api, fid, {"teams": [legal]})
    assert read(api, fid, "cara-test").status_code == 200
    send(api, "DELETE", "groups/" + legal)
    audience = read(api, fid, "ben-test").json()["page"]["audience"]
    assert audience["teams"] == [] and not audience["everyone"]
    recreated = send(api, "POST", "groups", {"name": "Legal", "add": {"people": ["cara"]}})
    assert recreated["id"] == legal
    assert read(api, fid, "cara-test").status_code == 404
    assert read(api, fid, "ben-test").status_code == 200


def test_removed_person_and_archived_bot_lose_explicit_page_grants(api):
    fid, _ = promoted(api)
    pid = post(api, "access/humans", {"name": "New member", "email": "new-member@acme.example"})["person"]
    edit(api, fid, {"people": [pid], "bots": ["finance"]})
    post(api, "humans/" + pid, {"left": True})
    removed = api.delete("/api/v2/humans/" + pid, headers=headers("ana-test"))
    assert removed.status_code == 200, removed.text
    assert post(api, "access/humans", {"name": "Replacement", "email": "new-member@acme.example"})["person"] == pid
    with api.app.state.store.transaction() as c:
        from backend.settings_admin import archive_bot

        archive_bot(c, "human:ana", "finance")
        audience = json.loads(c.execute("SELECT audience FROM pages WHERE file_id=?", (fid,)).fetchone()[0])
        assert audience["people"] == audience["bots"] == [] and not audience["everyone"]


def test_review_refs_are_denied_on_sql_timeline_and_undecorated_events(api):
    task = post(api, "tasks", {"owner": "ops", "title": "Read the attached plan", "body": "Review", "private": False})
    tid = task["id"]
    _, attempt = turn(api)
    fid = page(api, attempt, task=tid, title="Audience secret").json()["page"]["file_id"]
    comment = post(
        api, f"tasks/{tid}/comments", {"text": "Review this", "attachments": [f"{fid}@1"]}, token="ben-test"
    )["comment"]
    mid, cid = comment["id"], comment["conversation_id"]
    # A page ref outside attachments must use the same gate as the attachment object.
    with api.app.state.store.transaction() as c:
        refs = json.loads(c.execute("SELECT refs FROM messages WHERE id=?", (mid,)).fetchone()[0])
        refs["review"] = {"files": [{"file_id": fid, "title": "Audience secret", "name": "weekly.html", "size": 123}]}
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps(refs), mid))
    edit(api, fid, {"people": ["ben"]})
    with api.app.state.store.transaction() as c:
        before = events.latest(c)
        c.execute("UPDATE messages SET body='Review this now',revision=revision+1 WHERE id=?", (mid,))
    as_bot(api, "finance", "finance-test")
    for who, token in (
        (Identity("human:cara", "human", "cara@acme.example"), "cara-test"),
        (Identity("bot:finance", "bot", agent="test"), "finance-test"),
    ):
        with api.app.state.store.read() as c:
            timeline = threads.timeline(c, threads.Viewer(api.app.state.auth, who), cid)
        with api.app.state.store.read() as c:
            delivered, _, reset, _ = events.read(c, api.app.state.auth, who, before, topics=("messages",), visuals=None)
        assert not reset
        raw = post(api, "sql", {"sql": f"SELECT refs FROM messages WHERE id='{mid}'"}, token=token)["rows"]
        assert raw == []
        assert api.get("/api/v2/messages/" + mid, headers=headers(token)).status_code == 404
        for value in (timeline, delivered):
            text = json.dumps(value)
            for secret in (fid, "Audience secret", "weekly.html", '"size"'):
                assert secret not in text, (secret, text)
    assert fid in json.dumps(get(api, "messages/" + mid, token="ben-test"))


def test_events_recheck_page_references_in_detail(api):
    fid, _ = promoted(api)
    tid = post(api, "tasks", {"owner": "ops", "title": "Review the event", "body": "Review", "private": False})["id"]
    edit(api, fid, {"people": ["ben"]})
    who = Identity("human:cara", "human", "cara@acme.example")
    with api.app.state.store.transaction() as c:
        H.event(c, "human:ben", "message.visual", tid, {"file": fid, "version": 1, "kind": "page"})
        for detail in ({"file": fid}, {"files": [{"file_id": fid}]}, {"page_id": fid}, {"item": "page:" + fid}):
            assert not files.page_event_readable(c, api.app.state.auth, who, tid, detail)
    assert (
        post(
            api,
            "sql",
            {"sql": f"SELECT detail FROM events WHERE target='{tid}' AND action='message.visual'"},
            token="cara-test",
        )["rows"]
        == []
    )


def test_sql_ordinary_files_do_not_add_per_file_audience_queries(api):
    store, auth = api.app.state.store, api.app.state.auth
    counts = {}
    for start, size in ((0, 3), (3, 30)):
        for n in range(start, size):
            store_file(api, "Acme report", title=f"Report {n}")
        who = Identity("human:ben", "human", "ben@acme.example")
        # Warm shared roster/schema inputs equally; the measured connection still has its own fresh snapshot.
        with store.read() as c:
            warm = S.connect(store.settings.db_path, c, auth, who)
        try:
            S.run(warm, "SELECT id FROM bot_files", [], 100, 5)
        finally:
            warm.close()
        statements = []
        with store.read() as c:
            conn = S.connect(store.settings.db_path, c, auth, who, trace=statements.append)
        try:
            rows = S.run(conn, "SELECT id FROM bot_files", [], 100, 5)["rows"]
            assert len(rows) == size
            counts[size] = len(statements)
            assert not any("SELECT * FROM main.\"bot_files\" WHERE id=" in q for q in statements)
        finally:
            conn.close()
    print(f"SQL ordinary files 3 -> 30: {counts[3]} -> {counts[30]} statements")
    assert counts[30] == counts[3], counts
