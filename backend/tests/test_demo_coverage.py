"""The built demo, one build at 2026-09-25 18:30 UTC (a Friday, so a week in review exists) read by every check here
through one owner's client: every page in the app's navigation has demo data (a page added to the nav without a demo
section, or a demo section that stops filling its page, fails here); the build dials nothing and dates nothing after
its moment, and every rule of the task engine holds; the services (inboxes, the phone line, letters, the Gateway,
computers, GitHub, Slack, Billing) read as configured and never call out; the Strategy section; the Home threads, the
org rules, Ben's suggestion and the one draft a rule held for Ben; the org chart, goals and budgets; Finance's books and
Recruit; Growth's numbers and the automations' runs; and the demo keeps its edits, profiles, hosts and network. A build
and an app start are most of this file's time, so there is one of each: the checks that write (a market question, the
saved demo reopened with an edit) run last."""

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

from backend import file_metadata, gateway_tiers, github_app, hubdb, never_stuck
from backend import usage_limits as U
from backend.modules.demo import demo, demo_billing
from backend.modules.demo import demo_content as D
from backend.modules.demo.demo_sections import budgets as B
from backend.modules.demo.demo_sections import growth as growth_demo
from backend.modules.demo.demo_sections.finance import CONTENT as FINANCE
from backend.modules.demo.demo_sections.services import CONTENT as SERVICES
from backend.modules.demo.demo_sections.threads_rules import CONTENT
from backend.modules.market.market_briefing import this_week
from backend.scheduler import next_due
from backend.modules.demo.demo_sections.schedules import SETTLE
from backend.tests.helpers import demo_finance as finance
from backend.tests.helpers.demo import NOW, signed_in
from clients import gateway as G

WEEK_AGO = NOW - timedelta(days=7)
ROSTER = {slug for slug, _template, _parent in D.BOTS}


@pytest.fixture(scope="module", autouse=True)
def demo_clock():
    """Builds and API reads see the same day, including clocks outside hubdb.now."""
    with time_machine.travel(NOW, tick=False):
        yield


WORKER_BATCHES = []  # the previews batches run off the build's own thread while `built` builds
DIALED = []  # the outbound connections and remote name lookups the build tried (and was refused)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Like `tico demo` (demo.main), the build runs with the network blocked, and every connection or remote name
    lookup it tries is recorded in DIALED."""
    real_batch = file_metadata.Metadata.batch

    def batch(self):
        if threading.current_thread() is not threading.main_thread():
            WORKER_BATCHES.append(threading.current_thread().name)
        return real_batch(self)

    with pytest.MonkeyPatch.context() as patch, demo.network_blocked() as attempts:
        tried = len(attempts)
        patch.setattr(file_metadata.Metadata, "batch", batch)
        settings = demo.build(tmp_path_factory.mktemp("demo"), now=NOW)
        DIALED.extend(attempts[tried:])
        return settings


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
    # All tasks (web/src/routes/tasks.all.tsx): every open task across the pipelines, as its page reads them.
    "tasks-all": page("tasks", "tasks", status="open", brief="true", limit=100),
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
    "settings-social": page("social/accounts", "accounts"),
    "permissions": page("permissions/me", "bots"),
    "settings-inboxes-letters-out": page("letters", "items"),
    # History reuses the runs, task changes and decisions the existing demo sections record.
    "settings-history": page("history", "items"),
    # Monitor reads people's queries, refusals, and soft-refusal replies (demo_sections/monitor.py).
    "settings-monitor": page("debug/activity", "items", range="7d"),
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


# Read from the database before any app has opened it.


def _the_build_dials_and_looks_up_no_remote_host(settings):
    # Tests and rehearsal scripts call demo.build directly, not through `tico demo`: an org rule check that asked the
    # Tico Gateway stored "auth" on one build and "unavailable" on the next whenever the network blipped.
    assert settings.db_path.exists() and DIALED == [], f"the demo build tried {DIALED}"


def _the_build_settles_previews_itself_and_the_apps_previews_worker_runs_no_batch(settings):
    """The build describes pending files in its own order (demo_seed `drain_media`), so the same build writes the same
    rows; a batch from the app's worker would land at a moment of its own."""
    assert settings and WORKER_BATCHES == []


def settled_files(settings):
    """Every scan's state and the rows that hold them: a build that settles its files the same way every time."""
    with closing(sqlite3.connect(settings.db_path)) as db:
        states = db.execute("SELECT media_state, COUNT(*) FROM blob_media GROUP BY media_state ORDER BY 1").fetchall()
        versions = db.execute(
            "SELECT media_state, COUNT(*) FROM bot_file_versions GROUP BY media_state ORDER BY 1"
        ).fetchall()
        blobs = db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
    return states, versions, blobs


def _every_scan_is_settled_before_the_build_is_saved(settings):
    states, versions, _blobs = settled_files(settings)
    assert all(state != "pending" for state, _ in states + versions)


# Columns that hold a future time by design: a schedule's next run, a message's expiry, a task's due date, the end
# of a snooze and when the never-stuck check next looks at a visit.
FUTURE_BY_DESIGN = {"next_due_at", "expires_at", "due_at", "until_at", "next_try_at"}
# A history row whose new value is a future time by design: a snooze records the date it ends.
FUTURE_HISTORY = "kind='snooze'"


def _nothing_is_dated_after_the_build(settings):
    cut = NOW.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    later = []
    with closing(sqlite3.connect(settings.db_path)) as db:
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for column in [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]:
                if column in FUTURE_BY_DESIGN:
                    continue
                skip = f" AND NOT ({FUTURE_HISTORY})" if (table, column) == ("history_events", "new") else ""
                count = db.execute(
                    f'SELECT count(*) FROM "{table}" WHERE typeof("{column}")=\'text\' AND "{column}" > ? '
                    f'AND "{column}" LIKE \'20__-__-__T%\'' + skip,
                    (cut,),
                ).fetchone()[0]
                if count:
                    later.append((table, column, count))
    assert later == [], "rows dated after the build"


