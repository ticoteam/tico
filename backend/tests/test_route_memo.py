"""Apps built in one process share their routes' field validators (backend/tests/route_memo.py), never their handlers,
state or each other's types."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal

import fastapi
import pydantic
import pytest
import starlette
from fastapi import Depends, FastAPI, Header, Query
from fastapi import routing as fastapi_routing
from fastapi.testclient import TestClient
from pydantic import BaseModel

from backend import deps as D
from backend.tests import route_memo as RM

# The versions whose route building route_memo's keys were checked against: what get_dependant, ModelField and
# compile_path read. An upgrade can make them read more than a key holds.
REVIEWED = {"fastapi": "0.141.1", "starlette": "1.8.0", "pydantic": "2.14.1"}


@pytest.fixture(autouse=True)
def no_cap_clear(monkeypatch):
    """A cache reaching its cap clears itself; these tests compare what two builds share, so none clears mid-test."""
    monkeypatch.setattr(RM, "ADAPTER_LIMIT", 10**9)


def build(store):
    """An app the way create_app builds one: handlers and models made inside a function, over its own state."""
    app = FastAPI()

    class Note(BaseModel):  # one class per app
        text: str

    @app.get("/items/{item_id}")
    def item(item_id: int, kind: Literal["a", "b"] = Query("a"), limit: int = Query(10, ge=1)):
        return {"store": store, "item": item_id, "kind": kind, "limit": limit}

    @app.post("/notes")
    def note(body: Note):
        return {"store": store, "text": body.text}

    return app


def dependant(app, path):
    return next(r for r in app.routes if getattr(r, "path", None) == path).dependant


def fields(app, path):
    found = dependant(app, path)
    return found.path_params + found.query_params + found.body_params


def route(app, path):
    return next(r for r in app.routes if getattr(r, "path", None) == path)


def test_a_second_app_reuses_validators_but_keeps_its_own_state_and_types():
    first, second = build("first"), build("second")
    # FastAPI really goes through the memo: a renamed or bypassed get_dependant or compile_path fails here.
    assert route(first, "/items/{item_id}").path_regex is route(second, "/items/{item_id}").path_regex
    assert RM.DEPENDANTS
    one, two = dependant(first, "/items/{item_id}"), dependant(second, "/items/{item_id}")
    assert one.call is not two.call and one.query_params is not two.query_params
    shared = list(zip(fields(first, "/items/{item_id}"), fields(second, "/items/{item_id}")))
    assert len(shared) == 3
    for a, b in shared:
        assert a is b and a._type_adapter is b._type_adapter, a.name
    # A model made inside the function is each app's own, and is never kept by the cache.
    (note_a,), (note_b,) = fields(first, "/notes"), fields(second, "/notes")
    assert note_a is not note_b and note_a._type_adapter is not note_b._type_adapter
    assert not any(".build.<locals>." in repr(key) for key in [*RM.ADAPTERS, *RM.DEPENDANTS])
    assert all(template.call is None for template in RM.DEPENDANTS.values())
    sizes = len(RM.ADAPTERS), len(RM.DEPENDANTS)
    build("third")
    assert (len(RM.ADAPTERS), len(RM.DEPENDANTS)) == sizes

    client = TestClient(second)
    assert client.get("/items/7?kind=b&limit=3").json() == {"store": "second", "item": 7, "kind": "b", "limit": 3}
    assert client.post("/notes", json={"text": "hi"}).json() == {"store": "second", "text": "hi"}
    for bad in ("/items/x", "/items/7?kind=c", "/items/7?limit=0"):
        assert client.get(bad).status_code == 422, bad
    assert client.post("/notes", json={}).status_code == 422


def injected(store):
    """An app whose handler takes its services as `deps: Injected`, as every route module's does."""
    app = FastAPI()
    app.state.deps = SimpleNamespace(store=store)  # what get_deps hands the handler: this app's own

    @app.get("/who/{n}")
    def who(n: int, deps: D.Injected, q: int = Query(1, ge=1)):
        return {"store": deps.store, "n": n, "q": q}

    return app


def test_a_handler_taking_injected_services_is_shared_but_answers_from_its_own_app(monkeypatch):
    first, second = injected("first"), injected("second")
    one, two = dependant(first, "/who/{n}"), dependant(second, "/who/{n}")
    assert one.call is not two.call and one.dependencies is not two.dependencies
    # The Depends below it names the module's get_deps: each app has a copy of its own, never a handler.
    assert one.dependencies[0] is not two.dependencies[0] and one.dependencies[0].call is D.get_deps
    assert two.dependencies[0].call is D.get_deps
    assert all(template.call is None for template in RM.DEPENDANTS.values())
    for app, store in ((first, "first"), (second, "second")):
        assert TestClient(app).get("/who/3?q=2").json() == {"store": store, "n": 3, "q": 2}
        assert TestClient(app).get("/who/3?q=0").status_code == 422
    second.dependency_overrides[D.get_deps] = lambda: SimpleNamespace(store="override")
    assert TestClient(second).get("/who/1").json()["store"] == "override"
    assert TestClient(first).get("/who/1").json()["store"] == "first"
    # What FastAPI builds without the memo: the same document.
    monkeypatch.setattr(fastapi_routing, "get_dependant", RM._get_dependant)
    assert injected("plain").openapi() == first.openapi()


