"""Runs one company's compute service from a settings file, on a computer of its own: `python -m backend.compute_main FILE`.

    {"directory": "/var/lib/tico-ci/acme/compute",
     "aws": {"region": "us-east-1", "subnets": ["subnet-1"], "security_group": "sg-1", "owner": "acme-ci",
             "most_minutes": 120},
     "entries": [{"pool_id": "ci", "entry_id": "spot", "position": 0, "provider_id": "aws", "profile": "spot",
                  "capabilities": ["isolation=vm", "arch=x64"], "max_machines": 20, "boot_seconds": 1800,
                  "daily_limit_microusd": 70000000}]}

`owner` is this service's own name on its machines in AWS: never change it, and never give it to a second service.
The entries are tried in the order of `position`. AWS access comes from the process, never from this file. It needs only
pydantic and boto3, not the rest of the hub.
"""

import json
import re
import signal
import sys
from pathlib import Path
from typing import Any

from .compute_aws import Aws, Setup
from .compute_host import serve
from .compute_service import Entry


def read(text: str) -> tuple[Path, Setup, list[Entry]]:
    """A name that is not a setting is an error, so a misspelled limit is never ignored."""
    given: dict[str, Any] = json.loads(text)
    directory, aws, listed = given.pop("directory"), given.pop("aws"), given.pop("entries")
    if given:
        raise ValueError(f"not a setting: {', '.join(sorted(given))}")
    setup = Setup(subnets=tuple(aws.pop("subnets")), **aws)
    entries = [Entry.model_validate_json(json.dumps(one)) for one in listed]
    for one in entries:
        if one.provider_id != "aws":
            raise ValueError(f"{one.entry_id}: this service rents from aws only")
        if one.daily_limit_microusd is None or one.max_machines is None:
            raise ValueError(f"{one.entry_id}: set daily_limit_microusd and max_machines")
    if not entries or not setup.subnets or not re.fullmatch(r"[a-z0-9-]+", setup.owner):
        raise ValueError("entries and subnets cannot be empty, and owner is lowercase letters, digits and hyphens")
    return Path(directory), setup, entries


def main(path: str) -> None:
    directory, setup, entries = read(Path(path).read_text(encoding="utf-8"))
    stop: list[int] = []
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda number, _: stop.append(number))
    serve(directory, entries, {"aws": Aws.connect(setup)}, stopping=lambda: bool(stop))


if __name__ == "__main__":
    main(sys.argv[1])
