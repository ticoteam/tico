"""The built demo, one build at 2026-09-25 18:30 UTC (a Friday, so a week in review exists) read by every check here:
every page in the app's navigation has demo data (a page added to the nav without a demo section, or a demo section that
stops filling its page, fails here); the services (inboxes, the phone line, letters, the Gateway, computers, GitHub,
Slack, Billing) read as configured and never call out; the Strategy section (a live strategy with earlier versions,
three bets linked to goals, the Strategy Owner's accepted proposal, this week's briefing, the market map, listening news
and the brand book); the Home threads, the company thread, Ana's DMs, the org rules, Ben's suggestion and the one draft a
rule held for Ben; and the demo keeps its edits, profiles, hosts and network. A build is most of this file's time, so
they share one: the checks that write (the saved demo reopened with an edit, a market question) run last."""

import contextlib
import hashlib
import re
import socket
import sqlite3
import threading
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import time_machine

from backend import file_metadata, gateway_tiers, github_app, strategy
from backend.app import create_app
from backend.modules.demo import demo, demo_billing
from backend.modules.demo.demo_sections.finance import CONTENT as FINANCE
from backend.modules.demo.demo_sections.services import CONTENT as SERVICES
from backend.modules.demo.demo_sections.threads_rules import CONTENT
from backend.modules.market.market_briefing import this_week
from backend.tests.helpers.demo import NOW, signed_in
from clients import gateway as G

WEEK_AGO = NOW - timedelta(days=7)


@pytest.fixture(scope="module", autouse=True)
def demo_clock():
    """Builds and API reads see the same day, including clocks outside hubdb.now."""
    with time_machine.travel(NOW, tick=False):
        yield


