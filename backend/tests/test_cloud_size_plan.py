"""Cloud machine sizes the plan can start (backend/cloud_machines.py, Engineering #241): a size HQ marks as needing a
higher plan is listed with its reason, and the API refuses it for a bot and for the shared machine. HQ is the fake
client of backend/tests/helpers/cloud_machines.py."""

from backend import cloud_machines as CM
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.cloud_machines import SIZES, adopt, cloud  # noqa: F401  (the cloud fixture)


def unavailable(*names):
    return [{**s, "available": False, "reason": "Needs a higher plan"} if s["name"] in names else s for s in SIZES]


def offering(cloud, *names):
    """HQ marks these sizes unavailable for the company's plan; the next look reads it."""
    cloud.hq.sizes = unavailable(*names)
    cloud.manager.synced = None
    cloud.tick()


def test_an_unavailable_size_is_listed_with_its_reason_and_the_api_refuses_it_for_a_bot_and_the_shared_machine(cloud):
    offering(cloud, "xlarge")
    listed = get(cloud.api, "cloud-machines")["sizes"]
    assert [(s["name"], s.get("available", True), s.get("reason")) for s in listed] == [
        ("small", True, None),
        ("default", True, None),
        ("large", True, None),
        ("xlarge", False, "Needs a higher plan"),
    ]
    adopt(cloud)
    refused = cloud.api.post("/api/v2/bots/ops/cloud-machine", json={"size": "xlarge"}, headers=headers())
    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "size_unavailable" and "needs a higher plan" in error["detail"].lower()
    assert error["available"] == ["small", "default", "large"] and error["reason"] == "Needs a higher plan"
    assert cloud.row()["size"] == "default"  # unchanged
    assert post(cloud.api, "bots/ops/cloud-machine", {"size": "large"})["cloud_machine"]["size"] == "large"
    shared = cloud.api.post("/api/v2/cloud-machines/shared", json={"size": "xlarge"}, headers=headers())
    assert shared.status_code == 422 and shared.json()["error"]["code"] == "size_unavailable"
    assert cloud.row(CM.SHARED)["size"] == "large"  # unchanged
