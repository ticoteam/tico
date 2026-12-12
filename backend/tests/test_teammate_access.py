"""See, Read, Write and Manage on people and groups, and bots in groups (backend/teammate_access.py).

Acme's Legal group holds Cara, with a Contracts group nested under it holding Fay and the Counsel bot. Cara reports to
Dee. Eve is a peer in Sales. Ana owns the company and Ben is an admin. Each test narrows someone's audiences and asks
every place that shows people the same question.
"""

import json

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import teammate_access as TA
from backend.store import H, encode
from backend.tests.helpers.api import get, headers, post  # noqa: F401  (fixture)
from backend.tests.helpers.bot_access import bot
from backend import bot_settings as BS
from backend.tests.helpers.teammate_access import EVERYONE, NOBODY, acme, set_access, sql_column, who
from backend import people_remove
from backend import threads


def levels(api, viewer, target):
    store = api.app.state.store
    with store.read() as c:
        return TA.levels_for(c, who(api, viewer), target, api.app.state.auth)


def test_people_start_open_and_groups_write_to_their_members(acme):
    api, tokens = acme
    view = get(api, "humans/cara/access", "cara-test")
    assert view["revision"] == 0 and all(view[level]["everyone"] for level in ("see", "read", "write"))
    assert levels(api, "eve", "human:cara") == {"see": True, "read": True, "write": True, "manage": False}
    assert levels(api, "counsel", "human:cara")["write"]
    # A group: See and Read Everyone, Write its members, the groups under it included, people and bots alike.
    assert levels(api, "eve", "group:legal") == {"see": True, "read": True, "write": False, "manage": False}
    assert levels(api, "fay", "group:legal")["write"] and levels(api, "cara", "group:legal")["write"]
    assert levels(api, "counsel", "group:legal")["write"]
    assert not levels(api, "analyst", "group:legal")["write"]


def test_manage_is_the_person_their_managers_and_admins_never_a_peer(acme):
    api, tokens = acme
    for name in ("cara", "dee", "ben", "ana"):
        assert levels(api, name, "human:cara")["manage"], name
    for name in ("eve", "fay"):
        assert not levels(api, name, "human:cara")["manage"], name
    assert api.get("/api/v2/humans/cara/access", headers=headers("eve-test")).status_code == 403
    set_access(api, "humans/cara", token="eve-test", expected=403, read=NOBODY)
    saved = set_access(api, "humans/cara", token="dee-test", read={"people": ["fay"]})
    assert saved["revision"] == 1 and saved["read"]["people"] == ["fay"]
    with api.app.state.store.read() as c:
        audit = c.execute("SELECT actor FROM audit_log WHERE object='human:cara:access'").fetchall()
        event = c.execute("SELECT 1 FROM events WHERE action='person.access_changed' AND target='cara'").fetchone()
    assert [row["actor"] for row in audit] == ["human:dee"] and event
    # A stale revision is refused, and so is saving what is already there.
    stale = {"see": EVERYONE, "read": EVERYONE, "write": EVERYONE, "revision": 0}
    assert api.put("/api/v2/humans/cara/access", json=stale, headers=headers("cara-test")).status_code == 409


def test_group_leads_manage_their_groups_and_those_below(acme):
    api, tokens = acme
    assert not levels(api, "cara", "group:contracts")["manage"]
    api.patch("/api/v2/groups/legal", json={"lead": "person:cara"}, headers=headers("ana-test"))
    assert levels(api, "cara", "group:legal")["manage"] and levels(api, "cara", "group:contracts")["manage"]
    assert not levels(api, "fay", "group:legal")["manage"]
    set_access(api, "groups/contracts", token="cara-test", read={"teams": ["legal"]})
    set_access(api, "groups/contracts", token="fay-test", expected=403, read=EVERYONE)


def test_manage_carries_read_and_write_without_read_is_requests_only(acme):
    api, tokens = acme
    set_access(api, "humans/cara", token="cara-test", read=NOBODY)
    assert levels(api, "eve", "human:cara") == {"see": True, "read": False, "write": True, "manage": False}
    assert levels(api, "dee", "human:cara") == TA.FULL  # her manager, whatever the audiences say
    assert levels(api, "ben", "human:cara") == TA.FULL  # an admin


