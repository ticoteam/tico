"""Formal-verification regression tests for execution restore and late steered-input settlement."""

from backend.store import H
from backend.tests.helpers.api import claim, post, setup_attempt


def test_restore_also_restores_steered_input_jobs(api):
    r, _, a1 = setup_attempt(api, bot="ops")
    store = api.app.state.store
    execution = api.app.state.execution

    post(api, f"attempts/{a1['id']}/started", {"thread_id": "th-1"}, token=r["token"])

    m2 = post(api, "chat/ops", {"text": "Steered follow-up J2"})
    with store.read() as c:
        j2_id = c.execute("SELECT id FROM jobs WHERE message_id=?", (m2["id"],)).fetchone()["id"]
    post(api, f"attempts/{a1['id']}/inputs", {}, token=r["token"])

    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-120), a1["id"]))
        execution.expire(c, attempt_ids=[a1["id"]])

    post(api, f"attempts/{a1['id']}/renew", {}, token=r["token"])

    with store.read() as c:
        attempt = c.execute("SELECT state FROM attempts WHERE id=?", (a1["id"],)).fetchone()
        j1 = c.execute("SELECT state FROM jobs WHERE id=?", (a1["job_id"],)).fetchone()
        j2 = c.execute("SELECT state, attempt_id FROM jobs WHERE id=?", (j2_id,)).fetchone()
    assert attempt["state"] == "running"
    assert j1["state"] == "running"
    assert j2["state"] == "input"
    assert j2["attempt_id"] == a1["id"]


def test_late_complete_never_clobbers_steered_job_now_running_on_another_attempt(api):
    r, _, a1 = setup_attempt(api, bot="ops")
    store = api.app.state.store
    execution = api.app.state.execution

    post(api, f"attempts/{a1['id']}/started", {"thread_id": "th-1"}, token=r["token"])

    m2 = post(api, "chat/ops", {"text": "Steered follow-up J2"})
    with store.read() as c:
        j2_id = c.execute("SELECT id FROM jobs WHERE message_id=?", (m2["id"],)).fetchone()["id"]
    post(api, f"attempts/{a1['id']}/inputs", {}, token=r["token"])

    # A1 lapses; both J1 and steered J2 become uncertain.
    with store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-120), a1["id"]))
        execution.expire(c, attempt_ids=[a1["id"]])

    # J2 is retried and actively claimed/started by A2; J1 is canceled while still pointing to A1.
    post(api, f"jobs/{j2_id}/retry", {"acknowledge_uncertain_effects": True})
    a2 = claim(api, r, bot="ops")
    assert a2 and a2["job_id"] == j2_id
    post(api, f"attempts/{a2['id']}/started", {"thread_id": "th-2"}, token=r["token"])
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (a1["job_id"],))

    # A1 reports a late completion (settles_late admits it for J1). It must not overwrite A2's live J2.
    post(
        api,
        f"attempts/{a1['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Late answer for J1"},
        token=r["token"],
    )

    with store.read() as c:
        a2_row = c.execute("SELECT state FROM attempts WHERE id=?", (a2["id"],)).fetchone()
        j2_row = c.execute("SELECT state, attempt_id FROM jobs WHERE id=?", (j2_id,)).fetchone()
    assert a2_row["state"] == "running"
    assert j2_row["state"] == "running"
    assert j2_row["attempt_id"] == a2["id"]