WORKER_BATCHES = []  # the previews batches run off the build's own thread while `built` builds


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    real_batch = file_metadata.Metadata.batch

    def batch(self):
        if threading.current_thread() is not threading.main_thread():
            WORKER_BATCHES.append(threading.current_thread().name)
        return real_batch(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(file_metadata.Metadata, "batch", batch)
        return demo.build(tmp_path_factory.mktemp("demo"), now=NOW)


@pytest.fixture
def api(built):
    """The owner's client for the page checks, closed when they end: the checks after them open their own."""
    with signed_in(built) as client:
        yield client


def test_the_build_settles_previews_itself_and_the_apps_previews_worker_runs_no_batch(built):
    """The build describes pending files in its own order (demo_seed `drain_media`), so the same build writes the same
    rows; a batch from the app's worker would land at a moment of its own."""
    assert built and WORKER_BATCHES == []


def test_every_scan_is_settled_before_the_build_is_saved(built):
    """Before any check opens the app: the app's media worker would settle a pending scan and hide a build that saved
    without draining them (74f1d278f)."""
    _every_scan_is_settled_before_the_build_is_saved(built)


WEEK_AGO = NOW - timedelta(days=7)


def page(path, key=None, **query):
    return path, key, query


# Nav page -> (list endpoint, key of the list in the body or None when the body is the list, query).
PAGES = {
    # Company (#/home): the Floor.
    "overview": page("company/floor", "pipelines"),
    # Company's Floor card: stacks in the Lead, Opportunity, Customer and Engineering pipelines
    # (demo_sections/floor.py).
    "floor": page("company/floor", "pipelines"),
    "updates": page("updates", "updates"),
    "tasks": page("tasks", "tasks"),
    "docs": page("docs", "docs"),
    "library": page("docs", "docs"),
    "files": page("files", "files"),
    "pages": page("pages", "pages"),
    # Library › Skills (ui/app/skills.ts): the directory, its usage and proposals (backend/modules/demo/demo_sections/skills.py).
    "skills": page("skills", "skills"),
    # Library › Contacts (ui/app/directory.ts): the people the demo's company works with (backend/modules/demo/demo_sections/directory.py).
    "contacts": page("entities/find/person", "rows"),
    "tools": page("tools", "integrations"),
    # The Tools page's one list (backend/api_tools.py); the old Connections row maps here until the nav drops it.
    "connections": page("tool-index", "rows"),
    "meetings": page("meetings", "meetings"),
    "meetings-live": page("live-meetings", "meetings"),
    "threads": page("threads", "threads"),
    # The Inbox (web/src/routes/inbox.tsx): Ana's asks, threads and her own mail (demo_sections/inbox.py).
    "inbox": page("inbox", "items"),
    "inbox-mail": page("inbox", "items", lane="mail"),
    "strategy": page("strategy", "bets"),
    # Company › Products (ui/app/products.ts): what Acme Lights sells (backend/modules/demo/demo_sections/products.py).
    "products": page("products", "products"),
    # The Growth page is one read (backend/modules/growth/growth_core.py): its channels, and its retention grid from
    # the demo's customers (backend/modules/demo/demo_sections/growth.py).
    "growth": page("growth/read", "channels"),
    "growth-retention": page("growth/read", "retention", detail="retention"),
    "finance": page("finance/transactions", "rows"),
    # Company › Risk (ui/app/risk.ts): its risks, and the open disputes under them (backend/modules/demo/demo_sections/risk.py).
    "risk": page("risks", "risks"),
    "risk-disputes": page("matters", "matters", kind="dispute", open="true"),
    # Risk › Obligations: the dates under the risks' standing rules (backend/modules/demo/demo_sections/risk.py DATES).
    "risk-obligations": page("risk/obligations", "obligations"),
    # Improve (web/src/features/improve): the changes proposed on the org chart (demo_sections/improve.py).
    "improve": page("improve", "items"),
    "rules": page("rules", "rules"),
    # The Rules section's tabs, one row each under Rules (ui/app/org-rules.ts reads).
    "rules-internal": page("rules", "rules", kind="internal"),
    "rules-external": page("rules", "rules", kind="external"),
    "rules-due": page("rules/due", "due", next="3660d"),
    "rules-suggested": page("rules", "rules", status="suggested"),
    # Rules › Links (web/src/features/company/RuleLinks.tsx): each way out, from the demo's tools.
    "rules-links": page("rule-links", "links"),
    "automations": page("automations", "automations", limit=500),
    "usage": page("usage", "rows", **{"from": str(WEEK_AGO.date()), "to": str(NOW.date())}),
    "limits": page("limits", "pace"),
    "changelog": page("changelog", "entries"),
    "settings": page("bots"),
    "permissions": page("permissions/me", "bots"),
    "settings-inboxes-letters-out": page("letters", "items"),
    # History reuses the runs, task changes and decisions the existing demo sections record.
    "settings-history": page("history", "items"),
    "settings-email-sending": page("email/sends", "sends", mailbox="ana@acme.example", pending=True),
    "settings-alerts": page("alerts/me"),
    # Not a nav row: its seats show in the Team chart and open from there.
    "recruit": page("seats", "seats"),
}


# Nav pages that the demo does not fill, with the reason.
NO_DEMO_DATA = {
    "welcome": "Finish setup shows only until setup is done, and the demo starts set up.",
    "listening": "The demo makes no listening: its sources would have nothing to read.",
}


def _page_has_demo_data(api, name):
    path, key, query = PAGES[name]
    response = api.get("/api/v2/" + path, params=query)
    assert response.status_code == 200, f"{name}: GET /api/v2/{path} returned {response.status_code}"
    body = response.json()
    items = body if key is None else body.get(key)
    assert items, f"{name}: GET /api/v2/{path} has no {key or 'items'} in the demo"


def _full_page_audience_editor_has_a_restricted_example(api):
    pages = api.get('/api/v2/pages?bot=growth-manager').json()['pages']
    assert pages
    shown = api.get('/api/v2/pages/' + pages[0]['file_id']).json()
    assert shown['can_manage'] and shown['page']['audience']['people'] == ['ana']


def _a_demo_task_and_meeting_link_to_each_other(api):
    meetings = api.get('/api/v2/meetings').json()['meetings']
    linked = []
    for meeting in meetings:
        response = api.get(f"/api/v2/meetings/{meeting['id']}/tasks")
        assert response.status_code == 200, response.text
        linked.extend((meeting['id'], t['task_id']) for t in response.json()['tasks'])
    assert linked
    meeting, task = linked[0]
    response = api.get(f'/api/v2/tasks/{task}/meetings')
    assert response.status_code == 200, response.text
    assert meeting in {row['meeting_id'] for row in response.json()['meetings']}


def _meeting_follow_up_is_an_ask_in_needs_you(api):
    meetings = api.get('/api/v2/meetings').json()['meetings']
    linked = {
        row['task_id']
        for meeting in meetings
        for row in api.get(f"/api/v2/meetings/{meeting['id']}/tasks").json()['tasks']
    }
    needs = api.get('/api/v2/needs-you?limit=200').json()['items']
    # The follow-up is an OK the meeting's task asks of Ana, on that task.
    assert any(item['kind'] == 'ask' and item['task_id'] in linked for item in needs)


def _demo_task_has_an_editor_for_the_live_task_page(api):
    meetings = api.get('/api/v2/meetings').json()['meetings']
    task = next(
        row['task_id']
        for meeting in meetings
        for row in api.get(f"/api/v2/meetings/{meeting['id']}/tasks").json()['tasks']
    )
    detail = api.get(f'/api/v2/tasks/{task}').json()
    assert any(event['field'] == 'due' and event['actor'] == 'human:ana' for event in detail['events'])


def _task_pages_have_demo_data(api):
    pages = api.get("/api/v2/pages?bot=growth-manager").json()["pages"]
    fid = pages[0]["file_id"]
    with api.app.state.store.read() as c:
        target = "SELECT substr(target,6) FROM page_links WHERE page_id=? AND target LIKE 'task:%'"
        task = c.execute(target, (fid,)).fetchone()[0]
    assert fid in [p["file_id"] for p in api.get("/api/v2/pages?task=" + task).json()["pages"]]


def _a_demo_task_has_a_page_made_by_its_person(api):
    pages = api.get("/api/v2/pages?bot=assistant").json()["pages"]
    made = next(p for p in pages if p["updated_by"] == "human:ana")
    listed = api.get("/api/v2/pages?task=" + made["task_id"]).json()["pages"]
    assert made["file_id"] in [p["file_id"] for p in listed]
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT v.attempt_id,m.refs FROM bot_file_versions v JOIN attempts a ON a.id=v.attempt_id "
            "JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id WHERE v.file_id=?",
            (made["file_id"],),
        ).fetchone()
        assert row and made["task_id"] in row["refs"]


def _mail_settings_have_a_read_grant_and_keep_owner_routing(api):
    grant = api.get("/api/v2/postal/addresses/all/grants").json()["grants"][0]
    assert (grant["grantee_id"], grant["level"]) == ("contracts-manager", "read")
    assert api.get("/api/v2/postal/settings").json()["settings"]["legal_bot_id"] is None


def _skills_page_has_usage_proposals_and_an_unused_install(api):
    usage = api.get("/api/v2/skills/usage", params={"days": 30}).json()["skills"]
    assert all(row["uses"] for row in usage) and any(row["top"] for row in usage)
    pending = api.get("/api/v2/skills/proposals", params={"status": "pending"}).json()["proposals"]
    assert {p["screen_status"] for p in pending} == {"pending", "screened"}
    states = {i["coverage"] for i in api.get("/api/v2/skills/refund-check/usage").json()["installs"]}
    assert {"used", "unused"} <= states


def _every_scan_is_settled_before_the_build_is_saved(built):
    states, versions, _blobs = settled_files(built)
    assert all(state != "pending" for state, _ in states + versions)


# The demo's inboxes and messages as its own definitions list them (a message is (inbox, hours ago, ...)).
SMS_INBOXES = {row["id"] for row in SERVICES["inboxes"] if row["kind"] == "sms"}


