"""Small fixtures and helpers that many test modules share. A module imports the fixtures it uses by name, the way
the finance tests import theirs from finance_fixtures.py; an autouse fixture applies to each module that imports it."""

import pytest

from backend.blobs import Blobs
from backend.store import H


@pytest.fixture
def c(company):
    """A transaction on the fictional company's store (helpers/company.py), open for the whole test."""
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def store_with_blobs(company):
    """The company's store with a blob store, for tests that write files."""
    company.blobs = Blobs(company.settings)
    return company


@pytest.fixture(autouse=True)
def private_tasks_have_an_unrelated_manager(api):
    """Keep privacy negatives outside the parties' org chains (helpers/api.py unrelated_task_managers)."""
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)


def refusal(rule):
    """Expect a refusal whose rule matches `rule`."""
    return pytest.raises(H.Refused, match=rule)


def refused(fn, rule):
    """Call `fn`, expect it refused by exactly `rule`, and give the refusal's detail."""
    with pytest.raises(H.Refused) as raised:
        fn()
    assert raised.value.rule == rule, raised.value
    return raised.value.detail


def task_version(c, task_id):
    return H.task(c, task_id)["version"]


def tx(api):
    return api.app.state.store.transaction()


def rows(api, sql, *args):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def sql(api, query, args=()):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(query, args)]


def connect_gateway(api):
    """Point the server at a synthetic HQ gateway."""
    settings = api.app.state.store.settings
    settings.gateway_key, settings.gateway_url = "gw-synthetic", "https://hq.example/v1/gateway/decisions"


def recorded(name):
    """A recorded vendor answer (backend/tests/fixtures/vendors), with its source note required."""
    import json
    from pathlib import Path

    data = json.loads((Path(__file__).parents[1] / "fixtures" / "vendors" / name).read_text())
    assert isinstance(data.get("_source"), str) and data["_source"], f"{name} has no source note"
    return {key: value for key, value in data.items() if key != "_source"}