def _every_message_body_is_kept(settings):
    """Retention runs on the demo's own clock while it is built: a demo built before today keeps its bodies."""
    with closing(sqlite3.connect(settings.db_path)) as db:
        total = db.execute("SELECT COUNT(*) FROM inbound_messages").fetchone()[0]
        removed = db.execute(
            "SELECT COUNT(*) FROM inbound_messages WHERE body IS NULL OR retention_removed=1"
        ).fetchone()[0]
    assert total == 11 and removed == 0, f"{removed} of {total} inbound message bodies were removed"


def _every_rule_of_the_task_engine_holds(settings):
    """Every task has its pipeline, its stage and one open visit, and every open one waits on someone (the never-stuck
    check's rules, read at the build's moment)."""
    with closing(hubdb.connect(settings.db_path)) as c:
        assert never_stuck.rules_hold(c) == []


BEFORE_THE_APP_OPENS = (
    _the_build_dials_and_looks_up_no_remote_host,
    _the_build_settles_previews_itself_and_the_apps_previews_worker_runs_no_batch,
    # the app's media worker would settle a pending scan and hide a build that saved without draining them (74f1d278f)
    _every_scan_is_settled_before_the_build_is_saved,
    _nothing_is_dated_after_the_build,
    _every_message_body_is_kept,
    _every_rule_of_the_task_engine_holds,
)


# Every check below reads the one app, opened on the built demo as its owner: (api, settings).


def _full_page_audience_editor_has_a_restricted_example(api, settings):
    pages = api.get('/api/v2/pages?bot=growth-manager').json()['pages']
    assert pages
    shown = api.get('/api/v2/pages/' + pages[0]['file_id']).json()
    assert shown['can_manage'] and shown['page']['audience']['people'] == ['ana']


def _a_demo_task_and_meeting_link_to_each_other(api, settings):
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


def _meeting_follow_up_is_an_ask_in_needs_you(api, settings):
    meetings = api.get('/api/v2/meetings').json()['meetings']
    linked = {
        row['task_id']
        for meeting in meetings
        for row in api.get(f"/api/v2/meetings/{meeting['id']}/tasks").json()['tasks']
    }
    needs = api.get('/api/v2/needs-you?limit=200').json()['items']
    # The follow-up is an OK the meeting's task asks of Ana, on that task.
    assert any(item['kind'] == 'ask' and item['task_id'] in linked for item in needs)


def _demo_task_has_an_editor_for_the_live_task_page(api, settings):
    meetings = api.get('/api/v2/meetings').json()['meetings']
    task = next(
        row['task_id']
        for meeting in meetings
        for row in api.get(f"/api/v2/meetings/{meeting['id']}/tasks").json()['tasks']
    )
    detail = api.get(f'/api/v2/tasks/{task}').json()
    assert any(event['field'] == 'due' and event['actor'] == 'human:ana' for event in detail['events'])


def _task_pages_have_demo_data(api, settings):
    pages = api.get("/api/v2/pages?bot=growth-manager").json()["pages"]
    fid = pages[0]["file_id"]
    with api.app.state.store.read() as c:
        target = "SELECT substr(target,6) FROM page_links WHERE page_id=? AND target LIKE 'task:%'"
        task = c.execute(target, (fid,)).fetchone()[0]
    assert fid in [p["file_id"] for p in api.get("/api/v2/pages?task=" + task).json()["pages"]]


def _a_demo_task_has_a_page_made_by_its_person(api, settings):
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


def _mail_settings_have_a_read_grant_and_keep_owner_routing(api, settings):
    grant = api.get("/api/v2/postal/addresses/all/grants").json()["grants"][0]
    assert (grant["grantee_id"], grant["level"]) == ("contracts-manager", "read")
    assert api.get("/api/v2/postal/settings").json()["settings"]["legal_bot_id"] is None


def _skills_page_has_usage_proposals_and_an_unused_install(api, settings):
    usage = api.get("/api/v2/skills/usage", params={"days": 30}).json()["skills"]
    assert all(row["uses"] for row in usage) and any(row["top"] for row in usage)
    pending = api.get("/api/v2/skills/proposals", params={"status": "pending"}).json()["proposals"]
    assert {p["screen_status"] for p in pending} == {"pending", "screened"}
    states = {i["coverage"] for i in api.get("/api/v2/skills/refund-check/usage").json()["installs"]}
    assert {"used", "unused"} <= states


RECORDS_STORY = (
    _full_page_audience_editor_has_a_restricted_example,
    _a_demo_task_and_meeting_link_to_each_other,
    _meeting_follow_up_is_an_ask_in_needs_you,
    _demo_task_has_an_editor_for_the_live_task_page,
    _task_pages_have_demo_data,
    _a_demo_task_has_a_page_made_by_its_person,
    _mail_settings_have_a_read_grant_and_keep_owner_routing,
    _skills_page_has_usage_proposals_and_an_unused_install,
)


# The demo's inboxes and messages as its own definitions list them (a message is (inbox, hours ago, ...)).
SMS_INBOXES = {row["id"] for row in SERVICES["inboxes"] if row["kind"] == "sms"}


SMS_MESSAGES = sum(1 for message in SERVICES["messages"] if message[0] in SMS_INBOXES)


EMAIL_MESSAGES = len(SERVICES["messages"]) - SMS_MESSAGES


def _company_inboxes_and_phone_line_hold_their_messages(api, settings):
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


def _email_and_phone_page_reads_configured_in_the_demo_and_still_refuses_writes(api, settings):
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


def _phone_requests_read_is_empty_in_the_demo_not_an_error(api, settings):
    listed = api.get("/api/v2/inbound/phone-requests")
    assert listed.status_code == 200
    assert listed.json() == {"phone_requests": [], "next": None}