SMS_MESSAGES = sum(1 for message in SERVICES["messages"] if message[0] in SMS_INBOXES)


EMAIL_MESSAGES = len(SERVICES["messages"]) - SMS_MESSAGES


def _company_inboxes_and_phone_line_hold_their_messages(built):
    with signed_in(built) as api:
        inboxes = {row["inbox_id"]: row for row in api.get("/api/v2/inbound/inboxes").json()["inboxes"]}
        assert {"inbox-care", "inbox-sales", "inbox-billing", "inbox-phone"} <= set(inboxes)
        phone = inboxes["inbox-phone"]
        assert (phone["kind"], phone["state"]) == ("sms", "active")
        assert phone["period_end"] > NOW.timestamp()
        assert "support" in phone["used_for"]
        sms = api.get("/api/v2/inbound/messages", params={"kind": "sms"}).json()["messages"]
        assert len(sms) == SMS_MESSAGES and {row["inbox_id"] for row in sms} == {"inbox-phone"}
        email = api.get("/api/v2/inbound/messages", params={"kind": "email"}).json()["messages"]
        assert len(email) == EMAIL_MESSAGES


def _email_and_phone_page_reads_configured_in_the_demo_and_still_refuses_writes(built):
    with signed_in(built) as api:
        listed = api.get("/api/v2/inbound/inboxes").json()
        assert listed["configured"] is True
        assert {row["inbox_id"] for row in listed["inboxes"]} == {row["id"] for row in SERVICES["inboxes"]}
        assert listed["last_synced_at"] is not None
        assert api.get("/api/v2/inbound/messages").json()["messages"]
        refused = api.post(
            "/api/v2/inbound/inboxes",
            headers={"Idempotency-Key": "demo-services-create"},
            json={"kind": "email", "name": "Sales two"},
        )
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "inbound_unconfigured"


def _phone_requests_read_is_empty_in_the_demo_not_an_error(built):
    with signed_in(built) as api:
        listed = api.get("/api/v2/inbound/phone-requests")
        assert listed.status_code == 200
        assert listed.json() == {"phone_requests": [], "next": None}


def _letters_out_keeps_a_local_proof_and_a_provider_receipt_in_the_demo(built):
    with signed_in(built) as api:
        row = api.get("/api/v2/letters").json()["items"][0]
        assert row["status"] == "mailed" and row["hq_letter_id"] == "lt_demo"
        assert api.get(row["proof"]).content.startswith(b"%PDF-")
        assert api.get("/api/v2/letters/settings").json()["return_address"]


def _letters_carry_the_mailing_address_and_reach_their_owners(built):
    with signed_in(built) as api:
        items = {row["external_id"]: row for row in api.get("/api/v2/postal/items").json()["items"]}
        assert set(items) == {"letter-fcc-lab", "letter-state-tax", "letter-invoice"}
        for item in items.values():
            assert item["status"] == "filed"
            assert item["address"].startswith("1200 Example Way")
        # Each deadline is counted from the day its letter arrived (5, 3.1 and 1.4 days before NOW, due in 14, 14, 30).
        assert {name: row["deadline"] for name, row in items.items()} == {
            "letter-fcc-lab": "2026-10-04",
            "letter-state-tax": "2026-10-06",
            "letter-invoice": "2026-10-24",
        }
        assert "net 30" in items["letter-invoice"]["summary"]
        owners = {}
        for name, item in items.items():
            owners[name] = api.get(f"/api/v2/tasks/{item['task_id']}").json()["task"]["owner_id"]
        assert owners == {
            "letter-fcc-lab": "bot:compliance-manager",
            "letter-state-tax": "bot:finance-owner",
            "letter-invoice": "bot:accounts-payable-specialist",
        }


def _gateway_connection_and_models_in_use_per_level(built):
    with signed_in(built) as api:
        body = api.get("/api/v2/gateway").json()
        assert body["connection"]["connected"] is True
        assert body["connection"]["state"] == "connected"
        secret = hashlib.sha256(b"gateway").hexdigest()[:32]  # the key's derived part, as the seed makes it
        assert secret not in str(body)  # only a preview of the key leaves the server
        assert len(body["picks"]) >= 8
        assert all(pick["bots"] >= 1 for pick in body["picks"])


def _macbook_agents_choose_the_provider(built):
    with signed_in(built) as api:
        subs = api.get("/api/v2/model-subscriptions").json()["subscriptions"]
        assert [row["name"] for row in subs] == ["Acme Claude team plan"]
        assigned = api.get("/api/v2/computer-subscriptions").json()["assignments"]
        assert any(
            row["runtime"] == "claude" and row["subscription_id"] == subs[0]["id"] and not row["mixed"]
            for row in assigned
        )


def _the_demo_computers_run_a_codex_new_enough_for_every_codex_model(built):
    """The model picker marks a Codex model as needing a newer Codex when a computer's Codex is older than the model's
    `codex_min_version`, so a demo computer on an old Codex would show every Codex model marked."""
    from backend import providers

    def release(text):
        return tuple(int(n) for n in re.search(r"(\d+)\.(\d+)\.(\d+)", text).groups())

    floor = max(release(row["codex_min_version"]) for row in providers.MODEL_CATALOG if row.get("codex_min_version"))
    with signed_in(built) as api:
        computers = api.get("/api/v2/operations").json()["computers"]
    versions = [
        c["readiness"]["runtimes"]["codex"]["version"]
        for c in computers
        if ((c.get("readiness") or {}).get("runtimes") or {}).get("codex")
    ]
    assert versions and all(release(v) >= floor for v in versions), versions


def _github_and_slack_show_as_connected(built):
    with signed_in(built) as api:
        rows = {row["kind"]: row for row in api.get("/api/v2/tool-index").json()["rows"]}
        assert rows["github"]["status"] == {"tone": "ok", "text": "On"}
        assert rows["slack"]["status"] == {"tone": "ok", "text": "On"}