def tuned(tune: int = Query(1)):
    """A module-level dependency: kept by identity, with its signature by value."""
    return tune


def tuned_app():
    app = FastAPI()

    @app.get("/t")
    def t(value: Annotated[int, Depends(tuned)]):
        return {"value": value}

    return app


def test_an_app_changing_its_dependency_tree_changes_no_other_app():
    first = tuned_app()
    dependant(first, "/t").dependencies[0].call = lambda: -1  # one app's tree, changed in place
    dependant(first, "/t").dependencies[0].query_params.clear()
    second = tuned_app()
    assert dependant(second, "/t").dependencies[0].call is tuned
    assert TestClient(second).get("/t?tune=4").json() == {"value": 4}


def test_a_dependency_whose_default_changed_is_analysed_again(monkeypatch):
    assert TestClient(tuned_app()).get("/t").json() == {"value": 1}
    monkeypatch.setattr(tuned, "__defaults__", (Query(7),))  # the same function, with a new default
    assert TestClient(tuned_app()).get("/t").json() == {"value": 7}


def test_a_dependency_made_inside_a_function_is_never_kept():
    def closure_app():
        app = FastAPI()

        def mine():  # one per app
            return "mine"

        @app.get("/c")
        def c(value: Annotated[str, Depends(mine)], limit: int = Query(5, le=9)):
            return {"value": value, "limit": limit}

        return app

    before = len(RM.DEPENDANTS)
    apps = closure_app(), closure_app()
    assert len(RM.DEPENDANTS) == before
    assert dependant(apps[0], "/c").dependencies[0] is not dependant(apps[1], "/c").dependencies[0]
    assert TestClient(apps[1]).get("/c").json() == {"value": "mine", "limit": 5}
    with pytest.raises(RM.Uncacheable):
        RM.frozen(Depends(lambda: 1))
    with pytest.raises(RM.Uncacheable):
        RM.frozen(Depends(D.get_deps, max_concurrency=2))  # a limit of its own, counted per declaration


def test_keys_tell_apart_values_that_compare_equal():
    assert len({RM.frozen(1), RM.frozen(True), RM.frozen(1.0)}) == 3
    assert RM.frozen(Literal[1]) != RM.frozen(Literal[True])
    assert RM.frozen((1, [2])) != RM.frozen((1, (2,)))
    assert RM.adapter_key(Query(1), None) != RM.adapter_key(Query(True), None)
    assert RM.adapter_key(Query(1, ge=1), None) != RM.adapter_key(Query(1, ge=2), None)
    assert RM.adapter_key(Query(1, ge=1), None) == RM.adapter_key(Query(1, ge=1), None)

    class Local(BaseModel):
        x: int

    for made_here in (Local, list[Local], lambda: 1, object()):
        with pytest.raises(RM.Uncacheable):
            RM.frozen(made_here)


def test_a_signature_differing_only_in_what_get_dependant_reads_is_not_shared():
    """Header(None) and Header(None, convert_underscores=False) build the same validator but different aliases."""

    def header_app(convert):
        app = FastAPI()

        @app.get("/h")
        def read(x_token: str | None = Header(None, convert_underscores=convert)):
            return {"token": x_token}

        return app

    converted, kept = header_app(True), header_app(False)
    assert dependant(converted, "/h").header_params[0].alias == "x-token"
    assert dependant(kept, "/h").header_params[0].alias == "x_token"
    assert TestClient(kept).get("/h", headers={"x_token": "t"}).json() == {"token": "t"}
    assert header_app(True) and dependant(header_app(False), "/h").header_params[0].alias == "x_token"


def test_only_test_processes_patch_fastapi():
    """The root conftest.py installs the memo in every test process; a server process importing the app keeps
    FastAPI's own route building."""
    import fastapi.routing

    assert fastapi.routing.get_dependant is RM.get_dependant and fastapi.routing.compile_path is RM.compile_path
    check = (
        "import backend.app, fastapi.routing as r, fastapi.dependencies.utils as u, starlette.routing as s\n"
        "from fastapi._compat import v2\n"
        "from backend.tests import route_memo as RM\n"
        "assert r.get_dependant is u.get_dependant is RM._get_dependant\n"
        "assert r.compile_path is s.compile_path is RM._compile_path\n"
        "assert v2.ModelField.__post_init__ is RM._build_adapter\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", check],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
