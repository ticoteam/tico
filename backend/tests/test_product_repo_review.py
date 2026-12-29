"""Preserve a repository-create operation's target after an ambiguous external result."""

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import github_app as G
from backend.app import create_app
from backend.tests.helpers.github_app import api, auth, connect, gh, product_repo_request  # noqa: F401


def test_product_create_lost_response_keeps_key_bound_to_original_name(api, gh, monkeypatch):
    connect(api, administration='true')
    gh.permissions = {'administration': 'write', 'metadata': 'read'}
    dropped = [False]

    def lose_first_creation_response(request):
        response = gh(request)
        if request.method == 'POST' and request.url.path == '/orgs/Acme/repos' and not dropped[0]:
            dropped[0] = True
            raise httpx.ReadTimeout('synthetic response loss after GitHub created repository', request=request)
        return response

    monkeypatch.setattr(G, 'TRANSPORT', httpx.MockTransport(lose_first_creation_response))
    body = {'org': 'Acme', 'name': 'tico-recorder', 'visibility': 'private', 'auto_init': False, 'confirmed': True}
    first = product_repo_request(api, body, key='lost-response-key')
    assert first.status_code == 409
    assert first.json()['error']['code'] == 'github_create_outcome_unknown'
    assert gh.created_repositories == {'Acme/tico-recorder'}

    changed = product_repo_request(api, {**body, 'name': 'another-product'}, key='lost-response-key')
    assert changed.status_code == 409, {
        'status': changed.status_code,
        'body': changed.json(),
        'created': sorted(gh.created_repositories),
    }
    assert changed.json()['error']['code'] == 'idempotency_conflict'
    assert gh.created_repositories == {'Acme/tico-recorder'}

    same = product_repo_request(api, body, key='lost-response-key')
    assert same.status_code == 409
    assert same.json()['error']['code'] == 'github_create_outcome_unknown'
    assert len([call for call in gh.calls if call[:2] == ('POST', '/orgs/Acme/repos')]) == 1


def test_product_operation_survives_app_restart_cache_cleanup_and_disconnect(api, gh, monkeypatch):
    lost_response = True
    connect(api, administration='true')
    gh.permissions = {'administration': 'write', 'metadata': 'read'}
    body = {'org': 'Acme', 'name': 'tico-recorder', 'visibility': 'private', 'auto_init': False, 'confirmed': True}
    gh.lose_next_product_create_response = lost_response
    first = product_repo_request(api, body, key='durable-restart')
    assert first.status_code == (409 if lost_response else 200)
    with api.app_state.store.transaction() as c:
        c.execute('DELETE FROM idempotency WHERE binding IS NULL')  # the answers; the bindings stay
        c.execute('DELETE FROM github_app')

    # A new application and service lock reopen only the disposable fixture database.
    restarted = create_app(api.app_state.store.settings)
    with TestClient(restarted, follow_redirects=False) as retry:

        def forbid_github(request):
            raise AssertionError('Durable replay must not contact GitHub')

        monkeypatch.setattr(G, 'TRANSPORT', httpx.MockTransport(forbid_github))
        same = product_repo_request(retry, body, key='durable-restart')
        assert same.status_code == first.status_code
        if lost_response:
            assert same.json()['error']['code'] == 'github_create_outcome_unknown'
        else:
            assert same.json() == first.json()
        changed = product_repo_request(retry, {**body, 'name': 'another-product'}, key='durable-restart')
        assert changed.status_code == 409
        assert changed.json()['error']['code'] == 'idempotency_conflict'
    assert gh.created_repositories == {'Acme/tico-recorder'}