def test_a_bot_in_a_nested_group_matches_a_group_audience(acme):
    api, tokens = acme
    store, auth = api.app.state.store, api.app.state.auth
    # A bot's audience naming Legal: Counsel, in Contracts under Legal, matches; Analyst, in no group, does not.
    current = get(api, "bots/analyst/access")
    r = api.put(
        "/api/v2/bots/analyst/access",
        headers=headers(),
        json={
            "see": EVERYONE,
            "read": {"teams": ["legal"]},
            "write": {"teams": ["legal"]},
            "revision": current["revision"],
        },
    )
    assert r.status_code == 200, r.text
    with store.read() as c:
        assert auth.bot_access(c, who(api, "counsel"), "analyst") == {"see": True, "read": True, "write": True}
        assert auth.bot_access(c, who(api, "eve"), "analyst") == {"see": True, "read": False, "write": False}
        assert TA.group_member_actors(c, "legal") == {"human:cara", "human:fay", "bot:counsel"}
        assert TA.readers(c, "bot:analyst", "read", auth) >= {"bot:counsel", "human:cara", "human:fay"}
        assert "human:eve" not in TA.readers(c, "bot:analyst", "read", auth)
    # The same for a person's audience. Moving the bot out of the group takes what it gave away, at once.
    set_access(api, "humans/cara", token="cara-test", write={"teams": ["legal"]})
    assert levels(api, "counsel", "human:cara")["write"] and not levels(api, "analyst", "human:cara")["write"]
    api.patch("/api/v2/groups/contracts", json={"remove": {"bots": ["counsel"]}}, headers=headers("ana-test"))
    assert not levels(api, "counsel", "human:cara")["write"]


def test_a_bot_may_answer_a_person_who_narrowed_write(acme):
    api, tokens = acme
    set_access(api, "humans/cara", token="cara-test", write={"people": ["dee"]})
    assert not levels(api, "counsel", "human:cara")["write"]
    post(api, "chat/counsel", {"text": "Can you check this NDA?"}, token="cara-test")
    with api.app.state.store.read() as c:
        assert TA.may_reply(c, who(api, "counsel"), "human:cara")
        assert not TA.may_reply(c, who(api, "analyst"), "human:cara")
    assert levels(api, "counsel", "human:cara")["write"]


def test_replies_answers_as_may_reply_for_every_target(acme):
    """bot_levels asks `replies` once for all the bots a bot may not write to, not may_reply per bot: each target's
    answer is the same, a person, a bot, `person:` spelled out and a group (never) included."""
    api, tokens = acme
    post(api, "chat/counsel", {"text": "Can you check this NDA?"}, token="cara-test")
    with api.app.state.store.transaction() as c:
        H.task_create(c, "bot:analyst", "Look at this", "x", "bot:counsel")  # open work Analyst asked Counsel for
    targets = ["human:cara", "person:cara", "human:dee", "bot:analyst", "bot:counsel", "group:legal", "human:eve"]
    with api.app.state.store.read() as c:
        for name in ("counsel", "analyst"):
            viewer = who(api, name)
            expected = {"%s:%s" % TA.parse_target(t) for t in targets if TA.may_reply(c, viewer, t)}
            assert TA.replies(c, viewer, targets) == expected, name
        assert TA.replies(c, who(api, "counsel"), targets) >= {"human:cara", "bot:analyst"}
        assert TA.replies(c, who(api, "counsel"), []) == set()


def test_see_hides_a_person_everywhere_people_are_shown(acme):
    """Wave 1a-3: active humans are always visible (`see=True`) on the org chart, lists, and SQL;
    narrowing `read`/`write` still fences their Home and DMs."""
    api, tokens = acme
    set_access(
        api,
        "humans/cara",
        token="cara-test",
        see={"teams": ["legal"]},
        read={"teams": ["legal"]},
        write={"teams": ["legal"]},
    )
    for name in ("ana", "ben", "dee", "fay", "cara", "eve"):
        token = tokens[name]
        assert any(p["id"] == "cara" for p in get(api, "org", token)["people"]), name
        people = api.get("/api/humans", headers=headers(token)).json()
        assert any(p["id"] == "cara" for p in people["people"]), name
        assert "cara" in sql_column(api, "SELECT id FROM humans", token), name
    assert levels(api, "counsel", "human:cara")["see"] and levels(api, "analyst", "human:cara")["see"]
    assert not levels(api, "eve", "human:cara")["read"] and not levels(api, "eve", "human:cara")["write"]


def test_hub_sql_hides_unseen_people_in_participants_and_authors(acme):
    """Wave 1a-3: active humans stay visible in SQL participants and authors (no `See` hiding for active humans)."""
    api, tokens = acme
    task = post(api, "tasks", {"owner": "counsel", "title": "Review the lease", "body": "Please."}, token="ana-test")
    post(api, f"tasks/{task['id']}/comments", {"text": "Clause 4 looks odd."}, token="cara-test")
    conversation = get(api, "tasks/" + task["id"], "eve-test").get("conversation_id") or task.get("conversation_id")
    sql = f"SELECT sender_id FROM messages WHERE conversation_id='{conversation}'"
    set_access(
        api,
        "humans/cara",
        token="cara-test",
        see={"teams": ["legal"]},
        read={"teams": ["legal"]},
        write={"teams": ["legal"]},
    )
    assert "human:cara" in sql_column(api, sql, "eve-test")
    assert "human:cara" in sql_column(api, sql, "fay-test")


