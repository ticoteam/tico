"""AWS as a compute provider: Spot and on-demand machines in the owner's own account.

A machine here does one job and is gone. An entry's `profile` is the market, "spot" or "on-demand", with ":arm64" added
for Arm. A start goes through the best-value types that fit while AWS says it has none.

A machine ends itself: shutting down terminates it, and it shuts down after `Setup.most_minutes`. A job with root can
cancel that, so listing the machines also ends one that is still there after its time.
EC2 can show a new machine late, or two for one request; the compute service keeps the oldest and stops the rest.
Boot data can hold a one-use secret, so it is never logged, and neither are AWS's messages.
"""

import hashlib
import logging
import math
import re
import time
from threading import Lock, local
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import islice
from typing import Any, Literal, cast

from .compute_provider import Instance, Quote, Refused, Resources, Started, Unknown

log = logging.getLogger(__name__)

Market = Literal["spot", "on-demand"]
SPOT, ON_DEMAND = "spot", "on-demand"
MANAGED_BY = "tico-compute"
OWNER_TAG = "tico-owner"
REQUEST_TAG = "tico-request"
RATE_TAG = "tico-rate"  # what an hour of this machine costs, so its bill can be worked out once it is gone
STOP_MIN = 10  # from the deadline to the end of the bill
IMAGE_GB = 30
# Millionths of a dollar for an hour, in us-east-1: a public IPv4 address, and one GB of gp3 disk ($0.08 a month).
ADDRESS_HOUR, DISK_GB_HOUR = 5_000, 110
# A Spot request when AWS takes the machine back: the two-minute notice, then how it ended. The notice counts by itself,
# because the end can also read "by-user" when we end the machine first.
RECLAIMED = ["marked-for-termination"] + [
    "instance-terminated-" + why for why in ("no-capacity", "capacity-oversubscribed", "by-price", "by-service")
]
AVOID_FOR_S = 3600  # how long a type in one subnet is a last resort after AWS took one back
LOOK_FOR_RECLAIMS_S, LOOK_AGAIN_S = 60, 300  # the second after AWS did not answer, so it cannot keep slowing the list
MOST_TYPES, MOST_TRIES = 6, 8  # a try takes about a second
PRICE_FOR_S = 600
# An operation asks AWS nothing new after ASK_FOR_S, and one call takes 23 seconds at most (`connect`), so none lasts
# longer than 43. Concurrent requests must never extend each other's deadline.
ASK_FOR_S = 20
IMAGE_FOR_S = 3600
USER_DATA_MOST = 16_384  # EC2's limit, before base64

# Public Ubuntu 24.04 images close to GitHub's own, with its runner in /home/runner. The recipe is open source (MIT):
# github.com/runs-on/runner-images-for-aws. Only the newest two are kept, so an image is found by name, never by ID.
IMAGE_OWNER = "135269210855"
IMAGE_NAMES = {arch: f"runs-on-v2.2-ubuntu24-full-{arch}-*" for arch in ("x64", "arm64")}

# A family's memory for each CPU, in GiB. Sizes double from `large` (2 CPUs).
FAMILIES = {
    "x64": {
        **{"m8i": 4, "m8i-flex": 4, "m7i": 4, "m7i-flex": 4, "m7a": 4, "m6i": 4, "m6a": 4},
        **{"c7i": 2, "c7i-flex": 2, "c7a": 2, "c6i": 2, "c6a": 2, "r7i": 8, "r6i": 8},
    },
    "arm64": {"m8g": 4, "m7g": 4, "m6g": 4, "c8g": 2, "c7g": 2, "c6g": 2, "r8g": 8, "r7g": 8},
}
# How much a CPU of each generation gets done, so a newer one may cost more by the hour. A test suite that took 59 s on
# m6a took 50 s on m7i-flex.
SPEED = {"6": 1.0, "7": 1.2, "8": 1.4}
SIZES = {2: "large", 4: "xlarge", 8: "2xlarge", 16: "4xlarge"}