def _bots_declare_their_mcp_tools_as_ready(built):
    with signed_in(built) as api:
        for slug, service in (
            ("qa-owner", "linear"),
            ("sales-operations-manager", "crm"),
            ("support-owner", "helpdesk"),
        ):
            tools = {tool["service"]: tool for tool in api.get(f"/api/v2/bots/{slug}/tools").json()["tools"]}
            assert tools[service]["status"] == "ready"


def _the_demo_never_asks_the_gateway_its_catalog_or_github(built):
    """The Gateway key, its catalog and the models list, and GitHub's status are read from the sample: a check, a
    catalog fetch or a GitHub JWT here would be a call out of the demo."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        asked = []

        def refused(*args, **kwargs):
            asked.append(args[:1])
            raise AssertionError("the demo reached out")

        for name in ("check", "enroll", "rotate", "_send"):
            monkeypatch.setattr(G, name, refused)
        monkeypatch.setattr(gateway_tiers, "fetch", refused)
        monkeypatch.setattr(github_app, "_client", refused)
        monkeypatch.setattr(github_app.jwt, "encode", refused)
        gateway_tiers.reset()
        with signed_in(built) as api:
            for path in (
                "/api/v2/gateway",
                "/api/v2/gateway/catalog",
                "/api/v2/models",
                "/api/v2/providers/gateway",
                "/api/v2/github/app",
            ):
                assert api.get(path).status_code == 200, path
            assert api.post("/api/v2/providers/gateway/check").status_code == 200
        for thread in threading.enumerate():  # a check or catalog fetch would run on one of these threads
            if thread.name.startswith("gateway-"):
                thread.join(5)
        assert asked == []


def _github_app_status_reads_as_connected_in_the_demo(built):
    with signed_in(built) as api:
        status = api.get("/api/v2/github/app").json()
        assert status["connected"] is True and status["org"] == "acme-lights"
        assert status["installed"] is True and status["administration"] is True


def _a_stored_key_that_will_not_sign_reads_as_the_stored_choice(built):
    """Outside the demo, a stored key that will not sign is not a 500: no live answer, and the stored choice stands."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        service = create_app(built).state.github_app
        monkeypatch.setattr(built, "demo", False)
        service.live.clear()
        assert service.live_permissions(refresh=True) is None
        assert service.can_create_repos(refresh=True) is True


def _the_demo_sends_nothing_with_its_gateway_key(built):
    """The sample key is never a credential for a call out: Billing, hosted servers, a bot's pause bit and the Gateway
    routes stay in the demo. The CLI's socket guard is not in this process, so every urllib open is recorded here."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        sent = []

        def refused(self, request, *args, **kwargs):
            sent.append(getattr(request, "full_url", request))
            raise OSError("the demo sent a request")

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", refused)
        with signed_in(built) as api:
            assert api.get("/api/v2/billing").json()["state"] == "active"
            assert api.get("/api/v2/billing/usage", params={"day": "2026-09-24"}).json()["state"] == "ok"
            assert api.get("/api/v2/billing/statements/2026-09.csv").status_code == 200
            assert api.get("/api/v2/hosted-servers").json()["state"] == "none"
            assert api.post("/api/v2/hosted-servers/pv-0123456789abcdef/start").status_code == 409
            assert api.get("/api/v2/bots/assistant/pause-state").json()["company_paused"] is False
            assert api.post("/api/v2/gateway/search", json={"query": "projector"}).status_code == 409
        assert sent == []


def _email_and_phone_writes_refuse_in_the_demo_before_any_call_out(built):
    """The Tico address and number buttons (a new inbox, a phone request, the phone quote, the company connection) are refused by
    the product in the demo before any request leaves: no HTTP client sends. Every send is recorded here."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        sent = []
        local_send, local_async_send = httpx.Client.send, httpx.AsyncClient.send

        def sync_send(self, request, *args, **kwargs):
            if request.url.host in ("127.0.0.1", "localhost"):  # the test's own client, which talks to the app
                return local_send(self, request, *args, **kwargs)
            sent.append(str(request.url))
            raise OSError("the demo sent a request")

        async def async_send(self, request, *args, **kwargs):
            if request.url.host in ("127.0.0.1", "localhost"):
                return await local_async_send(self, request, *args, **kwargs)
            sent.append(str(request.url))
            raise OSError("the demo sent a request")

        monkeypatch.setattr(httpx.Client, "send", sync_send)
        monkeypatch.setattr(httpx.AsyncClient, "send", async_send)
        with signed_in(built) as api:
            create = api.post(
                "/api/v2/inbound/inboxes",
                headers={"Idempotency-Key": "demo-services-create"},
                json={"kind": "email", "name": "Sales two"},
            )
            assert create.status_code == 409 and create.json()["error"]["code"] == "inbound_unconfigured"
            phone = api.post(
                "/api/v2/inbound/phone-requests",
                headers={"Idempotency-Key": "demo-services-phone"},
                json={"name": "Mobile number"},
            )
            assert phone.status_code == 409
            assert api.get("/api/v2/inbound/phone-quote").status_code == 409
            connect = api.post("/api/v2/inbound/company-connection", json={"action": "preview", "code": "x" * 43})
            assert connect.status_code == 503
        assert sent == []


