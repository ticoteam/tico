"""Members, roles and Agent Ops acting for a person (docs/permissions.md).

Ana owns the Team and Ben is an admin (the base fixture). Cara is a member: she may register bots and
add teammates through Agent Ops, which acts as her, checked with her full rights.
"""

from backend.store import H, encode
from backend.tests.helpers.agent_ops_confirm_cards import confirm
from backend.tests.helpers.api import claim, get, headers, post, put, runner
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.member_bots import agent_ops, call, close_computer, finish, register, turn


def test_a_member_registers_a_bot_through_agent_ops_and_owns_it(api, agent_ops):
    attempt = turn(api, agent_ops)
    made = register(api, attempt, "jira-manager", description="Files and updates Jira tickets")
    assert made.status_code == 200, made.text
    bot = made.json()
    assert bot["created"] is True and bot["status"] == "planned" and bot["bot_owners"] == ["cara"]
    with api.app.state.store.read() as c:
        jira_id = H.resolve_bot(c, "jira-manager")["id"]
        row = c.execute("SELECT created_by,owner_id,reports_to FROM bot_config WHERE bot=?", (jira_id,)).fetchone()
        assert (row["created_by"], row["owner_id"], row["reports_to"]) == ("human:cara", "cara", "human:cara")
        # Recorded as hers, via Agent Ops.
        event = c.execute(
            "SELECT actor,detail FROM events WHERE action='bot.definition_created' AND target=?", (jira_id,)
        ).fetchone()
        assert event["actor"] == "human:cara" and '"via": "botops"' in event["detail"]
    # Idempotent for its own owner; the same slug held by someone else is a conflict.
    assert register(api, attempt, "jira-manager").json()["created"] is False
    assert register(api, attempt, "ops").status_code == 409
    # She owns it: her page lists the owners and she may change it, including who else owns it.
    listed = next(b for b in get(api, "bots", "cara-test") if b["slug"] == "jira-manager")
    assert [o["id"] for o in listed["bot_owners"]] == ["cara"]
    revision = listed["revision"]
    assert (
        call(
            api,
            "post",
            "bots/jira-manager/definition",
            "cara-test",
            {"display_name": "Jira Manager", "expected_revision": revision},
        ).status_code
        == 200
    )
    added = call(api, "post", "bots/jira-manager/co-owners", attempt["token"], {"add": ["ben"], "on_behalf_of": "turn"})
    assert added.status_code == 200 and added.json().get("needs_confirm") is True
    confirmed = confirm(api, added.json(), "cara-test")
    assert confirmed["action"]["status"] == "done"
    updated = next(b for b in get(api, "bots", "cara-test") if b["slug"] == "jira-manager")
    assert {o["id"] for o in updated["bot_owners"]} == {"cara", "ben"}


def test_a_bot_made_with_only_a_name_gets_a_free_slug_from_it(api, agent_ops):
    attempt = turn(api, agent_ops)
    named = lambda name, **more: call(
        api, "post", "bots/register", attempt["token"], {"display_name": name, "on_behalf_of": "turn", **more}
    )
    first = named("Head of Marketing")
    assert first.status_code == 200, first.text
    assert (first.json()["slug"], first.json()["display_name"]) == ("head-of-marketing", "Head of Marketing")
    assert named("Head of Marketing").json()["slug"] == "head-of-marketing-2"
    # Reserved and taken slugs get a suffix too; accents fold to ASCII and long names stay short.
    assert named("Agent Ops").json()["slug"] == "agent-ops-2"
    assert named("Librarian").json()["slug"] == "librarian-2"
    assert named("Café Ops").json()["slug"] == "cafe-ops"
    assert len(named("Director of Revenue Operations and Customer Success Programs").json()["slug"]) <= 40
    # An explicit slug is kept as given.
    assert named("Anything", slug="jira-manager").json()["slug"] == "jira-manager"
    # The Settings form sends no slug either.
    made = call(
        api,
        "post",
        "bots",
        "ana-test",
        {
            "display_name": "Head of Marketing",
            "model": "hermes-profile",
            "effort": "as-configured",
            "harness": "hermes",
        },
    )
    assert made.status_code == 200 and made.json()["slug"] == "head-of-marketing-3", made.text