def _letters_out_keeps_a_local_proof_and_a_provider_receipt_in_the_demo(api, settings):
    row = api.get("/api/v2/letters").json()["items"][0]
    assert row["status"] == "mailed" and row["hq_letter_id"] == "lt_demo"
    assert api.get(row["proof"]).content.startswith(b"%PDF-")
    assert api.get("/api/v2/letters/settings").json()["return_address"]


def _letters_carry_the_mailing_address_and_reach_their_owners(api, settings):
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


def _gateway_connection_and_models_in_use_per_level(api, settings):
    body = api.get("/api/v2/gateway").json()
    assert body["connection"]["connected"] is True
    assert body["connection"]["state"] == "connected"
    secret = hashlib.sha256(b"gateway").hexdigest()[:32]  # the key's derived part, as the seed makes it
    assert secret not in str(body)  # only a preview of the key leaves the server
    assert len(body["picks"]) >= 8
    assert all(pick["bots"] >= 1 for pick in body["picks"])


def _macbook_agents_choose_the_provider(api, settings):
    subs = api.get("/api/v2/model-subscriptions").json()["subscriptions"]
    assert [row["name"] for row in subs] == ["Acme Claude team plan"]
    assigned = api.get("/api/v2/computer-subscriptions").json()["assignments"]
    assert any(
        row["runtime"] == "claude" and row["subscription_id"] == subs[0]["id"] and not row["mixed"] for row in assigned
    )


def _the_demo_computers_run_a_codex_new_enough_for_every_codex_model(api, settings):
    """The model picker marks a Codex model as needing a newer Codex when a computer's Codex is older than the model's
    `codex_min_version`, so a demo computer on an old Codex would show every Codex model marked."""
    from backend import providers

    def release(text):
        return tuple(int(n) for n in re.search(r"(\d+)\.(\d+)\.(\d+)", text).groups())

    floor = max(release(row["codex_min_version"]) for row in providers.MODEL_CATALOG if row.get("codex_min_version"))
    computers = api.get("/api/v2/operations").json()["computers"]
    versions = [
        c["readiness"]["runtimes"]["codex"]["version"]
        for c in computers
        if ((c.get("readiness") or {}).get("runtimes") or {}).get("codex")
    ]
    assert versions and all(release(v) >= floor for v in versions), versions


def _github_and_slack_show_as_connected(api, settings):
    rows = {row["kind"]: row for row in api.get("/api/v2/tool-index").json()["rows"]}
    assert rows["github"]["status"] == {"tone": "ok", "text": "On"}
    assert rows["slack"]["status"] == {"tone": "ok", "text": "On"}


def _bots_declare_their_mcp_tools_as_ready(api, settings):
    for slug, service in (
        ("qa-owner", "linear"),
        ("sales-operations-manager", "crm"),
        ("support-owner", "helpdesk"),
    ):
        tools = {tool["service"]: tool for tool in api.get(f"/api/v2/bots/{slug}/tools").json()["tools"]}
        assert tools[service]["status"] == "ready"


def _the_demo_never_asks_the_gateway_its_catalog_or_github(api, settings):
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


def _github_app_status_reads_as_connected_in_the_demo(api, settings):
    status = api.get("/api/v2/github/app").json()
    assert status["connected"] is True and status["org"] == "acme-lights"
    assert status["installed"] is True and status["administration"] is True


def _a_stored_key_that_will_not_sign_reads_as_the_stored_choice(api, settings):
    """Outside the demo, a stored key that will not sign is not a 500: no live answer, and the stored choice stands."""
    service = api.app.state.github_app
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(service.settings, "demo", False)
        service.live.clear()
        assert service.live_permissions(refresh=True) is None
        assert service.can_create_repos(refresh=True) is True
    service.live.clear()