def _billing_is_a_sample_that_agrees_with_the_usage_page(built):
    """Billing comes from the demo's own usage: each day is the usage page's day to the micro, its hours and models add
    up to it, the statement's debits are the usage, and the CSV gives the statement's lines."""
    with signed_in(built) as api:
        billing = api.get("/api/v2/billing").json()
        page = api.get("/api/v2/usage", params={"group": "day", "from": "2026-09-01", "to": "2026-09-25"}).json()
        priced = {row["day"]: row["est_cost_usd"] for row in page["rows"] if row["est_cost_usd"]}
        assert billing["usage"] and {row["period"] for row in billing["usage"]} == set(priced)
        for day in billing["usage"]:
            assert abs(day["total_micros"] - round(priced[day["period"]] * 1_000_000)) <= 1
            assert sum(line["amount_micros"] for line in day["lines"]) == day["total_micros"]
            hours = api.get("/api/v2/billing/usage", params={"day": day["period"]}).json()["hours"]
            assert sum(hour["total_micros"] for hour in hours) == day["total_micros"]
        statement = billing["statement"]
        debits = sum(day["total_micros"] for day in billing["usage"])
        assert statement["debits_micros"] == debits == statement["debits_by_product"]["gateway"]
        # The launch credit, then the Gateway top-up Finance's books record (paid on the 2nd of the month before).
        launch, topup = billing["credits"]
        assert (launch["source"], launch["amount_micros"]) == ("grant", demo_billing.GRANT)
        assert (topup["source"], topup["created"]) == ("payment", "2026-08-02")
        assert topup["amount_micros"] == demo_billing.TOPUP == FINANCE["gateway_topup"]["amount"] * 10_000
        assert billing["balance_micros"] == launch["left_micros"] + topup["left_micros"] == statement["closing_micros"]
        assert launch["used_up"] or topup["left_micros"] == topup["amount_micros"]  # the launch credit goes first
        assert statement["closing_micros"] == statement["opening_micros"] + statement["credits_micros"] - debits
        csv_lines = api.get("/api/v2/billing/statements/2026-09.csv").text.splitlines()
        assert csv_lines == [
            "month,line,amount_micros",
            f"2026-09,opening,{statement['opening_micros']}",
            *[f"2026-09,credits:{k},{v}" for k, v in statement["credits_by_source"].items()],
            f"2026-09,debits:gateway,{-debits}",
            f"2026-09,closing,{statement['closing_micros']}",
        ]


def settled_files(settings):
    """Every scan's state and the rows that hold them: a build that settles its files the same way every time."""
    with closing(sqlite3.connect(settings.db_path)) as db:
        states = db.execute("SELECT media_state, COUNT(*) FROM blob_media GROUP BY media_state ORDER BY 1").fetchall()
        versions = db.execute(
            "SELECT media_state, COUNT(*) FROM bot_file_versions GROUP BY media_state ORDER BY 1"
        ).fetchall()
        blobs = db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
    return states, versions, blobs


FIXED_SECTIONS = ("serve", "sell", "know", "how", "not")


def _the_live_strategy_has_three_active_bets_and_its_sections(built):
    with signed_in(built) as api:
        strategy = api.get("/api/v2/strategy").json()
    version = strategy["current"]
    assert version["n"] == 3
    assert version["guide"] == "default"
    assert version["vision"]
    assert all(version["sections"][key].strip() for key in FIXED_SECTIONS)
    active = [bet for bet in strategy["bets"] if bet["status"] == "active"]
    assert len(active) == 3
    for bet in active:
        assert bet["why"] and bet["rules_out"]
        assert bet["wrong_if"]["kind"] == "text" and bet["wrong_if"]["check_by"] > NOW.date().isoformat()
    assert strategy["draft"] is not None and strategy["may_edit"] is True


def _an_earlier_version_and_a_diff_show_the_change(built):
    with signed_in(built) as api:
        versions = api.get("/api/v2/strategy/versions").json()
        diff = api.get("/api/v2/strategy/diff?from=1&to=2").json()
    assert [v["n"] for v in versions] == [3, 2, 1] and all(v["note"] for v in versions[1:])
    assert [field["key"] for field in diff["fields"]] == [
        "summary",
        "sections.serve",
        "sections.sell",
        "sections.proof",
        "sections.how",
        "sections.not",
    ]
    assert [bet["statement"] for bet in diff["bets"]["added"]] == [
        "Business installs are the margin; homes are the volume and the brand."
    ]


def _bets_serve_the_goals_the_core_seed_made(built):
    with signed_in(built) as api:
        strategy = api.get("/api/v2/strategy").json()
        goals = {g["id"]: g for g in api.get("/api/v2/goals?all=true").json()["goals"]}
    active = [bet["id"] for bet in strategy["bets"] if bet["status"] == "active"]
    assert all(strategy["goals_by_bet"].get(bet_id) for bet_id in active)
    for bet_id, rows in strategy["goals_by_bet"].items():
        assert all(goals[row["id"]]["bet_id"] == bet_id for row in rows)


def _the_strategy_bot_proposal_is_accepted_and_live(built):
    """The briefing's bet was proposed by the Strategy Owner and Ana said yes on her card: it is live as a proposed
    bet, and nothing waits on Goals."""
    with signed_in(built) as api:
        strategy = api.get("/api/v2/strategy").json()
        pending = api.get("/api/v2/proposals?status=pending").json()["proposals"]
        decided = api.get("/api/v2/proposals?status=confirmed").json()["proposals"]
        needs = api.get("/api/v2/goals/needs-you").json()
    assert pending == []
    [proposal] = [p for p in decided if p["kind"] == "strategy_draft"]
    assert proposal["proposed_by"] == "bot:strategy-owner" and proposal["decided_by"] == "human:ana"
    assert proposal["payload"]["source"] == "briefing"
    statement = "Public bids from towns and HOAs are a motion of their own, with a survey and a fixed date."
    [bet] = [b for b in strategy["bets"] if b["statement"] == statement]
    assert bet["status"] == "proposed"
    assert bet["wrong_if"]["kind"] == "text" and bet["wrong_if"]["check_by"] > NOW.date().isoformat()
    assert statement in str(strategy["current"])
    assert not [item for item in needs["items"] if item["kind"] == "proposal"]


def _this_weeks_briefing_is_posted_by_the_librarian(built):
    with signed_in(built) as api:
        briefing = api.get("/api/v2/market/briefings/latest").json()["briefing"]
    assert briefing["week"] == this_week(NOW)
    assert briefing["created_by"] == "bot:librarian"
    assert len(briefing["items"]) == 3


def parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _the_owners_card_for_the_proposal_was_filed_when_it_was_proposed_and_closed_by_her_yes(built):
    # Her yes settled the card (backend/strategy.py settle_card), which drops its goal_asks row: the task stays.
    with sqlite3.connect(built.db_path) as db:
        row = db.execute(
            "SELECT t.owner_id, t.status, t.created_at, p.proposed_at, p.decided_at FROM goal_proposals p "
            "JOIN tasks t ON t.title = 'Decide a suggested change to your strategy' "
            # What it was filed with is on its chat now (its request, or Tico's instructions to its bot).
            "AND EXISTS (SELECT 1 FROM messages m WHERE json_extract(m.refs, '$.task') = t.id "
            "AND m.body LIKE '%from this week''s market briefing%') "
            "WHERE p.kind = 'strategy_draft' AND p.status = 'confirmed'"
        ).fetchone()
        assert not db.execute("SELECT 1 FROM goal_asks WHERE kind = 'proposal'").fetchone()
    assert row is not None
    owner, status, created, proposed, decided = row
    # The Strategy Owner's card, with its question to Ana (backend/person_asks.py), settled by her yes.
    assert owner == "bot:strategy-owner" and status != "open"
    assert parse(proposed) <= parse(created) < parse(proposed) + timedelta(minutes=1)
    assert parse(created) > NOW - timedelta(days=2) and parse(decided) > parse(created)


def _where_we_play_has_a_market_with_us_next_and_sized_segments(built):
    with signed_in(built) as api:
        spend = api.get("/api/v2/market/spend").json()
    assert spend["definition"]["root"] == "segment/holiday-light-shows"
    assert spend["year"] == spend["definition"]["year"] == NOW.year
    urls = [e["source_url"] for seg in spend["segments"] for row in seg["estimates"] for e in row["evidence"]]
    assert urls and all(f"-{NOW.year}" in url for url in urls)
    segments = {seg["name"]: seg for seg in spend["segments"]}
    assert {"Home light shows", "Shops and hotels", "Towns, malls and HOAs", "Event venues"} <= set(segments)
    assert segments["Home light shows"]["self"] and segments["Shops and hotels"]["self"]
    assert segments["Towns, malls and HOAs"]["next"] and segments["Event venues"]["next"]
    sized = [seg for seg in spend["segments"] if seg["size"]]
    assert len(sized) >= 2 and all(seg["size"]["accepted"] for seg in sized)
    assert spend["total"]["spend_usd"] > 0
    assert "Lumenhaus" in {player["name"] for player in segments["Home light shows"]["players"]}


def _related_news_lists_listening_finds_from_the_last_week(built):
    with signed_in(built) as api:
        insights = api.get("/api/v2/market/insights").json()["insights"]
    finds = [i for i in insights if i["about"].startswith("Listening:") and i["status"] != "rejected"]
    recent = [i for i in finds if parse(i["reported_at"]) >= NOW - timedelta(days=7)]
    assert {i["about"] for i in recent} >= {"Listening: rival", "Listening: market"}
    assert all(i["source_url"].startswith("https://") for i in recent)


def _the_brand_book_is_published_by_the_owner(built):
    with signed_in(built) as api:
        published = api.get("/api/v2/brand").json()["published"]
    assert published["n"] == 1 and published["published_by"] == "human:ana"
    assert published["body"]["name"] == "Acme Lights"
    assert published["body"]["words"]["avoid"] and published["body"]["claims"]["never"]


def timeline(api, thread_id):
    return api.get(f"/api/v2/threads/{thread_id}/timeline").json()["messages"]


def home_id(api, actor):
    return api.get(f"/api/v2/threads/home/{actor}").json()["id"]


def _the_rules_say_who_follows_them_and_with_whom(built):
    settings = built
    rules = []
    with signed_in(settings) as api:
        # Every page: the demo's sections together hold more active rules than one page.
        cursor = None
        while True:
            params = {"status": "active", **({"cursor": cursor} if cursor else {})}
            body = api.get("/api/v2/rules", params=params).json()
            rules += body["rules"]
            cursor = body.get("next_cursor")
            if not cursor:
                break
    texts = {rule["text"]: rule for rule in rules}
    for item in CONTENT["rules"]:
        assert item["text"] in texts, item["text"]
        rule = texts[item["text"]]
        assert rule["if_broken"] == item.get("if_broken", "block")
        assert (rule.get("reviewer") or {}).get("id") == (
            item["reviewer"].split(":", 1)[1] if "reviewer" in item else None
        )
        if "who" not in item:
            assert rule["who"]["everyone"] is True
            continue
        who, with_ = item["who"], item["with"]
        assert rule["who"]["all_bots"] is bool(who.get("all_bots"))
        for key in ("groups", "bots", "people"):
            assert [x["id"] for x in rule["who"][key]] == who.get(key, []), (item["key"], key)
            assert [x["id"] for x in rule["with"][key]] == with_.get(key, []), (item["key"], key)


def _bens_rule_suggestion_waits_as_a_suggestion(built):
    settings = built
    suggestion = CONTENT["suggestion"]
    with signed_in(settings) as api:
        suggested = api.get("/api/v2/rules", params={"status": "suggested"}).json()["rules"]
        active = api.get("/api/v2/rules", params={"status": "active"}).json()["rules"]
    assert [r["text"] for r in suggested] == [suggestion["text"]]
    assert suggested[0]["suggested_by"] == "human:ben"
    assert suggested[0]["who"]["bots"][0]["id"] == suggestion["bot"]
    assert suggestion["text"] not in [r["text"] for r in active]


