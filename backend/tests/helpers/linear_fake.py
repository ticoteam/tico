"""A fake Linear GraphQL API at the network edge (`item_sources.linear.TRANSPORT`), and a Linear record integration
bound to its workspace, shared by the Linear tests and the issue sync conformance suite's Linear flavor.

The fake keeps issues by identifier (`ENG-7`), each with a UUID made from it (or set in `ids`: an issue moved to another
team keeps its UUID under its new identifier), answers the operations Tico sends by name (LinearViewer, LinearTenant,
LinearIssue, LinearIssues, LinearStates, LinearIssueUpdate) and records each call. As Linear's own API does, `issue(id:)`
takes a UUID or an identifier, while the batch filter `issues(filter: { id: { in } })` (an IDComparator) matches UUIDs
only: an identifier there matches nothing. A write is recorded under the identifier of the issue it found, as the
conformance suite's fake records it.
Its viewer is a workspace app unless a test says otherwise; `answers` queues raw answers for the next calls."""

import ipaddress
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from backend import egress
from backend.item_sources import linear as LS
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.credentials import setup

PUBLIC = "93.184.215.14"
WORKSPACE = "acme-hq"
ORG = "0b9e6a52-0000-4000-8000-0000000000aa"
APP_USER = "0b9e6a52-0000-4000-8000-0000000000bb"
TOKEN = "lin_oauth_synthetic_acme_5566778899"
TEAM_ID = "0b9e6a52-0000-4000-8000-0000000000cc"  # the ENG team's UUID
TYPES = {"s-todo": "unstarted", "s-doing": "started", "s-review": "started", "s-qa": "started"}
TYPES |= {"s-ship": "started", "s-done": "completed", "s-canceled": "canceled"}


def uuid_of(key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"linear:{key}"))


@dataclass
class Issue:
    title: str
    status_id: str
    status_name: str = ""
    scope: str = "ENG"


