"""Compute providers (backend/cloud_machines_cluster.py): where the next cloud machine is made, what HQ is told, and
the promise that a company with no policy, and every machine it has, stays on Boat."""

import json

import pytest

from backend import bot_settings as BS, cloud_machines as CM, placement
from backend.store import H
from backend.tests.helpers.api import get, post
from backend.tests.helpers.cloud_machines import SIZES, adopt, enrolled, events, work
from backend.tests.helpers.cloud_machines import cloud as cloud  # the fixture
from backend.tests.helpers.cloud_machines_shared import base_computer


def size(name, cpu, disk):
    return {**SIZES[0], "name": name, "cpu": cpu, "disk_gb": disk}


AGENT37 = {
    "id": "agent37",
    "label": "Agent37",
    "enabled": True,
    "runtimes": ["gvisor", "vm"],
    "sizes": [size("small", 2, 10), size("medium", 4, 20)],
}
AWS = {
    "id": "aws",
    "label": "AWS",
    "enabled": True,
    "runtimes": ["vm"],
    "sizes": [size("aws-medium", 4, 150), size("aws-large", 8, 150)],
}


def offer(cloud, *providers):
    cloud.hq.providers = list(providers)
    cloud.tick(61)  # HQ is listed again


def cluster(cloud, body, **kw):
    return post(cloud.api, "cloud-machines/cluster", body, **kw)


def sandboxes_first(cloud):
    """Agent37 offered by HQ, enabled, and the company's default."""
    offer(cloud, AGENT37, AWS)
    return cluster(cloud, {"default_provider": "agent37", "providers": {"agent37": {"enabled": True}}})["cluster"]


def created(cloud):
    """(key, size, provider) of every create HQ was asked for, in order."""
    asked = [call for call in cloud.hq.calls if call[0] == "create"]
    said = [o for o in cloud.hq.launch_options if "managed" not in o]
    told = [o.get("provider") for o in said] if len(said) == len(asked) else [None] * len(asked)
    return [(call[1], call[2], provider) for call, provider in zip(asked, told, strict=True)]


@pytest.fixture
def released(monkeypatch):
    """Every create carries an option, so `created` can pair each call with what it told HQ."""
    monkeypatch.setattr(CM, "runner_release", lambda: "9.9.9")


def test_without_a_policy_every_machine_is_boats_and_hq_is_told_nothing(cloud):
    offer(cloud, AGENT37, AWS)  # HQ offering more changes nothing until an admin enables it
    adopt(cloud, "ops", "own")
    adopt(cloud, "finance", "shared")
    work(cloud, "ops")
    work(cloud, "finance")
    cloud.tick()
    assert sorted(call[1:3] for call in cloud.hq.calls if call[0] == "create") == [
        (CM.SHARED, "large"),
        ("ops", "default"),
    ]
    assert not any({"provider", "runtime"} & set(options) for options in cloud.hq.launch_options)
    assert all(cloud.row(key)[column] is None for key in ("ops", CM.SHARED) for column in ("provider", "runtime"))
    said = get(cloud.api, "cloud-machines")
    assert said["cluster"]["default_provider"] == "boat"
    assert [(p["id"], p["enabled"], p["machines"]) for p in said["cluster"]["providers"]] == [
        ("boat", True, 2),
        ("agent37", False, 0),
        ("aws", False, 0),
    ]
    assert [(b["provider"], b["runtime"]) for b in said["shared"]["pool"]["bases"]] == [("boat", "vm")]