def _the_demo_sends_nothing_with_its_gateway_key(api, settings):
    """The sample key is never a credential for a call out: Billing, hosted servers, a bot's pause bit and the Gateway
    routes stay in the demo. The CLI's socket guard is not in this process, so every urllib open is recorded here."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        sent = []

        def refused(self, request, *args, **kwargs):
            sent.append(getattr(request, "full_url", request))
            raise OSError("the demo sent a request")

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", refused)
        assert api.get("/api/v2/billing").json()["state"] == "active"
        assert api.get("/api/v2/billing/usage", params={"day": "2026-09-24"}).json()["state"] == "ok"
        assert api.get("/api/v2/billing/statements/2026-09.csv").status_code == 200
        assert api.get("/api/v2/hosted-servers").json()["state"] == "none"
        assert api.post("/api/v2/hosted-servers/pv-0123456789abcdef/start").status_code == 409
        assert api.get("/api/v2/bots/assistant/pause-state").json()["company_paused"] is False
        assert api.post("/api/v2/gateway/search", json={"query": "projector"}).status_code == 409
        assert sent == []


def _email_and_phone_writes_refuse_in_the_demo_before_any_call_out(api, settings):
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


def _billing_is_a_sample_that_agrees_with_the_usage_page(api, settings):
    """Billing comes from the demo's own usage: each day is the usage page's day to the micro, its hours and models add
    up to it, the statement's debits are the usage, and the CSV gives the statement's lines."""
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


SERVICES_STORY = (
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
)


FIXED_SECTIONS = ("serve", "sell", "know", "how", "not")


def _the_live_strategy_has_three_active_bets_and_its_sections(api, settings):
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


def _an_earlier_version_and_a_diff_show_the_change(api, settings):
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


def _bets_serve_the_goals_the_core_seed_made(api, settings):
    strategy = api.get("/api/v2/strategy").json()
    goals = {g["id"]: g for g in api.get("/api/v2/goals?all=true").json()["goals"]}
    active = [bet["id"] for bet in strategy["bets"] if bet["status"] == "active"]
    assert all(strategy["goals_by_bet"].get(bet_id) for bet_id in active)
    for bet_id, rows in strategy["goals_by_bet"].items():
        assert all(goals[row["id"]]["bet_id"] == bet_id for row in rows)


def _the_strategy_bot_proposal_is_accepted_and_live(api, settings):
    """The briefing's bet was proposed by the Strategy Owner and Ana said yes on her card: it is live as a proposed
    bet, and nothing waits on Goals."""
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


def _this_weeks_briefing_is_posted_by_the_librarian(api, settings):
    briefing = api.get("/api/v2/market/briefings/latest").json()["briefing"]
    assert briefing["week"] == this_week(NOW)
    assert briefing["created_by"] == "bot:librarian"
    assert len(briefing["items"]) == 3


def parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _the_owners_card_for_the_proposal_was_filed_when_it_was_proposed_and_closed_by_her_yes(api, settings):
    # Her yes settled the card (backend/strategy.py settle_card), which drops its goal_asks row: the task stays.
    with sqlite3.connect(settings.db_path) as db:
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


def _where_we_play_has_a_market_with_us_next_and_sized_segments(api, settings):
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


def _related_news_lists_listening_finds_from_the_last_week(api, settings):
    insights = api.get("/api/v2/market/insights").json()["insights"]
    finds = [i for i in insights if i["about"].startswith("Listening:") and i["status"] != "rejected"]
    recent = [i for i in finds if parse(i["reported_at"]) >= NOW - timedelta(days=7)]
    assert {i["about"] for i in recent} >= {"Listening: rival", "Listening: market"}
    assert all(i["source_url"].startswith("https://") for i in recent)


def _the_brand_book_is_published_by_the_owner(api, settings):
    published = api.get("/api/v2/brand").json()["published"]
    assert published["n"] == 1 and published["published_by"] == "human:ana"
    assert published["body"]["name"] == "Acme Lights"
    assert published["body"]["words"]["avoid"] and published["body"]["claims"]["never"]


STRATEGY_STORY = (
    _the_live_strategy_has_three_active_bets_and_its_sections,
    _an_earlier_version_and_a_diff_show_the_change,
    _bets_serve_the_goals_the_core_seed_made,
    _the_strategy_bot_proposal_is_accepted_and_live,
    _this_weeks_briefing_is_posted_by_the_librarian,
    _the_owners_card_for_the_proposal_was_filed_when_it_was_proposed_and_closed_by_her_yes,
    _where_we_play_has_a_market_with_us_next_and_sized_segments,
    _related_news_lists_listening_finds_from_the_last_week,
    _the_brand_book_is_published_by_the_owner,
)


def timeline(api, thread_id):
    return api.get(f"/api/v2/threads/{thread_id}/timeline").json()["messages"]


def home_id(api, actor):
    return api.get(f"/api/v2/threads/home/{actor}").json()["id"]


def _the_rules_say_who_follows_them_and_with_whom(api, settings):
    rules = []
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


def _bens_rule_suggestion_waits_as_a_suggestion(api, settings):
    suggestion = CONTENT["suggestion"]
    suggested = api.get("/api/v2/rules", params={"status": "suggested"}).json()["rules"]
    active = api.get("/api/v2/rules", params={"status": "active"}).json()["rules"]
    assert [r["text"] for r in suggested] == [suggestion["text"]]
    assert suggested[0]["suggested_by"] == "human:ben"
    assert suggested[0]["who"]["bots"][0]["id"] == suggestion["bot"]
    assert suggestion["text"] not in [r["text"] for r in active]


def _the_refund_draft_is_held_for_ben_and_written_nowhere(api, settings):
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
    listed = api.get("/api/v2/rule-holds").json()["holds"]
    read = api.get(f"/api/v2/rule-holds/{hold_id}").json()
    task = api.get(f"/api/v2/tasks/{task_id}").json()["task"]
    assert [(h["id"], h["reviewer"], h["can_send"]) for h in listed] == [(hold_id, "human:ben", True)]
    assert read["text"] == held["say"] and read["nonce"]
    assert task["owner_id"] == "human:ben"
    assert task["title"].startswith("Held by: ")  # the review is named by its rule


def _the_engineering_home_has_the_pause_and_its_fix_thread(api, settings):
    # The Home is shared with the other sections' posts (recruit, automations), so this checks this section's own messages.
    said = [item["say"] for item in CONTENT["messages"] if item["in"] == "eng"]
    messages = [m for m in timeline(api, home_id(api, "bot:product-manager")) if m["body"] in said]
    assert len(messages) == len(said)
    bodies = [m["body"] for m in messages]
    assert any(text.startswith("Rollout paused") for text in bodies)
    assert sum(1 for m in messages if m["depth"] == 1) == 4  # the fix's sub-thread
    stamps = [
        datetime.strptime(m["created_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc) for m in messages
    ]
    assert all(NOW - timedelta(days=7) <= stamp <= NOW for stamp in stamps)


def _ana_sidebar_lists_her_department_homes_and_her_dms(api, settings):
    sidebar = api.get("/api/v2/threads").json()  # rooms and DMs are paged apart: threads, dms
    listed = {t["id"] for key in ("threads", "dms") for t in sidebar.get(key, [])}
    homes = [home_id(api, spec["home"]) for spec in CONTENT["threads"].values() if "home" in spec]
    dms = [
        api.get("/api/v2/threads/dm", params={"with": with_, "create": "false"}).json()["id"]
        for with_ in ("bot:assistant", "bot:pricing-analyst")
    ]
    assert [h for h in homes if h not in listed] == [], "department homes missing from the sidebar"
    assert [d for d in dms if d not in listed] == [], "DMs missing from the sidebar"


def _the_company_thread_and_ana_assistant_dm_show(api, settings):
    first = max((m for m in CONTENT["messages"] if m["in"] == "assistant"), key=lambda m: m["ago"])
    dm = api.get("/api/v2/threads/dm", params={"with": "bot:assistant", "create": "false"})
    assert dm.status_code == 200
    assert first["say"] in [m["body"] for m in timeline(api, dm.json()["id"])]
    titles = [t.get("title") for t in api.get("/api/v2/threads").json().get("threads", [])]
    assert CONTENT["threads"]["all"]["title"] in titles


def _ana_and_pricing_talk_through_the_december_price(api, settings):
    said = [
        m["say"]
        for m in sorted((m for m in CONTENT["messages"] if m["in"] == "pricing-analyst"), key=lambda m: -m["ago"])
    ]
    dm = api.get("/api/v2/threads/dm", params={"with": "bot:pricing-analyst", "create": "false"})
    assert dm.status_code == 200
    bodies = [m["body"] for m in timeline(api, dm.json()["id"])]
    assert bodies[-len(said) :] == said


THREADS_AND_RULES_STORY = (
    _the_rules_say_who_follows_them_and_with_whom,
    _bens_rule_suggestion_waits_as_a_suggestion,
    _the_refund_draft_is_held_for_ben_and_written_nowhere,
    _the_engineering_home_has_the_pause_and_its_fix_thread,
    _ana_sidebar_lists_her_department_homes_and_her_dms,
    _the_company_thread_and_ana_assistant_dm_show,
    _ana_and_pricing_talk_through_the_december_price,
)


LEADS = {
    "operations-manager": "human:ben",
    "success-manager": "human:ben",
    "growth-manager": "human:cara",
    "product-manager": "human:eli",
    "finance-owner": "human:ana",
}
PEOPLE = ("human:ana", "human:ben", "human:cara", "human:eli")


def _the_company_goal_has_department_goals_and_one_is_off_track(api, settings):
    goals = api.get("/api/v2/goals?all=true").json()["goals"]
    [company] = [goal for goal in goals if goal["owner_id"] == "company"]
    assert [goal["id"] for goal in goals if goal["parent_id"] == company["id"]], "departments hang off the company goal"
    red = [goal for goal in goals if goal["status"] == "red"]
    assert len(red) == 1 and red[0]["parent_id"] == company["id"], (
        "exactly one goal is off track, under the company goal"
    )


def _each_department_lead_has_a_goal_that_rolls_up_to_the_company_goal(api, settings):
    goals = {goal["id"]: goal for goal in api.get("/api/v2/goals?all=true").json()["goals"]}
    [company] = [goal for goal in goals.values() if goal["owner_id"] == "company"]
    for _gid, _name, lead, _members in D.GROUPS:
        if not lead.startswith("bot:"):
            continue
        mine = [goal for goal in goals.values() if goal["owner_id"] == lead and goal["status"] != "dropped"]
        assert mine, f"{lead} has a goal"
        for goal in mine:
            at, steps = goal, 0
            while at["parent_id"] and steps < 10:
                at, steps = goals[at["parent_id"]], steps + 1
            assert at["id"] == company["id"], f"{goal['title']} rolls up to the company goal"


def _every_department_has_its_lead_and_answers_to_a_person(api, settings):
    """The org chart reads groups and reporting lines: each department names its lead, each department lead reports to
    the person who runs it, and every bot in a group reports, a step at a time, up to a person (so the chart hangs each
    department under its human head)."""
    bots = api.get("/api/v2/bots").json()
    by_slug = {bot["slug"]: bot for bot in bots}
    assert {slug: by_slug[slug]["reports_to"] for slug in LEADS} == LEADS
    names = {bot.get("id"): bot["slug"] for bot in bots} | {slug: slug for slug in by_slug}
    groups = {group["id"]: group for group in api.get("/api/v2/groups").json()}
    for gid, _name, lead, members in D.GROUPS:
        assert set(members) <= set(groups[gid]["bot_slugs"]), f"{gid} holds {members}"
        if not lead:
            continue
        ref = groups[gid]["lead"]
        kind, _, key = ref.partition(":")
        assert (kind + ":" + names.get(key, key)) == lead, f"{gid} is led by {lead}"
    for group in groups.values():
        if group["id"] == "built-in":  # Tico's own upkeep, not a department: it has no lead and is not checked here
            continue
        for slug in group["bot_slugs"]:
            seen, at = set(), slug  # a bot's reports_to is a bot's slug or "human:<id>"
            while at in by_slug and at not in seen:
                seen.add(at)
                at = by_slug[at]["reports_to"] or ""
            assert at in PEOPLE, f"{slug} answers to a person ({at or 'nobody'})"


def _budgets_set_a_monthly_company_limit_and_leave_one_group_and_one_bot_near_a_limit(api, settings):
    """Strategy › Budget at the build's time: the whole team on a monthly limit, a few groups and bots with limits, the
    support pool and one bot at about 86% of theirs, and nothing paused."""
    with closing(hubdb.connect(settings.db_path)) as c:
        company = U.pool_state(c, U.COMPANY, at=NOW)
        pools = {g: U.pool_state(c, "group:" + g, at=NOW) for g in (*B.CONTENT["groups"], B.CONTENT["near_group"])}
        bots = {bot: U.state(c, bot, at=NOW) for bot in ROSTER}
    assert company["monthly_usd"] and company["percent"] < 80 and not company["blocked"]
    assert all(pools[g]["monthly_usd"] and pools[g]["percent"] < 80 for g in B.CONTENT["groups"])
    assert 80 <= pools[B.CONTENT["near_group"]]["percent"] < 100
    capped = {bot for bot, row in bots.items() if "bot" in row["source"].values()}
    assert set(B.CONTENT["bots"]) <= capped
    near = [bot for bot in capped if 80 <= bots[bot]["percent"] < 100]
    assert len(near) == 1 and near[0] in B.CONTENT["near_bots"]
    assert not [bot for bot, row in bots.items() if row["blocked"]]


COMPANY_STORY = (
    _the_company_goal_has_department_goals_and_one_is_off_track,
    _each_department_lead_has_a_goal_that_rolls_up_to_the_company_goal,
    _every_department_has_its_lead_and_answers_to_a_person,
    _budgets_set_a_monthly_company_limit_and_leave_one_group_and_one_bot_near_a_limit,
)


def open_seats(api):
    return {seat["title"]: seat for seat in api.get("/api/v2/seats").json()["seats"]}


def _open_seats_sit_under_their_managers(api, settings):
    seats = open_seats(api)
    assert seats["Install Crew Coordinator"]["reports_to"] == "operations-manager"
    assert seats["Warranty Claims"]["reports_to"] == "success-manager"
    assert seats["Install Crew Coordinator"]["request_state"] == ""
    assert seats["Devin"]["reports_to"] == "product-manager"


def _applicants_are_open_recruiter_tasks_one_asking_ana_and_one_snoozed(api, settings):
    tasks = api.get("/api/v2/tasks", params={"owner": "bot:recruiter", "snoozed": "all", "limit": 100}).json()["tasks"]
    applicants = {
        task["title"].rsplit(": ", 1)[1]: task
        for task in tasks
        if task["title"].startswith("Applicant for Install Crew Coordinator")
    }
    assert sorted(applicants) == ["Jordan Park", "Luis Ortega", "Maya Osei", "Priya Nair"]
    assert {task["status"] for task in applicants.values()} == {"open"}
    inbox_threads = api.get("/api/v2/inbox", params={"lane": "threads", "limit": 100}).json()["items"]
    maya_items = [item for item in inbox_threads if item.get("task_id") == applicants["Maya Osei"]["id"]]
    assert len(maya_items) == 1 and maya_items[0]["mention"] is True
    assert applicants["Luis Ortega"]["snoozed"]


def _the_cloud_agent_request_is_in_flight_with_its_first_task(api, settings):
    from backend import cloud_agents

    agents = {agent["id"]: agent for agent in api.get("/api/v2/cloud-agents").json()["agents"]}
    assert set(agents) == {agent["id"] for agent in cloud_agents.AGENTS}
    assert {key for key, agent in agents.items() if agent["supported"]} == {"claude", "codex"}
    seat = open_seats(api)["Devin"]
    request = api.get(f"/api/v2/seats/{seat['id']}/request").json()
    assert request["agent"]["id"] == "devin"
    assert request["seat"]["request_state"] == "requested"
    assert [task["title"] for task in request["tasks"]] == [
        "Write a replay test for the scene that landed on the wrong window"
    ]


def _the_hire_last_week_closed_its_seat_and_kept_the_bot(api, settings):
    with sqlite3.connect(settings.db_path) as db:
        seat = db.execute("SELECT closed_at, filled_by FROM seats WHERE title='Creator Partnerships'").fetchone()
    assert seat[0] and seat[1] == "creators"
    assert api.get("/api/v2/bots/creators").status_code == 200
    assert "Creator Partnerships" not in open_seats(api)


RECRUIT_STORY = (
    _open_seats_sit_under_their_managers,
    _applicants_are_open_recruiter_tasks_one_asking_ana_and_one_snoozed,
    _the_cloud_agent_request_is_in_flight_with_its_first_task,
    _the_hire_last_week_closed_its_seat_and_kept_the_bot,
)


GROWTH_CHANNELS = ["creator-videos", "online-store", "marketplace", "retail-partners", "paid-ads", "unknown"]


def _growth_numbers_tell_one_seasons_story(api, settings):
    """The numbers page tells one season's story from one model: the five channels and unknown with their stages, units
    ramping into the holiday, and the inputs and guardrails named."""
    numbers = api.get("/api/v2/growth/numbers").json()
    assert [channel["slug"] for channel in numbers["channels"]] == GROWTH_CHANNELS
    assert numbers["months"] == ["2026-07", "2026-08", "2026-09"]
    assert {channel["slug"]: channel["stage"] for channel in numbers["channels"]} == {
        "creator-videos": "scaling",
        "online-store": "scaling",
        "marketplace": "scaling",
        "retail-partners": "testing",
        "paid-ads": "paused",
        "unknown": None,
    }
    north = numbers["kpis"]["north_star"]
    series = [point["value"] for point in north["series"]]
    assert north["name"] == "Units sold" and len(series) == 8 and series[-1] > series[0]
    assert {kpi["name"] for kpi in numbers["kpis"]["guardrails"]} == {"First-try calibration rate", "Returns"}


def _retention_is_computed_from_the_loaded_customers_and_no_typed_actual_differs(api, settings):
    """The store's customer export, loaded when the demo is built, makes the Retention card compute its cohorts, and
    they agree with the typed rows: no owner is asked to choose between them."""
    by_channel = api.get("/api/v2/growth/computed", params={"by": "channel", "month": "2026-07"}).json()
    assert by_channel["computed_from"] > 0 and by_channel["loads"][0]["source"] == "upload"
    creators = {row["value"]: row for row in by_channel["cohorts"]}["creator-videos"]["kept_d30"]
    assert creators["status"] == "ok" and creators["origin"] == "computed" and 80 <= creators["value"] < 90
    cohorts = api.get("/api/v2/growth/cohorts", params={"limit": 100}).json()["cohorts"]
    differs = [
        (row["channel"], row["month"], field)
        for row in cohorts
        for field, origin in (row.get("origins") or {}).items()
        if (origin or {}).get("differs")
    ]
    assert differs == []
    with sqlite3.connect(settings.db_path) as db:
        assert db.execute("SELECT count(*) FROM growth_computed_choices").fetchone()[0] == 0


def automation_ids(api):
    return {row["name"]: row["id"] for row in api.get("/api/v2/automations?limit=100").json()["automations"]}


def runs_of(api, aid):
    body = api.get(f"/api/v2/automations/{aid}/runs?limit=100").json()
    return body["runs"], body["daily"]


def at_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _each_automation_shows_its_runs_and_drops_and_the_run_guard_held_a_loop(api, settings):
    ids = automation_ids(api)
    calibration, _ = runs_of(api, ids["Calibration failures to technical support"])
    assert len(calibration) == 14 and {run["status"] for run in calibration} == {"ok"}
    assert len({run["started_at"][:10] for run in calibration}) == 7  # spread over the week
    twice, daily = runs_of(api, ids["Calibration failed twice to Ben"])
    assert len(twice) == 2 and sum(day["dropped"] for day in daily) == 12
    # The loop's runs are the ones the guard held; Ben's drop skipped them, and the orders after it ran.
    orders = ids["Marketplace orders to inventory"]
    runs, daily = runs_of(api, orders)
    assert {run["status"] for run in runs} == {"ok", "skipped"}
    assert sum(day["runs"] for day in daily) == 128
    assert api.get(f"/api/v2/automations/{orders}").json().get("hold") is None


def _every_seeded_schedule_ran_at_its_times_this_week_and_is_next_in_the_future(api, settings):
    """Each enabled schedule a demo section seeds (D.ROUTINES) has one finished run at each of its own times this week,
    as the scheduler works them out, and its next run is its first time after the build's now."""
    rows = api.get("/api/v2/automations?limit=100").json()["automations"]
    seeded = {title for _bot, _key, title, *_ in D.ROUTINES}
    schedules = [
        row for row in rows if row["enabled"] and row["trigger"]["type"] == "schedule" and row["name"] in seeded
    ]
    assert {row["name"] for row in schedules} == seeded
    week_start = NOW - timedelta(days=7)
    for row in schedules:
        trigger = row["trigger"]
        assert at_time(row["next_run"]) == next_due(trigger["cron"], NOW, trigger["tz"]) > NOW, row["name"]
        due, at = [], next_due(trigger["cron"], week_start, trigger["tz"])
        while at < NOW - SETTLE:
            due.append(at)
            at = next_due(trigger["cron"], at, trigger["tz"])
        assert due, row["name"]
        runs, _ = runs_of(api, row["id"])
        this_week = [run for run in runs if at_time(run["started_at"]) > week_start]
        assert sorted(at_time(run["started_at"]).replace(microsecond=0) for run in this_week) == due, row["name"]
        assert {run["status"] for run in this_week} == {"ok"}, row["name"]


