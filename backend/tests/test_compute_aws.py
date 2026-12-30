"""The AWS provider against botocore's Stubber, which checks each request against AWS's own API model."""

import json
from dataclasses import replace
from datetime import datetime, timezone
from itertools import chain, repeat

import boto3
import pytest
from botocore.exceptions import ConnectTimeoutError
from botocore.stub import ANY, Stubber

from backend import compute_aws as aws
from backend.compute_provider import Refused, Resources, Started, Unknown

NEED = aws.Need(arch="x64", cpus=2, memory_gb=8, disk_gb=30)
ASKED = Resources(cpu_millis=2000, memory_bytes=8 * 2**30, disk_bytes=30 * 2**30)
EXTRAS = aws.ADDRESS_HOUR + 30 * aws.DISK_GB_HOUR
SETUP = aws.Setup("us-east-1", ("subnet-a",), "sg-1", "acme-ci")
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
        status = answer.get("status", 400)
        calls.add_client_error("run_instances", answer["code"], http_status_code=status, expected_params=asked)
    else:
        calls.add_response("run_instances", {"Instances": [instance(state="pending", InstanceLifecycle="spot")]}, asked)


def test_a_start_takes_the_cheapest_type_and_goes_to_the_next_when_aws_has_none(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", code="InsufficientInstanceCapacity")
    runs(calls, "m7a.large")
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Started(machine_id="i-1")


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("MaxSpotInstanceCountExceeded", "quota"),
        ("UnauthorizedOperation", "not_allowed"),
        ("RequestLimitExceeded", "busy"),
        ("InvalidBlockDeviceMapping", "rejected"),
    ],
)
def test_a_refusal_for_the_whole_account_tries_no_other_type(cloud, code, reason):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", code=code)
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Refused(reason=reason)


def test_an_answer_that_may_hide_a_machine_is_unknown_and_tries_nothing_else(cloud, monkeypatch):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", code="InternalError", status=500)
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Unknown()
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", code="IdempotentParameterMismatch")
    assert provider.start("job-2", aws.SPOT, ASKED, "echo hi") == Unknown()

    def lost(**_):
        raise ConnectTimeoutError(endpoint_url="https://ec2")

    calls.add_response("describe_instances", shown())
    monkeypatch.setattr(provider.ec2, "run_instances", lost)
    assert provider.start("job-3", aws.SPOT, ASKED, "echo hi") == Unknown()


@pytest.mark.parametrize("code", ["RequestLimitExceeded", "InsufficientInstanceCapacity"])
def test_a_refusal_of_a_repeated_launch_is_unknown_because_the_first_may_have_worked(cloud, code):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    again = {"RetryAttempts": 1}
    calls.add_client_error("run_instances", code, http_status_code=400, response_meta=again)
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Unknown()


def test_a_shortage_everywhere_gives_up_after_a_few_tries_in_different_zones(cloud):
    provider, calls, _ = cloud
    provider.setup = aws.Setup("us-east-1", ("a", "b", "c"), "sg-1", "acme-ci")
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    order = ["m6a.large", "m7a.large", "m7i.large", "m6i.large"]
    for type_, subnet in zip(order * 2, ["b", "c", "a", "b", "c", "a", "b", "c"], strict=True):
        runs(calls, type_, subnet, code="InsufficientInstanceCapacity")
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Refused(reason="no_room")


def clock(*times):
    """One time for each look, then the last one again."""
    return chain(times, repeat(times[-1])).__next__


def test_slow_answers_end_an_operation_in_time_for_the_next_lease_renewal(cloud):
    provider, calls, price_calls = cloud
    provider.clock = clock(0, 1, 2, 3, 21)
    spot_prices(calls)
    images(calls)
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Unknown()  # it may already have a machine
    calls.add_response("describe_instances", shown())
    provider.clock = clock(0, 1, 21)
    with pytest.raises(OSError):  # a list that is cut short is an error, never a shorter list
        provider.machines()
    types = aws.types_for(NEED)
    price_calls.add_response("get_products", {"PriceList": []})
    provider.clock = clock(0, 1, 21)
    assert len(types) > 1 and provider.price(aws.ON_DEMAND, ASKED) is None


