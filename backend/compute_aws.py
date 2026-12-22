"""AWS as a place to rent machines for a pool, in the owner's own account: Spot and on-demand.

A machine here does one job and is gone. `profile` is the market ("spot" or "on-demand"); `Need` says what the job needs.

    start   RunInstances, on the cheapest types that fit, one after another while AWS says it has none. The answer is
            Started, Refused (nothing was made; try the next entry) or Unknown (a machine may exist).
    stop    TerminateInstances. Safe to repeat.
    machines  every machine this provider made that AWS still shows, by the request that asked for it.
    price   the most one hour could cost, in millionths of a dollar.

Repeating a start with one request_id finds the machine the first one made (its tag, then EC2's ClientToken). After
Unknown, wait SETTLE_S and match `machines` on request_id before trying another entry; never settle it with a second start. EC2 can show a new machine late, so
two machines can carry one request: keep the oldest and stop the others.

A machine ends itself: shutting down terminates it, and it shuts down after MAX_LIFE_MIN whatever else fails. Boot data can
hold a one-use secret, so it is never logged, and neither are AWS's messages.
"""

import hashlib
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

SPOT, ON_DEMAND = "spot", "on-demand"
MANAGED_BY = "tico-compute"
REQUEST_TAG = "tico-request"
SETTLE_S = 15
MAX_LIFE_MIN = 12 * 60
MOST_TYPES, MOST_TRIES = 6, 8  # a try takes about a second
PRICE_FOR_S = 600
IMAGE_FOR_S = 3600
USER_DATA_MOST = 16_384  # EC2's limit, before base64

# Public Ubuntu 24.04 images close to GitHub's own, with its runner in /home/runner. The recipe is open source (MIT):
# github.com/runs-on/runner-images-for-aws. Only the newest two are kept, so an image is found by name, never by ID.
IMAGE_OWNER = "135269210855"
IMAGE_NAMES = {arch: f"runs-on-v2.2-ubuntu24-full-{arch}-*" for arch in ("x64", "arm64")}

# A family's memory for each CPU, in GiB. Sizes double from `large` (2 CPUs).
FAMILIES = {
    "x64": {"m7i": 4, "m7a": 4, "m6i": 4, "m6a": 4, "c7i": 2, "c7a": 2, "c6i": 2, "c6a": 2, "r7i": 8, "r6i": 8},
    "arm64": {"m8g": 4, "m7g": 4, "m6g": 4, "c8g": 2, "c7g": 2, "c6g": 2, "r8g": 8, "r7g": 8},
}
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
STATES = {"pending": "starting", "running": "running", "stopping": "stopping", "shutting-down": "stopping"}
RECLAIMED = "Server.SpotInstanceTermination"


@dataclass(frozen=True)
class Need:
    arch: str
    cpus: int
    memory_gb: int
    disk_gb: int


@dataclass(frozen=True)
class Setup:
    """Where machines run and what they start from. `image_names` is the name pattern for each arch."""

    region: str
    subnets: tuple[str, ...]
    security_group: str
    instance_profile: str = ""
    image_owner: str = IMAGE_OWNER
    image_names: dict[str, str] = field(default_factory=IMAGE_NAMES.copy)


@dataclass(frozen=True)
class Machine:
    id: str
    request_id: str
    state: str  # starting, running, stopping or gone
    market: str
    type: str
    started_at: float
    reclaimed: bool = False


@dataclass(frozen=True)
class Started:
    machine: Machine


@dataclass(frozen=True)
class Refused:
    reason: str  # no_room, quota, busy, not_allowed, bad_setup, no_fit or ended


@dataclass(frozen=True)
class Unknown:
    pass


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


def user_data(boot: str) -> str:
    """`boot` is a shell script. The deadline is set first, so a script that hangs still ends the machine."""
    text = f"#!/bin/bash\nshutdown -P +{MAX_LIFE_MIN}\n{boot}\n"
    if len(text.encode()) > USER_DATA_MOST:
        raise ValueError("The boot script is over EC2's 16 KB limit.")
    return text


