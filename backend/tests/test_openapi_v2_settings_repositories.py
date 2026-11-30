"""The answers the web app's Settings > General repository calls read (backend/api_schemas/repositories.py), checked
against what the routes return with a fake GitHub: each route the typed web client calls
(web/src/features/settings/queries.ts) answers its declared shape, and every field it returns is declared."""

import re

import pytest

from backend.tests.helpers.github_app import api, auth, connect, gh  # noqa: F401 - fixtures
from backend.tests.helpers.openapi_v2 import conforms, refused, undeclared
from backend.tests.helpers.repositories import catalog


@pytest.fixture
def call(api):  # noqa: F811 - the fixture above
    document = api.get("/api/v2/openapi.json", headers=auth()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}
    sent = iter(range(1000))

    def check(operation, method, path, **kw):
        response = getattr(api, method)(path, headers=auth() | {"Idempotency-Key": f"repos-{next(sent)}"}, **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        loose = sorted({re.sub(r"\[\d+\]", "[]", f) for f in undeclared(response.json(), schema, document)})
        assert loose == [], (operation, loose)
        return response.json()

    return check


def test_the_repository_list_a_tick_and_the_default_answer_their_declared_shape(api, gh, call):  # noqa: F811
    """A refreshed list says which repositories GitHub archived; a tick answers the stored row, its switches 0 or 1."""
    catalog(api, gh)
    gh.repositories = [{**r, "archived": r["full_name"] == "Acme/docs"} for r in gh.repositories]
    listed = call("refreshRepositories", "post", "/api/v2/repositories/refresh")
    assert {r["full_name"]: r["archived"] for r in listed["repositories"]}["Acme/docs"] is True
    assert call("listRepositories", "get", "/api/v2/repositories") == listed
    ticked = call("updateRepository", "put", "/api/v2/repositories/Acme/product", json={"enabled": True})
    assert ticked["enabled"] == 1 and ticked["full_name"] == "Acme/product"
    saved = call("setRepositoryDefaults", "put", "/api/v2/repositories/settings", json={"new_bot_default": "read"})
    assert saved == {"new_bot_default": "read"}


def test_a_product_repository_preview_and_create_answer_their_declared_shape(api, gh, call, monkeypatch):  # noqa: F811
    """The preview's private, empty repository is what the create takes back unchanged."""
    from backend import repositories

    monkeypatch.setattr(repositories, "queue_sync", lambda service, refresh=False: None)
    connect(api, administration="true")
    gh.permissions = {"administration": "write", "metadata": "read"}
    preview = call("previewProductRepository", "get", "/api/v2/github/product-repos/preview?name=tico-recorder")
    assert preview["auto_init"] is False and preview["capability"] == "available"
    body = {k: preview[k] for k in ("org", "name", "visibility", "auto_init")} | {"confirmed": True}
    created = call("createProductRepository", "post", "/api/v2/github/product-repos", json=body)
    assert created["repository"] == "Acme/tico-recorder" and created["auto_init"] is False


def test_a_tick_on_a_repository_gone_since_the_list_and_one_by_a_teammate_are_refusals_the_contract_publishes(
    api,  # noqa: F811 - the fixture above
    gh,  # noqa: F811
):
    """A repository removed after the page listed it answers 404, and a teammate who is not an admin 403: both are
    declared, with the shared error body."""
    catalog(api, gh)
    document = api.get("/api/v2/openapi.json", headers=auth()).json()
    gone = api.put("/api/v2/repositories/Acme/removed", json={"enabled": True}, headers=auth())
    refused(document, "updateRepository", gone, 404, "not_found")
    teammate = api.put("/api/v2/repositories/Acme/product", json={"enabled": True}, headers=auth("person-test"))
    refused(document, "updateRepository", teammate, 403, "forbidden")
