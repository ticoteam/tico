import json

from backend.tests.helpers.api import post, get, runner, assign, ready, claim, headers
from backend.tests.helpers.credentials import create, explicit_only, setup


def test_ciphertext_only_and_authorizers_and_validation_redaction(api):
    setup(api)
    row = create(api)
    assert row['preview'] == 'phx…654' and row['stored']
    assert 'synthetic-private' not in json.dumps(get(api, 'credentials'))
    assert get(api, 'credentials', 'ben-test')['can_manage']
    post(api, 'credentials', {'name': 'No', 'secret': 'secret'}, 'cara-test', expected=403)
    get(api, 'credentials', 'cara-test', expected=403)
    secret = '  space-sensitive-password  '
    pw = create(api, name='Password', kind='password', username='person@acme.example', secret=secret)
    assert pw['preview'] == '••••••'
    assert post(api, f"credentials/{pw['id']}/reveal", {})['value'] == secret
    with api.app.state.store.read() as c:
        for table in ('credentials', 'idempotency', 'events'):
            dump = str([tuple(r) for r in c.execute(f'SELECT * FROM {table}')])
            assert secret not in dump and 'phx-synthetic-private-987654' not in dump
        data = c.execute('SELECT ciphertext,nonce FROM credentials WHERE id=?', (row['id'],)).fetchone()
        assert isinstance(data['ciphertext'], bytes) and len(data['nonce']) == 12
    bad = post(api, 'credentials', {'name': 'Bad', 'secret': 'do-not-echo', 'unexpected': 'do-not-echo'}, expected=422)
    assert 'do-not-echo' not in json.dumps(bad)


def test_explicit_human_grants_do_not_delegate_and_direct_bot_grants_work(api):
    setup(api)
    row = create(api)
    cid = row['id']
    # Ana and Ben authorize; unrelated registered people start with no access.
    parent = post(api, f'credentials/{cid}/grants', {'subject': 'human:cara'}, 'ben-test')
    assert len(get(api, 'credentials', 'cara-test')['credentials']) == 1
    assert post(api, f'credentials/{cid}/reveal', {}, 'cara-test')['value'].startswith('phx-')
    post(api, f'credentials/{cid}/grants', {'subject': 'human:ben'}, 'cara-test', expected=403)
    post(api, f'credentials/{cid}/grants', {'subject': 'bot:ops'}, 'cara-test', expected=403)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='finance'")
    # Members cannot delegate company credentials they did not add (`parent_id` sunset).
    post(api, f'credentials/{cid}/grants', {'subject': 'bot:finance'}, 'cara-test', expected=403)
    bot_grant = post(api, f'credentials/{cid}/grants', {'subject': 'bot:finance'}, 'ben-test')
    explicit_only(api)  # what explicit grants alone give
    machine = runner(api)
    assign(api, machine, 'finance')
    ready(api, machine, ['finance'])
    post(api, 'chat/finance', {'text': 'Use only the synthetic fixture'})
    attempt = claim(api, machine)
    assert attempt['credential_vault'] is True
    # PostHog is a known service, so its key's tool is on the proxy: the run gets a proxy token, never the value.
    held = get(api, 'credential-runtime', attempt['token'])['credentials'][0]
    assert held['value'].startswith('tpx1.') and 'phx-' not in str(held)
    get(api, 'credential-runtime', machine['token'], expected=403)
    post(api, f'credentials/{cid}/grants/{parent["id"]}/revoke', {}, 'ben-test')
    post(api, f'credentials/{cid}/reveal', {}, 'cara-test', expected=403)
    # Direct bot grant stays live until explicitly revoked.
    assert len(get(api, 'credential-runtime', attempt['token'])['credentials']) == 1
    post(api, f'credentials/{cid}/grants/{bot_grant["id"]}/revoke', {}, 'ben-test')
    assert get(api, 'credential-runtime', attempt['token'])['credentials'] == []


def member_stores(api, bot, env, value, token='cara-test', expected=200):
    return post(
        api,
        'credential-set',
        {'env': env, 'for_bot': bot, 'value': value, 'name': env.title()},
        token,
        expected=expected,
    )


