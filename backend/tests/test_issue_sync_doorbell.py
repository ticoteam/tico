"""Jira's and Linear's webhook doorbells for two-way issue sync (backend/issue_sync_doorbell.py, backend/triggers.py
`receive`): a call to a trigger bound to a sync connection is checked (its signature under the shared secret an admin
typed into the tracker, Linear's signed timestamp, the tenant it comes from) and only marks the matching active pairs
to be read again. Nothing of its body is kept, and no rule or automation hears it. The engine then reads each marked
issue from the provider's API, never from the call; the five-minute sweep still repairs a change no call announced.
Only the trackers' APIs are fake (backend/tests/helpers/issue_sync_fake.py)."""

import hashlib
import hmac
import json
import time

import pytest

from backend import issue_sync as S
from backend import trigger_presets as P
from backend.tests.helpers import issue_sync_fake as F
from backend.tests.helpers import jira_sync_fake as J
from backend.tests.helpers import linear_fake as LF
from backend.tests.helpers.api import headers
from backend.tests.helpers.issue_sync_conformance import MAP, World, paired, task, turn
from backend.tests.helpers.triggers import hook, listener, turns

SECRET = "doorbell-synthetic-secret-0123456789"
RAW = "Raw title only the call carried"  # what a call says; the engine must never take it


@pytest.fixture(params=(F.JIRA, F.LINEAR), ids=lambda f: f.name)
def world(request, api, monkeypatch):
    """A pipeline Eng, the tracker's real adapter with its API fake, a record integration Ben writes through, and a
    status map for Eng on it."""
    from backend.tests.helpers.engine import pipeline

    flavor: F.Flavor = request.param
    monkeypatch.setattr(S, "_state", {"store": None, "swept": None, "sweeping": False})
    with F.store(api).transaction() as c:
        pipeline(
            c, "eng", "Eng", stages=({"name": "Build", "owner": "assignee"}, {"name": "Review", "owner": "assignee"})
        )
    tool, fake = F.provide(api, monkeypatch, flavor)
    body = {"pipeline_id": "eng", "provider": flavor.name, "connection_id": tool, "rows": MAP[:3] + MAP[4:]}
    made = api.post("/api/v2/issue-sync/maps", json=body, headers=headers("ana-test"))
    assert made.status_code == 200, made.text
    return World(api, fake, flavor, tool, made.json()["map"]["id"])


def doorbell(w: World, token="ben-test", secret=SECRET, expected=200):
    r = w.api.post(
        "/api/v2/issue-sync/doorbells",
        json={"provider": w.flavor.name, "connection_id": w.tool, "name": "Tracker sync", "secret": secret},
        headers=headers(token),
    )
    assert r.status_code == expected, r.text
    return r.json()["trigger"] if expected == 200 else r.json()


def call(w: World, key="ENG-7", *, tenant=None, stamp=None, event=None):
    """The body the tracker posts for an update to `key`, carrying a title the engine must not take."""
    if w.flavor.name == F.JIRA.name:
        ident = w.fake.id_of(key)
        host = tenant or J.HOST
        return {
            "timestamp": int(time.time() * 1000),
            "webhookEvent": event or "jira:issue_updated",
            "issue": {
                "id": ident,
                "key": key,
                "self": f"https://{host}/rest/api/2/issue/{ident}",
                "fields": {"summary": RAW},
            },
        }
    return {
        "action": "update",
        "type": event or "Issue",
        "organizationId": tenant or LF.ORG,
        "webhookTimestamp": int(time.time() * 1000) if stamp is None else stamp,
        "data": {"id": LF.uuid_of(key), "identifier": key, "title": RAW},
    }


def signed(w: World, body: dict, secret=SECRET) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode()
    mac = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if w.flavor.name == F.JIRA.name:
        return raw, {"X-Hub-Signature": "sha256=" + mac, "X-Atlassian-Webhook-Identifier": "jira-delivery-1"}
    return raw, {"Linear-Signature": mac, "Linear-Delivery": "linear-delivery-1", "Linear-Event": "Issue"}


def ring(w: World, bell, body: dict, secret=SECRET):
    raw, more = signed(w, body, secret)
    return hook(w.api, bell["url"], raw, more)