GROWTH_AND_AUTOMATIONS_STORY = (
    _growth_numbers_tell_one_seasons_story,
    _retention_is_computed_from_the_loaded_customers_and_no_typed_actual_differs,
    _each_automation_shows_its_runs_and_drops_and_the_run_guard_held_a_loop,
    _every_seeded_schedule_ran_at_its_times_this_week_and_is_next_in_the_future,
)


def _every_bot_has_a_profile_and_no_one_is_told_of_a_change(api, settings):
    """The demo is made with its bots, so a start finds no bot to give a profile to, and no owner gets the notice that
    explains a change (it would read as just now, at the top of Threads)."""
    assert api.get("/api/v2/tasks", params={"limit": 1}).status_code == 200  # a start has run
    with sqlite3.connect(settings.db_path) as db:
        told = db.execute("SELECT count(*) FROM messages WHERE body LIKE 'Tico gave each of your bots a profile%'")
        assert told.fetchone()[0] == 0
        from backend import profiles
        from backend.store import H
        from backend import bot_settings as BS

        configs = [H._json(config, {}) for (config,) in db.execute(f"SELECT {BS.CONFIG} FROM bot_config bc {BS.JOIN}")]
        assert configs and all(profiles.name_of(config) for config in configs)


def _only_localhost_may_ask(api, settings):
    assert api.get("/api/v2/config", headers={"Host": "192.168.1.20:8765"}).status_code == 421
    assert api.get("/api/v2/config", headers={"Host": "localhost:8765"}).status_code == 200