def test_the_person_who_stored_a_credential_shares_it_only_with_their_own_bots(api):
    setup(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot IN ('finance','cpo')")
    mine = member_stores(api, 'cpo', 'POSTHOG_API_KEY', 'phx-synthetic-private-987654')['id']
    theirs = create(api, name='Other', env='OTHER_KEY')['id']
    listing = get(api, 'credentials', 'cara-test')
    assert [r['id'] for r in listing['credentials']] == [mine] and not listing['credentials'][0]['can_reveal']
    assert 'finance' in [b['id'] for b in listing['bots']] and 'ops' not in [b['id'] for b in listing['bots']]
    post(api, f'credentials/{mine}/reveal', {}, 'cara-test', expected=403)
    given = post(api, f'credentials/{mine}/grants', {'subject': 'bot:finance'}, 'cara-test')
    refused = post(api, f'credentials/{mine}/grants', {'subject': 'bot:ops'}, 'cara-test', expected=403)
    assert 'bots you own or manage' in refused['error']['detail'] and 'Ask' in refused['error']['detail']
    post(api, f'credentials/{mine}/grants', {'subject': 'human:ben'}, 'cara-test', expected=403)
    post(api, f'credentials/{theirs}/grants', {'subject': 'bot:finance'}, 'cara-test', expected=403)
    ops = post(api, f'credentials/{mine}/grants', {'subject': 'bot:ops'})
    post(api, f'credentials/{mine}/grants/{ops["id"]}/revoke', {}, 'cara-test', expected=403)
    explicit_only(api)  # what explicit grants alone give
    machine = runner(api)
    assign(api, machine, 'finance')
    ready(api, machine, ['finance'])
    post(api, 'chat/finance', {'text': 'Use only the synthetic fixture'})
    attempt = claim(api, machine)
    assert [r['id'] for r in get(api, 'credential-runtime', attempt['token'])['credentials']] == [mine]
    post(api, f'credentials/{mine}/grants/{given["id"]}/revoke', {}, 'cara-test')
    assert get(api, 'credential-runtime', attempt['token'])['credentials'] == []


def test_a_company_credential_is_never_its_adders_and_a_members_own_ends_when_rotated_or_the_rule_is_off(api):
    setup(api)
    settings, store = api.app.state.store.settings, api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot IN ('finance','cpo')")
    # Cara adds company credentials while she is an Admin, by hand and through a card for a bot she runs, then is demoted.
    settings.credential_admins = ('ana@acme.example', 'ben@acme.example', 'cara@acme.example')
    company = post(
        api,
        'credentials',
        {'name': 'Company GitHub', 'secret': 'ghp-company-secret-123456', 'env': 'GITHUB_TOKEN'},
        'cara-test',
    )['id']
    carded = member_stores(api, 'finance', 'SENTRY_TOKEN', 'sentry-company-secret-123')['id']
    settings.credential_admins = ('ana@acme.example', 'ben@acme.example')
    for cid in (company, carded):
        post(api, f'credentials/{cid}/grants', {'subject': 'bot:cpo'}, 'cara-test', expected=403)
    get(api, 'credentials', 'cara-test', expected=403)
    # Storing under the same variable is a new credential of hers; the company's value is never overwritten.
    again = member_stores(api, 'cpo', 'GITHUB_TOKEN', 'member-own-value-123456')
    assert again['id'] != company and not again['replaced']
    post(
        api,
        f'credentials/{company}',
        {'name': 'Company GitHub', 'env': 'GITHUB_TOKEN', 'secret': 'member-own-value-123456', 'expected_revision': 1},
        'cara-test',
        expected=403,
    )
    assert post(api, f'credentials/{company}/reveal', {})['value'] == 'ghp-company-secret-123456'
    # A bot an administrator gave the company's value keeps it; the refusal names it and whom to ask.
    post(api, f'credentials/{company}/grants', {'subject': 'bot:finance'})
    busy = member_stores(api, 'finance', 'GITHUB_TOKEN', 'member-other-value-123456', expected=409)
    assert 'from the credential Company GitHub' in busy['error']['detail'] and 'Ask Ana' in busy['error']['detail']
    with store.read() as c:  # the refusal leaves the grant it named in place
        assert (
            c.execute(
                "SELECT count(*) FROM credential_grants WHERE credential_id=? AND subject='bot:finance' "
                'AND revoked_at IS NULL',
                (company,),
            ).fetchone()[0]
            == 1
        )

    # Her own credential stops being hers once someone else saves a new value for it.
    mine = member_stores(api, 'finance', 'POSTHOG_API_KEY', 'phx-member-own-value-987')['id']
    post(api, f'credentials/{mine}/grants', {'subject': 'bot:cpo'}, 'cara-test')
    row = post(
        api,
        f'credentials/{mine}',
        {
            'name': 'Posthog_Api_Key',
            'env': 'POSTHOG_API_KEY',
            'secret': 'phx-rotated-by-admin-987',
            'expected_revision': 1,
        },
        'ben-test',
    )
    post(api, f'credentials/{mine}/grants', {'subject': 'bot:finance'}, 'cara-test', expected=403)
    # Storing it again cannot replace the rotated value, and says what to take away first (her own grant, so no one to ask).
    busy = member_stores(api, 'finance', 'POSTHOG_API_KEY', 'phx-member-again-value-987', expected=409)
    assert 'Take Posthog_Api_Key away from finance' in busy['error']['detail'] and 'Ask' not in busy['error']['detail']
    with store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM credential_grants WHERE credential_id=? AND subject='bot:finance' "
                'AND revoked_at IS NULL',
                (mine,),
            ).fetchone()[0]
            == 1
        )
    assert post(api, f'credentials/{mine}/reveal', {})['value'] == 'phx-rotated-by-admin-987' and row['revision'] == 2

    # The owner turning the rule off ends what is hers too.
    own = member_stores(api, 'cpo', 'SLACK_TOKEN', 'xoxb-member-own-value-123')['id']
    r = api.put('/api/v2/access/rules', json={'members_add_bots_and_keys': False}, headers=headers())
    assert r.status_code == 200, r.text
    post(api, f'credentials/{own}/grants', {'subject': 'bot:finance'}, 'cara-test', expected=403)
    rule_off_list = get(api, 'credentials', 'cara-test')['credentials']
    assert all(r.get('remove_only') and not r['can_reveal'] and r['grants'] == [] for r in rule_off_list)