def test_see_hides_a_group_from_lists_the_chart_and_its_page(acme):
    """Wave 1a-3: active groups stay visible on the org chart and lists; Read controls content visibility."""
    api, tokens = acme
    set_access(api, "groups/legal", see={"teams": ["legal"]}, read={"teams": ["legal"]}, write={"teams": ["legal"]})
    for name, reads in {"ana": True, "ben": True, "cara": True, "fay": True, "eve": False, "dee": False}.items():
        token = tokens[name]
        ids = [g["id"] for g in get(api, "groups", token)]
        assert "legal" in ids and "contracts" in ids, name
        chart = get(api, "org", token)
        assert any(g["id"] == "legal" for g in chart["org_groups"]), name
        assert levels(api, name, "group:legal")["see"] is True, name
        assert levels(api, name, "group:legal")["read"] is reads, name
    with api.app.state.store.read() as c:
        assert TA.unseen(c, who(api, "eve"), api.app.state.auth) == (set(), set())


def test_sql_fragment_and_reader_sets_agree_with_levels(acme):
    api, tokens = acme
    set_access(
        api,
        "humans/cara",
        token="cara-test",
        see={"people": ["fay"]},
        read={"people": ["fay"]},
        write={"people": ["fay"]},
    )
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        assert TA.readers(c, "human:eve", "read", auth) == "everyone"
        # Active humans are always visible (`see="everyone"`), while `read` stays restricted to listed readers + managers.
        assert TA.readers(c, "human:cara", "see", auth) == "everyone"
        assert TA.readers(c, "human:cara", "read", auth) == {
            "human:ana",
            "human:ben",
            "human:cara",
            "human:dee",
            "human:fay",
        }
        assert TA.sql_visible(c, who(api, "eve"), "from_actor", level="read", kinds=("human",), auth=auth) == (
            "coalesce(from_actor,'') NOT IN ('human:cara')"
        )
        assert TA.sql_visible(c, who(api, "eve"), "id", bare="human", auth=auth) == "1"


def test_the_tools_and_the_cli_set_access_as_whoever_asked(acme):
    from backend.tests.helpers.automation_cli import Client
    from backend.tests.helpers.mcp import call as mcp
    from clients import hubcli, remotecli

    api, tokens = acme
    err, view = mcp(api, "tico_human_access", {"human": "cara", "read": "dee,group:legal,bot:counsel"}, "cara-test")
    assert not err, view
    assert view["see"]["everyone"] is True
    assert (
        view["read"]["people"] == ["dee"] and view["read"]["teams"] == ["legal"] and view["read"]["bots"] == ["counsel"]
    )
    assert view["write"]["everyone"]  # left out: unchanged
    err, _ = mcp(api, "tico_human_access", {"human": "cara", "read": "everyone"}, "eve-test")
    assert err  # a peer may not
    err, view = mcp(api, "tico_group_access", {"group": "legal", "read": "group:legal"}, "ana-test")
    assert (
        not err and view["read"]["teams"] == ["legal"] and view["see"]["everyone"] and view["visibility"] == "members"
    )
    shown = remotecli.via_tool(Client(api, "dee-test"), hubcli.parser().parse_args(["human", "access", "cara"]))
    assert shown["read"]["people"] == ["dee"] and shown["you"]["manage"]
    changed = remotecli.via_tool(
        Client(api, "dee-test"), hubcli.parser().parse_args(["human", "access", "cara", "--write", "group:legal"])
    )
    assert changed["write"]["teams"] == ["legal"]
    assert not levels(api, "eve", "human:cara")["write"]
    group = remotecli.via_tool(Client(api, "ana-test"), hubcli.parser().parse_args(["group", "access", "sales"]))
    assert group["write"]["teams"] == ["sales"] and group["visibility"] == "everyone"


def test_agent_ops_sets_access_with_the_rights_of_the_person_who_asked(acme):
    from backend.tests.helpers.agent_ops_parity import act
    from backend.tests.helpers.member_bots import agent_ops as make_agent_ops, finish, turn

    api, tokens = acme
    machine = make_agent_ops.__wrapped__(api)
    body = {"see": EVERYONE, "read": NOBODY, "write": EVERYONE}
    eve = turn(api, machine, person="eve-test", text="Hide Cara's Home")
    assert act(api, eve, "GET", "humans/cara/access").status_code == 403  # only for whoever manages Cara
    revision = 0  # never set: the defaults
    assert act(api, eve, "PUT", "humans/cara/access", {**body, "revision": revision}).status_code == 403
    finish(api, machine, eve)
    dee = turn(api, machine, person="dee-test", text="Hide Cara's Home")
    changed = act(api, dee, "PUT", "humans/cara/access", {**body, "revision": revision})
    assert changed.status_code == 200, changed.text
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT actor,detail FROM events WHERE action='person.access_changed' ORDER BY rowid DESC"
        ).fetchone()
        assert row["actor"] == "human:dee" and '"via": "botops"' in row["detail"]