def _the_refund_draft_is_held_for_ben_and_written_nowhere(built):
    settings = built
    with signed_in(settings) as api:
        care = timeline(api, home_id(api, "bot:success-manager"))
    held = next(m for m in CONTENT["messages"] if m.get("held"))
    assert held["say"] not in [m["body"] for m in care]
    with sqlite3.connect(settings.db_path) as db:
        hold = db.execute(
            "SELECT id, state, reviewer, task_id, json_extract(verdict, '$.outcome') FROM org_rule_holds"
        ).fetchall()
    assert len(hold) == 1
    hold_id, state, reviewer, task_id, outcome = hold[0]
    assert (state, reviewer, outcome) == ("held", "human:ben", "escalate")
    # Ben reviews it, and so does Ana, the owner (the demo's only sign-in): she lists the hold and reads its text.
    with signed_in(settings) as api:
        listed = api.get("/api/v2/rule-holds").json()["holds"]
        read = api.get(f"/api/v2/rule-holds/{hold_id}").json()
        task = api.get(f"/api/v2/tasks/{task_id}").json()["task"]
    assert [(h["id"], h["reviewer"], h["can_send"]) for h in listed] == [(hold_id, "human:ben", True)]
    assert read["text"] == held["say"] and read["nonce"]
    assert task["owner_id"] == "human:ben"
    assert task["title"].startswith("Held by: ")  # the review is named by its rule