def test_admin_deletes_the_value_and_all_grants_with_metadata_only_history(api):
    setup(api)
    row = create(api)
    post(api, f"credentials/{row['id']}/grants", {'subject': 'human:cara'})
    post(api, f"credentials/{row['id']}/grants", {'subject': 'bot:finance'}, 'ben-test')
    assert api.delete('/api/v2/credentials/' + row['id'], headers=headers('cara-test')).status_code == 403
    token = post(api, 'me/tokens', {'label': 'QA cleanup'}, 'ben-test')['token']
    from backend.tests.helpers.mcp import call

    err, out = call(api, 'tico_credential_delete', {'credential': row['name']}, token=token)
    assert not err and out['deleted']
    with api.app.state.store.read() as c:
        assert not c.execute('SELECT 1 FROM credentials WHERE id=?', (row['id'],)).fetchone()
        assert not c.execute('SELECT 1 FROM credential_grants WHERE credential_id=?', (row['id'],)).fetchone()
        event = c.execute(
            "SELECT detail FROM events WHERE action='credential.deleted' AND target=?", (row['id'],)
        ).fetchone()[0]
        assert 'PostHog' in event and 'synthetic-private' not in event and 'ciphertext' not in event


def test_member_removes_a_credential_they_stored_without_a_grant_to_read_it(api):
    setup(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='cpo'")
    cid = member_stores(api, 'cpo', 'POSTHOG_API_KEY', 'phx-member-owned-value-123456')['id']
    [item] = get(api, 'credentials', 'cara-test')['credentials']
    assert item['id'] == cid and item['can_remove'] and not item['can_reveal']
    assert api.delete(f'/api/v2/credentials/{cid}', headers=headers('cara-test')).json()['deleted']
    with api.app.state.store.read() as c:
        assert not c.execute('SELECT 1 FROM credentials WHERE id=?', (cid,)).fetchone()
        assert (
            c.execute("SELECT actor FROM events WHERE action='credential.deleted' AND target=?", (cid,)).fetchone()[0]
            == 'human:cara'
        )


def test_demoted_adder_can_list_and_remove_a_loose_password_without_seeing_its_value(api):
    setup(api)
    cid = post(
        api, 'credentials', {'name': 'Acme account', 'kind': 'password', 'secret': 'stored-password'}, 'ben-test'
    )['id']
    api.app.state.store.settings.credential_admins = ('ana@acme.example',)
    [item] = get(api, 'credentials', 'ben-test')['credentials']
    assert item['id'] == cid and item['tool_id'] is None and item['remove_only'] and not item['can_reveal']
    assert 'preview' not in item and 'username' not in item and item['grants'] == []
    get(api, 'credentials', 'cara-test', expected=403)
    assert api.delete(f'/api/v2/credentials/{cid}', headers=headers('ben-test')).json()['deleted']


def test_upgrade_migration_is_assigned_once_and_never_resurrects_revoked_grants(api):
    setup(api)
    from backend.credentials import FILE_MIGRATION

    machine = runner(api)
    assign(api, machine, 'ops')
    ready(api, machine, ['ops'])
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['ops']), FILE_MIGRATION))
    assert get(api, 'runner-credential-migration', machine['token'])['bots'] == ['ops']
    values = {'bot': 'ops', 'credentials': [{'env': 'QA_MIGRATED_KEY', 'value': 'fixture-private-migration'}]}
    post(api, 'runner-credential-migration', values, 'cara-test', expected=403)
    other = runner(api, label='Other Computer')
    post(api, 'runner-credential-migration', values, other['token'], expected=403)
    post(api, 'runner-credential-migration', values, machine['token'])
    assert get(api, 'runner-credential-migration', machine['token'])['bots'] == []
    assert get(api, 'runner-credential-grants', machine['token'])['bots'] == {'ops': ['QA_MIGRATED_KEY']}
    post(api, 'chat/ops', {'text': 'Check granted fixture'})
    attempt = claim(api, machine, 'ops')
    delivered = get(api, 'credential-runtime', attempt['token'])['credentials']
    assert delivered[0]['env'] == 'QA_MIGRATED_KEY' and delivered[0]['value'] == 'fixture-private-migration'
    row = get(api, 'credentials')['credentials'][0]
    post(api, f"credentials/{row['id']}/grants/{row['grants'][0]['id']}/revoke", {})
    post(api, 'runner-credential-migration', values, machine['token'])
    assert get(api, 'credential-runtime', attempt['token'])['credentials'] == []
    # A retry across an upgrade cannot overwrite an explicitly revoked variable either.
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['ops']), FILE_MIGRATION))
    post(api, 'runner-credential-migration', values, machine['token'])
    assert get(api, 'runner-credential-grants', machine['token'])['bots'] == {'ops': []}
    # A database an rc.1 server left with a HUB_ pass for a bot serves it to any runner, then drains it.
    from backend.credentials import HUB_MIGRATION

    with api.app.state.store.transaction() as c:
        c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['ops']), HUB_MIGRATION))
    assert get(api, 'runner-credential-migration', machine['token'])['bots'] == ['ops']
    post(api, 'runner-credential-migration', {'bot': 'ops', 'credentials': []}, machine['token'])
    assert get(api, 'runner-credential-migration', machine['token'])['bots'] == []


