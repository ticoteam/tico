"""PUT /api/v2/access/rules: rules since removed (`bots_go_ahead`, `go_ahead_days`) are refused on a fresh write, yet a
retry from before the update still replays the receipt its first request saved. Names from before the Agent Ops rename
(`botops_*`, #4863) are below the schema and runner floors: the request model refuses them outright."""

import json

import pytest

from backend import models as M
from backend.store import H, digest, encode
from backend.tests.helpers.api import headers, post

WAVE_3B = ("delegated_bots_direct", "members_add_bots_and_keys", "clear_retired")


def _as_hashed(wave3b=False, **sent):
    """The body as a release before Wave 3b (and every release since) hashed it: every AccessRules field, the Wave 3b
    additions only when sent. `wave3b`: as the Wave 3b release itself did, those too when unset."""
    body = {
        k: None for k in M.AccessRules.model_fields if k != "personal_token_approvals" and (wave3b or k not in WAVE_3B)
    }
    body.update(sent)
    return body


def _receipt(api, key, hashed):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            ("human:ana", "/api/v2/access/rules", key, digest(encode(hashed)), json.dumps({"replayed": key}), H.now()),
        )


def _stored(api):
    with api.app.state.store.read() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='rules'").fetchone()
    return row and row["value"]


@pytest.mark.parametrize(
    "sent",
    [{"botops_manages_bots": False}, {"botops_direct": False}, {"go_ahead_days": 6}, {"bots_go_ahead": False}],
)
def test_a_fresh_write_under_an_old_or_removed_name_is_refused_and_changes_nothing(api, sent):
    # botops_*: an unknown field (the model forbids extras); go-ahead: a removed rule team_rules.save refuses.
    before = _stored(api)
    refused = api.put("/api/v2/access/rules", json=sent, headers=headers("ana-test"))
    assert refused.status_code == 422, refused.text
    assert next(iter(sent)) in refused.json()["error"]["detail"]
    assert _stored(api) == before


@pytest.mark.parametrize(
    "sent, hashed",
    [
        # Sent before Wave 3b, or since.
        ({"agent_ops_manages_bots": False}, _as_hashed(agent_ops_manages_bots=False)),
        ({"agent_ops_direct": False}, _as_hashed(agent_ops_direct=False)),
        # Sent to the Wave 3b release, which hashed its unset additions too.
        ({"agent_ops_manages_bots": False}, _as_hashed(wave3b=True, agent_ops_manages_bots=False)),
        ({"go_ahead_days": 6}, _as_hashed(wave3b=True, go_ahead_days=6)),
        # Sent while the removed rules still existed.
        ({"go_ahead_days": 6}, _as_hashed(go_ahead_days=6)),
        ({"bots_go_ahead": False}, _as_hashed(bots_go_ahead=False)),
    ],
)
def test_a_retry_from_before_the_update_replays_its_receipt(api, sent, hashed):
    key = "old-" + digest(encode(hashed))[:12]
    _receipt(api, key, hashed)
    before = _stored(api)
    again = api.put("/api/v2/access/rules", json=sent, headers=headers("ana-test", key))
    assert again.status_code == 200 and again.json() == {"replayed": key}, again.text
    assert _stored(api) == before


def test_a_current_write_still_matches_its_own_receipt(api):
    body = {"agent_ops_manages_bots": False, "go_ahead_days": None}
    first = api.put("/api/v2/access/rules", json=body, headers=headers("ana-test", "now-1"))
    assert first.status_code == 200, first.text
    again = api.put(
        "/api/v2/access/rules", json={"agent_ops_manages_bots": False}, headers=headers("ana-test", "now-1")
    )
    assert again.status_code == 200 and again.json() == first.json(), again.text
    other = api.put("/api/v2/access/rules", json={"agent_ops_manages_bots": True}, headers=headers("ana-test", "now-1"))
    assert other.status_code == 409, other.text


def test_owner_api_token_can_clear_retired_overrides(api):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('rules',?)",
            (encode({"admin_credentials": False, "admin_sql": False}),),
        )
    owner = post(api, "me/tokens", {"label": "Owner script"})["token"]
    admin = post(api, "me/tokens", {"label": "Admin script"}, token="ben-test")["token"]
    path = "/api/v2/access/rules/retired/admin_sql"
    assert api.delete(path, headers=headers(admin)).status_code == 403
    cleared = api.delete(path, headers=headers(owner))
    assert cleared.status_code == 200, cleared.text
    result = api.put("/api/v2/access/rules", json={"clear_retired": ["admin_credentials"]}, headers=headers(owner))
    assert result.status_code == 200, result.text
    assert result.json()["retired_overrides"] == []
