"""Who may see and change an automation (backend/automations.py `may_change`), one rule for the UI, the CLI and MCP:
the top of the org; the owner; anyone above the owner; the lead of its group and anyone above that lead. Peers are
refused writes. Read access lets bots see teammate-owned automations. Agent Ops has whoever asked it's rights (test_agent_ops_automations.py)."""

from backend import automations as AU
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, headers, post, restrict  # noqa: F401
from backend.tests.helpers.automation_api import as_bot


class Chart:
    """An org chart: Chris at the top, the lead under him, two builders under the lead; the lead leads `eng`, which
    sits in `product` (led by Pat, under Chris)."""

    PARENTS = {"b:builder-a": "b:lead", "b:builder-b": "b:lead", "b:lead": "p:chris", "p:pat": "p:chris"}
    LEADS = {"eng": ["b:lead", "p:pat"], "product": ["p:pat"]}

    def above(self, key):
        out = []
        while key in self.PARENTS:
            key = self.PARENTS[key]
            out.append(key)
        return out

    OFF = ()  # the bots whose switch to manage their reports is off

    def manages(self, slug):
        return slug not in self.OFF

    def leads(self, gid):
        return self.LEADS.get(gid, [])


def bot(slug):
    return Identity("bot:" + slug, "bot")


def person(pid):
    return Identity("human:" + pid, "human")


def may(who, owner, group=None):
    flow = {"owner": owner, **({"group": group} if group else {})}
    return AU.may_change(None, who, flow, Chart())


def test_the_owner_and_everyone_above_it_may_change_it():
    assert may(bot("builder-a"), "bot:builder-a")
    assert may(bot("lead"), "bot:builder-a")
    assert may(person("chris"), "bot:builder-a")


def test_a_peer_or_a_report_is_refused():
    assert not may(bot("builder-b"), "bot:builder-a")
    assert not may(bot("builder-a"), "bot:lead")
    assert not may(person("pat"), "bot:builder-a")


def test_the_group_lead_and_the_leads_of_groups_it_sits_in_may_change_it():
    assert may(bot("lead"), "bot:builder-b", "group:eng")
    assert may(person("pat"), "bot:builder-a", "group:eng")
    assert may(bot("lead"), "group:eng") and not may(bot("builder-a"), "group:eng")


def test_the_top_of_the_org_may_change_anything_and_a_runner_nothing():
    assert may(Identity("human:ana", "owner"), "bot:builder-a")
    assert not may(Identity("runner:1", "runner"), "bot:builder-a")


def test_read_access_does_not_grant_automation_writes(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='ops'")
    aid = post(
        api,
        "automations",
        {"name": "Ops", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": []},
    )["id"]
    with api.app.state.store.transaction() as c:  # Cara has no Read on Ops (Read alone shows it: tests below)
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ben"]}, write={"everyone": True})
    assert [a["id"] for a in get(api, "automations", "ben-test")["automations"]] == [aid]
    assert get(api, "automations", "cara-test")["automations"] == []
    get(api, f"automations/{aid}", "cara-test", expected=403)
    get(api, f"automations/{aid}/runs", "cara-test", expected=403)
    post(api, f"automations/{aid}/run", {}, "cara-test", expected=403)
    assert api.delete(f"/api/v2/automations/{aid}", headers=headers("cara-test")).status_code == 403
    assert get(api, f"automations/{aid}", as_bot(api, "ops"))["can_edit"] is True
    peer = as_bot(api, "finance")
    botops = as_bot(api, "botops")
    monitor = as_bot(api, "health-monitor")
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"bots": ["finance"]}, write={})
    assert [a["id"] for a in get(api, "automations", peer)["automations"]] == [aid]
    assert get(api, f"automations/{aid}", peer)["can_edit"] is False
    get(api, f"automations/{aid}/runs", peer)
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={}, write={})
    assert get(api, "automations", peer)["automations"] == []
    get(api, f"automations/{aid}", peer, expected=403)
    for token in (botops, monitor):
        assert [a["id"] for a in get(api, "automations", token)["automations"]] == [aid]
        assert get(api, f"automations/{aid}", token)["can_edit"] is False
    for token in (peer, botops, monitor):
        post(api, f"automations/{aid}/run", {}, token, expected=403)
        assert api.delete(f"/api/v2/automations/{aid}", headers=headers(token)).status_code == 403


