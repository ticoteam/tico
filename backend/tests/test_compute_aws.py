"""The AWS provider against botocore's Stubber, which checks each request against AWS's own API model."""

import json
from datetime import datetime, timezone

import boto3
import pytest
from botocore.exceptions import ConnectTimeoutError
from botocore.stub import ANY, Stubber

from backend import compute_aws as aws

NEED = aws.Need(arch="x64", cpus=2, memory_gb=8, disk_gb=30)
SETUP = aws.Setup("us-east-1", ("subnet-a",), "sg-1")
LAUNCHED = datetime(2026, 12, 22, tzinfo=timezone.utc)
PRICES = {"m7i.large": "0.04", "m7a.large": "0.03", "m6i.large": "0.05", "m6a.large": "0.02"}


def instance(id_="i-1", request="job-1", state="running", **more):
    tags = [{"Key": "ManagedBy", "Value": aws.MANAGED_BY}, {"Key": aws.REQUEST_TAG, "Value": request}]
    return {
        "InstanceId": id_,
        "InstanceType": "m6a.large",
        "State": {"Name": state},
        "LaunchTime": LAUNCHED,
        "Tags": tags,
        **more,
    }


def images(calls):
    """The newest image is neither first nor last."""
    made = {"ami-old": "2026-12-01", "ami-new": "2026-12-17", "ami-mid": "2026-12-09"}
    calls.add_response("describe_images", {"Images": [{"ImageId": i, "CreationDate": at} for i, at in made.items()]})


def shown(*instances):
    return {"Reservations": [{"Instances": list(instances)}]}


@pytest.fixture
def cloud():
    keys = {"region_name": "us-east-1", "aws_access_key_id": "test", "aws_secret_access_key": "test"}
    ec2, pricing = boto3.client("ec2", **keys), boto3.client("pricing", **keys)
    with Stubber(ec2) as calls, Stubber(pricing) as price_calls:
        provider = aws.Aws(ec2, pricing, SETUP, now=LAUNCHED.timestamp)
        yield provider, calls, price_calls
        calls.assert_no_pending_responses()
        price_calls.assert_no_pending_responses()


def spot_prices(calls, prices=PRICES):
    rows = [{"InstanceType": name, "SpotPrice": price} for name, price in prices.items()]
    calls.add_response("describe_spot_price_history", {"SpotPriceHistory": rows})


def runs(calls, type_, subnet="subnet-a", **answer):
    """One RunInstances of `type_`: an instance back, or `code` refused."""
    asked = dict.fromkeys(
        (
            "ImageId MinCount MaxCount ClientToken UserData SubnetId SecurityGroupIds InstanceInitiatedShutdownBehavior "
            "MetadataOptions BlockDeviceMappings TagSpecifications InstanceMarketOptions"
        ).split(),
        ANY,
    )
    asked |= {"InstanceType": type_, "SubnetId": subnet, "ImageId": "ami-new"}
    if "code" in answer:
        calls.add_client_error("run_instances", answer["code"], expected_params=asked)
    else:
        calls.add_response("run_instances", {"Instances": [instance(state="pending", InstanceLifecycle="spot")]}, asked)


def test_a_start_takes_the_cheapest_type_and_goes_to_the_next_when_aws_has_none(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", code="InsufficientInstanceCapacity")
    runs(calls, "m7a.large")
    started = provider.start("job-1", aws.SPOT, NEED, "echo hi")
    assert isinstance(started, aws.Started)
    assert (started.machine.state, started.machine.market) == ("starting", aws.SPOT)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("MaxSpotInstanceCountExceeded", "quota"),
        ("UnauthorizedOperation", "not_allowed"),
        ("RequestLimitExceeded", "busy"),
    ],
)
def test_a_refusal_for_the_whole_account_tries_no_other_type(cloud, code, reason):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", code=code)
    assert provider.start("job-1", aws.SPOT, NEED, "echo hi") == aws.Refused(reason)


def test_an_answer_that_may_hide_a_machine_is_unknown_and_tries_nothing_else(cloud, monkeypatch):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", code="InternalError")
    assert provider.start("job-1", aws.SPOT, NEED, "echo hi") == aws.Unknown()

    def lost(**_):
        raise ConnectTimeoutError(endpoint_url="https://ec2")

    calls.add_response("describe_instances", shown())
    monkeypatch.setattr(provider.ec2, "run_instances", lost)
    assert provider.start("job-1", aws.SPOT, NEED, "echo hi") == aws.Unknown()


