"""Jira Cloud at the network seam (item_sources/jira.py `TRANSPORT`) for two-way issue sync: the real Jira provider, its
`SYNC` and its outbound sender run against it. It keeps what backend/tests/helpers/issue_sync_fake.py's FakeTracker
keeps (`issues`, `calls`, `fail`, `lost`, `writes()`), so the conformance suite runs against it unchanged, and answers
the calls Jira's sync makes: JQL search (`POST /rest/api/3/search/jql`, `id in (...)`), an issue read, a summary `PUT`,
the transitions an issue offers (`?expand=transitions.fields`) and the one that moves it, and a project's statuses."""

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from backend import outbound_actions as OA

HOST = "acme.atlassian.net"
TOKEN = "jira-synthetic-acme-7788990011"
USER = "ops@acme.example"
STATUSES = ("s-todo", "s-doing", "s-review", "s-qa", "s-ship", "s-done")
UPDATED = "2026-12-01T10:00:00.000+0000"


def project_id(key: str) -> str:
    """The immutable id the fake Jira gives the project `key` names."""
    return str(10000 + sum(map(ord, key)))


@dataclass
class FakeJiraSite:
    """Issues by key (each an issue_sync_fake.Issue: title, status_id, status_name, scope), every call recorded as the
        conformance suite's fake records them: ("read", ids), ("look", key, field), ("set_title", key, title) and
        ("set_status", key, status id). `fail` answers the next write instead (OA.Refused: Jira's 403; anything else: no
        answer, nothing written); `lost` lets the next write land and loses its answer. `transitions`, when set for a
        status id, is exactly what Jira offers from it: [{"id", "to": {"id", "name"}, "fields": {...}}]; else every other
        status is offered, with no fields. `search_pages` caps a search page below what was asked; `moved` names the issue
    an old key now answers for (an issue moved to another project); `before_write`, once, runs as a status write takes
    its last look (what changes in Tico in that moment). `fail_page` answers that search page (1 the second) 503."""

    issues: dict[str, Any] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    fail: Exception | None = None
    lost: bool = False
    transitions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    searches: list[dict[str, Any]] = field(default_factory=list)
    search_pages: int = 0
    fail_page: int = 0
    timeout_search: int = 0  # the search call (1 the first) that never answers
    omit_last: bool = False
    ids: dict[str, str] = field(default_factory=dict)
    moved: dict[str, str] = field(default_factory=dict)  # an old key Jira still answers for: the issue's key now
    before_write: Any = None  # run once as a status write takes its last look, just before it sends

    def writes(self):
        return [c for c in self.calls if c[0] in ("set_title", "set_status")]

    def id_of(self, key: str) -> str:
        return self.ids.setdefault(key, str(10001 + len(self.ids)))

    def _find(self, ident: str) -> str | None:
        ident = self.moved.get(ident, ident)
        if ident in self.issues:
            return ident
        return next((k for k in self.issues if self.id_of(k) == ident), None)

    def _status(self, status_id: str) -> dict[str, Any]:
        named = next((i.status_name for i in self.issues.values() if i.status_id == status_id and i.status_name), "")
        category = "done" if status_id == "s-done" else "new" if status_id == "s-todo" else "indeterminate"
        return {"id": status_id, "name": named or status_id, "statusCategory": {"key": category}}

    def issue(self, key: str) -> dict[str, Any]:
        found = self.issues[key]
        return {
            "id": self.id_of(key),
            "key": key,
            "fields": {
                "summary": found.title,
                "status": self._status(found.status_id),
                "updated": UPDATED,
                "project": {"id": project_id(found.scope), "key": found.scope},
            },
        }

    def offered(self, key: str) -> list[dict[str, Any]]:
        here = self.issues[key].status_id
        if here in self.transitions:
            return self.transitions[here]
        return [
            {"id": f"t-{s}", "name": f"To {s}", "to": {"id": s, "name": self._status(s)["name"]}, "fields": {}}
            for s in STATUSES
            if s != here
        ]

    def _write(self, what: str, key: str, value: str) -> httpx.Response | None:
        """The write's failure, recorded first as the suite's fake does; None when it goes ahead."""
        self.calls.append((what, key, value))
        if self.fail is not None:
            failing, self.fail = self.fail, None
            if isinstance(failing, OA.Refused):
                return httpx.Response(403, json={"errorMessages": ["synthetic: no permission"]})
            raise httpx.ReadTimeout("no answer")
        return None

    def _landed(self, response: httpx.Response) -> httpx.Response:
        if self.lost:
            self.lost = False
            raise httpx.ReadError("the answer was lost")
        return response

    def __call__(self, request: httpx.Request) -> httpx.Response:
        wanted = "Basic " + base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()
        if request.headers.get("authorization") != wanted:
            return httpx.Response(401, json={"errorMessages": ["synthetic"]})
        path = request.url.path
        if path == "/rest/api/3/search/jql" and request.method == "POST":
            return self._search(json.loads(request.content))
        project = re.fullmatch(r"/rest/api/3/project/([^/]+)/statuses", path)
        if project:
            statuses = [self._status(s) for s in STATUSES]
            return httpx.Response(200, json=[{"name": "Task", "statuses": statuses}])
        parts = path.split("/")  # /rest/api/3/issue/<id or key>[/transitions]
        if len(parts) < 6 or parts[4] != "issue":
            return httpx.Response(404, json={"errorMessages": ["synthetic: no such endpoint"]})
        key = self._find(parts[5])
        what = parts[6] if len(parts) > 6 else ""
        if key is None:
            return httpx.Response(404, json={"errorMessages": ["Issue does not exist"]})
        if what == "transitions" and request.method == "GET":
            return httpx.Response(200, json={"transitions": self.offered(key)})
        if what == "transitions" and request.method == "POST":
            tid = json.loads(request.content)["transition"]["id"]
            chosen = next((t for t in self.offered(key) if t["id"] == tid), None)
            if chosen is None:
                return httpx.Response(400, json={"errorMessages": ["Transition id is not valid for this issue"]})
            failed = self._write("set_status", key, chosen["to"]["id"])
            if failed is not None:
                return failed
            self.issues[key].status_id = chosen["to"]["id"]
            return self._landed(httpx.Response(204))
        if request.method == "PUT":
            summary = json.loads(request.content)["fields"]["summary"]
            failed = self._write("set_title", key, summary)
            if failed is not None:
                return failed
            self.issues[key].title = summary
            return self._landed(httpx.Response(204))
        fields = request.url.params.get("fields", "")
        if fields == "summary,status":
            self.calls.append(("look", key, fields))
        elif fields == "status":  # a status write's last look at the ids the issue answers to
            self.calls.append(("ids", key))
            if self.before_write is not None:
                hook, self.before_write = self.before_write, None
                hook()
        else:
            self.calls.append(("read", (parts[5],)))
        return httpx.Response(200, json=self.issue(key))

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        self.searches.append(body)
        if len(self.searches) == self.timeout_search:
            raise httpx.ReadTimeout("synthetic: no answer")
        found = re.fullmatch(r"id in \((.*)\)", body["jql"])
        asked = [t.strip() for t in found.group(1).split(",")] if found else []
        self.calls.append(("read", tuple(asked)))
        keys: list[str] = []
        for token in asked:
            key = self._find(token)
            if key is None:
                return httpx.Response(
                    400, json={"errorMessages": [f"An issue with key '{token}' does not exist for field 'id'."]}
                )
            keys.append(key)
        start = int(body.get("nextPageToken") or 0)
        if self.fail_page and start and start // max(self.search_pages, 1) == self.fail_page:
            return httpx.Response(503, json={"errorMessages": ["synthetic: unavailable"]})
        size = min(int(body.get("maxResults") or 50), self.search_pages or 5000)
        page = keys[start : start + size]
        last = start + size >= len(keys)
        answer: dict[str, Any] = {"issues": [self.issue(k) for k in page]}
        if not self.omit_last:
            answer["isLast"] = last
        if not last:
            answer["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=answer)
