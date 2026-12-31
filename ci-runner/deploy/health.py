"""Tells CloudWatch how the CI pool's controller is doing. tico-ci-health.timer runs it every five minutes.

The alarms in health-alarms.yaml read these numbers. They live outside this computer, so they also notice when it says
nothing at all. The names behind a number are in the journal: journalctl -u tico-ci-health."""

import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

NAMESPACE = "TicoCI"
STUCK_AFTER = timedelta(minutes=15)


def stuck(lines, now):
    """The runner sets with jobs, none of which has had a machine for STUCK_AFTER, from the listener's "counts" lines."""
    since = {}
    for line in lines:
        try:
            said = json.loads(line)
        except ValueError:
            continue
        if not isinstance(said, dict) or said.get("msg") != "counts":
            continue
        if said["jobs"] > 0 and said["running"] == 0:
            since.setdefault(said["set"], datetime.fromisoformat(said["time"]))
        else:
            since.pop(said["set"], None)
    return sorted(name for name, start in since.items() if now - start >= STUCK_AFTER)


def output(*command):
    # Both commands exit with an error for plain answers: a service that is down, no line found.
    return subprocess.run(command, capture_output=True, text=True, timeout=120, check=False).stdout


def look(companies, now):
    """Each number, and the names behind it."""
    services = [f"tico-ci-{kind}@{name}" for name in companies for kind in ("compute", "listener")]
    down = [service for service in services if output("systemctl", "is-active", service).strip() != "active"]
    waiting = []
    for name in companies:
        said = output("journalctl", "-u", f"tico-ci-listener@{name}", "--since", "-24h", "-o", "cat", "-g", '"counts"')
        waiting += [f"{name}/{one}" for one in stuck(said.splitlines(), now)]
    disk = shutil.disk_usage("/")
    return {
        "ServicesDown": (len(down), down),
        "StuckRunnerSets": (len(waiting), waiting),
        "DiskUsedPercent": (round(100 * disk.used / disk.total), []),
    }


def main():
    import boto3  # the pool's own Python has it, and the tests need none
    from botocore.utils import InstanceMetadataRegionFetcher

    companies = sorted(folder.name for folder in Path("/etc/tico-ci").iterdir() if folder.is_dir())
    if not companies:
        sys.exit("no company in /etc/tico-ci")
    found = look(companies, datetime.now(timezone.utc))
    print(json.dumps({name: {"value": value, "which": which} for name, (value, which) in found.items()}))
    region = InstanceMetadataRegionFetcher(timeout=5, num_attempts=3).retrieve_region()
    if not region:
        sys.exit("AWS did not say which region this computer is in, so nothing was sent")
    data = [{"MetricName": name, "Value": value} for name, (value, _) in found.items()]
    boto3.client("cloudwatch", region_name=region).put_metric_data(Namespace=NAMESPACE, MetricData=data)


if __name__ == "__main__":
    main()
