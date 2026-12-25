import json

from clients import hubtools


def test_the_health_check_names_each_computer_in_a_short_row_and_keeps_the_rest():
    bots = {f"bot-{n}": {"ready": True, "detail": "x" * 400} for n in range(50)}
    computer = {"id": "c1", "label": "Studio Mac", "online": True, "readiness": {"bots": bots}}
    answer = {"issues": [{"kind": "queue"}], "computers": [computer], "checks": [{"id": "queue"}]}

    class Api:
        def get(self, path, **query):
            return {"actor": "human:ana"} if path == "me" else answer

    seen = hubtools.BY_NAME["tico_health_check"]["fn"](Api(), {})
    assert seen["issues"] == answer["issues"] and seen["checks"] == answer["checks"]
    (row,) = seen["computers"]
    assert (row["id"], row["label"], row["online"], row["readiness"]) == ("c1", "Studio Mac", True, "ready")
    assert len(json.dumps(row)) < 1000 < len(json.dumps(computer))
    del answer["computers"]  # the Assistant's snapshot names none
    assert hubtools.BY_NAME["tico_health_check"]["fn"](Api(), {}) == answer


class _Groups:
    """The group tools: a person's own token writes to the routes itself; a bot (Agent Ops) is the requester."""

    def __init__(self, actor="human:ana"):
        self.actor, self.calls = actor, []

    def get(self, path, **query):
        self.calls.append(("GET", path, None))
        return (
            {"actor": self.actor, "role": "bot" if self.actor.startswith("bot:") else "human"}
            if path == "me"
            else [{"id": "seo"}]
        )

    def post(self, path, body=None, key=None):
        self.calls.append(("POST", path, body))
        return {"id": "seo"}

    def patch(self, path, body=None, key=None):
        self.calls.append(("PATCH", path, body))
        return {"id": "seo"}

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        self.calls.append((method, path, body, delegate))
        return {"id": "seo"}


def test_group_tools_list_create_and_update_and_agent_ops_acts_as_the_requester():
    fn = hubtools.BY_NAME
    api = _Groups()
    assert fn["tico_group_list"]["fn"](api, {}) == [{"id": "seo"}]
    fn["tico_group_update"]["fn"](api, {"name": "SEO", "parent": "marketing", "add_bots": ["seo"]})
    fn["tico_group_update"]["fn"](api, {"group": "seo", "parent": "", "remove_humans": ["cara"]})
    assert [call for call in api.calls if call[1] != "me"][1:] == [
        ("POST", "groups", {"name": "SEO", "add": {"people": [], "bots": ["seo"]}, "parent": "marketing"}),
        (
            "PATCH",
            "groups/seo",
            {"add": {"people": [], "bots": []}, "remove": {"people": ["cara"], "bots": []}, "parent": ""},
        ),
    ]
    agent_ops = _Groups("bot:botops")
    fn["tico_group_update"]["fn"](agent_ops, {"group": "seo", "name": "Search"})
    assert agent_ops.calls[-1][:2] == ("PATCH", "groups/seo") and agent_ops.calls[-1][3] is True
    try:
        fn["tico_group_update"]["fn"](api, {})
    except ValueError as exc:
        assert "Name the new group" in str(exc)
    assert "tico_group_update" in hubtools.AUDIENCE


def test_the_assistant_makes_an_asked_for_org_change_citing_the_persons_words():
    fn = hubtools.BY_NAME
    for name in ("tico_group_update", "tico_group_delete", "tico_org_reports_to"):
        assert "assistant" in hubtools.offered_to(fn[name]) and "bot" not in hubtools.offered_to(fn[name])
    api = _Groups("human:ana")
    fn["tico_group_update"]["fn"](api, {"group": "seo", "lead": "bot:writer", "on_behalf_of": "turn"})
    fn["tico_group_delete"]["fn"](api, {"group": "seo", "on_behalf_of": "turn"})
    fn["tico_org_reports_to"]["fn"](api, {"teammate": "human:cara", "reports_to": "human:ana", "on_behalf_of": "turn"})
    assert api.calls[-3:] == [
        (
            "PATCH",
            "groups/seo",
            {"add": {"people": [], "bots": []}, "remove": {"people": [], "bots": []}, "lead": "bot:writer"},
            "turn",
        ),
        ("DELETE", "groups/seo", None, "turn"),
        ("POST", "humans/cara", {"reports_to": "ana"}, "turn"),
    ]


def test_reports_to_for_a_bot_sends_its_revision():
    class _Bots(_Groups):
        def get(self, path, **query):
            return [{"slug": "writer", "revision": 7}] if path == "bots" else super().get(path, **query)

    api = _Bots()
    hubtools.BY_NAME["tico_org_reports_to"]["fn"](api, {"teammate": "bot:writer", "reports_to": "cmo"})
    assert api.calls[-1] == ("POST", "bots/writer/definition", {"reports_to": "cmo", "expected_revision": 7})
    try:
        hubtools.BY_NAME["tico_org_reports_to"]["fn"](api, {"teammate": "writer", "reports_to": "cmo"})
    except ValueError as exc:
        assert "bot:<slug> or human:<id>" in str(exc)
    else:
        raise AssertionError("an unprefixed teammate is refused")


def test_org_order_reads_and_sets_and_agent_ops_sets_as_the_requester():
    fn = hubtools.BY_NAME["tico_org_order"]["fn"]
    api = _Groups()
    fn(api, {"manager": "engineering-manager"})
    fn(api, {"manager": "human:ana", "set": ["bot:cmo", "ben"]})
    assert [call for call in api.calls if call[1] != "me"] == [
        ("GET", "org/order/engineering-manager", None),
        ("PUT", "org/order/human:ana", {"reports": ["bot:cmo", "ben"]}, False),
    ]
    agent_ops = _Groups("bot:botops")
    fn(agent_ops, {"manager": "cmo", "set": ["writer"]})
    assert agent_ops.calls[-1][:2] == ("PUT", "org/order/cmo") and agent_ops.calls[-1][3] is True


