"""The shared world of two-way issue sync's conformance suite (backend/tests/test_issue_sync_conformance.py): its status
map, the World a test runs in, and the steps each test takes (pair, turn, move, retitle, resolve). Jira's own sync
tests (backend/tests/test_jira_sync.py) take the same steps."""

import json
from dataclasses import dataclass
from typing import Any

from backend import issue_sync as S
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import issue_sync_fake as F
from backend.tests.helpers.api import headers

# Build <-> Doing, To do -> Build too (many to one), Review <-> In review, QA not shown, Ship <-> Shipping, done <-> Done.
MAP = [
    {"stage_id": "eng-build", "status_id": "s-doing", "status_name": "Doing", "inbound": True, "outbound": True},
    {"stage_id": "eng-build", "status_id": "s-todo", "status_name": "To do", "inbound": True, "outbound": False},
    {"stage_id": "eng-review", "status_id": "s-review", "status_name": "In review", "inbound": True, "outbound": True},
    {"stage_id": "eng-ship", "status_id": "s-ship", "status_name": "Shipping", "inbound": True, "outbound": True},
    {"stage_id": S.DONE, "status_id": "s-done", "status_name": "Done", "inbound": True, "outbound": True},
]


@dataclass
class World:
    api: Any
    fake: F.FakeTracker
    flavor: F.Flavor
    tool: str
    map_id: str
    tid: str = ""
    lid: str = ""
    pair: str = ""

    @property
    def store(self):
        return F.store(self.api)


def paired(
    w: World, title="Fix the login page", remote_title=None, status="s-doing", key="ENG-7", read: Any = None
) -> World:
    """A task in Build linked to the issue, which Tico has read once (with `read`'s fields beside its status), and the
    pair its owner Ben consented to."""
    remote_title = title if remote_title is None else remote_title
    w.fake.issues[key] = F.Issue(remote_title, status)
    w.tid, w.lid = F.linked_task(w.api, w.flavor, w.tool, key=key, title=title, pipeline="eng")
    with w.store.transaction() as c:  # what the item source keeps from its last read of the issue
        now = H.now()
        c.execute(
            "INSERT INTO item_metadata(id, source, item_type, item_key, connection_id, title, fields, "
            "metadata_version, read_at, created_at, updated_at) VALUES (?,?,'issue',?,?,?,?,1,?,?,?)",
            (
                H.new_id(),
                w.flavor.name,
                key,
                w.tool,
                remote_title,
                json.dumps({"status": status, "status_id": status, **(read or {})}),
                now,
                now,
                now,
            ),
        )
    w.pair = F.consent(w.api, w.tid, w.lid)["id"]
    return w


def turn(w: World, deliver=True):
    """The engine reads and settles the pair, the gate sends what it queued, and the engine reads the echo."""
    S.reconcile(w.store, [w.pair])
    if deliver:
        F.deliver(w.api)
        S.reconcile(w.store, [w.pair])


def field(w: World, name: str) -> dict[str, Any]:
    with w.store.read() as c:
        view = S.pair_view(c, w.pair)
    return next(f for f in view["fields"] if f["field"] == name)


def task(w: World) -> dict[str, Any]:
    with w.store.read() as c:
        return dict(H.task(c, w.tid) or {})


def retitle(w: World, title: str):
    r = w.api.post(f"/api/v2/tasks/{w.tid}", json={"title": title}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text


def move(w: World, to: str, by="human:ben", why=None):
    with w.store.transaction() as c:
        E.move(c, w.tid, to, by, why)


def writes(w: World):
    return w.fake.writes()


def events(w: World, kind: str):
    with w.store.read() as c:
        return [
            json.loads(r[0] or "{}")
            for r in c.execute("SELECT detail FROM events WHERE action=? AND target=? ORDER BY rowid", (kind, w.tid))
        ]


def resolve(w: World, field_name: str, choice: str, why="", token="ben-test"):
    return w.api.post(
        f"/api/v2/tasks/{w.tid}/sync/resolve",
        json={"field": field_name, "choice": choice, "why": why},
        headers=headers(token),
    )
