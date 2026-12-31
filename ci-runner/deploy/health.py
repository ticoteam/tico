"""Tells CloudWatch how the CI pool's controller is doing. tico-ci-health.timer runs it every five minutes.

The alarms in health-alarms.yaml read these numbers. They live outside this computer, so they also notice when it says
nothing at all. The names behind a number are in the journal: journalctl -u tico-ci-health."""

import http.client
import json
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

NAMESPACE = "TicoCI"
# Shorter than the 15 minutes after which scripts/remote.py cancels its run, by more than the five between two looks.
STUCK_AFTER = timedelta(minutes=8)
UNHEARD = ("could not open the scale set", "lost GitHub's messages")  # how the listener says it cannot reach GitHub
LINES = '"msg":"(counts|' + "|".join(UNHEARD) + ")"


def stuck(lines, now):
    """The runner sets that for STUCK_AFTER had jobs and no machine at all, or could not hear GitHub, from the
    listener's lines. It writes "counts" as soon as GitHub answers, so only those say that it hears again."""
    waiting, unheard = {}, {}
    for line in lines:
        try:
            said = json.loads(line)
        except ValueError:
            continue
        if not isinstance(said, dict) or "set" not in said:
            continue
        name, at, what = said["set"], datetime.fromisoformat(said["time"]), said.get("msg", "")
        if what.startswith(UNHEARD):
            unheard.setdefault(name, at)
        if what != "counts":
            continue
        unheard.pop(name, None)
        if said["jobs"] > 0 and said["running"] == 0:
            waiting.setdefault(name, at)
        else:
            waiting.pop(name, None)
    return sorted({name for since in (waiting, unheard) for name, at in since.items() if now - at >= STUCK_AFTER})


def offered(lines):
    """The runner sets that GitHub gave jobs, by each one's last "counts" line."""
    last = {}
    for line in lines:
        try:
            said = json.loads(line)
        except ValueError:
            continue
        if isinstance(said, dict) and said.get("msg") == "counts":
            last[said["set"]] = said["jobs"]
    return {name for name, jobs in last.items() if jobs > 0}


def passed_over(jobs, known, now):
    """Whether one of a queued run's jobs waits for this pool and was never offered to it. GitHub does not offer a job
    that the runner group may not take, so the listener never hears of it. `known` are the sets that were given jobs:
    those are only busy, or stuck() counts them."""
    return any(
        job["status"] == "queued"
        and now - datetime.fromisoformat(job["created_at"]) >= STUCK_AFTER
        and any(label.startswith("tico-") and label not in known for label in job["labels"])
        for job in jobs
    )


def github(path):
    with urllib.request.urlopen("https://api.github.com/repos/" + path, timeout=20) as answer:
        return json.load(answer)


def unoffered(repositories, known, now):
    """The public repositories' runs that wait for this pool unseen, and whether every queue could be read. GitHub
    answers 60 questions an hour without a key: enough for the three oldest runs of one repository."""
    found, read = [], True
    for name in repositories:
        try:
            runs = github(f"{name}/actions/runs?status=queued&per_page=100")["workflow_runs"]
            old = [run for run in runs if now - datetime.fromisoformat(run["run_started_at"]) >= STUCK_AFTER]
            for run in old[-3:]:
                if passed_over(github(f"{name}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"], known, now):
                    found.append(f"{name} run {run['id']}")
        except (OSError, ValueError, KeyError, http.client.HTTPException) as error:
            print(f"could not read the queue of {name}: {error}", file=sys.stderr)
            read = False
    return found, read


def output(*command):
    # Both commands exit with an error for plain answers too: a service that is down, no line found. Only a real failure
    # says why. Then nothing is sent, and the alarm for silence goes off.
    done = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    if done.returncode and done.stderr.strip():
        sys.exit(f"{command[0]} failed: {done.stderr.strip()}")
    return done.stdout


def look(companies, now, public=()):
    """Each number, and the names behind it."""
    services = [f"tico-ci-{kind}@{name}" for name in companies for kind in ("compute", "listener")]
    down = [service for service in services if output("systemctl", "is-active", service).strip() != "active"]
    waiting, known = [], set()
    for name in companies:
        said = output(
            "journalctl", "-u", f"tico-ci-listener@{name}", "--since", "-24h", "-o", "cat", "-g", LINES
        ).splitlines()
        waiting += [f"{name}/{one}" for one in stuck(said, now)]
        known |= offered(said)
    unseen, read = unoffered(public, known, now)
    waiting += unseen
    disk = shutil.disk_usage("/")
    found = {"ServicesDown": (len(down), down), "DiskUsedPercent": (round(100 * disk.used / disk.total), [])}
    if waiting or read:  # else nobody knows, and the alarm keeps its state
        found["StuckRunnerSets"] = (len(waiting), waiting)
    return found


def main():
    import boto3  # the pool's own Python has it, and the tests need none
    from botocore.utils import InstanceMetadataRegionFetcher

    companies = sorted(folder.name for folder in Path("/etc/tico-ci").iterdir() if folder.is_dir())
    if not companies:
        sys.exit("no company in /etc/tico-ci")
    public = Path("/etc/tico-ci/public-repos")
    found = look(companies, datetime.now(timezone.utc), public.read_text().split() if public.exists() else ())
    print(json.dumps({name: {"value": value, "which": which} for name, (value, which) in found.items()}))
    region = InstanceMetadataRegionFetcher(timeout=5, num_attempts=3).retrieve_region()
    if not region:
        sys.exit("AWS did not say which region this computer is in, so nothing was sent")
    data = [{"MetricName": name, "Value": value} for name, (value, _) in found.items()]
    boto3.client("cloudwatch", region_name=region).put_metric_data(Namespace=NAMESPACE, MetricData=data)


if __name__ == "__main__":
    main()
