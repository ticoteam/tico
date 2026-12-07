"""Help intake and replies through the watcher, task, approval and GitHub routes."""

import importlib.machinery
import importlib.util
import json
import re
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

import httpx
import pytest

from backend import outbound_actions as OA
from backend import (
    bot_settings,
    gateway_connection,
    needs_cache,
    outside_intake,
    pipeline_settings,
    relationship_runs,
    routing,
    watchers,
)
from backend.modules.channels.mail import mailbox_access
from backend.modules.support import support, support_hq, support_triage
from backend.entities import rules as directory_rules
from backend.entities import store as entities
from backend.store import H
from backend.tests.helpers.api import claim, get, post, put, unrelated_task_managers
from backend.tests.helpers.company import bot
from backend.tests.helpers.github import PR, SECRET, hook, pr_event
from backend.tests.helpers.watchers import hosted, report, tasks

URL = "https://hq.acme.example"
STAFF = "test-hq-key"
GATEWAY = "tgw_" + "A" * 43
COMPANY = "co_acme"
TICKET = "TK-ABCDEFGH"
ANSWER = "In Help, open the guide to connecting a second computer."


def load_watcher(name):
    script = Path(__file__).resolve().parents[2] / "templates/catalog/support-owner/software" / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_wiring", str(script))
    watcher = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(watcher)
    return watcher


class HQ:
    url = URL

    def __init__(self):
        self.ticket = None
        self.next_ticket = TICKET
        self.submissions = []
        self.replies = []
        self.reply_versions = []
        self.revise = None
        self.before_reply = None
        self.lose_receipt = False

    def __call__(self, request):
        path = request.url.path
        if path == "/v1/support" and request.method == "POST":
            fields = json.loads(request.content)
            bearer = request.headers.get("authorization")
            self.submissions.append((str(request.url), bearer))
            self.ticket = {
                "ticket_id": self.next_ticket,
                "body": fields["message"],
                "install_id": fields.get("install_id"),
                "version": fields.get("version"),
                "app_version": None,
                "created": self.now(),
                "updated": self.now(),
                "status": "open",
                "messages": [],
            }
            if bearer == f"Bearer {GATEWAY}" and fields.get("install_id"):
                self.ticket.update(
                    verified_company_id=COMPANY,
                    verified_install_id=fields["install_id"],
                    company={"id": COMPANY, "name": "Acme"},
                )
            return httpx.Response(
                201, json={"ticket_id": self.next_ticket, "secret": "test-ticket-secret", "status": "open"}
            )
        assert request.headers.get("authorization") == f"Bearer {STAFF}"
        if path == "/v1/staff/tickets":
            return httpx.Response(200, json={"tickets": [self.ticket]})
        ticket = self.ticket["ticket_id"]
        assert path in (f"/v1/staff/tickets/{ticket}", f"/v1/staff/tickets/{ticket}/reply")
        if path.endswith("/reply"):
            if self.before_reply:
                self.before_reply()
            fields = json.loads(request.content)
            self.reply_versions.append(fields["expected_last_message_id"])
            newest = max((m["id"] for m in self.ticket["messages"] if m["from"] == "person"), default=0)
            if fields["expected_last_message_id"] != newest:
                return httpx.Response(409, json={"error": "stale_reply"})
            body = fields["body"]
            self.replies.append(body)
            self.message("staff", body)
            self.ticket["status"] = "answered"
            if self.lose_receipt:
                return httpx.Response(502)
            return httpx.Response(200, json={"ticket_id": ticket, "reply_id": len(self.ticket["messages"])})
        if self.revise:
            self.revise()
        return httpx.Response(200, json=self.ticket)

    def call(self, method, path):
        return self(httpx.Request(method, self.url + path, headers={"Authorization": f"Bearer {STAFF}"})).json()

    @staticmethod
    def now():
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def message(self, author, body):
        message = {"id": len(self.ticket["messages"]) + 1, "from": author, "body": body, "created": self.now()}
        self.ticket["messages"].append(message)
        self.ticket["updated"] = self.now()