def test_a_member_cannot_change_a_bot_that_is_not_hers_even_through_agent_ops(api, agent_ops):
    attempt = turn(api, agent_ops)
    assert (
        call(
            api, "post", "bots/ops/definition", "cara-test", {"display_name": "Mine", "expected_revision": 1}
        ).status_code
        == 403
    )
    assert (
        call(
            api,
            "post",
            "bots/ops/definition",
            attempt["token"],
            {"display_name": "Mine", "expected_revision": 1, "on_behalf_of": "turn"},
        ).status_code
        == 403
    )
    assert (
        call(api, "post", "bots/ops/co-owners", attempt["token"], {"add": ["cara"], "on_behalf_of": "turn"}).status_code
        == 403
    )
    body = {"see": {"everyone": True}, "read": {"everyone": True}, "write": {"everyone": True}, "revision": 1}
    assert call(api, "put", "bots/ops/access", "cara-test", body).status_code == 403
    assert call(api, "put", "bots/ops/access", attempt["token"], {**body, "on_behalf_of": "turn"}).status_code == 403
    # Her own bot's access is hers to set, through Agent Ops too, and undoable from the history.
    register(api, attempt, "jira-manager")
    current = get(api, "bots/jira-manager/access", "cara-test")
    private = {"see": {"everyone": True}, "read": {"people": ["cara"]}, "write": {"everyone": True}}
    card = call(
        api,
        "put",
        "bots/jira-manager/access",
        attempt["token"],
        {**private, "revision": current["revision"], "on_behalf_of": "turn"},
    )
    assert card.status_code == 200 and card.json().get("needs_confirm") is True
    assert confirm(api, card.json(), "cara-test")["action"]["status"] == "done"
    with api.app.state.store.read() as c:
        jira_id = H.resolve_bot(c, "jira-manager")["id"]
        assert (
            c.execute("SELECT via FROM settings_changes WHERE bot=? AND field='access'", (jira_id,)).fetchone()[0]
            == "botops"
        )


def test_a_member_may_not_add_someone_outside_the_company_domain(api, agent_ops):
    attempt = turn(api, agent_ops)
    refused = call(
        api, "post", "access/humans", attempt["token"], {"email": "eve@other.example", "on_behalf_of": "turn"}
    )
    assert refused.status_code == 403 and "outside" in refused.json()["error"]["detail"]
    assert call(api, "post", "access/humans", "cara-test", {"email": "eve@other.example"}).status_code == 403
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM assistant_actions").fetchone()[0] == 0
    # Directly, in the company domain, she may; an admin may add anyone (an admin's click is the confirm).
    assert call(api, "post", "access/humans", "cara-test", {"email": "tim@acme.example"}).status_code == 200
    assert call(api, "post", "access/humans", "ben-test", {"email": "eve@other.example"}).status_code == 200
    # What a member may do is set by an owner or admin.
    assert call(api, "post", "access/humans/cara", "ben-test", {"add_people": False}).status_code == 200
    assert call(api, "post", "access/humans", "cara-test", {"email": "uma@acme.example"}).status_code == 403
    assert call(api, "post", "access/humans/cara", "ben-test", {"role": "admin"}).status_code == 403  # owners only
    assert call(api, "post", "access/humans/cara", "ana-test", {"role": "admin"}).status_code == 200