# Another type or zone may still work after these.
NO_ROOM = {"InsufficientInstanceCapacity", "Unsupported", "InsufficientFreeAddressesInSubnet", "SpotMaxPriceTooLow"}
# These hold for the whole account, so no other type is tried.
REFUSED = {
    "VcpuLimitExceeded": "quota",
    "InstanceLimitExceeded": "quota",
    "MaxSpotInstanceCountExceeded": "quota",
    "RequestLimitExceeded": "busy",
    "UnauthorizedOperation": "not_allowed",
    "AuthFailure": "not_allowed",
    "ExpiredToken": "not_allowed",
    "RequestExpired": "not_allowed",
    "OptInRequired": "not_allowed",
    "InvalidAMIID.NotFound": "bad_setup",
    "InvalidAMIID.Unavailable": "bad_setup",
    "InvalidSubnetID.NotFound": "bad_setup",
    "InvalidGroup.NotFound": "bad_setup",
}
# In AWS's own "stopped" the disk still costs money, so only a terminated machine has ended.
STATES = {"pending": "starting", "running": "running", "terminated": "stopped"}


@dataclass(frozen=True)
class Need:
    arch: str
    cpus: int
    memory_gb: int
    disk_gb: int


@dataclass(frozen=True)
class Setup:
    """Where machines run and what they start from. `image_names` is the name pattern for each arch.

    `owner` names one compute service and never changes. Services can share an AWS account: each lists and ends only the
    machines with its own name, so two of them with the same name would end each other's.
    """

    region: str
    subnets: tuple[str, ...]
    security_group: str
    owner: str
    instance_profile: str = ""
    image_owner: str = IMAGE_OWNER
    image_names: dict[str, str] = field(default_factory=IMAGE_NAMES.copy)
    most_minutes: int = 120  # a machine's longest life; the daily limit holds this much until the machine ends


def types_for(need: Need) -> list[str]:
    """The instance types that fit, the closest fit in memory first."""
    fits = []
    for cpus, size in SIZES.items():
        if cpus < need.cpus:
            continue
        for family, per_cpu in FAMILIES.get(need.arch, {}).items():
            if cpus * per_cpu >= need.memory_gb:
                fits.append((cpus, cpus * per_cpu, f"{family}.{size}"))
        if fits:  # a bigger machine costs more and is no likelier to be free
            break
    return [name for _, _, name in sorted(fits, key=lambda fit: fit[:2])]


def user_data(boot: str, most_minutes: int) -> str:
    """`boot` is a shell script. The deadline is set first, so a script that hangs still ends the machine."""
    return f"#!/bin/bash\nshutdown -P +{most_minutes}\n{boot}\n"