# The hosts _nothing_leaves_the_machine tries on purpose, in its order: every other attempt is the demo's own.
PROBED = ["example.com", "93.184.216.34", "api.github.com"]


def _nothing_leaves_the_machine(api, settings):
    """Run inside the app's own network block: a connection or name lookup out of the machine is refused and recorded,
    this machine is fine, and so is every page of the demo, a market question included (it falls back to the graph)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    tried = len(demo.ATTEMPTS)
    for target in (("example.com", 80), ("93.184.216.34", 443)):
        with pytest.raises(OSError, match="no outbound"):
            socket.create_connection(target, timeout=1)
    with pytest.raises(OSError):
        socket.getaddrinfo("api.github.com", 443)
    socket.create_connection(server.getsockname(), timeout=1).close()  # this machine is fine
    for path in ("/api/v2/config", "/api/v2/health", "/api/v2/updates", "/api/v2/market/entities"):
        assert api.get(path).status_code == 200
    asked = api.post(
        "/api/v2/market/ask", json={"question": "Who competes with us?"}, headers={"Idempotency-Key": "net-1"}
    )
    assert asked.status_code == 200  # falls back to the graph, no model
    from backend.modules.market import market

    assert market.complete.__module__ == "backend.modules.market.market"  # the demo never replaces the model call
    server.close()
    assert demo.ATTEMPTS[tried:] == PROBED  # only the three we tried


# Last, with the app still open: a market question is asked with the network blocked.
PROFILES_HOSTS_AND_NETWORK = (
    _every_bot_has_a_profile_and_no_one_is_told_of_a_change,
    _only_localhost_may_ask,
    _nothing_leaves_the_machine,
)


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


def _saved_demo_reopens_with_edits_and_the_same_owner_session(settings, task_id):
    """After the app has closed: the saved demo opens again as it was left, the edit made in it included, with the same
    owner session, and is not seeded again."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        before = rows(settings.db_path)
        token = settings.local_owner_token_file.read_bytes()
        from backend.modules.demo import demo_seed

        monkeypatch.setattr(demo_seed, "populate", lambda *args: pytest.fail("saved demo was reseeded"))
        reopened = demo.build(settings.db_path.parent, now=NOW)
        assert reopened.local_owner_token_file.read_bytes() == token
        assert rows(reopened.db_path) == before
        with signed_in(reopened) as api:
            assert api.get("/api/v2/tasks/" + task_id).json()["task"]["title"] == "Keep this demo edit"


