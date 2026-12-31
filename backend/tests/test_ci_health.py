"""ci-runner/deploy/health.py: what the CI pool's controller tells its alarms."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PATH = Path(__file__).parents[2] / "ci-runner" / "deploy" / "health.py"
spec = importlib.util.spec_from_file_location("ci_health", PATH)
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)

NOW = datetime(2026, 12, 31, 1, tzinfo=timezone.utc)


def counts(minutes_ago, jobs, running, name="small"):
    # The listener writes nanoseconds and a Z.
    at = (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    return json.dumps({"time": at, "level": "INFO", "msg": "counts", "set": name, "jobs": jobs, "running": running})


def test_jobs_without_a_machine_are_stuck_after_a_while():
    assert health.stuck([counts(20, 2, 0)], NOW) == ["small"]
    assert health.stuck([counts(20, 1, 0), counts(1, 3, 0)], NOW) == ["small"]  # more jobs do not start the wait again
    assert health.stuck([counts(5, 2, 0)], NOW) == []


def test_a_set_that_works_or_has_no_jobs_is_not_stuck():
    assert health.stuck([counts(30, 2, 0), counts(20, 2, 1)], NOW) == []
    assert health.stuck([counts(30, 2, 0), counts(20, 0, 0)], NOW) == []
    assert health.stuck([counts(30, 2, 0), counts(20, 2, 1), counts(5, 2, 0)], NOW) == []  # it waits only 5 minutes


def test_a_set_that_cannot_reach_github_is_stuck_until_it_hears_again():
    def says(minutes_ago, what):
        return counts(minutes_ago, 0, 0).replace('"counts"', json.dumps(what))

    closed = says(20, "could not open the scale set; trying again")
    lost = says(20, "lost GitHub's messages; connecting again")
    assert health.stuck([closed], NOW) == ["small"]
    assert health.stuck(
        [counts(30, 0, 0), lost, says(19, "listening for jobs"), says(1, "lost GitHub's messages; x")], NOW
    ) == ["small"]
    assert health.stuck([lost, counts(19, 0, 0)], NOW) == []
    assert health.stuck([says(5, "lost GitHub's messages; connecting again")], NOW) == []


def test_a_look_that_fails_is_not_an_answer():
    assert health.output("sh", "-c", "echo inactive; exit 3") == "inactive\n"
    with pytest.raises(SystemExit, match="no access"):
        health.output("sh", "-c", "echo no access >&2; exit 1")


def test_each_set_counts_by_itself_and_other_lines_are_skipped():
    lines = ["Started tico-ci-listener", "3", '{"msg":"job ended"}', counts(30, 1, 0, "big"), counts(20, 1, 1)]
    assert health.stuck(lines, NOW) == ["big"]


def test_the_numbers_name_what_is_wrong(monkeypatch):
    def output(*command):
        if command[0] == "systemctl":
            return "failed\n" if command[2] == "tico-ci-listener@acme" else "active\n"
        return counts(20, 1, 0) + "\n"

    monkeypatch.setattr(health, "output", output)
    found = health.look(["acme"], NOW)
    assert found["ServicesDown"] == (1, ["tico-ci-listener@acme"])
    assert found["StuckRunnerSets"] == (1, ["acme/small"])
    assert 0 < found["DiskUsedPercent"][0] <= 100