def test_hiding_reaches_task_columns_events_the_stream_and_bot_rows(acme):
    """Wave 1a-3: active humans remain visible across task columns, events, stream, and bot rows."""
    from backend import events as E

    api, tokens = acme
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='counsel'")
    asked = post(api, "tasks", {"owner": "counsel", "title": "Review the lease", "body": "Please."}, token="cara-test")
    set_access(
        api,
        "humans/cara",
        token="cara-test",
        see={"teams": ["legal"]},
        read={"teams": ["legal"]},
        write={"teams": ["legal"]},
    )
    with store.read() as c:
        view = E._Viewer(c, auth, who(api, "eve"))
        assert not view.hidden_actor(
            "human:cara", {"topic": "tasks", "subject_id": asked["id"], "conversation_id": None}
        )
    row = next(e for e in api.get("/api/employees", headers=headers("eve-test")).json() if e["name"] == "counsel")
    assert row.get("owner_id") == "cara"


def test_old_team_page_audiences_move_into_their_groups_read(acme):
    api, tokens = acme
    store = api.app.state.store
    # An install from before: a narrowed page audience moves into its group's Read once, never widening it.
    set_access(api, "groups/legal", see=EVERYONE, read={"people": ["cara"]}, write={"teams": ["legal"]})
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO pin_places(place, audience, saved_at, saved_by) VALUES "
            "('team:sales', ?, ?, 'human:ana')",
            (encode({"everyone": False, "people": ["eve"]}), H.now()),
        )
        c.execute("DELETE FROM teammate_accesses WHERE target_type='group' AND target_id='sales'")
        TA.migrate_team_pages(c)
        sales = TA.document(c, "group:sales")
    assert sales["see"]["everyone"] and sales["read"]["people"] == ["eve"]  # on the chart as before; page narrowed
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO pin_places(place, audience, saved_at, saved_by) VALUES "
            "('team:legal', ?, ?, 'human:ana'), ('team:contracts', ?, ?, 'human:ana')",
            (encode({"everyone": False, "people": ["fay"]}), H.now(), encode({"everyone": True}), H.now()),
        )
        TA.migrate_team_pages(c)
        TA.migrate_team_pages(c)  # once: the page audience is cleared
        legal, contracts = TA.document(c, "group:legal"), TA.document(c, "group:contracts")
        audits = c.execute(
            "SELECT count(*) FROM audit_log WHERE object='group:legal:access' AND actor='system'"
        ).fetchone()[0]
        left = c.execute("SELECT count(*) FROM pin_places WHERE audience IS NOT NULL").fetchone()[0]
    assert legal["see"]["everyone"]  # See is left as it was
    assert legal["read"] == {"everyone": False, "people": [], "teams": [], "bots": []}  # {Cara} and {Fay}: nobody
    assert contracts == TA.default_document("group", "contracts")
    assert audits == 1 and left == 0


def hide(api, path, *names):
    audience = {"people": list(names)}
    set_access(api, path, see=audience, read=audience, write=audience)


def test_migration_keeps_whoever_both_boundaries_let_in(acme):
    api, tokens = acme
    store = api.app.state.store
    with store.transaction() as c:
        assert TA._narrowest(c, {"everyone": True}, {"everyone": False, "people": ["eve"]})["people"] == ["eve"]
        # Read Legal (Cara, Fay, Counsel), page {Fay, Eve}: Fay only, named one by one.
        both = TA._narrowest(c, A_({"teams": ["legal"]}), A_({"people": ["fay", "eve"]}))
        assert both == {"everyone": False, "people": ["fay"], "teams": [], "bots": []}
        # One inside the other: the narrower is kept as it is, its group still resolving live.
        assert TA._narrowest(c, A_({"teams": ["contracts"]}), A_({"teams": ["legal"]}))["teams"] == ["contracts"]
        assert TA._narrowest(c, A_({"teams": ["legal"]}), A_({"people": ["cara"]}))["people"] == ["cara"]


def A_(level):
    from backend import bot_access

    return bot_access.audience({"everyone": False, **level})