def test_the_built_demo_tells_its_whole_story(built, subtests):
    """Every check of the one built demo, in this order: one test, so a parallel run builds the demo once on one worker
    whatever its scheduler. Each check is its own subtest, named for the function that failed. The app opens once, with
    the network blocked as `tico demo` runs it, and nothing it does from its start to its close, or as the saved demo
    reopens, dials out."""
    for check in BEFORE_THE_APP_OPENS:
        with subtests.test(check.__name__):
            check(built)
    with demo.network_blocked() as attempts:
        before = len(attempts)
        with signed_in(built) as api:
            for name in sorted(PAGES.keys() - NO_DEMO_DATA.keys()):
                with subtests.test(msg=name):
                    _page_has_demo_data(api, name)
            stories = (
                RECORDS_STORY
                + SERVICES_STORY
                + STRATEGY_STORY
                + THREADS_AND_RULES_STORY
                + COMPANY_STORY
                + RECRUIT_STORY
                + GROWTH_AND_AUTOMATIONS_STORY
            )
            for check in stories:
                with subtests.test(check.__name__):
                    check(api, built)
            for check in finance.CHECKS:
                with subtests.test(check.__name__):
                    check(api, built, NOW)
            with subtests.test("the app dials and looks up no remote host as it starts and is read"):
                assert attempts[before:] == []
            for check in PROFILES_HOSTS_AND_NETWORK:
                with subtests.test(check.__name__):
                    check(api, built)
            edit = api.post(
                "/api/v2/tasks",
                json={"title": "Keep this demo edit", "body": "Sample work", "owner": "bot:support-owner"},
                headers={"Idempotency-Key": "restart-edit"},
            )
            assert edit.status_code == 200
        with subtests.test("the edit and the app's shutdown dial nothing beyond the deliberate probes"):
            assert attempts[before:] == PROBED
        with subtests.test(_saved_demo_reopens_with_edits_and_the_same_owner_session.__name__):
            _saved_demo_reopens_with_edits_and_the_same_owner_session(built, edit.json()["task"]["id"])
        with subtests.test("reopening the saved demo dials nothing"):
            assert attempts[before:] == PROBED
    with subtests.test("the network block is gone once the demo closes"), pytest.raises(OSError):
        socket.create_connection(("192.0.2.1", 9), timeout=0.2)