def test_a_sandbox_default_gives_a_light_bot_its_own_and_keeps_heavy_ones_on_the_boat_base(cloud, released):
    sandboxes_first(cloud)
    with cloud.store.transaction() as c:
        people = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        people["org_groups"] = {"engineering": {"name": "Engineering"}}
        CM.put_meta(c, "people", json.dumps(people))
        BS.update(c, "cpo", {"team": "engineering"})
        BS.update(c, "finance", {"template": "video-owner"})
        for bot in ("ops", "cpo", "finance"):
            assert placement.auto_place(c, cloud.execution, bot) is None
    assert [cloud.row(bot)["placement"] for bot in ("ops", "cpo", "finance")] == ["own", "shared", "shared"]
    work(cloud, "ops")
    work(cloud, "cpo")
    cloud.tick()
    assert sorted(created(cloud), key=str) == [(CM.SHARED, "large", None), ("ops", "small", "agent37")]
    assert cloud.hq.launch_options[[c[0] for c in created(cloud)].index("ops")]["runtime"] == "gvisor"
    ops = cloud.row("ops")
    assert (ops["provider"], ops["runtime"], ops["size"]) == ("agent37", "gvisor", "small")
    assert not CM.resizing(ops)  # the row asks for the size it was made at, so nothing restarts it
    assert get(cloud.api, "cloud-machines")["cluster"]["sandboxes"] == {
        "provider": "agent37",
        "runtime": "gvisor",
        "awake": 1,
        "asleep": 0,
        "total": 1,
    }


def test_changing_the_default_moves_no_machine_and_no_placement(cloud, released):
    enrolled(cloud)  # ops' own machine, on Boat, before the company chose anything
    adopt(cloud, "finance", "shared")
    before = cloud.row("ops")
    sandboxes_first(cloud)
    cloud.hq.calls.clear()
    cloud.tick()
    assert not {"create", "stop", "delete"} & set(cloud.hq.actions())
    after = cloud.row("ops")
    assert [after[k] for k in ("machine_id", "size", "provider")] == [before["machine_id"], "default", None]
    assert cloud.row("finance")["placement"] == "shared"
    # A live Boat machine is never called another provider's, and the sandbox's sizes are not offered for it.
    assert post(cloud.api, "bots/ops/cloud-machine", {"always_on": False})["cloud_machine"]["provider"] == "boat"
    post(cloud.api, "bots/ops/cloud-machine", {"size": "medium"}, expected=422)


def test_hq_taking_a_provider_back_sends_new_machines_to_boat(cloud, released):
    """An HQ that no longer knows the provider would make a Boat machine under another name."""
    sandboxes_first(cloud)
    post(cloud.api, "bots/ops/cloud-machine", {"provider": "agent37"})
    assert cloud.row("ops")["size"] == "small"
    cloud.hq.providers = None
    cloud.tick(61)
    work(cloud, "ops")
    cloud.tick()
    assert created(cloud) == [("ops", "default", None)]
    assert cloud.row("ops")["provider"] is None


def test_a_person_puts_one_bot_on_another_provider_and_back(cloud, released):
    offer(cloud, AGENT37, AWS)
    adopt(cloud, "ops", "shared")
    choose = lambda body, **kw: post(cloud.api, "bots/ops/cloud-machine", body, **kw)  # noqa: E731 - one call, named
    assert choose({"provider": "agent37"}, expected=409)["error"]["code"] == "provider_disabled"
    cluster(cloud, {"providers": {"agent37": {"enabled": True}}})
    choose({"provider": "moon"}, expected=422)
    choose({"provider": "agent37", "runtime": "firecracker"}, expected=422)
    choose({"provider": "agent37", "placement": "shared"}, expected=422)
    choose({"provider": "agent37"}, token="cara-test", expected=403)
    assert cloud.row("ops")["placement"] == "shared"  # nothing refused was half done
    said = choose({"provider": "agent37", "size": "medium"})["cloud_machine"]
    assert [said[k] for k in ("placement", "provider", "runtime", "size")] == ["own", "agent37", "gvisor", "medium"]
    work(cloud, "ops")
    cloud.tick()
    assert created(cloud) == [("ops", "medium", "agent37")]
    # Its disk is there: another provider is refused until that machine is deleted, and the same choice is no change.
    assert choose({"provider": "boat"}, expected=409)["error"]["code"] == "machine_exists"
    assert choose({"provider": "auto"}, expected=409)["error"]["code"] == "machine_exists"
    assert choose({"provider": "agent37"})["cloud_machine"]["size"] == "medium"
    with cloud.store.transaction() as c:
        CM.save(c, "ops", state="deleted")
    assert choose({"provider": "auto"})["cloud_machine"]["provider"] == "boat"
    assert (cloud.row("ops")["provider"], cloud.row("ops")["size"]) == (None, "default")
    changes = [json.loads(e["detail"]) for e in events(cloud, "cloud_machine.changed") if e["target"] == "ops"]
    assert changes[0]["provider"] == "agent37" and changes[-1]["provider"] is None


