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


def test_a_public_job_that_github_never_offers_the_pool_is_found(monkeypatch, capsys):
    """Dec 31: the runner group did not allow the repository, so jobs waited 17 hours and the listener heard nothing."""

    def at(minutes_ago):
        return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def job(minutes_ago, label):
        return {"status": "queued", "created_at": at(minutes_ago), "labels": [label]}

    jobs = {1: [job(5, "tico-public-8cpu-x64")], 2: [job(60, "ubuntu-24.04")], 3: [job(60, "tico-public-8cpu-x64")]}

    def github(path):
        if path.startswith("o/closed/"):
            raise OSError("HTTP Error 403: rate limit exceeded")
        if "status=queued" in path:
            return {
                "workflow_runs": [
                    {"id": 1, "run_started_at": at(5)},
                    *({"id": n, "run_started_at": at(60)} for n in (2, 3)),
                ]
            }
        return {"jobs": jobs[int(path.split("/")[4])]}

    monkeypatch.setattr(health, "github", github)
    monkeypatch.setattr(health, "output", lambda *command: "active\n" if command[0] == "systemctl" else "")
    assert health.look(["acme"], NOW, ["o/closed", "o/r"])["StuckRunnerSets"] == (1, ["o/r run 3"])
    assert "could not read the queue of o/closed" in capsys.readouterr().err
    assert not health.passed_over(jobs[1], set(), NOW)
    assert "StuckRunnerSets" not in health.look(["acme"], NOW, ["o/closed"])  # not a false "none"

    # The listener knows of the job, so the pool is only busy.
    busy = "\n".join([counts(60, 0, 0, "tico-public-8cpu-x64"), counts(30, 3, 2, "tico-public-8cpu-x64")])
    monkeypatch.setattr(health, "output", lambda *command: "active\n" if command[0] == "systemctl" else busy)
    assert health.look(["acme"], NOW, ["o/r"])["StuckRunnerSets"] == (0, [])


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
