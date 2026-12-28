"""The readiness report's clean-up, as runners from before and after its details send it (runner-rs/src/disk_clean.rs)."""

import pytest
from pydantic import ValidationError

from backend.models import DiskCleanupReadiness

OLD = {
    "at": "2026-12-26T08:03:00+00:00",
    "free_before_bytes": 1,
    "free_after_bytes": 3,
    "low_bytes": 10,
    "freed_bytes": 2,
    "classes": [{"kind": "tmp", "count": 1, "bytes": 2}],
    "still_low": True,
}
BLOCKED = {"kind": "orphaned_bot_data", "cause": "unpushed", "count": 3, "bytes": 9}


def test_a_clean_up_from_an_older_runner_is_taken_and_read_back_without_a_measured_gain():
    read = DiskCleanupReadiness.model_validate(OLD).model_dump()
    assert read == {**OLD, "volumes": [], "blocked": []}


def test_a_clean_up_says_what_each_volume_gained_and_what_it_kept():
    sent = {
        **OLD,
        "classes": [{"kind": "tmp", "count": 1, "bytes": 2, "reclaimed_bytes": 0}],
        "volumes": [{"name": "workspace", "free_before_bytes": 1, "free_after_bytes": 3}],
        "blocked": [BLOCKED],
    }
    assert DiskCleanupReadiness.model_validate(sent).model_dump() == sent


@pytest.mark.parametrize("extra", [{"blocked": [BLOCKED] * 11}, {"blocked": [{**BLOCKED, "path": "/home/acme"}]}])
def test_a_clean_up_never_carries_an_unbounded_list_or_a_path(extra):
    with pytest.raises(ValidationError):
        DiskCleanupReadiness.model_validate({**OLD, **extra})