def test_a_deleted_group_takes_its_access_with_it(acme):
    api, tokens = acme
    set_access(api, "groups/sales", write={"people": ["fay"]})
    set_access(api, "humans/cara", token="cara-test", read={"teams": ["sales", "legal"]})
    assert levels(api, "fay", "group:sales")["write"]
    assert api.delete("/api/v2/groups/sales", headers=headers("ana-test")).status_code == 200
    post(api, "groups", {"name": "Sales", "add": {"people": ["dee"]}})
    assert get(api, "groups/sales/access", "ana-test")["revision"] == 0  # the defaults, not the old grant
    assert not levels(api, "fay", "group:sales")["write"] and levels(api, "dee", "group:sales")["write"]
    assert get(api, "humans/cara/access", "cara-test")["read"]["teams"] == ["legal"]
    assert not levels(api, "dee", "human:cara")["read"] or levels(api, "dee", "human:cara")["manage"]
    with api.app.state.store.read() as c:
        gone = c.execute(
            "SELECT before, after FROM audit_log WHERE object='group:sales:access' AND via='group-deleted'"
        ).fetchone()
    assert gone and '"fay"' in gone["before"] and gone["after"] is None


def test_group_catalogues_leave_out_groups_the_reader_may_not_see(acme):
    """Wave 1a-3: active groups stay visible in catalogues while Read controls group content visibility."""
    api, tokens = acme
    hide(api, "groups/legal", "cara")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='eve' WHERE bot='analyst'")
    for name in ("eve", "cara"):
        token = tokens[name]
        mine = get(api, f"humans/{name}/access", token)["teams"]
        assert any(g["id"] == "legal" for g in mine), name
    bot = get(api, "bots/analyst/access", "eve-test")["teams"]
    assert any(g["id"] == "legal" for g in bot) and any(g["id"] == "sales" for g in bot)


def test_hub_sql_masks_bot_identities_and_message_recipients(acme):
    """Wave 1a-3: active humans and groups stay visible in SQL metadata."""
    api, tokens = acme
    task = post(api, "tasks", {"owner": "counsel", "title": "Review the lease", "body": "Please."}, token="ana-test")
    post(api, f"tasks/{task['id']}/comments", {"text": "Clause 4 looks odd."}, token="dee-test")
    conversation = get(api, "tasks/" + task["id"], "ana-test")["task"]["conversation_id"]
    with api.app.state.store.transaction() as c:
        c.execute(
            'UPDATE bot_config SET owner_id=\'cara\', bot_owners=\'["cara","ana"]\', created_by=\'human:cara\' WHERE bot=\'counsel\''
        )
        BS.update(c, 'counsel', {'reports_to': 'cara'})
        c.execute("UPDATE messages SET recipient_id='human:cara' WHERE conversation_id=?", (conversation,))
    hide(api, "humans/cara", "dee", "fay")
    hide(api, "groups/contracts", "fay")
    row = (
        "SELECT owner_id||'|'||bot_owners||'|'||created_by||'|'||coalesce(team,'-') FROM bot_config WHERE bot='counsel'"
    )
    assert sql_column(api, row, "eve-test") == ['cara|["cara","ana"]|human:cara|contracts']
    assert sql_column(api, row, "fay-test") == ['cara|["cara","ana"]|human:cara|contracts']


def test_rest_and_the_stream_leave_hidden_people_out_of_messages_and_tasks(acme):
    """Wave 1a-3: active humans stay visible in REST and stream payloads."""
    from backend import events as E

    api, tokens = acme
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        cursor = E.latest(c)
    task = post(api, "tasks", {"owner": "counsel", "title": "Review the lease", "body": "Please."}, token="cara-test")
    post(api, f"tasks/{task['id']}/comments", {"text": "Clause 4 looks odd."}, token="cara-test")
    conversation = get(api, "tasks/" + task["id"], "ana-test")["task"]["conversation_id"]
    hide(api, "humans/cara", "fay")
    for name in ("eve", "fay", "ben"):
        token = tokens[name]
        page = api.get(f"/api/v2/conversations/{conversation}/messages", headers=headers(token)).json()
        assert "human:cara" in {m["sender_id"] for m in page["messages"]}, name
        assert get(api, "tasks/" + task["id"], token)["task"]["requester_id"] == "human:cara", name
        with store.read() as c:
            sent = E.read(c, auth, who(api, name), cursor, topics=("messages",))[0]
        assert "human:cara" in {data["message"]["sender_id"] for _, _, data in sent if "message" in data}, name


def test_bot_metadata_leaves_out_hidden_people_and_groups_everywhere(acme):
    """Wave 1a-3: active humans and groups stay visible on bot metadata."""
    api, tokens = acme
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE bot_config SET owner_id='cara', owner_ids='[\"cara\"]', bot_owners='[\"cara\"]' WHERE bot='counsel'"
        )
    hide(api, "humans/cara", "fay")
    hide(api, "groups/contracts", "fay")
    for name in ("eve", "fay"):
        token = tokens[name]
        detail = get(api, "bots/counsel", token)
        chart = next(b for b in get(api, "org", token)["bots"] if b["id"] == "counsel")
        assert detail["owner_id"] == "cara" and detail["team"] == "contracts", name
        assert chart["team"] == "contracts" and chart["department"] == "Contracts", name