def _the_engineering_home_has_the_pause_and_its_fix_thread(built):
    settings = built
    # The Home is shared with the other sections' posts (recruit, automations), so this checks this section's own messages.
    said = [item["say"] for item in CONTENT["messages"] if item["in"] == "eng"]
    with signed_in(settings) as api:
        messages = [m for m in timeline(api, home_id(api, "bot:product-manager")) if m["body"] in said]
    assert len(messages) == len(said)
    bodies = [m["body"] for m in messages]
    assert any(text.startswith("Rollout paused") for text in bodies)
    assert sum(1 for m in messages if m["depth"] == 1) == 4  # the fix's sub-thread
    stamps = [
        datetime.strptime(m["created_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc) for m in messages
    ]
    assert all(NOW - timedelta(days=7) <= stamp <= NOW for stamp in stamps)


def _ana_sidebar_lists_her_department_homes_and_her_dms(built):
    settings = built
    with signed_in(settings) as api:
        sidebar = api.get("/api/v2/threads").json()  # rooms and DMs are paged apart: threads, dms
        listed = {t["id"] for key in ("threads", "dms") for t in sidebar.get(key, [])}
        homes = [home_id(api, spec["home"]) for spec in CONTENT["threads"].values() if "home" in spec]
        dms = [
            api.get("/api/v2/threads/dm", params={"with": with_, "create": "false"}).json()["id"]
            for with_ in ("bot:assistant", "bot:pricing-analyst")
        ]
    assert [h for h in homes if h not in listed] == [], "department homes missing from the sidebar"
    assert [d for d in dms if d not in listed] == [], "DMs missing from the sidebar"


def _the_company_thread_and_ana_assistant_dm_show(built):
    settings = built
    first = max((m for m in CONTENT["messages"] if m["in"] == "assistant"), key=lambda m: m["ago"])
    with signed_in(settings) as api:
        dm = api.get("/api/v2/threads/dm", params={"with": "bot:assistant", "create": "false"})
        assert dm.status_code == 200
        assert first["say"] in [m["body"] for m in timeline(api, dm.json()["id"])]
        titles = [t.get("title") for t in api.get("/api/v2/threads").json().get("threads", [])]
    assert CONTENT["threads"]["all"]["title"] in titles


def _ana_and_pricing_talk_through_the_december_price(built):
    settings = built
    said = [
        m["say"]
        for m in sorted((m for m in CONTENT["messages"] if m["in"] == "pricing-analyst"), key=lambda m: -m["ago"])
    ]
    with signed_in(settings) as api:
        dm = api.get("/api/v2/threads/dm", params={"with": "bot:pricing-analyst", "create": "false"})
        assert dm.status_code == 200
        bodies = [m["body"] for m in timeline(api, dm.json()["id"])]
    assert bodies[-len(said) :] == said


def rows(path):
    with sqlite3.connect(path) as db:
        tables = [
            table
            for (table,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        # Ordered by the first two columns, or the only one.
        return {
            table: db.execute(
                f'SELECT * FROM "{table}" ORDER BY '
                + ("1" if len(db.execute(f'PRAGMA table_info("{table}")').fetchall()) == 1 else "1,2")
            ).fetchall()
            for table in tables
        }


def _saved_demo_reopens_with_edits_and_the_same_owner_session(built):
    with pytest.MonkeyPatch.context() as monkeypatch:
        directory, settings = built.db_path.parent, built
        with signed_in(settings) as api:
            response = api.post(
                "/api/v2/tasks",
                json={"title": "Keep this demo edit", "body": "Sample work", "owner": "bot:support-owner"},
                headers={"Idempotency-Key": "restart-edit"},
            )
            assert response.status_code == 200
            task_id = response.json()["task"]["id"]
        before = rows(settings.db_path)
        token = settings.local_owner_token_file.read_bytes()
        from backend.modules.demo import demo_seed

        monkeypatch.setattr(demo_seed, "populate", lambda *args: pytest.fail("saved demo was reseeded"))
        reopened = demo.build(directory, now=NOW)
        assert reopened.local_owner_token_file.read_bytes() == token
        assert rows(reopened.db_path) == before
        with signed_in(reopened) as api:
            assert api.get("/api/v2/tasks/" + task_id).json()["task"]["title"] == "Keep this demo edit"


def _every_bot_has_a_profile_and_no_one_is_told_of_a_change(built):
    """The demo is made with its bots, so a start finds no bot to give a profile to, and no owner gets the notice that
    explains a change (it would read as just now, at the top of Threads)."""
    settings = built
    with signed_in(settings) as api:
        assert api.get("/api/v2/tasks", params={"limit": 1}).status_code == 200  # a start has run
    with sqlite3.connect(settings.db_path) as db:
        told = db.execute("SELECT count(*) FROM messages WHERE body LIKE 'Tico gave each of your bots a profile%'")
        assert told.fetchone()[0] == 0
        from backend import profiles
        from backend.store import H
        from backend import bot_settings as BS

        configs = [H._json(config, {}) for (config,) in db.execute(f"SELECT {BS.CONFIG} FROM bot_config bc {BS.JOIN}")]
        assert configs and all(profiles.name_of(config) for config in configs)


def _only_localhost_may_ask(built):
    with signed_in(built) as api:
        assert api.get("/api/v2/config", headers={"Host": "192.168.1.20:8765"}).status_code == 421
        assert api.get("/api/v2/config", headers={"Host": "localhost:8765"}).status_code == 200


def _nothing_leaves_the_machine(built):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    demo.ATTEMPTS.clear()
    with demo.network_blocked():
        for target in (("example.com", 80), ("93.184.216.34", 443)):
            with pytest.raises(OSError, match="no outbound"):
                socket.create_connection(target, timeout=1)
        with pytest.raises(OSError):
            socket.getaddrinfo("api.github.com", 443)
        socket.create_connection(server.getsockname(), timeout=1).close()  # this machine is fine
        with signed_in(built) as api:  # and so is every page of the demo
            for path in ("/api/v2/config", "/api/v2/health", "/api/v2/updates", "/api/v2/market/entities"):
                assert api.get(path).status_code == 200
            assert (
                api.post(
                    "/api/v2/market/ask",
                    json={"question": "Who competes with us?"},
                    headers={"Idempotency-Key": "net-1"},
                ).status_code
                == 200
            )  # falls back to the graph, no model
            from backend.modules.market import market

            assert (
                market.complete.__module__ == "backend.modules.market.market"
            )  # the demo never replaces the model call for everyone
    server.close()
    assert demo.ATTEMPTS == ["example.com", "93.184.216.34", "api.github.com"]  # only the three we tried
    with pytest.raises(OSError):  # and the block is gone outside
        socket.create_connection(("192.0.2.1", 9), timeout=0.2)


def test_the_demo_fills_every_page_and_links_its_records(api, subtests):
    """A subtest per nav page, named for it, then the records' own checks."""
    for name in sorted(PAGES.keys() - NO_DEMO_DATA.keys()):
        with subtests.test(msg=name):
            _page_has_demo_data(api, name)
    for check in (
        _full_page_audience_editor_has_a_restricted_example,
        _a_demo_task_and_meeting_link_to_each_other,
        _meeting_follow_up_is_an_ask_in_needs_you,
        _demo_task_has_an_editor_for_the_live_task_page,
        _task_pages_have_demo_data,
        _a_demo_task_has_a_page_made_by_its_person,
        _mail_settings_have_a_read_grant_and_keep_owner_routing,
        _skills_page_has_usage_proposals_and_an_unused_install,
    ):
        with subtests.test(check.__name__):
            check(api)


def test_the_demo_services_tell_their_story(built, subtests):
    """Each check as its own subtest, in file order. The checks that patch a client run inside their own MonkeyPatch
    context."""
    for check in (
        _company_inboxes_and_phone_line_hold_their_messages,
        _email_and_phone_page_reads_configured_in_the_demo_and_still_refuses_writes,
        _phone_requests_read_is_empty_in_the_demo_not_an_error,
        _letters_out_keeps_a_local_proof_and_a_provider_receipt_in_the_demo,
        _letters_carry_the_mailing_address_and_reach_their_owners,
        _gateway_connection_and_models_in_use_per_level,
        _macbook_agents_choose_the_provider,
        _the_demo_computers_run_a_codex_new_enough_for_every_codex_model,
        _github_and_slack_show_as_connected,
        _bots_declare_their_mcp_tools_as_ready,
        _the_demo_never_asks_the_gateway_its_catalog_or_github,
        _github_app_status_reads_as_connected_in_the_demo,
        _a_stored_key_that_will_not_sign_reads_as_the_stored_choice,
        _the_demo_sends_nothing_with_its_gateway_key,
        _email_and_phone_writes_refuse_in_the_demo_before_any_call_out,
        _billing_is_a_sample_that_agrees_with_the_usage_page,
    ):
        with subtests.test(check.__name__):
            check(built)


def test_the_demo_strategy_tells_its_story(built, subtests):
    """Each check as its own subtest, in file order."""
    for check in (
        _the_live_strategy_has_three_active_bets_and_its_sections,
        _an_earlier_version_and_a_diff_show_the_change,
        _bets_serve_the_goals_the_core_seed_made,
        _the_strategy_bot_proposal_is_accepted_and_live,
        _this_weeks_briefing_is_posted_by_the_librarian,
        _the_owners_card_for_the_proposal_was_filed_when_it_was_proposed_and_closed_by_her_yes,
        _where_we_play_has_a_market_with_us_next_and_sized_segments,
        _related_news_lists_listening_finds_from_the_last_week,
        _the_brand_book_is_published_by_the_owner,
    ):
        with subtests.test(check.__name__):
            check(built)


def test_the_demo_threads_and_rules_tell_their_story(built, subtests):
    """Each check as its own subtest, in file order."""
    for check in (
        _the_rules_say_who_follows_them_and_with_whom,
        _bens_rule_suggestion_waits_as_a_suggestion,
        _the_refund_draft_is_held_for_ben_and_written_nowhere,
        _the_engineering_home_has_the_pause_and_its_fix_thread,
        _ana_sidebar_lists_her_department_homes_and_her_dms,
        _the_company_thread_and_ana_assistant_dm_show,
        _ana_and_pricing_talk_through_the_december_price,
    ):
        with subtests.test(check.__name__):
            check(built)


def test_the_built_demo_keeps_its_edits_profiles_hosts_and_network(built, subtests):
    """Last: the saved demo is reopened with an edit, and a market question is asked with the network blocked. Each
    check as its own subtest, in file order."""
    for check in (
        _saved_demo_reopens_with_edits_and_the_same_owner_session,
        _every_bot_has_a_profile_and_no_one_is_told_of_a_change,
        _only_localhost_may_ask,
        _nothing_leaves_the_machine,
    ):
        with subtests.test(check.__name__):
            check(built)