def test_a_computer_file_import_records_the_computers_owner_as_the_keys_adder(api):
    setup(api)
    from backend.credentials import FILE_MIGRATION

    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ben' WHERE bot='ops'")  # Ben's bot, on Ben's computer
    machine = runner(api, operator='ben')
    assign(api, machine, 'ops')
    ready(api, machine, ['ops'])
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['ops']), FILE_MIGRATION))
    values = {'bot': 'ops', 'credentials': [{'env': 'QA_MOVED_KEY', 'value': 'fixture-moved-value-123456'}]}
    post(api, 'runner-credential-migration', values, machine['token'])
    with api.app.state.store.read() as c:
        row = c.execute("SELECT id,created_by,updated_by FROM credentials WHERE env='QA_MOVED_KEY'").fetchone()
        [granted_by] = c.execute('SELECT granted_by FROM credential_grants WHERE credential_id=?', (row['id'],))
        [event] = c.execute("SELECT actor FROM events WHERE action='credential.migrated' AND target=?", (row['id'],))
    # Ben's computer brought it over: he is its adder. The Computer itself still made the grant and the event.
    assert row['created_by'] == 'human:ben'
    assert row['updated_by'] == granted_by[0] == event[0] == 'runner:' + machine['runner_id']


def test_migration_shares_one_credential_per_value_by_grant(api):
    setup(api)
    from backend.credentials import FILE_MIGRATION

    machine = runner(api)
    for bot in ('ops', 'finance', 'cpo'):
        assign(api, machine, bot)
    ready(api, machine, ['ops', 'finance', 'cpo'])
    with api.app.state.store.transaction() as c:
        c.execute(
            'UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['ops', 'finance', 'cpo']), FILE_MIGRATION)
        )

    def migrate(bot, value):
        item = {'env': 'QA_SHARED_KEY', 'value': value}
        post(api, 'runner-credential-migration', {'bot': bot, 'credentials': [item]}, machine['token'])

    def rows():
        with api.app.state.store.read() as c:
            return [
                dict(r)
                for r in c.execute("SELECT id,name,tool_id FROM credentials WHERE env='QA_SHARED_KEY' ORDER BY name")
            ]

    # Two bots with the same value: one credential named after its variable, two grants, one tool.
    migrate('ops', 'fixture-shared-value-1')
    migrate('finance', 'fixture-shared-value-1')
    shared = rows()
    assert [r['name'] for r in shared] == ['QA_SHARED_KEY'] and shared[0]['tool_id']
    assert get(api, 'runner-credential-grants', machine['token'])['bots'] == {
        'ops': ['QA_SHARED_KEY'],
        'finance': ['QA_SHARED_KEY'],
        'cpo': [],
    }
    with api.app.state.store.read() as c:
        assert (
            c.execute('SELECT count(*) FROM credential_grants WHERE credential_id=?', (shared[0]['id'],)).fetchone()[0]
            == 2
        )
        assert c.execute('SELECT count(*) FROM tools').fetchone()[0] == 1
        events = [
            r[0] for r in c.execute("SELECT detail FROM events WHERE action='credential.migrated' ORDER BY rowid")
        ]
    assert json.loads(events[1])['shared'] is True and all('fixture-shared' not in e for e in events)
    # A different value is its own credential; the bot's name tells it apart from the first.
    migrate('cpo', 'fixture-other-value-2')
    assert [r['name'] for r in rows()] == ['QA_SHARED_KEY', 'QA_SHARED_KEY (cpo)']

    # A revoked grant still wins: the same value migrated again never gives the bot the shared credential back.
    row = next(r for r in get(api, 'credentials')['credentials'] if r['id'] == shared[0]['id'])
    grant = next(g for g in row['grants'] if g['subject'] == 'bot:finance')
    post(api, f"credentials/{row['id']}/grants/{grant['id']}/revoke", {})
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['finance']), FILE_MIGRATION))
    migrate('finance', 'fixture-shared-value-1')
    assert get(api, 'runner-credential-grants', machine['token'])['bots']['finance'] == []
    assert len(rows()) == 2

    # A key of an Only listed tool is never shared this way: the value gets a credential of its own.
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE tools SET audience=? WHERE id=?', (json.dumps(['human:ana']), shared[0]['tool_id']))
        c.execute("DELETE FROM credential_grants WHERE subject='bot:cpo'")
        c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['cpo']), FILE_MIGRATION))
    migrate('cpo', 'fixture-shared-value-1')
    assert len(rows()) == 3

    # A key on the proxy is never shared this way either: the bot keeps getting the value itself, not a proxy token.
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE tools SET audience=NULL, delivery='proxy' WHERE id IN "
            "(SELECT tool_id FROM credentials WHERE env='QA_SHARED_KEY')"
        )
        c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (json.dumps(['ops']), FILE_MIGRATION))
        c.execute("DELETE FROM credential_grants WHERE subject='bot:ops'")
    migrate('ops', 'fixture-shared-value-1')
    assert len(rows()) == 4