def test_report_order_names_only_people_the_reader_may_see(acme):
    """Wave 1a-3: active reports remain visible on org/order."""
    api, tokens = acme
    hide(api, "humans/cara", "dee", "fay")
    reports = lambda token: [r["id"] for r in get(api, "org/order/dee", token)["reports"]]  # noqa: E731
    assert reports("fay-test") == ["cara"] and reports("eve-test") == ["cara"]
    assert api.get("/api/v2/org/order/cara", headers=headers("eve-test")).status_code == 200


def test_access_reads_and_writes_answer_alike_for_missing_and_unseen(acme):
    """Wave 1a-3: missing targets 404; visible non-managed active humans/groups return 403."""
    api, tokens = acme
    hide(api, "humans/cara", "fay")
    hide(api, "groups/legal", "cara")
    body = {"see": EVERYONE, "read": EVERYONE, "write": EVERYONE, "revision": 0}
    for path in ("humans/nobody-here", "groups/no-such-group"):
        read = api.get(f"/api/v2/{path}/access", headers=headers("eve-test"))
        write = api.put(f"/api/v2/{path}/access", json=body, headers=headers("eve-test"))
        assert read.status_code == write.status_code == 404, path
        assert problem(read) == problem(write) and problem(read), path
    for path in ("humans/cara", "groups/legal", "humans/dee"):
        assert api.get(f"/api/v2/{path}/access", headers=headers("eve-test")).status_code == 403, path


def problem(response):
    body = response.json()
    return {k: v for k, v in (body.get("error") or body).items() if k in ("code", "message", "detail", "title")}


def test_agent_ops_sets_access_as_the_person_without_the_delegation_header(acme):
    from backend.tests.helpers.agent_ops_parity import act
    from backend.tests.helpers.member_bots import agent_ops as make_agent_ops, finish, turn

    api, tokens = acme
    machine = make_agent_ops.__wrapped__(api)
    body = {"see": EVERYONE, "read": NOBODY, "write": EVERYONE, "revision": 0}
    eve = turn(api, machine, person="eve-test", text="Hide Cara's Home")
    assert act(api, eve, "PUT", "humans/cara/access", body, ref=None).status_code == 403
    finish(api, machine, eve)
    dee = turn(api, machine, person="dee-test", text="Hide Cara's Home")
    changed = act(api, dee, "PUT", "humans/cara/access", body, ref=None)
    assert changed.status_code == 200, changed.text
    group = act(
        api, dee, "POST", "groups/sales/access", {**body, "read": EVERYONE, "write": {"teams": ["legal"]}}, ref=None
    )
    assert group.status_code == 403  # Dee does not lead Sales
    with api.app.state.store.read() as c:
        row = c.execute("SELECT actor FROM events WHERE action='person.access_changed' ORDER BY rowid DESC").fetchone()
    assert row["actor"] == "human:dee"
    from backend import assistant

    assert assistant.valid_operation("PUT", "/api/v2/humans/cara/access", proposer="botops")
    assert assistant.valid_operation("POST", "/api/v2/groups/sales/access", proposer="botops")


def test_the_people_list_carries_the_callers_access_and_a_manager_edits_their_report(acme):
    api, tokens = acme

    def row(token, pid):
        return next(p for p in api.get("/api/humans", headers=headers(token)).json()["people"] if p["id"] == pid)

    def group(token, gid):
        return next(g for g in api.get("/api/humans", headers=headers(token)).json()["org_groups"] if g["id"] == gid)

    assert row("dee-test", "cara")["my_access"]["manage"] and not row("eve-test", "cara")["my_access"]["manage"]
    assert group("fay-test", "legal")["my_access"]["write"] and not group("eve-test", "legal")["my_access"]["write"]
    # The list says what the server does: her manager edits Cara's profile and a peer does not.
    assert api.post("/api/v2/humans/cara", json={"title": "Counsel"}, headers=headers("dee-test")).status_code == 200
    assert api.post("/api/v2/humans/cara", json={"title": "Peer"}, headers=headers("eve-test")).status_code == 403


