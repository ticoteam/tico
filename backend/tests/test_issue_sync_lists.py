"""What the issue sync screens read to build a status map (backend/issue_sync.py `connections`, `statuses`): the
connections each tracker syncs through, and the statuses one of them offers, read from the tracker itself for someone
who may change the pipeline the map is for."""

import httpx
import pytest

from backend.item_sources import jira as JS
from backend.tests.helpers import issue_sync_fake as F
from backend.tests.helpers import jira_sync_fake as J
from backend.tests.helpers import linear_fake as LF
from backend.tests.helpers.api import headers, post


@pytest.fixture
def eng(api):
    """A pipeline Eng (Build, Review) Ana may change and Cara may not."""
    from backend.tests.helpers.engine import pipeline

    with api.app.state.store.transaction() as c:
        pipeline(
            c, "eng", "Eng", stages=({"name": "Build", "owner": "assignee"}, {"name": "Review", "owner": "assignee"})
        )
    return "eng"


def _connections(api, token="ana-test"):
    return api.get("/api/v2/issue-sync/connections", headers=headers(token))


def _statuses(api, token="ana-test", **query):
    return api.get("/api/v2/issue-sync/statuses", params=query, headers=headers(token))


def test_connections_are_each_trackers_record_integrations_by_name(api, monkeypatch):
    jira = F.connection(api, F.JIRA)
    plain = post(
        api, "api-tools", {"name": "Jira scratch", "base_url": f"https://{J.HOST}", "auth_scheme": "basic_password"}
    )
    LF.install(monkeypatch)
    linear = LF.tool(api, name="Linear HQ")
    LF.bind(api, linear)
    r = _connections(api, token="ben-test")
    assert r.status_code == 200, r.text
    listed = {(c["provider"], c["connection_id"]): c for c in r.json()["connections"]}
    assert set(listed) == {("jira", jira), ("linear", linear)}  # a tool that is no record integration is not one
    assert listed[("jira", jira)] == {
        "provider": "jira",
        "label": "Jira",
        "connection_id": jira,
        "name": "Tracker",
        "tenant": J.HOST,
    }
    assert listed[("linear", linear)]["name"] == "Linear HQ" and listed[("linear", linear)]["tenant"] == LF.WORKSPACE
    assert plain["id"] not in {c["connection_id"] for c in r.json()["connections"]}


def test_statuses_are_read_from_the_tracker_for_who_may_change_the_pipeline(api, eng, monkeypatch):
    jira = F.connection(api, F.JIRA)
    F.jira_site(monkeypatch)
    r = _statuses(api, pipeline_id=eng, provider="jira", connection_id=jira, scope="ENG")
    assert r.status_code == 200, r.text
    got = r.json()["statuses"]
    assert [s["id"] for s in got] == list(J.STATUSES)
    assert {s["id"]: s["category"] for s in got}["s-done"] == "done"
    refused = _statuses(api, token="cara-test", pipeline_id=eng, provider="jira", connection_id=jira, scope="ENG")
    assert refused.status_code == 403 and "pipeline" in refused.json()["error"]["detail"]


def test_statuses_name_the_refusal_before_and_after_asking_the_tracker(api, eng, monkeypatch):
    jira = F.connection(api, F.JIRA)
    unknown = _statuses(api, pipeline_id=eng, provider="nowhere", connection_id=jira)
    assert unknown.status_code == 422 and unknown.json()["error"]["code"] == "provider"
    plain = post(
        api, "api-tools", {"name": "Jira scratch", "base_url": f"https://{J.HOST}", "auth_scheme": "basic_password"}
    )
    other = _statuses(api, pipeline_id=eng, provider="jira", connection_id=plain["id"], scope="ENG")
    assert other.status_code == 422 and other.json()["error"]["code"] == "record_integration"
    F.jira_site(monkeypatch)
    monkeypatch.setattr(JS, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(503, json={})))
    down = _statuses(api, pipeline_id=eng, provider="jira", connection_id=jira, scope="ENG")
    assert down.status_code == 502 and down.json()["error"]["code"] == "statuses_unreadable"
    assert down.json()["error"]["detail"].startswith("Jira's statuses could not be read")