def test_the_shared_bases_follow_an_aws_default_and_overflow_stays_on_boat(cloud, released):
    offer(cloud, AWS)
    cluster(cloud, {"default_provider": "aws", "providers": {"aws": {"enabled": True, "size": "aws-medium"}}})
    adopt(cloud, "ops", "shared")
    work(cloud, "ops")
    cloud.tick()
    assert created(cloud) == [(CM.SHARED, "aws-medium", "aws")]
    with cloud.store.read() as c:
        assert CM.cluster.wanted(c, "_burst:1") == ("boat", "vm")
        # The CPU cap counts an AWS Base at its own size.
        assert CM.others_cpu(c, "ops") == 4
    assert get(cloud.api, "cloud-machines")["shared"]["pool"]["bases"][0]["provider"] == "aws"
    assert post(cloud.api, "cloud-machines/shared", {"size": "aws-large"})["shared"]["size"] == "aws-large"
    post(cloud.api, "cloud-machines/shared", {"size": "xlarge"}, expected=422)


def test_only_admins_change_the_cluster_and_it_must_hold_together(cloud):
    post(cloud.api, "cloud-machines/cluster", {"default_provider": "aws"}, token="cara-test", expected=403)
    # HQ does not offer it (an older one lists no providers at all).
    said = cluster(cloud, {"providers": {"agent37": {"enabled": True}}}, expected=409)
    assert said["error"]["code"] == "provider_unavailable"
    offer(cloud, AGENT37, AWS)
    for body in (
        {"default_provider": "agent37"},  # not enabled
        {"providers": {"boat": {"enabled": False}}},
        {"providers": {"boat": {"size": "xlarge"}}},
        {"providers": {"agent37": {"enabled": True, "size": "aws-large"}}},
        {"providers": {"aws": {"enabled": True, "runtime": "gvisor"}}},
        {"providers": {"moon": {"enabled": True}}},
        {"routing": {"docker_or_heavy_provider": "agent37"}},
        {"everything": True},
    ):
        cluster(cloud, body, expected=422)
    assert events(cloud, "cloud_machine.cluster_changed") == []
    sandboxes_first(cloud)
    cluster(cloud, {"providers": {"agent37": {"enabled": False}}}, expected=422)  # still the default
    cluster(cloud, {"default_provider": "agent37"})  # the same again is no change
    assert len(events(cloud, "cloud_machine.cluster_changed")) == 1
    back = cluster(cloud, {"default_provider": "boat", "providers": {"agent37": {"enabled": False}}})["cluster"]
    assert back["default_provider"] == "boat" and not back["providers"][1]["enabled"]


def test_an_unreadable_policy_is_boat_alone(cloud):
    offer(cloud, AGENT37)
    for stored in ("{", "[]", '{"default_provider":"agent37"}', '{"providers":{"agent37":7},"default_provider":[]}'):
        with cloud.store.transaction() as c:
            CM.put_meta(c, CM.cluster.CLUSTER_KEY, stored)
            assert CM.cluster.wanted(c, "ops", CM.row(c, "ops")) == ("boat", "vm")


def test_a_sandbox_bot_going_live_on_the_base_keeps_its_own_home(cloud):
    """A new bot starts on the shared machine, where its repository is built. That is not a choice of it."""
    sandboxes_first(cloud)
    base = base_computer(cloud, CM.SHARED, 80)
    with cloud.store.transaction() as c:
        placement.auto_place(c, cloud.execution, "ops")
        c.execute("UPDATE bots SET state='planned' WHERE id='ops'")
        CM.placed(c, "ops", base["runner_id"], "human:ana")
        assert CM.row(c, "ops")["placement"] == "own"
        c.execute("UPDATE bots SET state='active' WHERE id='ops'")
        CM.placed(c, "ops", base["runner_id"], "human:ana")  # a person moving a live bot there is one
        assert CM.row(c, "ops")["placement"] == "shared"