def test_a_start_that_ran_out_of_time_between_tries_made_nothing(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    assert provider._cheapest(aws.SPOT, NEED)[0] and provider._image(
        "x64"
    )  # kept, so only the list and tries are asked
    runs(calls, "m6a.large", code="InsufficientInstanceCapacity")
    provider.clock = clock(0, 1, 2, 3, 21)
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Refused(reason="no_room")


def test_broken_access_is_refused_before_anything_is_asked_for(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    calls.add_client_error("describe_images", "AuthFailure")
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Refused(reason="not_allowed")


def test_a_type_the_region_does_not_sell_is_neither_tried_nor_priced(cloud):
    provider, calls, _ = cloud
    spot_prices(calls, {"m6i.large": "0.05"})
    quote = provider.price(aws.SPOT, ASKED)
    assert quote and quote.hourly_microusd == 50_000 + EXTRAS
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6i.large", code="InsufficientInstanceCapacity")
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Refused(reason="no_room")
    # A definite refusal has no ambiguous machine to wait for.
    calls.add_response("describe_instances", shown())
    runs(calls, "m6i.large")
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Started(machine_id="i-1")


def test_repeating_a_start_finds_its_machine_and_never_makes_another(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    ended = instance("i-0", "job-1", "terminated")
    calls.add_response("describe_instances", shown(instance("i-other", "job-2"), ended, instance("i-1", "job-1")))
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Started(machine_id="i-1")
    calls.add_response("describe_instances", shown(ended))
    assert provider.start("job-1", aws.SPOT, ASKED, "echo hi") == Started(machine_id="i-0")


def test_a_machine_ends_itself_and_its_request_is_the_same_each_time():
    provider = aws.Aws(None, None, SETUP)
    args = ("job-1", aws.SPOT, "m6a.large", "subnet-a", "ami-1", NEED, aws.user_data("echo hi", 45), 60_000)
    asked = provider._request(*args)
    assert asked == provider._request(*args)
    assert asked["InstanceInitiatedShutdownBehavior"] == "terminate"
    assert asked["UserData"].splitlines()[1] == "shutdown -P +45"
    other = provider._request("job-2", *args[1:])
    assert other["ClientToken"] != asked["ClientToken"]
    assert "InstanceMarketOptions" not in provider._request("job-1", aws.ON_DEMAND, *args[2:])


def test_an_ended_machine_costs_what_it_ran_and_one_with_no_rate_says_so(cloud):
    provider, calls, _ = cloud
    provider.now = lambda: LAUNCHED.timestamp() + 40 * 60
    why = "User initiated (2026-12-22 00:30:00 GMT)"
    ended, no_time = instance("i-2", state="terminated", StateTransitionReason=why), instance("i-3", state="terminated")
    for one in (ended, no_time):
        one["Tags"].append({"Key": aws.RATE_TAG, "Value": "60000"})
    calls.add_response("describe_instances", shown(instance(), ended, no_time, instance("i-4", state="terminated")))
    found = [(one.state, one.charge_microusd) for one in provider.machines()]
    assert found == [("running", None), ("stopped", 30_000), ("stopped", 40_000), ("stopped", None)]


def test_a_machine_still_there_after_its_time_is_ended_and_its_whole_life_is_charged(cloud):
    provider, calls, _ = cloud
    provider.now = lambda: LAUNCHED.timestamp() + 4 * 3600
    end = {"InstanceIds": ["i-1", "i-2"]}
    disk_left = instance("i-2", state="stopped")
    for _ in range(2):  # a failed end is tried again with the next list
        calls.add_response("describe_instances", shown(instance(), disk_left, instance("i-3", state="terminated")))
        calls.add_client_error("terminate_instances", "InternalError", http_status_code=500, expected_params=end)
        assert [one.state for one in provider.machines()] == ["running", "stopping", "stopped"]
    gone = instance(state="terminated", StateTransitionReason="User initiated (2026-12-22 04:00:00 GMT)")
    gone["Tags"].append({"Key": aws.RATE_TAG, "Value": "60000"})
    calls.add_response("describe_instances", shown(gone))
    assert provider.machines()[0].charge_microusd == 240_000


class SharedAccount:
    """EC2 with every company's machines in it. A list gives the ones whose tags pass all its filters, as AWS does."""

    def __init__(self):
        self.machines, self.ended = [], []

    def add(self, provider, id_):
        args = (aws.SPOT, "m6a.large", "subnet-a", "ami-1", NEED, "", 60_000)
        asked = provider._request("job-1", *args)
        self.machines.append(instance(id_) | {"Tags": asked["TagSpecifications"][0]["Tags"]})
        return asked["ClientToken"]

    def get_paginator(self, _):
        return self

    def paginate(self, Filters):
        def passes(tags, one):
            name = one["Name"].removeprefix("tag:")
            return one["Values"][0] in tags if name == "tag-key" else tags.get(name) in one["Values"]

        tagged = [(one, {tag["Key"]: tag["Value"] for tag in one["Tags"]}) for one in self.machines]
        yield shown(*(one for one, tags in tagged if all(passes(tags, wanted) for wanted in Filters)))

    def terminate_instances(self, InstanceIds):
        self.ended += InstanceIds


def test_two_companies_in_one_account_never_see_or_end_each_others_machines():
    """Acme's machines live 30 minutes and Bolt's two hours. After an hour only Acme's is late."""
    account = SharedAccount()
    acme, bolt = (
        aws.Aws(account, None, replace(SETUP, owner=owner, most_minutes=most), now=lambda: LAUNCHED.timestamp() + 3600)
        for owner, most in (("acme-ci", 30), ("bolt-ci", 120))
    )
    assert account.add(acme, "i-acme") != account.add(bolt, "i-bolt")  # one token would give both the same machine
    assert [one.machine_id for one in bolt.machines()] == ["i-bolt"] and account.ended == []
    assert [one.machine_id for one in acme.machines()] == ["i-acme"] and account.ended == ["i-acme"]


def test_a_list_or_a_stop_that_aws_did_not_answer_is_an_error_and_never_an_empty_list(cloud):
    provider, calls, _ = cloud
    calls.add_client_error("describe_instances", "InternalError", http_status_code=500)
    with pytest.raises(OSError):
        provider.machines()
    calls.add_client_error("terminate_instances", "InternalError", http_status_code=500)
    with pytest.raises(OSError):
        provider.stop("i-1", "job-1")
    calls.add_client_error("terminate_instances", "InvalidInstanceID.NotFound")
    assert provider.stop("i-1", "job-1") is None


def test_the_quote_covers_the_dearest_type_for_the_longest_life_and_is_none_without_a_price(cloud):
    provider, calls, price_calls = cloud
    types = aws.types_for(NEED)[: aws.MOST_TYPES]
    spot_prices(calls, dict.fromkeys(types, "0.03") | {types[0]: "0.05"})
    quote = provider.price(aws.SPOT, ASKED)
    assert quote and quote.hourly_microusd == 50_000 + EXTRAS
    assert quote.max_charge_microusd >= quote.hourly_microusd * provider.setup.most_minutes / 60
    for _ in aws.types_for(NEED):
        terms = {"OnDemand": {"a": {"priceDimensions": {"b": {"pricePerUnit": {"USD": "0.1008000000"}}}}}}
        price_calls.add_response("get_products", {"PriceList": [json.dumps({"terms": terms})]})
    quote = provider.price(aws.ON_DEMAND, ASKED)
    assert quote and quote.hourly_microusd == 100_800 + EXTRAS
    calls.add_client_error("describe_spot_price_history", "InternalError")
    assert provider.price("spot:arm64", ASKED) is None
    assert provider.price("spot:arm64", ASKED) is None  # coalesced after a failed price lookup


def test_types_fit_the_job():
    families = {"m8i", "m8i-flex", "m7i", "m7i-flex", "m7a", "m6i", "m6a", "r7i", "r6i"}
    assert set(aws.types_for(NEED)) == {f"{family}.large" for family in families}
    assert aws.types_for(aws.Need("arm64", 3, 8, 30))[0] in {"c8g.xlarge", "c7g.xlarge", "c6g.xlarge"}
    assert aws.types_for(aws.Need("x64", 64, 8, 30)) == []


def test_a_faster_machine_comes_first_when_it_costs_a_little_more(cloud):
    provider, calls, _ = cloud
    spot_prices(calls, {"m6a.large": "0.040", "m7i-flex.large": "0.044", "m8i.large": "0.060"})
    assert provider._cheapest(aws.SPOT, NEED)[0] == ["m7i-flex.large", "m6a.large", "m8i.large"]


def test_what_can_never_start_is_refused_before_aws_is_asked(cloud):
    provider, *_ = cloud
    big = provider.start("job-1", aws.SPOT, ASKED, "x" * aws.USER_DATA_MOST)
    assert big == Refused(reason="boot_too_large")
    assert provider.start("job-1", "reserved", ASKED, "echo hi") == Refused(reason="bad_setup")


def test_throttled_inventory_does_not_rule_out_the_market(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)
    calls.add_client_error("describe_instances", "RequestLimitExceeded")
    assert provider.start("job-1", aws.SPOT, ASKED, "") == Unknown()


def test_spot_burst_spreads_the_cheapest_type_across_subnets_and_leaves_on_demand_alone(cloud):
    provider, calls, _ = cloud
    provider.setup = replace(SETUP, subnets=("a", "b", "c"))
    spot_prices(calls)
    images(calls)
    for request, subnet in [("job-1", "b"), ("job-2", "c"), ("job-4", "a")]:
        calls.add_response("describe_instances", shown())
        runs(calls, "m6a.large", subnet)
        assert isinstance(provider.start(request, aws.SPOT, ASKED, ""), Started)
        assert next(iter(provider._choices(request, aws.ON_DEMAND, ["m6a.large"]))) == ("m6a.large", "a")


def test_recent_spot_reclaim_and_capacity_refusal_only_deprioritize_the_affected_choices(cloud):
    provider, calls, _ = cloud
    spot_prices(calls)
    images(calls)

    def ended(kind, reason):
        return instance(
            "i-old-" + kind,
            "old",
            "terminated",
            InstanceType=kind,
            SubnetId="subnet-a",
            InstanceLifecycle="spot",
            StateReason={"Code": reason},
            StateTransitionReason="Stopped (2026-12-22 00:00:00 GMT)",
        )

    inventory = shown(
        ended("m6a.large", "Server.SpotInstanceTermination"), ended("m7a.large", "Client.UserInitiatedShutdown")
    )
    calls.add_response("describe_instances", inventory)
    runs(calls, "m7a.large", code="InsufficientInstanceCapacity")
    runs(calls, "m7i.large")
    assert isinstance(provider.start("job-1", aws.SPOT, ASKED, ""), Started)
    for request, elapsed, expected in [
        ("job-2", 20, "m7i.large"),
        ("job-3", 301, "m7a.large"),
        ("job-4", 3601, "m6a.large"),
    ]:
        provider.now = lambda seconds=elapsed: LAUNCHED.timestamp() + seconds
        if elapsed > 3600:
            spot_prices(calls)
            images(calls)
        calls.add_response("describe_instances", inventory)
        runs(calls, expected)
        assert isinstance(provider.start(request, aws.SPOT, ASKED, ""), Started)


def test_a_reclaim_in_one_subnet_keeps_the_cheapest_type_in_its_other_zone(cloud):
    provider, calls, _ = cloud
    provider.setup = replace(SETUP, subnets=("a", "b", "c"))
    spot_prices(calls)
    images(calls)
    lost = instance(
        "i-old",
        "other",
        "terminated",
        SubnetId="b",
        InstanceLifecycle="spot",
        StateReason={"Code": "Server.SpotInstanceTermination"},
    )
    calls.add_response("describe_instances", shown(lost))
    runs(calls, "m6a.large", "c")
    assert isinstance(provider.start("job-1", aws.SPOT, ASKED, ""), Started)


def test_unknown_start_cannot_change_zones_before_its_machine_becomes_visible(cloud):
    provider, calls, _ = cloud
    provider.setup = replace(SETUP, subnets=("a", "b", "c"))
    spot_prices(calls)
    images(calls)
    calls.add_response("describe_instances", shown())
    runs(calls, "m6a.large", "b", code="InsufficientInstanceCapacity")
    runs(calls, "m7a.large", "c", code="InternalError", status=500)
    assert provider.start("job-1", aws.SPOT, ASKED, "") == Unknown()
    calls.add_response("describe_instances", shown())
    assert provider.start("job-1", aws.SPOT, ASKED, "") == Unknown()
    calls.add_response("describe_instances", shown(instance("i-existing", "job-1")))
    assert provider.start("job-1", aws.SPOT, ASKED, "") == Started(machine_id="i-existing")


def test_production_spot_client_tries_another_pool_on_a_server_shortage(monkeypatch):
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    provider = aws.Aws.connect(SETUP)
    assert provider.spot_ec2.meta.config.retries["total_max_attempts"] == 1
    assert provider.ec2.meta.config.retries["total_max_attempts"] == 2
    with Stubber(provider.ec2) as inventory, Stubber(provider.spot_ec2) as launches:
        spot_prices(inventory)
        images(inventory)
        inventory.add_response("describe_instances", shown())
        runs(launches, "m6a.large", code="InsufficientInstanceCapacity", status=500)
        runs(launches, "m7a.large")
        assert provider.start("job-1", aws.SPOT, ASKED, "") == Started(machine_id="i-1")
        launches.assert_no_pending_responses()


@pytest.mark.parametrize("status", ["marked-for-termination", "instance-terminated-no-capacity"])
def test_a_machine_we_ended_after_its_reclaim_still_marks_its_zone(cloud, status, caplog):
    """Dec 30, 2026: r8g.large was taken back in one zone five times, and jobs kept starting there. The job failed on
    the two-minute notice, so we ended the machine first and EC2 said "user initiated"."""
    provider, calls, _ = cloud
    provider.setup = replace(SETUP, subnets=("a", "b", "c"))
    ended = instance(
        "i-old",
        "other",
        "terminated",
        SubnetId="b",
        InstanceLifecycle="spot",
        StateReason={"Code": "Client.UserInitiatedShutdown"},
    )
    reclaims = {"Filters": [{"Name": "status-code", "Values": aws.RECLAIMED}]}
    assert status in aws.RECLAIMED
    lost = {
        "InstanceId": "i-old",
        "LaunchSpecification": {"InstanceType": "m6a.large", "NetworkInterfaces": [{"SubnetId": "b"}]},
        "Status": {"Code": status, "UpdateTime": LAUNCHED},
    }
    calls.add_response("describe_instances", shown(ended))
    calls.add_response("describe_spot_instance_requests", {"SpotInstanceRequests": [lost]}, reclaims)
    provider.machines()
    # job-1 starts in "b" by itself (see the spreading test).
    assert next(iter(provider._choices("job-1", aws.SPOT, ["m6a.large"]))) == ("m6a.large", "c")
    # Another list within the minute does not ask again: an unexpected question would be logged.
    calls.add_response("describe_instances", shown(ended))
    provider.machines()
    assert not caplog.records
    # Seeing the same old event again does not make the hour longer.
    provider.now = lambda: LAUNCHED.timestamp() + 3601
    calls.add_response("describe_instances", shown())
    calls.add_response("describe_spot_instance_requests", {"SpotInstanceRequests": [lost]}, reclaims)
    provider.machines()
    assert next(iter(provider._choices("job-1", aws.SPOT, ["m6a.large"]))) == ("m6a.large", "b")


def test_machines_are_still_listed_without_the_permission_to_see_reclaims(cloud, caplog):
    provider, calls, _ = cloud
    provider.now = lambda: LAUNCHED.timestamp()
    calls.add_response("describe_instances", shown(instance()))
    calls.add_client_error("describe_spot_instance_requests", "UnauthorizedOperation", "secret", http_status_code=403)
    assert [one.machine_id for one in provider.machines()] == ["i-1"]
    assert "UnauthorizedOperation" in caplog.text and "secret" not in caplog.text
    # It asks again only after a longer wait.
    provider.now = lambda: LAUNCHED.timestamp() + 299
    calls.add_response("describe_instances", shown(instance()))
    provider.machines()
    assert len(caplog.records) == 1