@dataclass
class Aws:
    ec2: Any
    pricing: Any  # the Price List API, which AWS serves from us-east-1
    setup: Setup
    now: Callable[[], float] = time.time
    _images: dict[str, tuple[float, str]] = field(default_factory=dict)
    _prices: dict[tuple[str, tuple[str, ...]], tuple[float, dict[str, int]]] = field(default_factory=dict)

    def start(self, request_id: str, profile: str, need: Need, boot: str) -> Started | Refused | Unknown:
        from botocore.exceptions import BotoCoreError, ClientError

        if profile not in (SPOT, ON_DEMAND):
            raise ValueError("The market is spot or on-demand.")
        types, data = self._cheapest(profile, need), user_data(boot)
        if not types:
            return Refused("no_fit")
        try:
            image = self._image(need.arch)
            made = [one for one in self.machines() if one.request_id == request_id]
        except ClientError as error:
            return _refusal(error)
        except BotoCoreError:
            return Unknown()
        if made:
            alive = [one for one in made if one.state != "gone"]
            return Started(min(alive, key=lambda one: one.started_at)) if alive else Refused("ended")
        if not image or not self.setup.subnets:
            return Refused("bad_setup")
        for type_, subnet in islice(_spread(types, self.setup.subnets), MOST_TRIES):
            asked = self._request(request_id, profile, type_, subnet, image, need, data)
            try:
                found = self.ec2.run_instances(**asked)
            except ClientError as error:
                if _code(error) in NO_ROOM:
                    continue
                return _refusal(error)
            except BotoCoreError:
                return Unknown()
            return Started(_machine(found["Instances"][0]))
        return Refused("no_room")

    def stop(self, machine_id: str) -> None:
        from botocore.exceptions import ClientError

        try:
            self.ec2.terminate_instances(InstanceIds=[machine_id])
        except ClientError as error:
            if _code(error) != "InvalidInstanceID.NotFound":
                raise

    def machines(self) -> list[Machine]:
        pages = self.ec2.get_paginator("describe_instances").paginate(
            Filters=[{"Name": "tag:ManagedBy", "Values": [MANAGED_BY]}]
        )
        return [_machine(one) for page in pages for group in page["Reservations"] for one in group["Instances"]]

    def price(self, profile: str, need: Need) -> int | None:
        """None when AWS gives no price: with a daily limit set, do not rent what cannot be counted."""
        types = self._cheapest(profile, need)
        prices = self._priced(profile, types_for(need))
        return max((prices[name] for name in types if name in prices), default=None)

    def _cheapest(self, profile: str, need: Need) -> list[str]:
        """The types a start tries. One with no price is not sold in this region, unless AWS gave no prices at all."""
        types = types_for(need)
        prices = self._priced(profile, types)
        return (
            sorted((name for name in types if name in prices), key=prices.__getitem__)[:MOST_TYPES]
            or types[:MOST_TYPES]
        )

    def _image(self, arch: str) -> str | None:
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
        self, request_id: str, profile: str, type_: str, subnet: str, image: str, need: Need, data: str
    ) -> dict[str, Any]:
        tags = [
            {"Key": "Name", "Value": MANAGED_BY},
            {"Key": "ManagedBy", "Value": MANAGED_BY},
            {"Key": REQUEST_TAG, "Value": request_id},
        ]
        asked: dict[str, Any] = {
            "ImageId": image,
            "InstanceType": type_,
            "MinCount": 1,
            "MaxCount": 1,
            "ClientToken": hashlib.sha256(f"{request_id}/{profile}/{type_}/{subnet}".encode()).hexdigest(),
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
        if profile == SPOT:
            asked["InstanceMarketOptions"] = {
                "MarketType": "spot",
                "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"},
            }
        return asked

    def _priced(self, profile: str, types: list[str]) -> dict[str, int]:
        """Prices are kept for PRICE_FOR_S. Without them a start still works, in the order of `types_for`."""
        from botocore.exceptions import BotoCoreError, ClientError

        key, at = (profile, tuple(types)), self.now()
        kept = self._prices.get(key)
        if kept and at - kept[0] < PRICE_FOR_S:
            return kept[1]
        try:
            prices = self._spot_prices(types) if profile == SPOT else self._on_demand_prices(types)
        except (BotoCoreError, ClientError):
            return kept[1] if kept else {}
        self._prices[key] = (at, prices)
        return prices

    def _spot_prices(self, types: list[str]) -> dict[str, int]:
        """The dearest zone's price now for each type."""
        pages = self.ec2.get_paginator("describe_spot_price_history").paginate(
            InstanceTypes=types, ProductDescriptions=["Linux/UNIX"], StartTime=self.now()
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
    reason = REFUSED.get(_code(error))
    return Refused(reason) if reason else Unknown()


def _highest(rows: Iterable[tuple[str, str]]) -> dict[str, int]:
    highest: dict[str, int] = {}
    for name, dollars in rows:
        if re.fullmatch(r"\d+(\.\d+)?", dollars) and float(dollars) > 0:
            highest[name] = max(highest.get(name, 0), round(float(dollars) * 1_000_000))
    return highest


def _machine(instance: dict[str, Any]) -> Machine:
    tags = {tag["Key"]: tag["Value"] for tag in instance.get("Tags", [])}
    return Machine(
        id=instance["InstanceId"],
        request_id=tags.get(REQUEST_TAG, ""),
        state=STATES.get(instance["State"]["Name"], "gone"),
        market=SPOT if instance.get("InstanceLifecycle") == "spot" else ON_DEMAND,
        type=instance["InstanceType"],
        started_at=instance["LaunchTime"].timestamp(),
        reclaimed=instance.get("StateReason", {}).get("Code") == RECLAIMED,
    )