def test_a_reserved_variable_name_is_refused_and_an_old_one_is_named_in_health(api):
    setup(api)
    refused = post(
        api,
        'credentials',
        {'name': 'Acme update key', 'secret': 'k-synthetic-123456', 'env': 'TICO_TOOL_UPDATE_KEY_ACME'},
        expected=422,
    )
    assert refused['error']['code'] == 'env' and 'TICO_TOOL_UPDATE_KEY_ACME' in refused['error']['detail']
    # Claude Code reads CLAUDE_CONFIG_DIR ahead of HOME: a grant under it would move a bot's Claude login (runner-rs env.rs).
    for env in (
        'CLAUDE_CONFIG_DIR',
        'CODEX_HOME',
        'TICO_PROFILE',
        'TICO_CONFIG',
        'TICO_CRED_SOCKET',
        'TICO_GITHUB_HOST',
        'TICO_PROJECTS_DIR',
        'TICO_BROWSER_PROXY',
    ):
        assert (
            post(
                api,
                'credentials',
                {'name': 'Config folder', 'secret': '/synthetic/elsewhere', 'env': env},
                expected=422,
            )['error']['code']
            == 'env'
        )
    row = create(api, name='Acme update key', env='TICO_API_KEY')
    assert row['env'] == 'TICO_API_KEY'
    # A credential stored before the rule keeps its name, cannot be given to another bot, and Health names it.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credentials SET env='TICO_TOOL_UPDATE_KEY_ACME' WHERE id=?", (row['id'],))
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) VALUES('g-old',?,'bot:ops','human:ana','2026-01-01')",
            (row['id'],),
        )
    assert post(api, f"credentials/{row['id']}/grants", {'subject': 'bot:cpo'}, expected=422)['error']['code'] == 'env'
    rotate = {'name': 'Acme update key', 'secret': 'k-synthetic-rotated', 'expected_revision': row['revision']}
    kept = post(api, f"credentials/{row['id']}", {**rotate, 'env': 'TICO_TOOL_UPDATE_KEY_ACME'}, expected=422)
    assert 'Rename the variable in the same save' in kept['error']['detail']
    check = {x['id']: x for x in get(api, 'health')['checks']}['reserved_credentials']
    assert 'Acme update key (TICO_TOOL_UPDATE_KEY_ACME) for ops' in check['summary']
    assert post(api, f"credentials/{row['id']}", {**rotate, 'env': 'UPDATE_KEY_ACME'})['env'] == 'UPDATE_KEY_ACME'
    assert 'reserved_credentials' not in {x['id'] for x in get(api, 'health')['checks']}