@dataclass
class FakeLinear:
    issues: dict[str, Issue] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    seen: list[dict[str, Any]] = field(default_factory=list)
    answers: list[Any] = field(
        default_factory=list
    )  # queued raw answers to the next calls: (status, json) or an exception
    write_answers: list[Any] = field(default_factory=list)  # the same, for the next writes only (nothing is applied)
    fail_page: int = 0  # the issues query with this number (1 is the first) answers an internal error
    fail: Exception | None = None  # the next write answers a refusal (Refused) or no answer (any other)
    lost: bool = False  # the next write lands, then its answer is lost
    app: bool = True
    viewer_id: str = APP_USER
    org: str = ORG
    url_key: str = WORKSPACE
    page_most: int = 50  # Linear answers at most this many nodes a page, with a cursor for the rest
    token: str = TOKEN
    bearer: bool = True  # an OAuth token is sent as `Bearer <token>`; a person's API key bare
    states_most: int = 250  # workflow states a page, with a cursor for the rest
    now: float = 0.0  # a clock a test may read as Linear's (`item_sources.linear.CLOCK`)
    per_call: float = 0.0  # seconds each call takes on that clock
    before_look: Callable[[], object] | None = None  # runs as Linear is asked for one issue (a test's "meanwhile")
    refuse: dict[str, str] = field(default_factory=dict)  # id or identifier: the error code a look at it answers
    ids: dict[str, str] = field(default_factory=dict)  # an identifier's UUID when not the one made from it (a move)

    def writes(self):
        return [c for c in self.calls if c[0] in ("set_title", "set_status")]

    def id_of(self, key: str) -> str:
        """The issue's UUID: the one made from its identifier, or the one it kept when it moved team."""
        return self.ids.get(key) or uuid_of(key)

    def _find(self, ref: str, uuid_only: bool = False) -> tuple[str, Issue] | None:
        for key, issue in self.issues.items():
            if (ref.upper() == key and not uuid_only) or ref.lower() == self.id_of(key):
                return key, issue
        return None

    def node(self, key: str, issue: Issue) -> dict[str, Any]:
        return {
            "id": self.id_of(key),
            "identifier": key,
            "url": f"https://linear.app/{self.url_key}/issue/{key}",
            "title": issue.title,
            "updatedAt": "2026-12-01T00:00:00.000Z",
            "state": {
                "id": issue.status_id,
                "name": issue.status_name or issue.status_id,
                "type": TYPES.get(issue.status_id, "started"),
            },
            "team": {"id": TEAM_ID if issue.scope == "ENG" else uuid_of(f"team:{issue.scope}"), "key": issue.scope},
        }

    def viewer(self) -> dict[str, Any]:
        return {"id": self.viewer_id, "app": self.app, "organization": {"id": self.org, "urlKey": self.url_key}}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.seen.append(body)
        self.now += self.per_call
        if self.answers:
            queued = self.answers.pop(0)
            if isinstance(queued, Exception):
                raise queued
            return httpx.Response(queued[0], json=queued[1])
        if request.headers.get("authorization") != ("Bearer " if self.bearer else "") + self.token:
            return httpx.Response(
                400,
                json={
                    "errors": [{"message": "Authentication required", "extensions": {"code": "AUTHENTICATION_ERROR"}}]
                },
            )
        name, variables = body.get("operationName"), body.get("variables") or {}
        if name in ("LinearViewer", "LinearTenant"):
            return self._data({"viewer": self.viewer()})
        if name == "LinearIssue":
            self.calls.append(("look", variables["id"]))
            if self.before_look is not None:
                self.before_look()
            if variables["id"] in self.refuse:
                code = self.refuse[variables["id"]]
                return httpx.Response(
                    200, json={"data": None, "errors": [{"message": code, "extensions": {"code": code}}]}
                )
            found = self._find(variables["id"])
            if found is None:
                return httpx.Response(
                    200,
                    json={
                        "data": None,
                        "errors": [{"message": "Entity not found", "extensions": {"code": "ENTITY_NOT_FOUND"}}],
                    },
                )
            return self._data({"viewer": self.viewer(), "issue": self.node(*found)})
        if name == "LinearIssues":
            ids = list(variables["ids"])
            self.calls.append(("read", tuple(ids)))
            if self.fail_page and sum(c[0] == "read" for c in self.calls) == self.fail_page:
                return httpx.Response(200, json={"data": None, "errors": [{"extensions": {"code": "INTERNAL_ERROR"}}]})
            matched = [found for i in ids if (found := self._find(i, uuid_only=True))]  # IDComparator: UUIDs only
            start = int(variables.get("after") or 0)
            most = min(int(variables["first"]), self.page_most)
            page = matched[start : start + most]
            more = start + most < len(matched)
            info = {"hasNextPage": more, "endCursor": str(start + most) if more else None}
            return self._data(
                {"viewer": self.viewer(), "issues": {"nodes": [self.node(*f) for f in page], "pageInfo": info}}
            )
        if name == "LinearStates":
            self.calls.append(("states", json.dumps(variables.get("filter"), sort_keys=True)))
            nodes = [{"id": s, "name": s, "type": t, "team": {"id": TEAM_ID, "key": "ENG"}} for s, t in TYPES.items()]
            team = (variables.get("filter") or {}).get("team") or {}
            for field_name in ("key", "id"):  # the filter restricts the team owning each state
                if field_name in team:
                    nodes = [n for n in nodes if n["team"][field_name] == team[field_name]["eq"]]
            start = int(variables.get("after") or 0)
            most = min(int(variables["first"]), self.states_most)
            more = start + most < len(nodes)
            info = {"hasNextPage": more, "endCursor": str(start + most) if more else None}
            states = {"nodes": nodes[start : start + most], "pageInfo": info}
            return self._data({"viewer": self.viewer(), "workflowStates": states})
        if name == "LinearIssueUpdate":
            return self._update(variables["id"], variables["input"])
        return httpx.Response(
            400,
            json={"errors": [{"message": "Unknown operation", "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]},
        )

    def _data(self, data: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"data": data})

    def _update(self, ref: str, given: dict[str, Any]) -> httpx.Response:
        what, value = ("set_title", given["title"]) if "title" in given else ("set_status", given["stateId"])
        named = self._find(ref)
        self.calls.append((what, named[0] if named else ref, value))
        if self.write_answers:
            queued = self.write_answers.pop(0)
            if isinstance(queued, Exception):
                raise queued
            return httpx.Response(queued[0], json=queued[1])
        if self.fail is not None:
            failing, self.fail = self.fail, None
            if type(failing).__name__ == "Refused":
                error = {"message": str(failing), "extensions": {"code": "FORBIDDEN"}}
                return httpx.Response(200, json={"data": {"issueUpdate": None}, "errors": [error]})
            raise httpx.ReadTimeout(str(failing))
        found = self._find(ref)
        if found is None:
            error = {"message": "Entity not found", "extensions": {"code": "ENTITY_NOT_FOUND"}}
            return httpx.Response(200, json={"data": {"issueUpdate": None}, "errors": [error]})
        key, issue = found
        if what == "set_title":
            issue.title = value
        else:
            issue.status_id = value
        if self.lost:
            self.lost = False
            raise httpx.ReadTimeout("the answer was lost")
        node = self.node(key, issue)
        shown = {"id": node["id"], "identifier": key, "title": issue.title, "state": {"id": issue.status_id}}
        return self._data({"issueUpdate": {"success": True, "issue": shown}})


def install(monkeypatch) -> FakeLinear:
    """The fake behind Linear's API host for this test."""
    fake = FakeLinear()
    monkeypatch.setattr(egress, "resolve", lambda host: [ipaddress.ip_address(PUBLIC)])
    monkeypatch.setattr(LS, "TRANSPORT", httpx.MockTransport(fake))
    monkeypatch.setattr(LS, "_TURN", {})  # each test's passes start at its first identifier
    return fake


def tool(api, name="Linear", value=TOKEN, record_owner="outside", token="ana-test", auth_scheme="bearer", **more):
    """A Linear tool with one shared read and write key; a record integration unless `record_owner` is ''. An OAuth
    app token goes as `Bearer` (Tico's `bearer` scheme); a person's API key bare (`header:Authorization`)."""
    if api.app.state.store.settings.credential_kms_key != "test-key":  # once: a second setup forgets every key
        setup(api)
    made = post(
        api,
        "api-tools",
        {"name": name, "base_url": "https://api.linear.app", "auth_scheme": auth_scheme, **more},
        token=token,
    )
    key = {"name": "Linear key", "value": value, "access_level": "read_write"}
    post(api, f"api-tools/{made['id']}/keys", key, token=token)
    if record_owner:
        r = api.patch(
            f"/api/v2/api-tools/{made['id']}", json={"record_owner": record_owner}, headers=headers("ana-test")
        )
        assert r.status_code == 200, r.text
    return made["id"]


def bind(api, tool_id, token="ana-test", expected=200, **body):
    r = api.post(f"/api/v2/issue-sync/linear/{tool_id}/binding", json=body, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json() if expected == 200 else r.json()["error"]
