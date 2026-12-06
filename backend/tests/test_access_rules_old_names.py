"""PUT /api/v2/access/rules: names from before the Agent Ops rename (`botops_*`) and rules since removed
(`bots_go_ahead`, `go_ahead_days`) are refused on a fresh write, yet a retry from before the update still replays the
receipt its first request saved."""

import json

import pytest

from backend import models as M, team_rules
from backend.store import H, digest, encode
from backend.tests.helpers.api import headers

WAVE_3B = ("delegated_bots_direct", "members_add_bots_and_keys", "clear_retired")


def _as_hashed(renamed=False, **sent):
    """The body as the last release hashed it: every AccessRules field but the old names, the Wave 3b additions only
    when sent. `renamed`: as a release from before the rename did, under the old names."""
    body = {k: None for k in M.AccessRules.model_fields if k not in team_rules.OLD_NAMES and k not in WAVE_3B}
    body.update(sent)
    if renamed:
        old = {new: old for old, new in team_rules.OLD_NAMES.items()}
        body = {old.get(k, k): v for k, v in body.items()}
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
    before = _stored(api)
    refused = api.put("/api/v2/access/rules", json=sent, headers=headers("ana-test"))
    assert refused.status_code == 422, refused.text
    assert next(iter(sent)) in refused.json()["error"]["detail"]
    assert _stored(api) == before


@pytest.mark.parametrize(
    "sent, hashed",
    [
        # Sent under the old name after the rename, which read it as the new one.
        ({"botops_manages_bots": False}, _as_hashed(agent_ops_manages_bots=False)),
        ({"botops_direct": False}, _as_hashed(agent_ops_direct=False)),
        # Sent before the rename.
        ({"botops_manages_bots": False}, _as_hashed(renamed=True, agent_ops_manages_bots=False)),
        ({"botops_direct": False}, _as_hashed(renamed=True, agent_ops_direct=False)),
        # Sent while the removed rules still existed.
        ({"go_ahead_days": 6}, _as_hashed(go_ahead_days=6)),
        ({"bots_go_ahead": False}, _as_hashed(bots_go_ahead=False)),
        ({"go_ahead_days": 6}, _as_hashed(renamed=True, go_ahead_days=6)),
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
    other = api.put("/api/v2/access/rules", json={"botops_manages_bots": True}, headers=headers("ana-test", "now-1"))
    assert other.status_code == 409, other.text