def test_read_only_bots_see_run_status_without_private_mail_content(api):
    aid = post(
        api,
        "automations",
        {
            "name": "Triage mail",
            "owner": "person:ana",
            "trigger": {"type": "message", "inbox": "ana@acme.example"},
            "steps": [
                {"id": "sort", "type": "filter", "rules": [{"when": [], "then": [{"do": "archive"}]}]},
            ],
        },
    )["id"]
    source = {"from": "sender@example.net", "subject": "Private invoice"}
    run = post(api, f"automations/{aid}/run", {"input": {"message": source}})["run"]
    assert get(api, f"automations/{aid}/runs")["runs"][0]["steps"]
    overview = f"automations/runs?ids={aid}"
    owner_row = get(api, overview)["runs"][0]
    assert source["subject"] in owner_row["started_by"]
    assert source["from"] in owner_row["started_by"]

    for token in (as_bot(api, "finance"), as_bot(api, "botops"), as_bot(api, "health-monitor")):
        assert get(api, f"automations/{aid}", token)["can_edit"] is False
        detail = get(api, f"automations/{aid}/runs", token)["runs"][0]
        summary = get(api, overview, token)["runs"][0]
        assert detail["id"] == summary["id"] == run["id"]
        assert detail["status"] == summary["status"] == run["status"]
        assert {"steps", "error", "reason", "summary"}.isdisjoint(detail)
        assert not detail["trigger_ref"] and not summary["trigger_ref"] and not summary["started_by"]
        assert "reason" not in summary and summary["outcome"] == "Failed"


def test_automations_follow_their_owner_into_a_new_group(api):
    """A bot moved to another group takes its automations with it, so the new group's lead may change them."""
    eng = post(api, "groups", {"name": "Engineering", "add": {"bots": ["ops"]}})["id"]
    rel = post(api, "groups", {"name": "Release"})["id"]
    aid = post(
        api,
        "automations",
        {
            "name": "Ops",
            "owner": "bot:ops",
            "group": f"group:{eng}",
            "trigger": {"type": "event", "name": "x.y"},
            "steps": [],
        },
    )["id"]
    other = post(
        api,
        "automations",
        {
            "name": "Coo",
            "owner": "bot:assistant",
            "group": f"group:{eng}",
            "trigger": {"type": "event", "name": "x.y"},
            "steps": [],
        },
    )["id"]
    assert api.patch(f"/api/v2/groups/{rel}", json={"add": {"bots": ["ops"]}}, headers=headers()).status_code == 200
    moved = get(api, f"automations/{aid}")
    assert moved["group"] == f"group:{rel}" and moved["version"] == 1
    assert get(api, f"automations/{other}")["group"] == f"group:{eng}"


def test_a_chat_may_name_only_an_automation_its_writer_can_see(api):
    """A chat's refs.automation (Agent Ops edits the open one): the automation must exist and the writer must be able to
    see it, the rule GET /api/v2/automations/{aid} applies."""
    chat = {"text": "Change this one", "refs": {"automation": "auto_missing"}}
    aid = post(
        api,
        "automations",
        {"name": "Ops", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": []},
    )["id"]
    with (
        api.app.state.store.transaction() as c
    ):  # Cara writes to Ops but has no Read on it, so cannot see its automations
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ana"]}, write={"everyone": True})
    named = {"text": "Change this one", "refs": {"automation": aid}}
    assert api.post("/api/v2/chat/ops", json=named, headers=headers()).status_code == 200
    unknown = api.post("/api/v2/chat/ops", json=chat, headers=headers())
    assert unknown.status_code == 422 and "Unknown automation" in unknown.text, unknown.text
    peer = api.post("/api/v2/chat/ops", json=named, headers=headers("cara-test"))
    assert peer.status_code == 422 and "Unknown automation" in peer.text, peer.text


class Off(Chart):
    OFF = ("lead",)


def test_a_bot_whose_switch_is_off_reaches_nothing_below_it_but_its_own_routines():
    assert not AU.may_change(None, bot("lead"), {"owner": "bot:builder-a"}, Off())
    assert AU.may_change(None, bot("lead"), {"owner": "bot:lead"}, Off())
    assert AU.may_change(None, person("chris"), {"owner": "bot:builder-a"}, Off())


def test_a_bot_asking_for_a_bots_automations_it_may_not_read_is_told_they_are_hidden(api):
    """`tico automation list --owner B` by a bot with See but not Read on B answers 403, not an empty list. A bot it
    cannot see answers empty, as an unknown one does, so the answer never says B exists. Read lists them; B's own
    bot and the people above it are unchanged."""
    aid = post(
        api,
        "automations",
        {"name": "Ops", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": []},
    )["id"]
    peer = as_bot(api, "finance")
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={}, write={})
    r = api.get("/api/v2/automations?owner=bot:ops", headers=headers(peer))
    assert r.status_code == 403, r.text
    assert r.json()["error"]["detail"] == "You can't read ops's activity, so its automations are hidden"
    assert get(api, "automations", peer)["automations"] == []  # the whole list keeps no count of what is hidden
    assert [a["id"] for a in get(api, "automations?owner=bot:ops")["automations"]] == [aid]
    assert [
        (a["id"], a["can_edit"]) for a in get(api, "automations?owner=bot:ops", as_bot(api, "ops"))["automations"]
    ] == [(aid, True)]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"bots": ["finance"]}, write={})
    assert [(a["id"], a["can_edit"]) for a in get(api, "automations?owner=bot:ops", peer)["automations"]] == [
        (aid, False)
    ]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={}, read={}, write={})
    assert get(api, "automations?owner=bot:ops", peer)["automations"] == []
    assert get(api, "automations?owner=bot:nobody", peer)["automations"] == []