@dataclass
class Aws:
    ec2: Any
    pricing: Any  # the Price List API, which AWS serves from us-east-1
    setup: Setup
    now: Callable[[], float] = time.time
    clock: Callable[[], float] = time.monotonic
    settle_seconds: int = 60
    spot_ec2: Any = field(default=None, repr=False)
    _image_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)
    _price_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)
    _spot_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)
    _spot_pending: dict[str, float] = field(default_factory=dict, init=False, repr=False, compare=False)
    _spot_retry_at: dict[tuple[str, str], float] = field(default_factory=dict, init=False, repr=False, compare=False)
    _look_at: float = field(default=-math.inf, init=False, repr=False, compare=False)
    _deadline: local = field(default_factory=local, init=False, repr=False, compare=False)
    _images: dict[str, tuple[float, str]] = field(default_factory=dict)
    _prices: dict[tuple[str, tuple[str, ...]], tuple[float, dict[str, int]]] = field(default_factory=dict)

    @classmethod
    def connect(cls, setup: Setup) -> "Aws":
        """With the AWS credentials this process has. A repeated call is safe: each launch has its own ClientToken."""
        import boto3
        from botocore.config import Config

        config = Config(
            max_pool_connections=24,
            connect_timeout=3,
            read_timeout=8,
            retries={"mode": "standard", "total_max_attempts": 2},
        )
        # InsufficientInstanceCapacity can be a 5xx. Let placement choose another
        # pool after a definite shortage. A transport failure still needs inventory.
        single = config.merge(Config(retries={"mode": "standard", "total_max_attempts": 1}))
        return cls(
            boto3.client("ec2", region_name=setup.region, config=config),
            boto3.client("pricing", region_name="us-east-1", config=config),
            setup,
            spot_ec2=boto3.client("ec2", region_name=setup.region, config=single),
        )

    def price(self, profile: str, resources: Resources) -> Quote | None:
        """None when AWS gives no price: with a daily limit set, do not rent what cannot be counted."""
        self._deadline.until = self.clock() + ASK_FOR_S
        asked = _asked(profile, resources)
        if not asked:
            return None
        market, need = asked
        types, prices = self._cheapest(market, need)
        dearest = max((prices[name] for name in types if name in prices), default=None)
        if dearest is None:
            return None
        rate = _rate(dearest, need)
        return Quote(
            hourly_microusd=rate,
            max_charge_microusd=_cost(rate, self._most_seconds()),
            expires_at=int(self.now()) + PRICE_FOR_S,
        )

    def start(self, request_id: str, profile: str, resources: Resources, boot: str) -> Started | Refused | Unknown:
        from botocore.exceptions import BotoCoreError, ClientError

        self._deadline.until = self.clock() + ASK_FOR_S
        asked, data = _asked(profile, resources), user_data(boot, self.setup.most_minutes)
        if len(data.encode()) > USER_DATA_MOST:
            return Refused(reason="boot_too_large")
        if not asked or not self.setup.subnets:
            return Refused(reason="bad_setup")
        market, need = asked
        types, prices = self._cheapest(market, need)
        if not types:
            return Refused(reason="no_fit")
        try:
            image = self._image(need.arch)
            made = [one for one in self._instances() if one.request_id == request_id]
        except ClientError as error:
            if _code(error) == "RequestLimitExceeded":
                return Unknown()
            return _refusal(error)
        except BotoCoreError:
            return Unknown()
        if made:
            oldest = min(made, key=lambda one: (one.state == "stopped", one.started_at or 0))
            return Started(machine_id=str(oldest.machine_id))
        if not image:
            return Refused(reason="bad_setup")
        if market == SPOT:
            # A second caller may race the inventory becoming consistent. Never
            # replan across zones during settlement: a different zone has a different
            # ClientToken. The durable ledger only polls after an unknown start.
            with self._spot_lock:
                now = self.now()
                self._spot_pending = {key: end for key, end in self._spot_pending.items() if end > now}
                if request_id in self._spot_pending:
                    return Unknown()
                self._spot_pending[request_id] = math.inf
        result = None
        try:
            result = self._launch(request_id, market, types, prices, image, need, data)
            return result
        finally:
            if market == SPOT:
                with self._spot_lock:
                    if isinstance(result, Refused):
                        del self._spot_pending[request_id]
                    else:
                        self._spot_pending[request_id] = self.now() + self.settle_seconds

    def _launch(
        self,
        request_id: str,
        market: Market,
        types: list[str],
        prices: dict[str, int],
        image: str,
        need: Need,
        data: str,
    ) -> Started | Refused | Unknown:
        from botocore.exceptions import BotoCoreError, ClientError

        client = self.spot_ec2 if market == SPOT and self.spot_ec2 is not None else self.ec2
        choices = self._choices(request_id, market, types)
        for attempt, (type_, subnet) in enumerate(islice(choices, MOST_TRIES)):
            if self.clock() >= self._deadline.until:
                return Refused(reason="no_room" if attempt else "busy")
            rate = _rate(prices[type_], need) if type_ in prices else None
            try:
                found = client.run_instances(
                    **self._request(request_id, market, type_, subnet, image, need, data, rate)
                )
            except ClientError as error:
                if error.response.get("ResponseMetadata", {}).get("RetryAttempts"):
                    return Unknown()  # the first call may have worked, even on a subsequent shortage
                if _code(error) in NO_ROOM:
                    if market == SPOT and _code(error) == "InsufficientInstanceCapacity":
                        self._avoid((type_, subnet), self.now() + 300)
                    continue
                return _refusal(error)
            except BotoCoreError:
                return Unknown()
            return Started(machine_id=found["Instances"][0]["InstanceId"])
        return Refused(reason="no_room")

    def _choices(self, request_id: str, market: str, types: list[str]) -> Iterable[tuple[str, str]]:
        """Spread first attempts across zones without changing the quoted set of types.

        The launch ID is random and stable across retries. A recently interrupted
        type in one subnet remains a last resort. An unrelated zone stays eligible.
        """
        subnets = self.setup.subnets
        if market != SPOT:
            return _spread(types, subnets)
        offset = int.from_bytes(hashlib.sha256(request_id.encode()).digest()[:8], "big") % len(subnets)
        rotated = subnets[offset:] + subnets[:offset]
        now = self.now()
        with self._spot_lock:
            retry_at = self._spot_retry_at.copy()
        # Prefer a healthy zone for the same cheapest type before paying for a different type.
        first = next((i for i, subnet in enumerate(rotated) if retry_at.get((types[0], subnet), 0) <= now), 0)
        rotated = rotated[first:] + rotated[:first]
        return sorted(_spread(types, rotated), key=lambda pair: retry_at.get(pair, 0) > now)

    def _avoid(self, pair: tuple[str, str], until: float) -> None:
        with self._spot_lock:
            self._spot_retry_at[pair] = max(self._spot_retry_at.get(pair, 0), until)

    def machines(self) -> list[Instance]:
        from botocore.exceptions import BotoCoreError, ClientError

        self._deadline.until = self.clock() + ASK_FOR_S
        try:
            found = self._instances()
        except (BotoCoreError, ClientError) as error:
            raise OSError("AWS did not list the machines") from error
        late = [str(one.machine_id) for one in found if one.state != "stopped" and self._is_late(one)]
        if late:
            try:
                self.ec2.terminate_instances(InstanceIds=late)
            except (BotoCoreError, ClientError):
                pass  # the next list tries again
        self._learn_reclaims()
        return found

    def _learn_reclaims(self) -> None:
        """What AWS took back, from the Spot requests. The machine itself says "user initiated" once the job's failure
        made us end it, which is before AWS does. Without the permission, starts only spread less well."""
        from botocore.exceptions import BotoCoreError, ClientError

        if self.now() < self._look_at:
            return
        self._look_at = self.now() + LOOK_FOR_RECLAIMS_S
        try:
            for page in self._pages(
                "describe_spot_instance_requests", Filters=[{"Name": "status-code", "Values": RECLAIMED}]
            ):
                for lost in page.get("SpotInstanceRequests", []):
                    self._learn_reclaim(lost)
        except (BotoCoreError, ClientError) as error:
            self._look_at = self.now() + LOOK_AGAIN_S
            why = _code(error) if isinstance(error, ClientError) else type(error).__name__
            log.warning("AWS did not say which Spot machines it took back: %s", why)

    def _learn_reclaim(self, lost: dict[str, Any]) -> None:
        asked = lost.get("LaunchSpecification", {})
        subnets = [asked.get("SubnetId"), *(one.get("SubnetId") for one in asked.get("NetworkInterfaces", []))]
        at = lost.get("Status", {}).get("UpdateTime")
        for subnet in self.setup.subnets:
            if at and subnet in subnets and "InstanceType" in asked:
                self._avoid((asked["InstanceType"], subnet), at.timestamp() + AVOID_FOR_S)

    def stop(self, machine_id: str, request_id: str) -> int | None:
        """The bill is known a little later, from `machines`: ending takes AWS about a minute."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            self.ec2.terminate_instances(InstanceIds=[machine_id])
        except ClientError as error:
            if _code(error) != "InvalidInstanceID.NotFound":
                raise OSError("AWS did not stop the machine") from error
        except BotoCoreError as error:
            raise OSError("AWS did not stop the machine") from error
        return None

    def _is_late(self, one: Instance) -> bool:
        return one.started_at is not None and self.now() - one.started_at > self._most_seconds()

    def _in_time(self) -> None:
        from botocore.exceptions import ReadTimeoutError

        if self.clock() >= getattr(self._deadline, "until", math.inf):
            raise ReadTimeoutError(endpoint_url="AWS")

    def _pages(self, call: str, **asked: Any) -> Iterator[dict[str, Any]]:
        self._in_time()
        for page in self.ec2.get_paginator(call).paginate(**asked):
            yield page
            self._in_time()

    def _instances(self) -> list[Instance]:
        pages = self._pages(
            "describe_instances",
            Filters=[
                {"Name": "tag:ManagedBy", "Values": [MANAGED_BY]},
                {"Name": f"tag:{OWNER_TAG}", "Values": [self.setup.owner]},
                {"Name": "tag-key", "Values": [REQUEST_TAG]},
            ],
        )
        return [self._instance(one) for page in pages for group in page["Reservations"] for one in group["Instances"]]

    def _instance(self, found: dict[str, Any]) -> Instance:
        tags = {tag["Key"]: tag["Value"] for tag in found.get("Tags", [])}
        state, began = STATES.get(found["State"]["Name"], "stopping"), found["LaunchTime"].timestamp()
        # Reuse the existing owner-scoped inventory. A user-initiated shutdown
        # says nothing about spare capacity. Never extend a dated event on every scan.
        if (
            found.get("InstanceLifecycle") == SPOT
            and found.get("StateReason", {}).get("Code")
            in ("Server.SpotInstanceTermination", "Server.SpotInstanceShutdown")
            and found.get("SubnetId") in self.setup.subnets
        ):
            pair = (found["InstanceType"], found["SubnetId"])
            ended = _ended(found.get("StateTransitionReason", ""))
            retry_at = ended + AVOID_FOR_S if ended else self.now() + 300
            self._avoid(pair, retry_at)
        charge = None
        if state == "stopped" and tags.get(RATE_TAG, "").isdecimal():
            ended = _ended(found.get("StateTransitionReason", "")) or min(self.now(), began + self._most_seconds())
            charge = _cost(int(tags[RATE_TAG]), max(ended - began, 60))  # AWS bills a minute at least
        return Instance(
            request_id=tags[REQUEST_TAG],
            machine_id=found["InstanceId"],
            state=cast(Any, state),
            market=SPOT if found.get("InstanceLifecycle") == "spot" else ON_DEMAND,
            started_at=int(began),
            charge_microusd=charge,
        )

    def _most_seconds(self) -> int:
        return (self.setup.most_minutes + STOP_MIN) * 60

    def _cheapest(self, market: str, need: Need) -> tuple[list[str], dict[str, int]]:
        """The types a start tries, the least money for the work first. One with no price is not sold in this region, unless AWS gave no prices at all."""
        types = types_for(need)
        prices = self._priced(market, types)
        ranked = sorted((name for name in types if name in prices), key=lambda name: prices[name] / SPEED[name[1]])
        return (ranked or types)[:MOST_TYPES], prices

    def _image(self, arch: str) -> str | None:
        with self._image_lock:
            return self._cached_image(arch)

    def _cached_image(self, arch: str) -> str | None:
        """The newest image. A failed look-up uses the one found before."""
        from botocore.exceptions import BotoCoreError, ClientError

        kept, at = self._images.get(arch), self.now()
        if arch not in self.setup.image_names or (kept and at - kept[0] < IMAGE_FOR_S):
            return kept[1] if kept else None
        filters = [
            {"Name": "name", "Values": [self.setup.image_names[arch]]},
            {"Name": "state", "Values": ["available"]},
        ]
        try:
            self._in_time()
            found = self.ec2.describe_images(Owners=[self.setup.image_owner], Filters=filters)["Images"]
        except (BotoCoreError, ClientError):
            if kept:
                return kept[1]
            raise
        if not found:
            return None
        newest = max(found, key=lambda one: one["CreationDate"])["ImageId"]
        self._images[arch] = (at, newest)
        return newest

    def _request(
        self, request: str, market: str, type_: str, subnet: str, image: str, need: Need, data: str, rate: int | None
    ) -> dict[str, Any]:
        tags = [
            {"Key": "Name", "Value": MANAGED_BY},
            {"Key": "ManagedBy", "Value": MANAGED_BY},
            {"Key": OWNER_TAG, "Value": self.setup.owner},
            {"Key": REQUEST_TAG, "Value": request},
        ]
        if rate is not None:
            tags.append({"Key": RATE_TAG, "Value": str(rate)})
        asked: dict[str, Any] = {
            "ImageId": image,
            "InstanceType": type_,
            "MinCount": 1,
            "MaxCount": 1,
            "ClientToken": hashlib.sha256(
                f"{self.setup.owner}/{request}/{market}/{type_}/{subnet}".encode()
            ).hexdigest(),
            "UserData": data,
            "SubnetId": subnet,
            "SecurityGroupIds": [self.setup.security_group],
            "InstanceInitiatedShutdownBehavior": "terminate",
            "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
            "BlockDeviceMappings": [
                {
                    "DeviceName": "/dev/sda1",
                    "Ebs": {
                        "VolumeSize": need.disk_gb,
                        "VolumeType": "gp3",
                        "Encrypted": True,
                        "DeleteOnTermination": True,
                    },
                }
            ],
            "TagSpecifications": [{"ResourceType": kind, "Tags": tags} for kind in ("instance", "volume")],
        }
        if self.setup.instance_profile:
            asked["IamInstanceProfile"] = {"Name": self.setup.instance_profile}
        if market == SPOT:
            asked["InstanceMarketOptions"] = {
                "MarketType": "spot",
                "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"},
            }
        return asked

    def _priced(self, market: str, types: list[str]) -> dict[str, int]:
        with self._price_lock:
            return self._cached_prices(market, types)

    def _cached_prices(self, market: str, types: list[str]) -> dict[str, int]:
        """Prices are kept for PRICE_FOR_S. Without them a start still works, in the order of `types_for`."""
        from botocore.exceptions import BotoCoreError, ClientError

        key, at = (market, tuple(types)), self.now()
        kept = self._prices.get(key)
        if kept and at - kept[0] < PRICE_FOR_S:
            return kept[1]
        try:
            prices = self._spot_prices(types) if market == SPOT else self._on_demand_prices(types)
        except (BotoCoreError, ClientError):
            prices = kept[1] if kept else {}
            # Share the error briefly so a burst does not serially retry a failed lookup.
            self._prices[key] = (self.now() - PRICE_FOR_S + 15, prices)
            return prices
        self._prices[key] = (at, prices)
        return prices

    def _spot_prices(self, types: list[str]) -> dict[str, int]:
        """The dearest zone's price now for each type."""
        pages = self._pages(
            "describe_spot_price_history",
            InstanceTypes=types,
            ProductDescriptions=["Linux/UNIX"],
            StartTime=self.now(),
        )
        return _highest((row["InstanceType"], row["SpotPrice"]) for page in pages for row in page["SpotPriceHistory"])

    def _on_demand_prices(self, types: list[str]) -> dict[str, int]:
        import json

        found = []
        for type_ in types:
            wanted = {
                "instanceType": type_,
                "regionCode": self.setup.region,
                "operatingSystem": "Linux",
                "preInstalledSw": "NA",
                "tenancy": "Shared",
                "capacitystatus": "Used",
            }
            self._in_time()
            page = self.pricing.get_products(
                ServiceCode="AmazonEC2",
                Filters=[{"Type": "TERM_MATCH", "Field": name, "Value": value} for name, value in wanted.items()],
            )
            for product in page["PriceList"]:
                for term in json.loads(product)["terms"].get("OnDemand", {}).values():
                    for rate in term["priceDimensions"].values():
                        found.append((type_, rate["pricePerUnit"].get("USD", "0")))
        return _highest(found)