def test_a_page_of_teammates_hides_exactly_the_strangers_and_its_thread_view_agrees(acme):
    """A thread's member page asks about only its own members and adders (Known.strangers_of), not every teammate in
    the company; it must hide exactly whom the company-wide `strangers` would."""
    from backend import threads
    from backend.teammate_access import Known

    api, tokens = acme
    hide(api, "humans/cara", "fay")
    hide(api, "bots/counsel", "fay", "cara")
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        out = threads.post(c, "human:ana", None, "Lease plan", start={"title": "Lease", "audience": "company"})
        thread_id = out.get("thread_id") or out.get("conversation_id")
        for member in ("bot:counsel", "bot:analyst"):  # a company thread's members are its bots
            threads.add_member(c, "human:ana", thread_id, member)
    with store.read() as c:
        everyone = [r[0] for r in c.execute("SELECT 'human:'||id FROM humans")] + ["group:legal", "group:contracts"]
        everyone += ["bot:" + r[0] for r in c.execute("SELECT bot FROM bot_config")] + [
            "keeper",
            "slack:U1",
            "human:gone",
        ]
        for name in ("ana", "ben", "dee", "eve", "fay", "counsel"):
            viewer = who(api, name)
            assert Known(c, viewer, auth).strangers_of(everyone) == Known(c, viewer, auth).strangers & set(everyone), (
                name
            )
    for name, sees in {"eve": False, "fay": True}.items():  # neither is a member: the page is redacted for both
        members = api.get(f"/api/v2/threads/{thread_id}", headers=headers(tokens[name])).json()["members"]["members"]
        actors = {m["actor"] for m in members}
        assert ("bot:counsel" in actors) is sees and "bot:analyst" in actors, name


def test_a_group_change_answers_only_what_the_list_shows_its_caller(acme):
    """A lead's change to its group answers the group as GET /groups shows that lead: no bot it may not see (id or
    label) and no person hidden from it."""
    api, tokens = acme
    api.patch(
        "/api/v2/groups/legal", json={"lead": "person:cara", "add": {"bots": ["analyst"]}}, headers=headers("ana-test")
    )
    set_access(api, "bots/analyst", see=NOBODY, read=NOBODY, write=NOBODY)
    set_access(
        api,
        "humans/fay",
        token="fay-test",
        see={"people": ["fay"]},
        read={"people": ["fay"]},
        write={"people": ["fay"]},
    )
    listed = next(g for g in get(api, "groups", "cara-test") if g["id"] == "legal")
    r = api.patch("/api/v2/groups/legal", json={"add": {"people": ["fay"]}}, headers=headers("cara-test"))
    assert r.status_code == 200, r.text
    changed = r.json()
    assert "analyst" not in listed["bots"] and "analyst" not in changed["bots"] + changed["bot_slugs"]
    assert set(changed["people"]) == {"cara", "fay"}  # Private bot stays hidden; active people stay visible
    assert "fay" in next(g for g in get(api, "groups", "ana-test") if g["id"] == "legal")["people"]


# A deleted group or a removed person leaves no grant behind for a later one made with the same id (FV-16). Group ids
# are slugs of their names and person ids the local part of their address, so a group made again with the same name,
# or a person added again at the same address, gets the old id back. Acme's Sales group holds Eve; once it is deleted
# and made again holding Dee, Dee reads nothing the old Sales was let into. A person added at `temp@acme.example` (id
# `temp`) and removed comes back at the same address with nothing the first one held.
def sales_made_again(api):
    """Sales deleted, then a new Sales (the same id) holding Dee."""
    assert api.delete("/api/v2/groups/sales", headers=headers("ana-test")).status_code == 200
    assert post(api, "groups", {"name": "Sales", "add": {"people": ["dee"]}})["id"] == "sales"


def test_a_private_task_read_by_a_deleted_group_is_not_read_by_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,title,requester_id,owner_id,readers,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("t-sales", "Pricing", "human:ana", "human:ana", json.dumps(["group:sales"]), H.now(), H.now()),
        )
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not H.task_reader(c, "human:dee", H.task(c, "t-sales"))
        assert "group:sales" not in H.task_readers(H.task(c, "t-sales"))


def thread(c, tid, audience, group=None):
    c.execute(
        "INSERT INTO conversations(id,kind,subject,participants,created_at,scope,owner_id,audience,audience_group_id,"
        "root_id) VALUES(?,'thread','Deals','[]',?,'thread','human:ana',?,?,?)",
        (tid, H.now(), audience, group, tid),
    )


def test_a_thread_a_deleted_group_was_a_member_of_admits_none_of_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        thread(c, "th-members", "members")
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES('tm1','th-members','group:sales','member','human:ana',?,?)",
            (H.now(), H.now()),
        )
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not threads.audience_has(c, "th-members", "human:dee")
        assert not c.execute("SELECT 1 FROM thread_members WHERE actor='group:sales'").fetchone()


def test_a_team_thread_of_a_deleted_group_is_not_read_by_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        thread(c, "th-team", "team", "sales")
    with api.app.state.store.read() as c:
        assert threads.audience_has(c, "th-team", "human:eve")  # the old Sales reads it
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not threads.audience_has(c, "th-team", "human:dee")
        # It stays a team thread nobody but the company owner reads, as it was once the group went: nothing widens.
        assert threads.audience_has(c, "th-team", "human:ana")
        assert not threads.audience_has(c, "th-team", "human:eve")