def test_the_list_says_when_a_bot_last_used_a_credential_and_a_persons_reveal_is_not_a_use(api):
    setup(api)
    cid = create(api)['id']
    assert {k: v for k, v in get(api, 'credentials')['credentials'][0].items() if k.startswith('last_used')} == {
        'last_used_at': None,
        'last_used_by': '',
    }
    post(api, f'credentials/{cid}/reveal', {})
    assert get(api, 'credentials')['credentials'][0]['last_used_at'] is None
    post(api, f'credentials/{cid}/grants', {'subject': 'bot:finance'})
    machine = runner(api)
    assign(api, machine, 'finance')
    ready(api, machine, ['finance'])
    post(api, 'chat/finance', {'text': 'Use only the synthetic fixture'})
    attempt = claim(api, machine)
    assert get(api, 'credential-runtime', attempt['token'])['credentials']
    row = get(api, 'credentials')['credentials'][0]
    assert row['last_used_at'] and row['last_used_by'] == 'finance'
    assert 'phx-synthetic' not in json.dumps(row)


# ------------------------------------------------------------------ the use log: one row per run, newest per actor and bot
def _clock(monkeypatch, start):
    from backend import hubdb as H

    now = {'v': start}
    monkeypatch.setattr(H, 'now', lambda: now['v'])
    return now


def test_repeats_by_the_same_actor_and_bot_within_the_hour_write_no_row_and_last_used_is_the_newest(api, monkeypatch):
    from backend import credentials as C

    setup(api)
    cid = create(api)['id']
    store = api.app.state.store
    clock = _clock(monkeypatch, '2026-10-29T10:00:00Z')

    def use(stamp, actor, attempt):
        clock['v'] = stamp
        with store.transaction() as c:
            C.record_use(c, actor, 'credential.revealed', cid, {'attempt': attempt}, windowed=True)

    use('2026-10-29T10:00:00Z', 'bot:finance', 'att-1')
    use('2026-10-29T10:05:00Z', 'bot:finance', 'att-1')  # repeat of finance: none
    use('2026-10-29T10:09:00Z', 'bot:finance', 'att-1')  # repeat of finance: none
    use('2026-10-29T10:10:00Z', 'bot:cpo', 'att-2')  # another bot: its own row
    use('2026-10-29T10:11:00Z', 'bot:finance', 'att-3')  # finance again, though cpo was newest: none
    use('2026-10-29T10:12:00Z', 'bot:cpo', 'att-4')  # cpo again, though finance was newest: none
    use('2026-10-29T11:30:00Z', 'bot:finance', 'att-5')  # quiet for over an hour: a row
    with store.read() as c:
        rows = c.execute(
            "SELECT actor,created_at FROM events WHERE target=? AND action='credential.revealed' ORDER BY created_at",
            (cid,),
        ).fetchall()
        assert [(r['actor'], r['created_at']) for r in rows] == [
            ('bot:finance', '2026-10-29T10:00:00Z'),
            ('bot:cpo', '2026-10-29T10:10:00Z'),
            ('bot:finance', '2026-10-29T11:30:00Z'),
        ]
        pairs = c.execute(
            'SELECT actor,bot,used_at FROM credential_uses WHERE credential_id=? ORDER BY actor', (cid,)
        ).fetchall()
        assert [(p['actor'], p['bot'], p['used_at']) for p in pairs] == [
            ('bot:cpo', 'cpo', '2026-10-29T10:12:00Z'),
            ('bot:finance', 'finance', '2026-10-29T11:30:00Z'),
        ]
    listed = get(api, 'credentials')['credentials'][0]
    assert (listed['last_used_at'], listed['last_used_by']) == ('2026-10-29T11:30:00Z', 'finance')


