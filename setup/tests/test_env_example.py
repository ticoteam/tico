""".env.example is copied as it is to start a server, so the release it names must be one that still installs."""

import re
from pathlib import Path

from backend import release_floor

EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def test_the_example_names_latest_or_a_release_at_or_above_the_floor():
    tags = re.findall(r"(?m)^TICO_TAG=(.*)$", EXAMPLE.read_text())
    assert tags, "scripts/build_install_bundle.py pins the release on this line"
    for tag in tags:
        assert tag == "latest" or release_floor.refused(tag) is None, release_floor.refused(tag)