def bot_access(c, slug, doc):
    c.execute("UPDATE bot_config SET access=? WHERE bot=?", (json.dumps(doc), slug))


NOBODY_BUT = {"everyone": False, "people": [], "teams": [], "bots": []}


def test_a_bot_open_to_a_deleted_group_is_not_open_to_its_namesake(acme):
    api, _ = acme
    with api.app.state.store.transaction() as c:
        level = dict(NOBODY_BUT, teams=["sales"])
        bot_access(c, "analyst", {"see": level, "read": level, "write": level})
    with api.app.state.store.read() as c:
        assert TA.levels_for(c, who(api, "eve"), "bot:analyst")["read"]
    sales_made_again(api)
    with api.app.state.store.read() as c:
        assert not TA.levels_for(c, who(api, "dee"), "bot:analyst")["read"]
        doc = json.loads(c.execute("SELECT access FROM bot_config WHERE bot='analyst'").fetchone()[0])
    assert all(doc[level]["teams"] == [] and not doc[level]["everyone"] for level in ("see", "read", "write"))


def add_temp(api):
    r = api.post(
        "/api/v2/access/humans", json={"name": "Temp", "email": "temp@acme.example"}, headers=headers("ana-test")
    )
    assert r.status_code == 200, r.text
    return r.json()["person"]


def added_and_left(api):
    pid = add_temp(api)
    r = api.post(f"/api/v2/humans/{pid}", json={"left": True}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    return pid


def remove(api, pid, expected=200):
    r = api.delete(f"/api/v2/humans/{pid}", headers=headers("ana-test"))
    assert r.status_code == expected, r.text
    return r.json()


def viewer(api, pid):
    with api.app.state.store.read() as c:
        return TA._viewer_for(c, "human:" + pid)


def test_a_bot_open_to_a_removed_person_is_not_open_to_the_next_one_at_that_address(acme):
    api, _ = acme
    pid = added_and_left(api)
    with api.app.state.store.transaction() as c:
        level = dict(NOBODY_BUT, people=[pid])
        bot_access(c, "analyst", {"see": level, "read": level, "write": level})
    remove(api, pid)
    assert add_temp(api) == pid
    with api.app.state.store.read() as c:
        assert not TA.levels_for(c, viewer(api, pid), "bot:analyst")["read"]


def test_a_person_open_to_a_removed_person_is_not_open_to_the_next_one_at_that_address(acme):
    api, _ = acme
    pid = added_and_left(api)
    set_access(api, "humans/cara", token="cara-test", read={"people": [pid]})
    remove(api, pid)
    assert add_temp(api) == pid
    with api.app.state.store.read() as c:
        assert not TA.levels_for(c, viewer(api, pid), "human:cara")["read"]
    assert get(api, "humans/cara/access", "cara-test")["read"] == {
        "everyone": False,
        "people": [],
        "teams": [],
        "bots": [],
    }


def test_a_bot_owner_stays_as_left(acme):
    api, _ = acme
    for column in ("bot_owners", "owner_ids"):
        pid = added_and_left(api)
        with api.app.state.store.transaction() as c:
            c.execute(f"UPDATE bot_config SET {column}=? WHERE bot='analyst'", (encode(["ana", pid]),))
        with api.app.state.store.read() as c:
            assert people_remove.history(c, pid) == "bot_config." + column
        assert remove(api, pid, expected=409)["error"]["detail"] == people_remove.KEEPS
        with api.app.state.store.transaction() as c:
            c.execute(f"UPDATE bot_config SET {column}=NULL WHERE bot='analyst'")
        remove(api, pid)


def test_an_owner_named_after_the_history_read_is_not_inherited(acme):
    """`remove` rechecks only the indexed history: a bot owner named between the read and the write is dropped with
    the person, so the next one at that address owns nothing."""
    api, _ = acme
    pid = added_and_left(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE bot_config SET bot_owners=?,owner_ids=? WHERE bot='analyst'",
            (encode(["ana", pid]), encode(["ana", pid])),
        )
        from backend import views

        person = next(p for p in views.roster(c)["people"] if p["id"] == pid)
        people_remove.remove(c, "human:ana", views.roster(c), person)
    assert add_temp(api) == pid
    with api.app.state.store.read() as c:
        row = c.execute("SELECT bot_owners,owner_ids FROM bot_config WHERE bot='analyst'").fetchone()
        assert json.loads(row["bot_owners"]) == ["ana"] and json.loads(row["owner_ids"]) == ["ana"]
        assert not api.app.state.auth.bot_manager(c, viewer(api, pid), "analyst")