def _ops_routine(api):
    return post(
        api,
        "automations",
        {"name": "Ops", "owner": "bot:ops", "trigger": {"type": "event", "name": "x.y"}, "steps": []},
    )["id"]


def test_the_owner_filter_takes_a_bare_slug_as_the_cli_sends_it(api):
    """`tico automation list --owner ops` sends `owner=ops`: the same rows, and the same 403, as `owner=bot:ops`."""
    aid = _ops_routine(api)
    peer = as_bot(api, "finance")
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"bots": ["finance"]}, write={})
    assert [(a["id"], a["can_edit"]) for a in get(api, "automations?owner=ops", peer)["automations"]] == [(aid, False)]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={}, write={})
    assert api.get("/api/v2/automations?owner=ops", headers=headers(peer)).status_code == 403
    assert get(api, "automations?owner=nobody", peer)["automations"] == []


def test_a_renamed_bot_without_read_is_still_hidden_by_its_new_name(api):
    """Access is stored under the bot's id; a slug that differs from it must not read as an Open bot."""
    _ops_routine(api)
    with api.app.state.store.transaction() as c:
        ops = H.resolve_bot(c, "ops")["id"]
        H.rename_bot(c, ops, "ops-desk")
        restrict(c, ops, see={"everyone": True}, read={}, write={})
    peer = as_bot(api, "finance")
    for owner in ("bot:ops-desk", "ops-desk", f"bot:{ops}"):
        r = api.get(f"/api/v2/automations?owner={owner}", headers=headers(peer))
        assert r.status_code == 403, (owner, r.text)
        assert r.json()["error"]["detail"] == "You can't read ops-desk's activity, so its automations are hidden"


def test_a_person_with_read_on_a_bot_sees_its_automations_read_only(api):
    """The spec's goal covers a person or bot with Read: Cara is above nobody, so Read is her only way in."""
    aid = _ops_routine(api)
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"people": ["cara"]}, write={})
    assert [(a["id"], a["can_edit"]) for a in get(api, "automations?owner=ops", "cara-test")["automations"]] == [
        (aid, False)
    ]
    assert aid in [a["id"] for a in get(api, "automations", "cara-test")["automations"]]
    assert get(api, f"automations/{aid}", "cara-test")["can_edit"] is False
    assert get(api, f"automations/{aid}/runs", "cara-test")["runs"] == []
    for change in ({"name": "Mine now"}, {"enabled": False}, {"trigger": {"type": "event", "name": "a.b"}}):
        r = api.patch(f"/api/v2/automations/{aid}", json=change, headers=headers("cara-test"))
        assert r.status_code == 403, (change, r.text)
    post(api, f"automations/{aid}/run", {}, "cara-test", expected=403)
    assert api.delete(f"/api/v2/automations/{aid}", headers=headers("cara-test")).status_code == 403
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ben"]}, write={})
    assert aid not in [a["id"] for a in get(api, "automations", "cara-test")["automations"]]
    get(api, f"automations/{aid}", "cara-test", expected=403)
    r = api.get("/api/v2/automations?owner=ops", headers=headers("cara-test"))
    assert r.status_code == 403, r.text