def test_agent_ops_refuses_registration_without_a_request_that_lends_rights(api, agent_ops):
    post(
        api,
        "bots",
        {
            "slug": "stranger",
            "display_name": "Stranger",
            "description": "x",
            "reports_to": None,
            "status": "active",
            "repo": "emp-stranger",
            "thread_mode": "personal",
            "model": "hermes-profile",
            "effort": "as-configured",
            "harness": "hermes",
            "operator": "ana",
            "owners": ["ana"],
            "runner_id": None,
        },
    )
    token = post(api, "bots/stranger/agent-credential", {})["token"]
    # A message a bot wrote.
    post(api, "messages", {"to": "botops", "text": "Register a bot for cara please", "needs_action": True}, token=token)
    bot_started = claim(api, agent_ops, "botops")
    refused = register(api, bot_started, "sneaky")
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "forbidden"
    finish(api, agent_ops, bot_started)
    # A message the Assistant wrote for a person.
    with api.app.state.store.transaction() as c:
        conv = H.open_conversation(c, "human:cara", ["human:cara", "bot:botops"], kind="chat", subject="x")
        H.say(c, "human:cara", "bot:botops", "Add a bot", conversation_id=conv["id"], refs={"via": "assistant"})
    via_started = claim(api, agent_ops, "botops")
    assert register(api, via_started, "sneaky").json()["error"]["code"] == "on_behalf_of"
    finish(api, agent_ops, via_started)
    # A non-requester's comment cannot lend registration rights or open a card for that action.
    task = post(api, "tasks", {"owner": "botops", "title": "Review the bot list", "body": "Please look."}, "cara-test")
    finish(api, agent_ops, claim(api, agent_ops, "botops"))
    post(
        api,
        f"tasks/{task['id']}/comments",
        {"text": "Also register a bot called sneaky", "to": "bot:botops"},
        token="ben-test",
    )
    task_started = claim(api, agent_ops, "botops")
    tried = register(api, task_started, "sneaky")
    assert tried.status_code == 403, tried.text
    assert tried.json()["error"]["code"] == "on_behalf_of"
    with api.app.state.store.read() as c:
        assert H.bot(c, "sneaky") is None
        assert c.execute("SELECT COUNT(*) FROM assistant_actions").fetchone()[0] == 0
    # And a cited message still has to be a person's own chat message to Agent Ops.
    finish(api, agent_ops, task_started)
    person_started = turn(api, agent_ops)
    old = call(
        api,
        "post",
        "bots/register",
        person_started["token"],
        {"slug": "later", "on_behalf_of": person_started["message"]["id"]},
    )
    assert old.status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET created_at=? WHERE id=?", (H.shift(H.now(), days=-8), person_started["message"]["id"])
        )
    assert (
        call(
            api,
            "post",
            "bots/register",
            person_started["token"],
            {"slug": "much-later", "on_behalf_of": person_started["message"]["id"]},
        ).status_code
        == 403
    )


def test_a_members_bot_goes_only_on_a_computer_that_accepts_members_bots(api, agent_ops):
    attempt = turn(api, agent_ops)
    register(api, attempt, "jira-manager")
    closed = close_computer(api, runner(api))  # an admin closes it to members' bots
    body = {"runner_id": closed["runner_id"], "expected_generation": 0}
    refused = call(api, "post", "bots/jira-manager/assignment", "cara-test", body)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "computer_closed"
    assert "admin" in refused.json()["error"]["detail"]
    assert call(api, "post", "bots/jira-manager/assignment", attempt["token"], body).status_code == 409
    # Adding the bot with that computer chosen registers it, planned, and says why it is not placed.
    created = call(
        api,
        "post",
        "bots",
        "cara-test",
        {
            "slug": "second",
            "display_name": "Second",
            "description": "x",
            "status": "active",
            "model": "hermes-profile",
            "effort": "as-configured",
            "harness": "hermes",
            "runner_id": None,
        },
    )
    assert created.status_code == 200, created.text
    # An admin opens the computer; then it is hers to use. Only owners and admins say so.
    assert (
        call(api, "post", f"computers/{closed['runner_id']}/member-bots", "cara-test", {"accepts": True}).status_code
        == 403
    )
    assert (
        call(api, "post", f"computers/{closed['runner_id']}/member-bots", "ben-test", {"accepts": True}).status_code
        == 200
    )
    assert call(api, "post", "bots/jira-manager/assignment", "cara-test", body).status_code == 200
    # A new computer takes members' bots, including one a member enrols, until an admin closes it.
    code = post(api, "enrollments", {"operator": "cara"}, token="cara-test")["code"]
    enroll = api.post(
        "/api/v2/runners/enroll",
        json={"code": code, "label": "Cara Mac", "platform": "test"},
        headers={"Idempotency-Key": "k-cara-mac"},
    )
    assert enroll.status_code == 200
    with api.app.state.store.read() as c:
        assert c.execute("SELECT accepts_member_bots FROM runners WHERE label='Cara Mac'").fetchone()[0] == 1
    # An admin may place it there through Agent Ops too, on their own tap: a card in their chat, nothing moved before it.
    other = close_computer(api, runner(api, label="Closed Mac"))
    finish(api, agent_ops, attempt)
    ben_turn = turn(api, agent_ops, person="ben-test", text="Move jira-manager to the closed Mac")
    proposed = call(
        api,
        "post",
        "bots/jira-manager/assignment",
        ben_turn["token"],
        {"runner_id": other["runner_id"], "expected_generation": 1, "on_behalf_of": "turn"},
    )
    assert proposed.status_code == 200 and proposed.json()["needs_confirm"]

    def placed():
        with api.app.state.store.read() as c:
            jira_id = H.resolve_bot(c, "jira-manager")["id"]
            return c.execute("SELECT runner_id FROM assignments WHERE bot=?", (jira_id,)).fetchone()[0]

    assert placed() != other["runner_id"]
    post(api, f"assistant/actions/{proposed.json()['action']['id']}/confirm", {}, token="ben-test")
    assert placed() == other["runner_id"]
    # Opening and closing it forgets that choice. Naming the computer again renews it, on their own tap here too.
    post(api, f"computers/{other['runner_id']}/member-bots", {"accepts": True}, token="ben-test")
    close_computer(api, other)
    asked = act(api, ben_turn, "POST", "bots/jira-manager/place", {"computer": "Closed Mac"}).json()

    def chosen():
        with api.app.state.store.read() as c:
            return [r[0] for r in c.execute("SELECT value FROM registry_metadata WHERE key GLOB 'closed-computer*'")]

    assert asked["needs_confirm"] and chosen() == []
    post(api, f"assistant/actions/{asked['action']['id']}/confirm", {}, token="ben-test")
    assert chosen() == [other["runner_id"]]


