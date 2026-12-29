"""Check the page files on the native server image by the digest that release.yml will publish."""

import argparse
import json
import re
import subprocess

SNAPSHOT = """
import json
from pathlib import Path

web = Path("/opt/tico/build/web")
metadata = web / "carried-assets.json"
record = json.loads(metadata.read_text()) if metadata.exists() else {}
print(json.dumps({
    "files": sorted(path.name for path in (web / "assets").iterdir()),
    "built": record.get("built"),
    "carried": sorted(record.get("carried", {})),
    "has_index": (web / "index.html").stat().st_size > 0,
}))
"""


def snapshot(image, platform):
    return json.loads(
        subprocess.check_output(
            [
                "docker",
                "run",
                "--rm",
                "--platform",
                f"linux/{platform}",
                "--entrypoint",
                "python3",
                image,
                "-c",
                SNAPSHOT,
            ],
            text=True,
        )
    )


def verify(current, previous, omit):
    files, carried = set(current["files"]), set(current["carried"])
    built = current["built"]
    # Older frozen candidates have no fresh-build inventory. Only ordinary validations can use them.
    own = set(built) if built is not None else files - carried
    if not current["has_index"] or not own or own & carried or files != own | carried:
        raise ValueError("the server image's page files do not match its current build and carryover inventory")
    if omit:
        if built is None or carried:
            raise ValueError("expected an explicit current build inventory and zero carried page files")
    else:
        previous_own = set(previous["files"]) - set(previous["carried"])
        if not previous_own or previous_own - files:
            raise ValueError(f"previous release page files missing: {sorted(previous_own - files)}")
    return len(own), len(carried)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--platform", required=True, choices=["amd64", "arm64"])
    parser.add_argument("--previous", required=True)
    parser.add_argument("--omit", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.digest) or not re.fullmatch(r"v\d+\.\d+\.\d+", args.previous):
        parser.error("expected a server image digest and a stable previous release")
    image = f"ghcr.io/ticoteam/tico@{args.digest}"
    current = snapshot(image, args.platform)
    previous = None if args.omit else snapshot(f"ghcr.io/ticoteam/tico:{args.previous}", args.platform)
    own, carried = verify(current, previous, args.omit)
    print(f"{args.platform} {image}: {own} current page files, {carried} carried page files")


if __name__ == "__main__":
    main()