@pytest.mark.slow
def test_separate_api_service_cannot_create_while_first_operation_is_in_flight(api, gh, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    connect(api, administration='true')
    gh.permissions = {'administration': 'write', 'metadata': 'read'}
    body = {'org': 'Acme', 'name': 'tico-recorder', 'visibility': 'private', 'auto_init': False, 'confirmed': True}
    started, release = Event(), Event()
    # These waits only bound a hang. Under a loaded full-suite run the first request can take well over
    # ten seconds to reach GitHub, so none of them is a timing expectation.
    hang = 120

    def hold_external_create(request):
        response = gh(request)
        if request.method == 'POST' and request.url.path == '/orgs/Acme/repos':
            started.set()
            assert release.wait(hang), 'Synthetic create was not released'
        return response

    monkeypatch.setattr(G, 'TRANSPORT', httpx.MockTransport(hold_external_create))
    separate = create_app(api.app_state.store.settings)
    assert separate.state.github_app.product_repo_create_lock is not api.app_state.github_app.product_repo_create_lock
    with TestClient(separate, follow_redirects=False) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(product_repo_request, api, body, key='separate-service')
        try:
            # Wait for the create to start, but stop as soon as the request ends without reaching it.
            deadline = time.monotonic() + hang
            while not started.wait(0.05):
                assert not pending.done(), (
                    f'The request ended before the create: {pending.result().status_code} {pending.result().text}'
                )
                assert time.monotonic() < deadline, 'Synthetic create did not start'
            same = product_repo_request(other, body, key='separate-service')
            assert same.status_code == 409
            assert same.json()['error']['code'] == 'github_create_outcome_unknown'
            changed = product_repo_request(other, {**body, 'name': 'another-product'}, key='separate-service')
            assert changed.status_code == 409
            assert changed.json()['error']['code'] == 'idempotency_conflict'
        finally:
            release.set()
        assert pending.result(timeout=hang).status_code == 200
    assert len([call for call in gh.calls if call[:2] == ('POST', '/orgs/Acme/repos')]) == 1
    assert gh.created_repositories == {'Acme/tico-recorder'}


# Independent checks for caller authority and uncertain external creation through MCP.
def mcp(api, args, token="owner-test"):
    return api.post(
        "/api/v2/mcp",
        headers=auth(token),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "tico_repo_product_create", "arguments": args},
        },
    )


def test_non_owner_cannot_invoke_hidden_product_tool_or_contact_github(api, gh):
    connect(api, administration="true")
    gh.permissions = {"administration": "write", "metadata": "read"}
    before = len(gh.calls)
    args = {"name": "tico-recorder", "operation_id": "review-non-owner", "confirm_repository": "Acme/tico-recorder"}
    for token in ("person-test", "bot-test", "agent-ops-test", "runner-test"):
        response = mcp(api, args, token)
        if response.status_code == 200:
            result = response.json()["result"]
            assert result["isError"] and result["structuredContent"]["error"] == "forbidden"
        else:
            assert response.status_code in (401, 403)
        assert len(gh.calls) == before, "a forbidden direct call must not even fetch a preview"
    assert not gh.created_repositories


def test_mcp_uncertain_creation_preserves_original_target_and_never_creates_again(api, gh):
    connect(api, administration="true")
    gh.permissions = {"administration": "write", "metadata": "read"}
    args = {"name": "tico-recorder", "operation_id": "review-uncertain-mcp", "confirm_repository": "Acme/tico-recorder"}
    gh.lose_next_product_create_response = True
    first = mcp(api, args).json()["result"]
    assert first["isError"] and first["structuredContent"]["error"] == "github_create_outcome_unknown"
    changed = mcp(api, {**args, "name": "another-product", "confirm_repository": "Acme/another-product"}).json()[
        "result"
    ]
    assert changed["isError"] and changed["structuredContent"]["error"] == "idempotency_conflict"
    same = mcp(api, args).json()["result"]
    assert same["isError"] and same["structuredContent"]["error"] == "github_create_outcome_unknown"
    assert gh.created_repositories == {"Acme/tico-recorder"}
    assert len(gh.of("/orgs/Acme/repos")) == 1