def _spread(types: list[str], subnets: tuple[str, ...]) -> Iterable[tuple[str, str]]:
    """Every type once before any type again, each in another zone from the one before."""
    for turn in range(len(subnets)):
        for index, type_ in enumerate(types):
            yield type_, subnets[(index + turn) % len(subnets)]


def _code(error: Any) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _refusal(error: Any) -> Refused | Unknown:
    """AWS made nothing when it blames the request (4xx), except when an earlier call used the same ClientToken."""
    code, status = _code(error), error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 500)
    if code not in REFUSED and (status >= 500 or code == "IdempotentParameterMismatch"):
        return Unknown()
    return Refused(reason=REFUSED.get(code, "rejected"))


def _asked(profile: str, resources: Resources) -> tuple[Market, Need] | None:
    market, _, arch = profile.partition(":")
    arch = arch or "x64"
    if market not in (SPOT, ON_DEMAND) or arch not in FAMILIES:
        return None
    return market, Need(
        arch=arch,
        cpus=math.ceil(resources.cpu_millis / 1000),
        memory_gb=math.ceil(resources.memory_bytes / 2**30),
        disk_gb=max(IMAGE_GB, math.ceil(resources.disk_bytes / 2**30)),
    )


def _rate(machine_hour: int, need: Need) -> int:
    return machine_hour + ADDRESS_HOUR + need.disk_gb * DISK_GB_HOUR


def _cost(rate: int, seconds: float) -> int:
    return math.ceil(rate * seconds / 3600)


def _ended(why: str) -> float | None:
    """AWS gives the end only inside a sentence, and not always: "User initiated (2026-12-22 16:55:01 GMT)"."""
    found = re.search(r"\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) GMT\)", why)
    if not found:
        return None
    return datetime.strptime(found[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def _highest(rows: Iterable[tuple[str, str]]) -> dict[str, int]:
    highest: dict[str, int] = {}
    for name, dollars in rows:
        if re.fullmatch(r"\d+(\.\d+)?", dollars) and float(dollars) > 0:
            highest[name] = max(highest.get(name, 0), round(float(dollars) * 1_000_000))
    return highest