def marked(w: World) -> list[str]:
    with w.store.read() as c:
        return [str(r[0]) for r in c.execute("SELECT pair_id FROM issue_sync_dirty ORDER BY pair_id")]


def kept(w: World, bell) -> dict[str, list]:
    """What generic trigger history holds of the doorbell's calls."""
    with w.store.read() as c:
        return {
            table: [dict(r) for r in c.execute(f"SELECT * FROM {table} WHERE trigger_id=?", (bell["id"],))]
            for table in ("trigger_bodies", "trigger_seen", "trigger_deliveries")
        }


def settled_once(w: World):
    """The engine's first turn (it sweeps once on start), so later turns sweep only when SWEEP_S has passed."""
    S.step(w.store, clock=lambda: 0.0)


def renamed_outside(w: World, title="Renamed in the tracker", key="ENG-7"):
    w.fake.issues[key].title = title


# ----------------------------------------------------------------------------- the signatures, as pure checks


def _mac(body: bytes, secret=SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_jira_s_shared_secret_signature_is_checked_over_the_raw_body():
    body, now = b'{"webhookEvent":"jira:issue_updated"}', time.time()
    assert P.verify("jira", {"x-hub-signature": "sha256=" + _mac(body)}, body, SECRET, now) == (True, "")
    assert not P.verify(
        "jira", {"x-hub-signature": "sha256=" + _mac(body, "another-secret-0123456")}, body, SECRET, now
    )[0]
    assert not P.verify("jira", {"x-hub-signature": "sha256=" + _mac(body)}, body + b" ", SECRET, now)[0]
    assert not P.verify("jira", {}, body, SECRET, now)[0]


def test_linear_s_signature_and_its_signed_timestamp_are_both_checked():
    now = time.time()

    def body(at_ms):
        return json.dumps({"type": "Issue", "webhookTimestamp": at_ms}).encode()

    fresh = body(int(now * 1000))
    assert P.verify("linear", {"linear-signature": _mac(fresh)}, fresh, SECRET, now) == (True, "")
    assert not P.verify("linear", {"linear-signature": _mac(fresh, "another-secret-0123456")}, fresh, SECRET, now)[0]
    assert not P.verify("linear", {}, fresh, SECRET, now)[0]
    old = body(int((now - 61) * 1000))  # signed properly, a minute late: a replay
    ok, why = P.verify("linear", {"linear-signature": _mac(old)}, old, SECRET, now)
    assert not ok and "minute" in why
    future = body(int((now + 61) * 1000))
    assert not P.verify("linear", {"linear-signature": _mac(future)}, future, SECRET, now)[0]
    for odd in ("NaN", "Infinity", "-Infinity", str(now * 1000), '"%d"' % int(now * 1000), "true"):
        # Signed properly, but no integer of milliseconds: never inside the window.
        body_odd = b'{"type": "Issue", "webhookTimestamp": ' + odd.encode() + b"}"
        assert not P.verify("linear", {"linear-signature": _mac(body_odd)}, body_odd, SECRET, now)[0], odd
    bare = json.dumps({"type": "Issue"}).encode()
    assert not P.verify("linear", {"linear-signature": _mac(bare)}, bare, SECRET, now)[0]


# ----------------------------------------------------------------------------- a good call


def test_a_signed_call_marks_its_pair_and_the_engine_reads_the_issue_from_the_api(world):
    w = paired(world)
    turn(w)
    bell = doorbell(w)
    settled_once(w)
    renamed_outside(w)
    S.step(w.store, clock=lambda: 1.0)  # no call yet, and no sweep due: nothing reads the issue
    assert task(w)["title"] == "Fix the login page" and marked(w) == []

    r = ring(w, bell, call(w))
    assert r.status_code == 200, r.text
    assert marked(w) == [w.pair]
    S.step(w.store, clock=lambda: 2.0)
    # The title came from the tracker's API, never from the call's own copy of it.
    assert task(w)["title"] == "Renamed in the tracker" != RAW
    assert marked(w) == []


def test_a_call_keeps_no_body_and_reaches_no_rule_or_automation(world):
    w = paired(world)
    bell = doorbell(w)
    listener(w.api, bell["id"])
    r = ring(w, bell, call(w))
    assert r.status_code == 200, r.text
    held = kept(w, bell)
    assert held["trigger_bodies"] == [] and held["trigger_seen"] == []
    assert [d["outcome"] for d in held["trigger_deliveries"]] == ["accepted"]
    assert RAW not in json.dumps(held) and "ENG-7" not in json.dumps(held)
    assert turns(w.api) == []
    with w.store.read() as c:
        assert c.execute("SELECT count(*) FROM events WHERE action='trigger.rules_error'").fetchone()[0] == 0


def test_a_call_about_an_issue_no_pair_syncs_marks_nothing(world):
    w = paired(world)
    bell = doorbell(w)
    r = ring(w, bell, call(w, key="ENG-99"))
    assert r.status_code == 200, r.text
    assert marked(w) == []


def test_a_paused_pair_is_not_marked(world):
    w = paired(world)
    bell = doorbell(w)
    with w.store.transaction() as c:
        S.pause(c, w.pair, "Paused for the test")
    assert ring(w, bell, call(w)).status_code == 200
    assert marked(w) == []


# ----------------------------------------------------------------------------- refusals keep nothing


def test_a_call_under_the_wrong_secret_is_refused_and_nothing_of_it_is_kept(world):
    w = paired(world)
    bell = doorbell(w)
    r = ring(w, bell, call(w), secret="not-the-shared-secret-000000")
    assert r.status_code == 401, r.text
    assert marked(w) == []
    held = kept(w, bell)
    assert held["trigger_bodies"] == [] and held["trigger_seen"] == []
    assert [d["outcome"] for d in held["trigger_deliveries"]] == ["refused"]
    assert RAW not in json.dumps(held)


def test_a_call_from_another_tenant_is_refused(world):
    w = paired(world)
    bell = doorbell(w)
    other = "other.atlassian.net" if w.flavor.name == F.JIRA.name else "0b9e6a52-0000-4000-8000-0000000000ff"
    r = ring(w, bell, call(w, tenant=other))
    assert r.status_code == 403, r.text
    assert marked(w) == [] and kept(w, bell)["trigger_bodies"] == []


@pytest.mark.parametrize("world", [F.LINEAR], indirect=True, ids=["linear"])  # Jira's admin webhooks sign no time
def test_a_linear_call_replayed_after_a_minute_is_refused(world):
    w = paired(world)
    bell = doorbell(w)
    r = ring(w, bell, call(w, stamp=int((time.time() - 120) * 1000)))
    assert r.status_code == 401, r.text
    assert marked(w) == [] and kept(w, bell)["trigger_bodies"] == []


# ----------------------------------------------------------------------------- the sweep stays the backstop


def test_the_sweep_still_repairs_a_change_no_call_announced(world):
    w = paired(world)
    turn(w)
    doorbell(w)
    settled_once(w)
    renamed_outside(w, "Renamed while the webhook was down")
    S.step(w.store, clock=lambda: 1.0)
    assert task(w)["title"] == "Fix the login page"
    S.step(w.store, clock=lambda: S.SWEEP_S + 1.0)
    assert task(w)["title"] == "Renamed while the webhook was down"


# ----------------------------------------------------------------------------- setting one up


def test_only_a_person_who_writes_through_the_connection_sets_up_a_doorbell(world):
    w = world
    F.grant(w.api, w.tool, "human:ben", level="read")
    doorbell(w, expected=403)
    F.grant(w.api, w.tool, "human:ben")
    made = doorbell(w)
    assert made["signing_secret"] == SECRET and made["provider"] == w.flavor.name
    assert made["url"].startswith("http") and "/api/v2/hooks/" in made["url"]


def test_a_deleted_doorbell_takes_its_binding_with_it(world):
    w = paired(world)
    bell = doorbell(w)
    r = w.api.post(f"/api/v2/triggers/{bell['id']}/delete", json={}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    with w.store.read() as c:
        assert c.execute("SELECT count(*) FROM issue_sync_doorbells").fetchone()[0] == 0
    assert ring(w, bell, call(w)).status_code == 404