def test_a_demo_built_long_after_its_dates_keeps_its_message_bodies():
    """The build reads inbound retention on the demo's clock (demo_seed.fixed): built 200 days after its moment, a
    message from the build's week keeps its body. The module's frozen clock is the demo's own moment, so the whole
    build above cannot tell the two clocks apart."""
    from types import SimpleNamespace

    from backend import inbound
    from backend.modules.demo import demo_seed

    received = (NOW - timedelta(days=3)).timestamp()
    with closing(sqlite3.connect(":memory:")) as c:
        c.execute("CREATE TABLE inbound_messages(body, code, preview, retention_removed, received_at)")
        c.execute("INSERT INTO inbound_messages VALUES('kept', '123456', 'kept', 0, ?)", (received,))
        with time_machine.travel(NOW + timedelta(days=200), tick=False), demo_seed.fixed(demo_seed.Clock(NOW)):
            assert inbound.Inbound.expire(SimpleNamespace(), c) == 0
        assert c.execute("SELECT body, retention_removed FROM inbound_messages").fetchone() == ("kept", 0)


def loaded(people, now):
    """The rows the demo's load step sends when the demo is built at `now`."""

    class Build:
        def __init__(self):
            self.now, self.sent = now, []

        def call(self, method, path, body):
            self.sent.append((method, path, body))

    build = Build()
    growth_demo.load_customers(build, people)
    ((method, path, body),) = build.sent
    assert (method, path) == ("POST", "growth/customers")
    return body["rows"]


@pytest.mark.parametrize(
    "day",
    [
        datetime(2026, 1, 1, 18, 30, tzinfo=timezone.utc),  # the year's first day
        datetime(
            2026, 3, 9, 2, 0, tzinfo=timezone.utc
        ),  # Sunday evening in Pacific, Monday in UTC, after spring-forward
        datetime(2026, 3, 9, 13, 59, tzinfo=timezone.utc),  # Monday, a minute before the 07:00 Pacific run
        datetime(2026, 3, 9, 14, 1, tzinfo=timezone.utc),  # Monday, a minute after it
        datetime(2026, 8, 30, 18, 30, tzinfo=timezone.utc),  # the day July's last customers reach day 30
        NOW,
        datetime(2026, 12, 31, 18, 30, tzinfo=timezone.utc),  # the year's last day
    ],
)
def test_a_month_whose_day_30_has_filled_sends_every_stop_on_any_build_day(day):
    """The demo is built on the real clock, so on any build day the export sends each lost customer's stop day once
    their month's day 30 has filled, and the computed share is the typed one (day 30 filling between the last Monday
    and the build day once left those customers kept, and asked an owner to choose)."""
    start, runs = growth_demo.window(day)
    people = growth_demo.customers(growth_demo.model(start, runs))
    today = day.astimezone(growth_demo.ZONE).date()
    sent = {row["customer key"]: row["churned"] for row in loaded(people, day)}
    months = {}
    for person in people:
        months.setdefault((person["channel"], f"{person['day']:%Y-%m}"), []).append(person)
    filled = 0
    for group in months.values():
        if max(p["day"] for p in group) + timedelta(days=30) > today:
            continue  # not yet: Growth shows when day 30 fills
        kept = sum(1 for p in group if sent[p["key"]] is None)
        assert round(kept * 100 / len(group), 1) == growth_demo.kept_share(group), group[0]["channel"]
        filled += 1
    assert filled
