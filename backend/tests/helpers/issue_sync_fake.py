"""A fake outside tracker for two-way issue sync's conformance suite (backend/tests/test_issue_sync_conformance.py), at
the network seam: its issues live in memory, every call is recorded, and a write can be made to fail or to leave its
outcome unknown. It registers what a real provider registers, by name: a `Provider` (backend/issue_sync_providers.py),
its item source's `SYNC` (`item_sources.source(name).SYNC`) and its outbound adapter (`outbound_actions.ADAPTERS`),
which hands `set_title` and `set_status` to `issue_sync.deliver` and `issue_sync.look_up` as a real one would.

The `jira` flavor is no fake of the engine's side at all: Jira's own Provider, item source `SYNC` and outbound sender
run, and only Jira's network is fake (backend/tests/helpers/jira_sync_fake.py at item_sources/jira.py `TRANSPORT`).
The `linear` flavor likewise runs Linear's own provider, SYNC and adapter, with only its GraphQL API fake
(backend/tests/helpers/linear_fake.py at item_sources/linear.py `TRANSPORT`), behind a record integration bound to
its workspace."""

import ipaddress
import re
import types
from dataclasses import dataclass, field
from typing import Any

import httpx

from backend import egress
from backend import issue_sync as S
from backend import issue_sync_providers as P
from backend import item_sources
from backend import outbound_actions as OA
from backend.auth import Identity
from backend.tests.helpers.api import headers, post
from backend.item_sources import jira as JS
from backend.tests.helpers import jira_sync_fake as J
from backend.tests.helpers.credentials import setup

SITE = "tracker.acme.example"
WORKSPACE = "acme-hq"
TOKEN = "tracker-synthetic-acme-5566778899"


@dataclass
class Flavor:
    """How one tracker spells titles: its own normalization and limit. The suite runs against each."""

    name: str
    label: str
    max_title: int
    squeeze: bool  # whitespace runs become one space and the ends are trimmed
    url: str = "https://tracker.acme.example/{workspace}/issue/{key}"  # an issue's link


JIRA = Flavor("jira", "Jira", 255, False)  # the real Jira adapter, at its network seam
LINEAR = Flavor("linear", "Linear", 255, False, "https://linear.app/{workspace}/issue/{key}")  # the real Linear adapter
FLAVORS = (
    Flavor("acme_tracker", "Acme Tracker", 255, False),
    Flavor("globex_tracker", "Globex Tracker", 40, True),
    JIRA,
    LINEAR,
)


@dataclass
class Issue:
    title: str
    status_id: str
    status_name: str = ""
    scope: str = "ENG"


@dataclass
class FakeTracker(S.Sync):
    flavor: Flavor
    issues: dict[str, Issue] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    fail: Exception | None = None  # raised by the next write instead of writing
    lost: bool = False  # the next write lands, then its answer is lost (the gate sees an exception)

    @property
    def max_title(self) -> int:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self.flavor.max_title

    def tenant(self, conn):
        return WORKSPACE

    def resolve(self, conn, ref):
        found = re.search(r"([A-Z]+-\d+)$", ref)
        issue = self.issues.get(found.group(1)) if found else None
        if found is None or issue is None:
            return None
        key = found.group(1)
        return {
            "external_id": key,
            "key": key,
            "title": issue.title,
            "status_id": issue.status_id,
            "scope": issue.scope,
        }

    def normalize_title(self, text):
        return " ".join(text.split()) if self.flavor.squeeze else text

    def read_many(self, conn, ids):
        self.calls.append(("read", tuple(ids)))
        return {
            i: S.Remote(
                self.issues[i].title, self.issues[i].status_id, self.issues[i].status_name, self.issues[i].scope
            )
            for i in ids
            if i in self.issues
        }

    def statuses(self, conn, scope):
        return [
            {"id": s, "name": s, "category": ""} for s in ("s-todo", "s-doing", "s-review", "s-qa", "s-ship", "s-done")
        ]

    def _write(self, what, issue, value):
        self.calls.append((what, issue, value))
        if self.fail is not None:
            failing, self.fail = self.fail, None
            raise failing
        if what == "set_title":
            self.issues[issue].title = value
        else:
            self.issues[issue].status_id = value
        if self.lost:
            self.lost = False
            raise TimeoutError("the answer was lost")
        return {"ok": True, what: value}

    def set_title(self, conn, id, title):
        return self._write("set_title", id, title)

    def set_status(self, conn, id, status_id):
        return self._write("set_status", id, status_id)

    def reconcile(self, conn, id, field):
        self.calls.append(("look", id, field))
        found = self.issues.get(id)
        if found is None:
            return None
        return self.normalize_title(found.title) if field == "title" else found.status_id

    def writes(self):
        return [c for c in self.calls if c[0] in ("set_title", "set_status")]


def _prepare(c, settings, actor, destination, payload, *, operation, connection_id, task_id=None):
    return "external", destination


def provide(api, monkeypatch, flavor: Flavor) -> tuple[str, Any]:
    """(connection, fake) for a flavor: a record integration Ben writes through, and the tracker behind it."""
    if flavor.name == LINEAR.name:
        from backend.tests.helpers import linear_fake as LF

        fake = LF.install(monkeypatch)
        tool = LF.tool(api)
        LF.bind(api, tool)
        grant(api, tool, "human:ben")
        return tool, fake
    tool = connection(api, flavor)
    return tool, register(monkeypatch, flavor, {tool})


