"""A cloud machine's runner release (backend/cloud_machines.py): HQ is told the server's release for a machine that
enrolls at this boot (`runner_release`), a machine whose runner reports a release below the floor says `stale_image`
until it updates, and a heartbeat HQ rate-limits is asked again within HEARTBEAT_RETRY_MAX. HQ is a fake client and the
clock a fake one; an overflow machine's stale image is in test_compute_pool.py."""

import httpx
import pytest

from backend import cloud_machines as CM
from backend.tests.helpers.api import post
from backend.tests.helpers.cloud_machines import cloud, enrolled, work  # noqa: F401


def beat(cloud, computer, release):  # noqa: F811
    body = {"version": "test", "platform": "linux", "release": release}
    return post(cloud.api, "runners/heartbeat", body, token=computer["token"])


@pytest.mark.parametrize(("server", "sent"), [("0.7.20", "0.7.20"), ("0.7.20-rc.1", None), ("dev", None)])
def test_a_new_machine_is_made_on_the_servers_plain_release_only(cloud, monkeypatch, server, sent):  # noqa: F811
    monkeypatch.setenv("TICO_VERSION", server)
    computer = enrolled(cloud)
    create = [o for o in cloud.hq.launch_options]
    assert [o.get("runner_release") for o in create] == ([sent] if sent else [])
    # A start of a disk whose runner enrolled keeps its checkout: it updates through runners/desired, not at boot.
    current = cloud.row()
    assert current["runner_id"] == computer["runner_id"]
    stopped(cloud)
    assert cloud.tick(10)[-1] == "start" and len(cloud.hq.launch_options) == len(create)


def stopped(cloud, **fields):  # noqa: F811
    """The bot's machine stopped at HQ and on its row, and new work for it."""
    cloud.hq._machine(cloud.row()["machine_id"], state="stopped")
    with cloud.store.transaction() as c:
        CM.save(c, "ops", state="stopped", **fields)
    work(cloud, text="Another thing")


def test_the_start_of_a_machine_that_never_enrolled_carries_the_release(cloud, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TICO_VERSION", "0.7.20")
    enrolled(cloud)
    cloud.hq.launch_options.clear()
    stopped(cloud, runner_id=None, enroll_by=cloud.at[0] + CM.CREATE_HOLD)
    assert cloud.tick(10)[-1] == "start"
    assert cloud.hq.launch_options == [{"runner_release": "0.7.20"}]


def test_a_runner_below_the_floor_marks_its_machine_stale_until_it_updates(cloud):  # noqa: F811
    computer = enrolled(cloud)
    beat(cloud, computer, "0.6.100")
    assert cloud.row()["problem"] == CM.STALE_IMAGE
    with cloud.store.read() as c:
        health = CM.health(c, cloud.store.settings)
        (event,) = c.execute("SELECT detail FROM events WHERE action='cloud_machine.stale_image'").fetchall()
    assert "New cloud machines start an old runner; HQ has been told" in health["summary"]
    assert '"release": "0.6.100"' in event[0]
    beat(cloud, computer, "0.6.100")  # said once, not once a heartbeat
    with cloud.store.read() as c:
        assert c.execute("SELECT count(*) FROM events WHERE action='cloud_machine.stale_image'").fetchone()[0] == 1
    beat(cloud, computer, "0.6.900")
    assert cloud.row()["problem"] == ""


def test_a_stale_report_never_hides_a_problem_that_says_more(cloud):  # noqa: F811
    computer = enrolled(cloud)
    with cloud.store.transaction() as c:
        CM.save(c, "ops", problem="out_of_credit")
    beat(cloud, computer, "0.6.100")
    assert cloud.row()["problem"] == "out_of_credit"


def rate_limited(cloud, retry_after):  # noqa: F811
    return CM.Refused("rate_limited", 429, retry_after=retry_after)


def test_a_rate_limited_heartbeat_is_asked_again_within_fifteen_seconds_not_a_minute(cloud):  # noqa: F811
    enrolled(cloud)
    cloud.manager.synced = None
    cloud.tick()
    cloud.hq.calls.clear()
    # HQ says wait 40 s three times: each retry comes 15 s later, never on the growing backoff (15, 30, 60 s).
    cloud.hq.fail["heartbeat"] = [rate_limited(cloud, 40)] * 3
    for _ in range(3):
        before = cloud.hq.actions().count("heartbeat")
        cloud.tick(CM.HEARTBEAT if not before else CM.HEARTBEAT_RETRY_MAX - 1)
        if before:
            assert cloud.hq.actions().count("heartbeat") == before
            cloud.tick(1)
        assert cloud.hq.actions().count("heartbeat") == before + 1
    cloud.tick(CM.HEARTBEAT_RETRY_MAX)
    assert cloud.hq.actions().count("heartbeat") == 4 and cloud.row()["failures"] == 0
    # A shorter Retry-After is kept.
    cloud.hq.fail["heartbeat"] = [rate_limited(cloud, 5)]
    cloud.tick(CM.HEARTBEAT)
    cloud.tick(5)
    assert cloud.hq.actions().count("heartbeat") == 6


def test_hq_passes_on_a_429s_retry_after(monkeypatch):
    def answer(request):
        return httpx.Response(429, json={"error": "rate_limited"}, headers={"Retry-After": "40"})

    monkeypatch.setattr(CM, "TRANSPORT", httpx.MockTransport(answer))
    hq = CM.HQ("tgw-synthetic-fixture-key-0042", "https://gateway.acme.example/v1/gateway")
    with pytest.raises(CM.Refused) as refused:
        hq.heartbeat("m1")
    assert (refused.value.code, refused.value.status, refused.value.retry_after) == ("rate_limited", 429, 40)
    assert CM.retry_after("Wed, 21 Oct 2026 07:28:00 GMT") is None and CM.retry_after("-1") is None
