"""The runner's standing tool context is drawn from the claimed bot's access."""

from collections import Counter

from backend import integrations
from backend.store import H
from backend.tests.helpers.api import assign, claim, post, put, runner, setup_attempt
from backend.tests.helpers.api_tools import key, level, tool
from backend.tests.helpers.bot_tools import configure, report
from backend.tests.helpers.credentials import explicit_only, setup
from backend.tests.helpers.session_clear import finish
from scripts import check_wire_contract as wire


def test_a_claim_lists_only_websites_with_an_account_the_bot_can_use(api):
    setup(api)
    sites = ["search.acme.example", "reports.acme.example"]
    search = post(api, "website-tools", {"name": "Acme Search", "sites": sites})["id"]
    billing = post(api, "website-tools", {"name": "Acme Billing", "sites": ["billing.acme.example"]})["id"]
    login = {"username": "ops@acme.example", "password": "acme-synthetic-password", "totp": "JBSWY3DPEHPK3PXP"}
    account = post(api, f"website-tools/{search}/accounts", login)["id"]
    post(api, f"website-tools/{billing}/accounts", login)
    access = f"website-tools/{search}/accounts/{account}/access/bot:ops"
    put(api, access, {"on": True})
    with api.app.state.store.transaction() as c:
        owner = api.app.state.auth.owner_identity(c)
        integrations.add_learning(c, owner, search, "Select a property before filtering.")
        integrations.add_learning(c, owner, billing, "Choose the billing region.")

    machine, _, ops = setup_attempt(api)
    assert ops["website_tools"] == [{"id": search, "name": "Acme Search", "sites": sites}]
    assert ops["tool_learnings"] == [{"service": search, "text": "Select a property before filtering."}]
    contract = wire.load()["wire"]
    assert not wire.errors(ops, contract["$defs"]["Attempt"], contract)

    _, _, finance = setup_attempt(api, "finance")
    assert "website_tools" not in finance and "tool_learnings" not in finance
    finish(api, machine, ops)
    put(api, access, {"on": False})
    post(api, "chat/ops", {"text": "Review the accounts again."})
    revoked = claim(api, machine)
    assert "website_tools" not in revoked and "tool_learnings" not in revoked


def test_a_claim_carries_active_notes_for_granted_and_declared_services(api):
    setup(api)
    close = tool(api)
    assert close["delivery"] == "proxy"
    key(api, close["id"], "acme-synthetic-close-key")
    explicit_only(api)
    level(api, close["id"], "bot:ops", "read_write")

    post(api, "tools/close/learnings", {"text": "Use the cursor for leads."})
    deleted = post(api, "tools/close/learnings", {"text": "This endpoint has been removed."})
    post(api, f"tools/close/learnings/{deleted['id']}/delete", {})
    post(api, "tools/aside/learnings", {"text": "Filter to one channel."})
    post(api, "tools/slack/learnings", {"text": "Do not share this with bots without Slack."})

    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    assert report(api, machine, "ops", [{"service": "aside", "can": ["read"]}]).status_code == 200
    post(api, "chat/ops", {"text": "Review tool notes."})
    attempt = claim(api, machine)
    assert "website_tools" not in attempt
    assert sorted((row["service"], row["text"]) for row in attempt["tool_learnings"]) == [
        ("aside", "Filter to one channel."),
        ("close-crm", "Use the cursor for leads."),
    ]

    _, _, finance = setup_attempt(api, "finance")
    assert "tool_learnings" not in finance


def test_a_claim_limits_tool_notes_by_service_count_and_length(api):
    services = [f"acme-tool-{i}" for i in range(6)]
    start = H.now()
    with api.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO learnings(id,integration,actor,text,created_at) VALUES(?,?,'human:ana',?,?)",
            [
                (H.new_id(), service, f"{i} " + "é" * 250, H.shift(start, seconds=i * len(services) + j))
                for i in range(6)
                for j, service in enumerate(services)
            ],
        )
    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    assert (
        report(api, machine, "ops", [{"service": service, "can": ["read"]} for service in services]).status_code == 200
    )
    post(api, "chat/ops", {"text": "Review tool notes."})
    notes = claim(api, machine)["tool_learnings"]
    assert len(notes) == 25
    assert max(Counter(note["service"] for note in notes).values()) == 5
    assert all(len(note["text"]) == 200 and not note["text"].startswith("0 ") for note in notes)
    assert [note["service"] for note in notes[:6]] == services[::-1]


def test_a_broken_company_catalog_does_not_stop_claims(api, tmp_path):
    (tmp_path / "acme-tool.md").write_text("Invalid integration page")
    api.app.state.integrations.company = (tmp_path,)
    configure(api)
    machine = runner(api)
    assign(api, machine, "ops")
    assert report(api, machine, "ops", [{"service": "aside", "can": ["read"]}]).status_code == 200
    post(api, "chat/ops", {"text": "Continue my work."})
    assert claim(api, machine)["bot"] == "ops"