@pytest.fixture
def flow(api, tmp_path, monkeypatch):
    hq = HQ()
    monkeypatch.setenv("TICO_HQ_URL", URL)
    monkeypatch.setenv("TICO_HQ_STAFF_KEY", STAFF)
    monkeypatch.setenv("TICO_HQ_SUPPORT_BOT", "ops")
    monkeypatch.setenv("TICO_SUPPORT", "on")
    monkeypatch.setattr(support, "TRANSPORT", httpx.MockTransport(hq))
    monkeypatch.setattr(support_triage, "kick", lambda *_: None)
    monkeypatch.setattr(OA, "ring", lambda: None)
    api.app.state.store.settings.github_webhook_secret = SECRET
    runner = hosted(api)
    token = bot(api, "ops")

    watcher = load_watcher("hq-tickets")

    def poll():
        events = []
        watcher.watch(hq, {"TICO_WATCHER_STATE": str(tmp_path / "watch")}, events.append, log=lambda _: None)
        return events

    def intake(kind="question", *, held=False, decide=True):
        post(api, "support/tickets", {"message": "How do I add another computer?"})
        events = poll()
        assert len(events) == 1
        monkeypatch.setattr(support_triage, "engine_for", lambda *_: True if decide else None)
        opened = report(api, runner, *events)["tasks"]
        assert list(opened) == ([] if decide else [events[0]["key"]])
        verdict = {
            "spam": 0.95 if held else 0,
            "kind": kind,
            "kind_confidence": 1,
            "urgency": 1,
            "held": held,
            "hold_at": 0.85,
        }
        if decide:
            monkeypatch.setattr(support_triage, "ask_many", lambda *_: [(verdict, "")])
        support_triage.drain(api.app.state.store, api.app.state.auth, None)
        assert report(api, runner, *events)["tasks"] == {}
        with api.app.state.store.read() as c:
            return c.execute(
                "SELECT task_id FROM watcher_items WHERE key=?", ("hq:" + hq.ticket["ticket_id"],)
            ).fetchone()[0]

    return hq, runner, token, poll, intake, watcher


def approve(api, action):
    detail = get(api, f"outbound-actions/{action['id']}")
    assert detail["shown_hash"]
    post(api, f"outbound-actions/{action['id']}/approve", {"shown_hash": detail["shown_hash"]})


def queue_answer(api, task, token, last_message_id=0, body=ANSWER):
    return post(
        api,
        "outbound-actions",
        {
            "channel": "help-ticket",
            "operation": "answer",
            "destination": TICKET,
            "occurrence_key": "docs-answer",
            "task_id": task,
            "payload": {"body": body, "last_message_id": last_message_id},
        },
        token=token,
    )["action"]


def test_help_intake_is_deduplicated_and_does_not_treat_install_id_as_company_proof(api, flow):
    hq, _, _, _, intake, _ = flow
    task_id = intake()
    task = get(api, f"tasks/{task_id}")["task"]
    assert task["pipeline_id"] == "support"
    assert hq.ticket["install_id"]
    assert not task.get("entity_id")
    assert not hq.replies
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM conversations WHERE audience='entity'").fetchone()
        assert not c.execute("SELECT 1 FROM jobs WHERE bot_id=?", (H.RELATIONSHIP_WORKER,)).fetchone()


def test_directory_writers_cannot_claim_hq_company_references(api):
    with api.app.state.store.transaction() as c:
        entity = entities.upsert(c, H.TICO_ACTOR, "organization", match={}, name="Unrelated company")["id"]
    body = {"ref": entity, "system": " Tico-HQ ", "external_type": "company", "external_id": COMPANY}
    post(api, "entities/external-refs", body, expected=422)
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM entity_external_refs WHERE external_id=?", (COMPANY,)).fetchone()


