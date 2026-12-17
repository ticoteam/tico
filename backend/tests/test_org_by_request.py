"""Org changes by request (backend/assistant.py `instructed_org`): the Assistant suggests them in words and makes one only
when the person in its chat asks, citing their message, with exactly their rights. On its own it changes nothing."""

from backend.tests.helpers.api import get, headers  # noqa: F401  (the api fixture)
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.chat_turns import turn
from backend.tests.helpers.groups import group
from backend.tests.helpers.groups_leads import as_bot


def cited(api, method, path, body, token, ref="turn", expected=200):
    """A write of the chat's turn; `ref` cites the person's message asking for it (None: cites nothing)."""
    extra = {"X-Tico-On-Behalf-Of": ref} if ref else {}
    r = api.request(method, "/api/v2/" + path, json=body, headers={**headers(token), **extra})
    assert r.status_code == expected, r.text
    return r.json()


def test_the_assistant_makes_the_org_change_the_owner_asked_for(api):
    _, attempt = turn(api, "assistant", "ana-test", "Make a Research group with ops leading it, and Ben reports to me")
    token = attempt["token"]
    # The turn cites the message that started it, so an uncited write is admitted on those words; a citation that is not
    # theirs (or not in their Assistant chat) lends nothing.
    refused = cited(api, "POST", "groups", {"name": "Research"}, token, ref="nope", expected=403)
    assert refused["error"]["code"] == "on_behalf_of"
    gid = cited(api, "POST", "groups", {"name": "Research", "add": {"bots": ["ops"]}}, token)["id"]
    cited(api, "PATCH", f"groups/{gid}", {"name": "Lab", "lead": "bot:ops"}, token)
    assert (group(api, gid)["name"], group(api, gid)["lead"]) == ("Lab", "bot:ops")
    # Guard S2: changing a person's `reports_to` grants org-chain authority, so an unconfirmed delegated turn is
    # refused (403) and must go through a Confirm card from the Owner.
    cited(api, "POST", "humans/ben", {"reports_to": "ana"}, token, expected=403)
    action = api.post(
        "/api/v2/assistant/actions",
        json={
            "summary": "Set Ben to report to Ana",
            "method": "POST",
            "path": "/api/v2/humans/ben",
            "body": {"reports_to": "ana"},
        },
        headers=headers(token),
    )
    assert action.status_code == 200, action.text
    done = api.post(f"/api/v2/assistant/actions/{action.json()['action']['id']}/confirm", json={}, headers=headers())
    assert done.status_code == 200 and done.json()["action"]["result"]["status_code"] == 200, done.text
    revision = next(b for b in get(api, "bots") if b["slug"] == "ops")["revision"]
    cited(api, "POST", "bots/ops/definition", {"reports_to": "cpo", "expected_revision": revision}, token)
    org = get(api, "org")
    assert next(p for p in org["people"] if p["id"] == "ben")["reports_to"] == "ana"
    assert next(b for b in get(api, "bots") if b["slug"] == "ops")["reports_to"] == "cpo"
    # Deleting a team is the owner's own tap on a card (backend/route_policy.py `person_tap`), never run on the turn.
    refused = cited(api, "DELETE", f"groups/{gid}", None, token, expected=403)
    assert refused["error"]["code"] == "confirm_required"
    assert group(api, gid)["name"] == "Lab"
    removed = api.delete(f"/api/v2/groups/{gid}", headers=headers())
    assert removed.status_code == 200, removed.text
    assert gid not in {row["id"] for row in get(api, "groups")}
    # The owner's own turn may change Ben's profile as the owner, on their words; the route's own checks decide the rest.
    cited(api, "POST", "humans/ben", {"reports_to": "ana", "title": "CTO"}, token)


def test_on_its_own_a_bot_changes_no_group(api):
    as_bot(api, "inbox", "inbox-bot-test")
    cited(api, "POST", "groups", {"name": "Research"}, "inbox-bot-test", ref=None, expected=403)
    assert "Research" not in {row["name"] for row in get(api, "groups")}


def test_a_member_asking_their_assistant_gets_only_their_own_rights(api):
    _, attempt = assistant_turn(api, "cara-test", "Make a Research group")
    refused = cited(api, "POST", "groups", {"name": "Research"}, attempt["token"], expected=403)
    assert refused["error"]["code"] == "forbidden"