def test_a_pair_in_use_writes_one_row_an_hour_while_last_used_stays_exact(api, monkeypatch):
    from backend import credentials as C

    setup(api)
    cid = create(api)['id']
    store = api.app.state.store
    clock = _clock(monkeypatch, '2026-10-29T10:00:00Z')
    minute = 0
    while minute <= 150:  # a use every 5 minutes for 2.5 hours
        clock['v'] = '2026-10-29T%02d:%02d:00Z' % (10 + minute // 60, minute % 60)
        with store.transaction() as c:
            C.record_use(
                c,
                'bot:finance',
                'credential.sent_to_computer',
                cid,
                {'bot': 'finance', 'use': 'watcher'},
                windowed=True,
            )
        minute += 5
    with store.read() as c:
        rows = [
            r[0]
            for r in c.execute(
                "SELECT created_at FROM events WHERE target=? AND action='credential.sent_to_computer' ORDER BY created_at",
                (cid,),
            )
        ]
        assert rows == ['2026-10-29T10:00:00Z', '2026-10-29T11:05:00Z', '2026-10-29T12:10:00Z']
        assert (
            c.execute('SELECT used_at FROM credential_uses WHERE credential_id=?', (cid,)).fetchone()[0]
            == '2026-10-29T12:30:00Z'
        )
    assert get(api, 'credentials')['credentials'][0]['last_used_at'] == '2026-10-29T12:30:00Z'


def test_a_person_reveal_and_a_reveal_with_no_attempt_always_write_a_row(api, monkeypatch):
    from backend import credentials as C

    setup(api)
    cid = create(api)['id']
    store = api.app.state.store
    clock = _clock(monkeypatch, '2026-10-29T10:00:00Z')
    with store.transaction() as c:
        for stamp, actor in (
            ('10:00', 'human:ana'),
            ('10:01', 'human:ana'),
            ('10:02', 'bot:finance'),
            ('10:03', 'bot:finance'),
        ):
            clock['v'] = '2026-10-29T' + stamp + ':00Z'
            C.record_use(c, actor, 'credential.revealed', cid, {'attempt': None}, windowed=False)
    with store.read() as c:
        assert (
            c.execute("SELECT count(*) FROM events WHERE target=? AND action='credential.revealed'", (cid,)).fetchone()[
                0
            ]
            == 4
        )
        # Person reveals are not uses; the bot's two are, and with no attempt both still write a row.
        assert [r[0] for r in c.execute('SELECT actor FROM credential_uses WHERE credential_id=?', (cid,))] == [
            'bot:finance'
        ]


def test_a_run_that_reads_its_credentials_again_writes_one_reveal_row(api):
    setup(api)
    cid = create(api)['id']
    post(api, 'credentials/%s/grants' % cid, {'subject': 'bot:finance'})
    machine = runner(api)
    assign(api, machine, 'finance')
    ready(api, machine, ['finance'])
    post(api, 'chat/finance', {'text': 'Use only the synthetic fixture'})
    attempt = claim(api, machine)
    for _ in range(3):  # a run's tool calls each read the credential again
        assert get(api, 'credential-runtime', attempt['token'])['credentials']
    with api.app.state.store.read() as c:
        # PostHog's key is on the proxy, so the run is handed a proxy token: credential.proxied, not .revealed.
        rows = c.execute(
            "SELECT count(*) FROM events WHERE target=? AND action IN ('credential.revealed','credential.proxied')",
            (cid,),
        ).fetchone()[0]
        assert rows == 1
    row = get(api, 'credentials')['credentials'][0]
    assert row['last_used_at'] and row['last_used_by'] == 'finance'


def test_a_bot_lists_only_the_names_of_what_it_is_granted(api):
    from backend.tests.helpers.automation_api import as_bot

    setup(api)
    mine = create(api)['id']
    other = create(api, name='Stripe', secret='sk-synthetic-other-123456', env='STRIPE_KEY')['id']
    explicit_only(api)  # what explicit grants alone give
    post(api, f'credentials/{mine}/grants', {'subject': 'bot:ops'})
    post(api, f'credentials/{other}/grants', {'subject': 'bot:finance'})
    as_bot(api, 'ops')
    body = api.get('/api/v2/credentials', headers=headers('ops-test')).json()
    assert [(x['name'], x['env']) for x in body['credentials']] == [('PostHog', 'POSTHOG_API_KEY')]
    text = json.dumps(body)
    assert 'preview' not in body['credentials'][0] and 'phx-' not in text and 'bot:finance' not in text
    assert body['can_manage'] is False and body['people'] == [] and body['bots'] == []
    as_bot(api, 'cpo')  # a bot granted nothing sees nothing
    assert api.get('/api/v2/credentials', headers=headers('cpo-test')).json()['credentials'] == []


def test_a_website_login_is_sealed_and_never_in_a_table_or_the_inventory(api):
    """A website tool's account (kind 'login', backend/website_tools.py): its password and 2FA key are in the sealed
    value only, the list leaves it out for a person and a bot, and the old routes refuse to change or share it."""
    from backend.tests.helpers.automation_api import as_bot

    setup(api)
    password, key = 'canary-login-password-7c41d2', 'KRUGS4ZANFZSAYJAMNQW4YLSPEQGWZLZEBTG64RAORSXG5DT'
    tid = post(api, 'website-tools', {'sites': ['bank.acme.example']})['id']
    aid = post(
        api, f'website-tools/{tid}/accounts', {'username': 'ops@acme.example', 'password': password, 'totp': key}
    )['id']
    shared = api.put(f'/api/v2/website-tools/{tid}/accounts/{aid}/access/bot:ops', json={'on': True}, headers=headers())
    assert shared.status_code == 200, shared.text
    with api.app.state.store.read() as c:
        row = c.execute('SELECT kind,env,preview,has_totp,ciphertext FROM credentials WHERE id=?', (aid,)).fetchone()
        assert (row['kind'], row['env'], row['preview'], row['has_totp']) == ('login', '', '', 1)
        assert isinstance(row['ciphertext'], bytes)
        for table in ('credentials', 'events', 'idempotency', 'tool_calls', 'messages'):
            dump = str([tuple(r) for r in c.execute(f'SELECT * FROM {table}')])
            assert password not in dump and key not in dump and key.lower() not in dump, table
    assert aid not in json.dumps(get(api, 'credentials'))
    as_bot(api, 'ops')
    assert aid not in api.get('/api/v2/credentials', headers=headers('ops-test')).text
    assert (
        post(api, f'credentials/{aid}', {'name': 'x', 'secret': 'y'}, expected=409)['error']['code']
        == 'website_account'
    )
    assert post(api, f'credentials/{aid}/reveal', {})['value'] == password  # a signed-in administrator: the password


def test_the_credential_routes_keep_the_vault_they_were_set_up_with(api, monkeypatch):
    """Credentials and the credential cards keep the vault the app made where their routes were added, as their install
    closures did: a later app.state.vault is not the one they read."""
    setup(api)
    row = create(api)
    monkeypatch.setattr(api.app.state, 'vault', object())
    assert [r['id'] for r in get(api, 'credentials')['credentials']] == [row['id']]
    assert post(api, f"credentials/{row['id']}/reveal", {})['value'] == 'phx-synthetic-private-987654'
    post(api, 'credential-imports', {'env': 'JIRA_BASIC_AUTH', 'bot': 'doc-updater'}, expected=409)  # on no computer


def test_runtime_and_gateway_credentials_skip_write_transaction_when_nothing_is_due(api, monkeypatch):
    setup(api)
    explicit_only(api)
    machine = runner(api)
    assign(api, machine, 'finance')
    ready(api, machine, ['finance'])
    post(api, 'chat/finance', {'text': 'Quick check with no credentials'})
    attempt = claim(api, machine)
    store = api.app.state.store
    real_tx = store.transaction
    tx_calls = 0

    def counting_tx(*a, **kw):
        nonlocal tx_calls
        tx_calls += 1
        return real_tx(*a, **kw)

    monkeypatch.setattr(store, 'transaction', counting_tx)
    # Bot holds zero credentials: credential-runtime answers from read_transaction with 0 write transactions.
    assert get(api, 'credential-runtime', attempt['token']) == {'credentials': []}
    assert tx_calls == 0
    # Turn was not handed a Tico Gateway model: runner-gateway-credentials answers with 0 write transactions.
    assert get(api, f"runner-gateway-credentials?attempt={attempt['id']}", machine['token']) == {'credentials': []}
    assert tx_calls == 0
    # Once a real credential is granted, credential-runtime takes the write transaction to record its use.
    monkeypatch.setattr(store, 'transaction', real_tx)
    cid = create(api)['id']
    post(api, f'credentials/{cid}/grants', {'subject': 'bot:finance'})
    monkeypatch.setattr(store, 'transaction', counting_tx)
    delivered = get(api, 'credential-runtime', attempt['token'])['credentials']
    assert len(delivered) == 1 and tx_calls == 1