def register(monkeypatch, flavor: Flavor, allowed: set[str]) -> Any:
    """Register the fake under `flavor.name` everywhere the engine looks a provider up, for this test only. Jira is
    registered already: only its network is replaced."""
    if flavor.name == JIRA.name:
        return jira_site(monkeypatch)
    fake = FakeTracker(flavor)
    provider = P.Provider(
        name=flavor.name,
        label=flavor.label,
        item_type="issue",
        writable=lambda c, cid: cid in allowed,
        tenant=lambda c, cid: WORKSPACE if cid in allowed else "",
        tenant_of=lambda link: str(link["url"]).split("/")[3],
        write_key=P.JIRA.write_key,
        scope=lambda key: key.partition("-")[0],
        audience=f"everyone in the {flavor.label} workspace",
    )
    monkeypatch.setitem(P._REGISTRY, flavor.name, provider)
    module = types.SimpleNamespace(SYNC=fake)
    real = item_sources.source
    monkeypatch.setattr(item_sources, "source", lambda name: module if name == flavor.name else real(name))
    adapter = OA.Adapter(
        flavor.name,
        _prepare,
        S.deliver,
        S.look_up,
        defaults={"external": "on_their_own", "internal": "on_their_own"},
    )
    monkeypatch.setitem(OA.ADAPTERS, flavor.name, adapter)
    return fake


# ----------------------------------------------------------------------------- the company side


def store(api):
    return api.app.state.store


def jira_site(monkeypatch) -> Any:
    """A fake Jira Cloud site behind item_sources/jira.py's TRANSPORT, its host resolving to a public address."""
    site = J.FakeJiraSite()
    monkeypatch.setattr(egress, "resolve", lambda host: [ipaddress.ip_address("93.184.215.14")])
    monkeypatch.setattr(JS, "TRANSPORT", httpx.MockTransport(site))
    return site


def connection(api, flavor: Flavor | None = None):
    """A record integration with a shared read and write key that Ben may write through: on a Jira Cloud site for the
    Jira flavor."""
    jira = flavor is not None and flavor.name == JIRA.name
    site, token = (J.HOST, J.TOKEN) if jira else (SITE, TOKEN)
    setup(api)
    made = post(api, "api-tools", {"name": "Tracker", "base_url": f"https://{site}", "auth_scheme": "basic_password"})
    key = {"name": "Tracker key", "value": token, "username": "ops@acme.example", "access_level": "read_write"}
    post(api, f"api-tools/{made['id']}/keys", key)
    r = api.patch(f"/api/v2/api-tools/{made['id']}", json={"record_owner": "outside"}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    grant(api, made["id"], "human:ben")
    return made["id"]


def grant(api, tool, subject, level="read_write"):
    with store(api).transaction() as c:
        key = c.execute("SELECT id FROM credentials WHERE tool_id=?", (tool,)).fetchone()[0]
        c.execute("UPDATE credential_grants SET revoked_at=? WHERE credential_id=? AND subject=?", ("x", key, subject))
        api.app.state.vault.grant(c, Identity("human:ana", "owner", "ana@acme.example"), key, subject)
        c.execute(
            "UPDATE credential_grants SET access_level=? WHERE credential_id=? AND subject=? AND revoked_at IS NULL",
            (level, key, subject),
        )


def linked_task(api, flavor: Flavor, tool: str, key="ENG-7", title="Fix the login page", **more):
    if flavor.name == JIRA.name:
        url = f"https://{J.HOST}/browse/{key}"
    else:
        url = flavor.url.format(workspace=WORKSPACE, key=key)
    task = post(api, "tasks", {"owner": "ops", "title": title, "body": "Login fails.", **more}, token="ben-test")
    links = post(api, f"tasks/{task['id']}/links", {"url": url}, token="ben-test")["links"]
    lid = next(link["id"] for link in links if link["url"] == url)
    with store(api).transaction() as c:  # what the tracker's item source would store for the link
        c.execute(
            "UPDATE task_links SET source=?, item_type='issue', item_key=?, connection_id=? WHERE id=?",
            (flavor.name, key, tool, lid),
        )
    return task["id"], lid


def consent(api, tid, lid, token="ben-test", **more):
    url = f"/api/v2/tasks/{tid}/links/{lid}/sync"
    preview = api.post(url, json={"dry_run": True, **more}, headers=headers(token))
    assert preview.status_code == 200, preview.text
    done = api.post(
        url, json={"consent_hash": preview.json()["preview"]["consent_hash"], **more}, headers=headers(token)
    )
    assert done.status_code == 200, done.text
    return done.json()["pair"]


def deliver(api, most=20):
    """Run the outbound gate's worker until nothing is due: each sync write goes through its permit and the adapter.
    The states each attempt ended in."""
    ended = []
    for _ in range(most):
        claimed = OA.claim(store(api))
        if claimed is None:
            break
        ended.append(OA.attempt(store(api), claimed))
    return ended