def test_a_member_has_at_most_the_companys_limit_of_active_bots(api, agent_ops):
    attempt = turn(api, agent_ops)
    assert call(api, "put", "access/limits", "cara-test", {"member_bot_limit": 2}).status_code == 403
    assert call(api, "put", "access/limits", "ben-test", {"member_bot_limit": 2}).status_code == 200
    assert register(api, attempt, "one").status_code == 200
    assert register(api, attempt, "two").status_code == 200
    third = register(api, attempt, "three")
    assert third.status_code == 409 and third.json()["error"]["code"] == "bot_limit"
    # Archiving one makes room; admins and the owner have no limit.
    revision = get(api, "bots", "cara-test")
    row = next(b for b in revision if b["slug"] == "two")
    assert call(api, "post", "bots/two/archive", "cara-test", {"expected_revision": row["revision"]}).status_code == 200
    assert register(api, attempt, "three").status_code == 200
    for n in range(4):
        assert call(api, "post", "bots/register", "ben-test", {"slug": f"admin-{n}"}).status_code == 200
    # A member switched off from creating bots may not.
    assert call(api, "post", "access/humans/cara", "ben-test", {"create_bots": False}).status_code == 200
    assert register(api, attempt, "four").status_code == 403


def test_the_bot_limit_defaults_to_25_and_an_untouched_5_is_raised_once(api):
    from backend import access as Access

    assert get(api, "access", "ben-test")["member_bot_limit"] == 25
    store = api.app.state.store

    def upgrade(stored, events=()):
        with store.transaction() as c:
            c.execute("DELETE FROM registry_metadata WHERE key=?", (Access.BOT_LIMIT_RAISED,))
            c.execute("DELETE FROM events WHERE action='access.limits_updated'")
            record = {k: v for k, v in Access.load_access(c, store.settings).items() if k != "member_bot_limit"}
            Access._store(c, Access.ACCESS, {**record, **({} if stored is None else {"member_bot_limit": stored})})
            for before, after in events:
                H.event(c, "human:ana", "access.limits_updated", "", {"before": before, "after": after})
            Access.raise_bot_limit(c, H.now())
            Access.raise_bot_limit(c, H.now())  # once per database
            return Access.load_access(c, store.settings)["member_bot_limit"]

    assert upgrade(None) == 25
    assert upgrade(5) == 25  # the old default, or saved along with the allow list
    assert upgrade(5, [(5, 5)]) == 25
    assert upgrade(7) == 7  # someone's own number stays
    assert upgrade(5, [(7, 5)]) == 5  # someone lowered it to 5 on purpose
    with store.transaction() as c:
        Access._store(c, Access.ACCESS, {**Access._load_json(c, Access.ACCESS), "member_bot_limit": 5})
        assert Access.raise_bot_limit(c, H.now()) is None  # already done: a later 5 is a choice


