"""Each gate shard's JUnit reports from its latest attempt, for the timings refresh (ci.yml test-timings).

A rerun of failed jobs uploads its reports as new artifacts (release-junit-<run>-<attempt>-<shard>) with the same file
names, while the shards that passed keep their first attempt's. Extracted together, an earlier attempt's report could
overwrite the rerun's. This copies only each shard's latest attempt into one folder, and says whether every python and
browser shard of the gate's matrix has one: a refreshed record is published only from a complete set.

    python3 scripts/ci/latest_reports.py ARTIFACTS DEST PREFIX   (MATRIX: the gate's matrix JSON)
"""

import json
import os
import re
import shutil
import sys
from pathlib import Path

REPORTED_PARTS = {"python", "browser"}


def latest(artifacts, prefix):
    """{shard: folder} of each shard's highest attempt among the artifact folders named PREFIX<attempt>-<shard>."""
    found = {}
    for folder in sorted(Path(artifacts).iterdir()) if Path(artifacts).is_dir() else []:
        match = re.fullmatch(re.escape(prefix) + r"(\d+)-(.+)", folder.name)
        if folder.is_dir() and match:
            attempt, shard = int(match[1]), match[2]
            if shard not in found or attempt > found[shard][0]:
                found[shard] = (attempt, folder)
    return {shard: folder for shard, (_, folder) in found.items()}


def expected(matrix):
    return {
        entry["name"] for entry in json.loads(matrix or "{}").get("include", []) if entry.get("part") in REPORTED_PARTS
    }


def collect(artifacts, dest, prefix, matrix):
    """Copies each shard's latest reports into DEST and returns the shards with none (empty when complete)."""
    chosen = latest(artifacts, prefix)
    Path(dest).mkdir(parents=True, exist_ok=True)
    for folder in chosen.values():
        for report in folder.rglob("*"):
            if report.is_file():
                shutil.copy2(report, Path(dest) / report.name)
    shards = expected(matrix)
    if not shards:
        return ["the gate's shard list"]  # an unreadable matrix fails closed
    return sorted(shards - chosen.keys()) if chosen else ["every shard"]


def main(argv):
    artifacts, dest, prefix = argv
    missing = collect(artifacts, dest, prefix, os.environ.get("MATRIX", ""))
    if missing:
        print(f"::warning::No JUnit report from {', '.join(missing)}: the timings are not refreshed from this run")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a") as handle:
            handle.write(f"complete={'false' if missing else 'true'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