def test_a_shortage_everywhere_gives_up_after_a_few_tries_in_different_zones(cloud):
    provider, calls, _ = cloud
    provider.setup = aws.Setup("us-east-1", ("a", "b", "c"), "sg-1")
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    order = ["m6a.large", "m7a.large", "m7i.large", "m6i.large"]
    for type_, subnet in zip(order * 2, ["a", "b", "c", "a", "b", "c", "a", "b"], strict=True):
        runs(calls, type_, subnet, code="InsufficientInstanceCapacity")
    assert provider.start("job-1", aws.SPOT, NEED, "echo hi") == aws.Refused("no_room")


def test_broken_access_is_refused_before_anything_is_asked_for(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    calls.add_client_error("describe_images", "AuthFailure")
    assert provider.start("job-1", aws.SPOT, NEED, "echo hi") == aws.Refused("not_allowed")


def test_a_type_the_region_does_not_sell_is_neither_tried_nor_priced(cloud):
    provider, calls, _ = cloud
    spot_prices(calls, {"m6i.large": "0.05"})
    assert provider.price(aws.SPOT, NEED) == 50_000
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6i.large", code="InsufficientInstanceCapacity")
    assert provider.start("job-1", aws.SPOT, NEED, "echo hi") == aws.Refused("no_room")


def test_repeating_a_start_finds_its_machine_and_never_makes_another(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown(instance("i-other", "job-2"), instance("i-1", "job-1")))
    again = provider.start("job-1", aws.SPOT, NEED, "echo hi")
    assert isinstance(again, aws.Started) and again.machine.id == "i-1"
    calls.add_response("describe_instances", shown(instance(state="terminated")))
    assert provider.start("job-1", aws.SPOT, NEED, "echo hi") == aws.Refused("ended")


def test_a_machine_ends_itself_and_its_request_is_the_same_each_time():
    provider = aws.Aws(None, None, SETUP)
    args = ("job-1", aws.SPOT, "m6a.large", "subnet-a", "ami-1", NEED, aws.user_data("echo hi"))
    asked = provider._request(*args)
    assert asked == provider._request(*args)
    assert asked["InstanceInitiatedShutdownBehavior"] == "terminate"
    assert asked["UserData"].splitlines()[1] == f"shutdown -P +{aws.MAX_LIFE_MIN}"
    other = provider._request("job-2", *args[1:])
    assert other["ClientToken"] != asked["ClientToken"]
    assert "InstanceMarketOptions" not in provider._request("job-1", aws.ON_DEMAND, *args[2:])


def test_machines_says_when_aws_took_a_spot_machine_back(cloud):
    provider, calls, _ = cloud
    taken = instance("i-2", state="terminated", InstanceLifecycle="spot", StateReason={"Code": aws.RECLAIMED})
    calls.add_response("describe_instances", shown(instance(), taken))
    first, second = provider.machines()
    assert (first.state, first.reclaimed) == ("running", False)
    assert (second.state, second.reclaimed) == ("gone", True)


def test_stopping_a_machine_that_is_gone_is_fine(cloud):
    provider, calls, _ = cloud
    calls.add_client_error("terminate_instances", "InvalidInstanceID.NotFound")
    provider.stop("i-1")


def test_the_price_is_the_most_a_start_could_cost_and_none_when_aws_gives_none(cloud):
    provider, calls, price_calls = cloud
    types = aws.types_for(NEED)
    spot_prices(calls, dict.fromkeys(types, "0.03") | {types[0]: "0.05"})
    assert provider.price(aws.SPOT, NEED) == 50_000
    for _ in types:
        terms = {"OnDemand": {"a": {"priceDimensions": {"b": {"pricePerUnit": {"USD": "0.1008000000"}}}}}}
        price_calls.add_response("get_products", {"PriceList": [json.dumps({"terms": terms})]})
    assert provider.price(aws.ON_DEMAND, NEED) == 100_800
    calls.add_client_error("describe_spot_price_history", "InternalError")
    assert provider.price(aws.SPOT, aws.Need("arm64", 4, 8, 30)) is None


def test_types_fit_the_job():
    assert set(aws.types_for(NEED)) == {"m7i.large", "m7a.large", "m6i.large", "m6a.large", "r7i.large", "r6i.large"}
    assert aws.types_for(aws.Need("arm64", 3, 8, 30))[0] in {"c8g.xlarge", "c7g.xlarge", "c6g.xlarge"}
    assert aws.types_for(aws.Need("x64", 64, 8, 30)) == []


def test_a_boot_script_over_the_limit_is_refused():
    with pytest.raises(ValueError, match="16 KB"):
        aws.user_data("x" * aws.USER_DATA_MOST)