def test_sign_in_is_switched_per_person_and_never_for_the_owner(api):
    assert api.get("/api/me", headers=headers("cara-test")).status_code == 200
    # A member cannot, nobody switches off their own or the owner's, and only an owner switches an admin's.
    assert call(api, "post", "access/humans/ben", "cara-test", {"sign_in": False}).status_code == 403
    assert call(api, "post", "access/humans/ben", "ben-test", {"sign_in": False}).status_code == 403
    assert call(api, "post", "access/humans/ana", "ben-test", {"sign_in": False}).status_code == 409
    assert call(api, "post", "access/humans/cara", "ben-test", {"sign_in": False}).status_code == 200
    cara = next(p for p in get(api, "access", "ben-test")["people"] if p["id"] == "cara")
    assert (cara["sign_in"], cara["can_sign_in"], cara["left"]) == (False, False, False)
    # Off: still on the roster, refused at every door, and cannot be made owner.
    assert api.get("/api/me", headers=headers("cara-test")).status_code == 403
    moved = call(api, "post", "access/owner", "ana-test", {"person": "cara", "expected_revision": 1, "confirm": True})
    assert moved.status_code == 409 and moved.json()["error"]["code"] == "sign_in"
    assert call(api, "post", "access/humans/cara", "ben-test", {"sign_in": True}).status_code == 200
    assert api.get("/api/me", headers=headers("cara-test")).status_code == 200


def test_domain_sign_in_is_the_company_domain_on_the_allow_list(api):
    view = get(api, "access", "ana-test")
    assert (view["home_domain"], view["domain_sign_in"], view["directory"]) == ("acme.example", False, "")
    auth = api.app.state.auth
    assert not auth.admits("dan@acme.example")
    body = {"allowed": view["allowed"], "allowed_domains": ["acme.example"], "expected_revision": view["revision"]}
    assert call(api, "put", "access/allow", "ben-test", body).status_code == 403  # the owner's alone
    assert call(api, "put", "access/allow", "ana-test", body).status_code == 200
    view = get(api, "access", "ana-test")
    assert view["domain_sign_in"] is True and view["allowed_domains"] == ["acme.example"]
    assert auth.admits("dan@acme.example") and not auth.admits("dan@other.example")


GMAIL_SEND = {"service": "gmail", "identity": "cara@acme.example", "can": ["read", "draft", "send"]}


def test_agent_ops_changes_a_bots_tools_as_the_requester_who_owns_it_and_never_for_a_bot_that_is_not_hers(
    api, agent_ops
):
    attempt = turn(api, agent_ops, text="Let my inbox bot send mail")
    register(api, attempt, "cara-mail", template="support-owner")
    # With the header the requester's rights decide; without it (an older client) the turn's person still does.
    delegated = {**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"}
    with_header = api.post("/api/v2/bots/cara-mail/tools", json=GMAIL_SEND, headers=delegated)
    assert with_header.status_code == 200, with_header.text
    with api.app.state.store.read() as c:
        mail_id = H.resolve_bot(c, "cara-mail")["id"]
        assert (
            c.execute("SELECT requested_by FROM bot_tool_requests WHERE bot=?", (mail_id,)).fetchone()[0]
            == "human:cara"
        )
    api_no_header = api.post(
        "/api/v2/bots/cara-mail/tools",
        json={**GMAIL_SEND, "identity": "cara@other.example"},
        headers=headers(attempt["token"]),
    )
    assert api_no_header.status_code == 200, api_no_header.text
    # A bot that is not hers stays closed, with or without the header: owner-only protection is unchanged.
    assert api.post("/api/v2/bots/ops/tools", json=GMAIL_SEND, headers=delegated).status_code == 403
    assert api.post("/api/v2/bots/ops/tools", json=GMAIL_SEND, headers=headers(attempt["token"])).status_code == 403
    # No person's turn, no authority: a plain call from Agent Ops with nobody asking is still refused.
    finish(api, agent_ops, attempt)
    idle = api.post(
        "/api/v2/bots/cara-mail/tools",
        json={**GMAIL_SEND, "identity": "x@acme.example"},
        headers=headers(agent_ops["token"]),
    )
    assert idle.status_code in (401, 403)