def test_tool_add_and_remove_are_the_requesters_when_agent_ops_calls_them():
    fn = hubtools.BY_NAME
    entry = {"bot": "cara-mail", "service": "gmail", "can": "read,draft,send", "identity": "a@acme.example"}
    person, agent_ops = _Groups(), _Groups("bot:botops")
    fn["tico_tool_add"]["fn"](person, entry)
    fn["tico_tool_remove"]["fn"](person, {"bot": "cara-mail", "id": "gmail"})
    assert [c[:2] for c in person.calls if c[1] != "me"] == [
        ("POST", "bots/cara-mail/tools"),
        ("POST", "bots/cara-mail/tools/gmail/delete"),
    ]
    fn["tico_tool_add"]["fn"](agent_ops, entry)
    fn["tico_tool_remove"]["fn"](agent_ops, {"bot": "cara-mail", "id": "gmail"})
    assert [c[:2] + (c[3],) for c in agent_ops.calls if c[1] != "me"] == [
        ("POST", "bots/cara-mail/tools", True),
        ("POST", "bots/cara-mail/tools/gmail/delete", True),
    ]
    # Since #3844 a bot may register and change its own tools (the server decides whose), so bots are offered it too.
    assert {"botops", "bot"} <= set(hubtools.offered_to(fn["tico_tool_add"]))


def test_tool_update_changes_only_what_is_sent_and_is_the_requesters_when_agent_ops_calls_it():
    fn = hubtools.BY_NAME
    person, agent_ops = _Groups(), _Groups("bot:botops")
    args = {
        "bot": "cara-mail",
        "id": "gmail",
        "can": "read, draft,send",
        "scope": ["mailbox=a@acme.example", "sites="],
        "note": "",
    }
    fn["tico_tool_update"]["fn"](person, args)
    assert [c for c in person.calls if c[1] != "me"] == [
        (
            "POST",
            "bots/cara-mail/tools/gmail/update",
            {"can": ["read", "draft", "send"], "scope": {"mailbox": "a@acme.example", "sites": ""}, "note": ""},
        )
    ]
    fn["tico_tool_update"]["fn"](agent_ops, {"bot": "cara-mail", "id": "gmail", "note": "sends on Fridays"})
    assert [c for c in agent_ops.calls if c[1] != "me"] == [
        ("POST", "bots/cara-mail/tools/gmail/update", {"note": "sends on Fridays"}, True)
    ]
    try:
        fn["tico_tool_update"]["fn"](person, {"bot": "cara-mail", "id": "gmail"})
        raise AssertionError("an update that changes nothing is refused")
    except ValueError as exc:
        assert "Say what changes" in str(exc)
    # Since #3844 a bot may register and change its own tools (the server decides whose), so bots are offered it too.
    assert {"botops", "bot"} <= set(hubtools.offered_to(fn["tico_tool_update"]))


def test_task_list_asks_for_the_callers_own_requests_with_requester_me():
    asked = []

    class Api:
        def get(self, path, **query):
            asked.append((path, query))
            return {"actor": "bot:botops"} if path == "me" else {"tasks": [{"id": "t1"}]}

    assert hubtools.BY_NAME["tico_task_list"]["fn"](Api(), {"requester": "me", "status": ["open", "done"]}) == [
        {"id": "t1"}
    ]
    assert asked[-1] == ("tasks", {"owner": None, "requester": "bot:botops", "status": "open,done", "label": None})
    hubtools.BY_NAME["tico_task_list"]["fn"](Api(), {"requester": "me", "exact": True})
    assert asked[-1] == (
        "tasks",
        {"owner": None, "requester": "bot:botops", "status": None, "label": None, "exact": "true"},
    )
    hubtools.BY_NAME["tico_task_list"]["fn"](Api(), {"owner": "", "requester": "", "exact": True})
    assert asked[-1][1]["owner"] == "" and asked[-1][1]["requester"] == ""  # sent, so the server refuses them
    hubtools.BY_NAME["tico_task_list"]["fn"](Api(), {"owner": ""})
    assert asked[-1][1]["owner"] is None


class _Sync:
    """external/sync on a server with or without `inbox`: one from before it refuses the field."""

    def __init__(self, knows_inbox):
        self.knows_inbox, self.bodies = knows_inbox, []

    def post(self, path, body=None, key=None):
        assert path == "external/sync"
        self.bodies.append(body)
        if "inbox" in body and not self.knows_inbox:
            raise hubtools.APIError("validation", "body.inbox: Extra inputs are not permitted", 422)
        return {"bots": []}


def test_only_the_new_sync_tool_takes_the_inbox_and_an_older_server_still_syncs():
    bots = [{"id": "g1", "name": "Designer"}]
    for knows in (True, False):
        api = _Sync(knows)
        assert hubtools.BY_NAME["tico_external_sync"]["fn"](api, {"provider": "grokbot", "bots": bots}) == {"bots": []}
        assert [b.get("inbox") for b in api.bodies] == ([True] if knows else [True, None])
    api = _Sync(True)
    hubtools.BY_NAME["tico_grokbot_sync"]["fn"](api, {"bots": bots})  # routines from before the inbox ignore it
    assert api.bodies == [{"provider": "grokbot", "bots": bots}]
