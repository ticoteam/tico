import json

import pytest

from backend import compute_main

ENTRY = {
    "pool_id": "ci",
    "entry_id": "spot",
    "position": 0,
    "provider_id": "aws",
    "profile": "spot",
    "capabilities": ["isolation=vm", "arch=x64"],
    "max_machines": 20,
    "boot_seconds": 1800,
    "daily_limit_microusd": 70_000_000,
}
AWS = {"region": "us-east-1", "subnets": ["subnet-1"], "security_group": "sg-1", "owner": "acme-ci"}


def settings(entry=None, **more):
    return json.dumps({"directory": "/tmp/x", "aws": AWS, "entries": [ENTRY | (entry or {})], **more})


def test_the_settings_file_becomes_entries_and_a_setup():
    directory, setup, (entry,) = compute_main.read(settings())
    assert (str(directory), setup.subnets, entry.daily_limit_microusd) == ("/tmp/x", ("subnet-1",), 70_000_000)


@pytest.mark.parametrize(
    "text",
    [
        settings(daily_limt=1),
        settings({"daily_limt_microusd": 1}),
        settings({"daily_limit_microusd": None}),
        settings({"max_machines": None}),
        settings({"provider_id": "other"}),
        settings(entries=[]),
        settings(aws=AWS | {"subnets": []}),
        settings(aws=AWS | {"owner": ""}),
    ],
)
def test_a_missing_or_misspelled_limit_stops_the_start(text):
    with pytest.raises(ValueError):
        compute_main.read(text)