def test_directory_link_visibility_is_checked_in_task_details_lists_and_history(api, flow, monkeypatch):
    _, _, _, _, intake, _ = flow
    monkeypatch.setenv("TICO_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("TICO_GATEWAY_URL", URL)
    task = intake(decide=False)
    entity = get(api, f"tasks/{task}")["task"]["entity_id"]
    assert entity
    with api.app.state.store.transaction() as c:
        entities.add_source(c, H.TICO_ACTOR, entity, "finance_book", "private-book", visibility="restricted")
    detail = get(api, f"tasks/{task}", token="cara-test")
    assert not detail["task"]["entity_id"]
    assert entity not in json.dumps(detail["events"])
    listed = get(api, "tasks", token="cara-test")["tasks"]
    assert not next(row for row in listed if row["id"] == task)["entity_id"]


def test_support_sends_no_gateway_key_without_install_id_or_to_a_different_origin(api, flow, monkeypatch):
    hq, *_ = flow
    monkeypatch.setenv("TICO_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("TICO_GATEWAY_URL", URL + "/v1/gateway")
    post(api, "support/tickets", {"message": "I need help", "include_ids": False})
    hq.next_ticket = "TK-BCDEFGHJ"
    monkeypatch.setenv("TICO_GATEWAY_URL", "https://other.acme.example/v1/gateway")
    post(api, "support/tickets", {"message": "I still need help"})
    assert hq.submissions == [(URL + "/v1/support", None)] * 2


def test_gateway_proofs_require_https_and_disable_environment_proxies(api, flow, monkeypatch):
    hq, *_ = flow
    make_client = httpx.Client
    clients = []

    def client(**options):
        clients.append(options)
        return make_client(**options)

    monkeypatch.setattr(support.httpx, "Client", client)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.acme.example")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.acme.example")
    monkeypatch.setenv("TICO_GATEWAY_KEY", GATEWAY)
    for base in ("http://localhost:9000", URL):
        monkeypatch.setenv("TICO_HQ_URL", base)
        monkeypatch.setenv("TICO_GATEWAY_URL", base)
        post(api, "support/tickets", {"message": "I need help"})
        hq.next_ticket = "TK-BCDEFGHJ"
    assert hq.submissions == [("http://localhost:9000/v1/support", None), (URL + "/v1/support", f"Bearer {GATEWAY}")]
    assert clients[-1]["trust_env"] is False and clients[-1]["follow_redirects"] is False


def test_hq_rejects_a_reply_when_the_customer_writes_between_lookup_and_post(api, flow):
    hq, _, token, _, intake, _ = flow
    task = intake()
    action = queue_answer(api, task, token)
    approve(api, action)
    hq.before_reply = lambda: hq.message("person", "I have a different question now.")
    assert OA.step(api.app.state.store)
    blocked = get(api, f"outbound-actions/{action['id']}")["action"]
    assert blocked["state"] == "blocked" and "fresh draft" in blocked["last_error"]
    assert not OA.step(api.app.state.store)
    assert hq.reply_versions == [0] and hq.replies == []
    assert get(api, f"tasks/{task}")["task"]["status"] == "open"
    assert queue_answer(api, task, token)["id"] == action["id"]

    hq.before_reply = None
    assert queue_answer(api, task, token, last_message_id=1)["id"] == action["id"]
    revised = ANSWER + " It also covers the new question."
    fresh = queue_answer(api, task, token, last_message_id=1, body=revised)
    assert fresh["id"] != action["id"] and fresh["state"] == "waiting_approval"
    approve(api, fresh)
    assert OA.step(api.app.state.store)
    assert hq.reply_versions == [0, 1] and hq.replies == [revised]


def test_help_reply_stops_when_policy_changes_during_provider_lookup(api, flow):
    hq, _, token, _, intake, _ = flow
    task = intake()
    action = queue_answer(api, task, token)
    approve(api, action)
    hq.revise = lambda: put(api, "bots/ops/email-sending-policy", {"mode": "never"})
    assert OA.step(api.app.state.store)
    assert hq.replies == []
    assert get(api, f"outbound-actions/{action['id']}")["action"]["state"] == "blocked"


def test_sender_approval_floor_still_checks_org_rules(api, monkeypatch):
    monkeypatch.setitem(directory_rules.CHANNEL_OF, "help-ticket", "sms")
    adapter = replace(OA.ADAPTERS["help-ticket"], policy_floor=lambda c, actor: "ask_first")
    monkeypatch.setitem(OA.ADAPTERS, "help-ticket", adapter)
    put(api, "outbound-actions/policy", {"settings": {"help-ticket:external": "on_their_own"}})
    with api.app.state.store.transaction() as c:
        args = {"actor": "bot:ops", "channel": "help-ticket", "audience": "external", "destination": TICKET}
        assert OA.decide(c, **args)["choice"] == "ask_first"
        now = H.now()
        c.execute(
            "INSERT INTO org_rules(id,kind,text,who,with_scope,if_broken,status,suggested_by,created_at,"
            "updated_at,toward_scope) VALUES('sms-block','external','No SMS to customers',"
            "'{\"everyone\":true}','{}','block','active','human:ana',?,?,?)",
            (now, now, json.dumps(["channel:sms"])),
        )
        assert OA.decide(c, **args)["choice"] == "never"


@pytest.mark.parametrize("kind,restricted", [("organization", True), ("organization", False), ("person", False)])
def test_verified_help_does_not_use_a_restricted_or_legacy_ref(api, flow, monkeypatch, kind, restricted):
    _, _, _, _, intake, _ = flow
    monkeypatch.setenv("TICO_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("TICO_GATEWAY_URL", URL)
    with api.app.state.store.transaction() as c:
        entity = entities.upsert(c, H.TICO_ACTOR, kind, match={}, name="Private contact")["id"]
        if restricted:
            entities.external_ref(c, H.TICO_ACTOR, entity, "tico-hq", "company", COMPANY)
            entities.add_source(c, H.TICO_ACTOR, entity, "finance_book", "private-book", visibility="restricted")
        else:
            c.execute(
                "INSERT INTO entity_external_refs(id,entity_id,system,external_type,external_id,status,synced_at) "
                "VALUES(?,?,'tico-hq','company',?,'active',?)",
                (H.new_id(), entity, COMPANY, H.now()),
            )
    task = intake(decide=False)
    assert not get(api, f"tasks/{task}")["task"]["entity_id"]
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM entities WHERE name='Acme'").fetchone()


def test_needs_you_rechecks_help_company_visibility_on_held_pages(api, flow, monkeypatch):
    hq, _, _, _, intake, _ = flow
    monkeypatch.setenv("TICO_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("TICO_GATEWAY_URL", URL)
    # The Needs-you cache's clock stands still, so every cursor below reaches the held build however slow the runner
    # is. Read on the real clock, an expired build would rebuild and restart too, and pass without the held page.
    now = [needs_cache.clock()]
    monkeypatch.setattr(needs_cache, "clock", lambda: now[0])
    held_lists = needs_cache.of(api.app)
    served, dropped = [], []
    get_held, drop_held = held_lists.get, held_lists.drop

    def get_seen(viewer, version):
        built = get_held(viewer, version)
        served.append(built is not None)
        return built

    def drop_seen(viewer, built):
        dropped.append(built.version)
        drop_held(viewer, built)

    monkeypatch.setattr(held_lists, "get", get_seen)
    monkeypatch.setattr(held_lists, "drop", drop_seen)
    first = intake(decide=False)
    hq.next_ticket = "TK-BCDEFGHJ"
    second = intake(decide=False)
    entity = get(api, f"tasks/{first}")["task"]["entity_id"]
    assert entity
    for task in (first, second):
        post(api, f"tasks/{task}/asks", {"to": "cara", "line": "Check the answer", "kind": "ok"})
    page = get(api, "needs-you?limit=1", token="cara-test")
    assert page["next"] and page["items"][0]["task"]["entity_id"] == entity
    later = get(api, f"needs-you?limit=1&cursor={page['next']}", token="cara-test")
    assert later["items"][0]["task"]["entity_id"] == entity
    assert {page["items"][0]["task"]["id"], later["items"][0]["task"]["id"]} == {first, second}
    with api.app.state.store.transaction() as c:
        entities.add_source(c, H.TICO_ACTOR, entity, "finance_book", "private-book", visibility="restricted")
    held = get(api, f"needs-you?limit=1&cursor={page['next']}", token="cara-test")
    # Both cursors were cut from the held build; the second was refused by the recheck once the company was restricted.
    assert served == [True, True] and dropped == [page["version"]]
    assert held["restart"] and "entity_id" not in held["items"][0]["task"]
    fresh = get(api, "needs-you", token="cara-test")
    assert {item["task"]["id"] for item in fresh["items"]} == {first, second}
    assert all("entity_id" not in item["task"] for item in fresh["items"])
    # The rebuilt list is held at the cursor's version until TTL passes on the same clock, and no longer after it:
    # the frozen clock is what kept the build above.
    assert fresh["version"] == held["version"] == held["next"].partition(".")[0]
    get(api, f"needs-you?limit=1&cursor={held['next']}", token="cara-test")
    assert served == [True, True, True] and dropped == [page["version"]]
    now[0] += needs_cache.TTL + 1
    get(api, f"needs-you?limit=1&cursor={held['next']}", token="cara-test")
    assert served == [True, True, True, False] and dropped == [page["version"]]
