#!/usr/bin/env python3
"""The contracts published releases shipped, for the checks that compare this checkout with them
(scripts/check_wire_contract.py, scripts/check_api_contract.py).

Each release carries two assets (.github/workflows/release.yml): `openapi-v2.json`, the public API document, and
`runner-contract.json`, the runner wire contract. They are read from the GitHub releases of ticoteam/tico (with
GITHUB_TOKEN or GH_TOKEN when set), or from a directory of `VERSION/ASSET` files (`--baselines-dir`), which is how the
tests stay offline.

A release line that has shipped nothing yet has no baseline: the answer says `bootstrap` and the check has nothing to
compare. From the line's first release on, a baseline that cannot be read raises BaselineError and the check fails: a
missing asset is never taken for a compatible one.

    python3 scripts/release_baselines.py runner-contract --version v0.7.1 --output dist/runner-contract.json
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The release line main is on: the train cuts patches of it only. Main's first release of a new line (v0.7.0) is tagged
# by hand; until then the train cuts nothing, so a new line's main never ships as a patch of the old one.
LINE = (0, 7)

REPO = "ticoteam/tico"
API_ASSET = "openapi-v2.json"
RUNNER_ASSET = "runner-contract.json"
# The first release line of this repository: the public API's promise starts with it and outlives later lines.
FIRST_LINE = (0, 7)
STABLE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
TIMEOUT = 20
TRIES = 3
PAGE = 100


class BaselineError(Exception):
    """A baseline that must exist could not be read."""


@dataclass(frozen=True)
class Baseline:
    """One contract, and every release in the window that shipped exactly it, oldest first."""

    versions: tuple[str, ...]
    document: dict

    @property
    def name(self):
        return ", ".join(self.versions)


@dataclass(frozen=True)
class Window:
    """What to compare with. `bootstrap`: the line has shipped nothing yet, so there is nothing to compare."""

    baselines: tuple[Baseline, ...] = ()

    @property
    def bootstrap(self):
        return not self.baselines


def parse(tag):
    """(major, minor, patch) of a stable release tag; None for anything else, prereleases included."""
    match = STABLE.fullmatch(str(tag or ""))
    return tuple(int(part) for part in match.groups()) if match else None


def text(version):
    return ".".join(map(str, version))


# --- where releases come from --------------------------------------------------------------------------------------


class LocalReleases:
    """Releases as directories of `directory`, each named for its version and holding its assets. The latest release is
    the newest."""

    def __init__(self, directory):
        self.directory = Path(directory)
        if not self.directory.is_dir():
            raise BaselineError("%s is not a directory of releases" % directory)

    def versions(self, line=None):
        found = [parse(path.name) for path in self.directory.iterdir() if path.is_dir()]
        return sorted(v for v in found if v and (line is None or v[:2] == line))

    def latest(self):
        return max(self.versions(), default=None)

    def read(self, version, asset):
        for name in (text(version), "v" + text(version)):
            path = self.directory / name / asset
            if path.is_file():
                return path.read_bytes()
        raise BaselineError("release %s has no %s" % (text(version), asset))


class GitHubReleases:
    """The published releases of `repo`; drafts and prereleases are left out."""

    def __init__(self, repo=REPO, token=None, api="https://api.github.com", sleep=time.sleep):
        self.repo, self.api, self.sleep = repo, api, sleep
        self.token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")) if token is None else token
        self.assets = {}

    def _get(self, url, accept="application/vnd.github+json"):
        """The bytes at `url`, or None for a 404. Every other failure raises, after retries where one can help."""
        request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "tico-release-baselines"})
        if self.token:
            # Unredirected: an asset redirects to a signed storage URL, which must not be sent the token.
            request.add_unredirected_header("Authorization", "Bearer " + self.token)
        problem = "no answer"
        for attempt in range(TRIES):
            if attempt:
                self.sleep(2 * attempt)
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                    return response.read()
            except urllib.error.HTTPError as e:
                with e:
                    if e.code == 404:
                        return None
                    problem = "HTTP %d" % e.code
                    if e.code < 500 and e.code != 429:
                        break
            except (OSError, http.client.HTTPException) as e:
                problem = str(e) or type(e).__name__
        raise BaselineError("GitHub did not give %s: %s" % (url, problem))

    def _json(self, path):
        url = "%s/repos/%s/%s" % (self.api, self.repo, path)
        body = self._get(url)
        if body is None:
            return None
        try:
            return json.loads(body)
        except ValueError as e:
            raise BaselineError("GitHub's answer to %s is not JSON: %s" % (url, e)) from e

    def _keep(self, release):
        version = parse(release.get("tag_name"))
        if version is None or release.get("draft") or release.get("prerelease"):
            return None
        self.assets[version] = {asset["name"]: asset for asset in release.get("assets", [])}
        return version

    def versions(self, line=None):
        """Every stable release (of `line`). For a line, reading stops once a full page's worth of it is known: GitHub
        lists the newest first, and a window is far smaller."""
        found, page = set(), 1
        while True:
            listed = self._json("releases?per_page=%d&page=%d" % (PAGE, page))
            if listed is None:
                raise BaselineError("GitHub has no repository %s" % self.repo)
            found |= {v for v in map(self._keep, listed) if v and (line is None or v[:2] == line)}
            if len(listed) < PAGE or (line is not None and len(found) >= PAGE):
                return sorted(found)
            page += 1

    def latest(self):
        """The release marked latest; the newest one while none is."""
        release = self._json("releases/latest")
        return (self._keep(release) if release else None) or max(self.versions(), default=None)

    def read(self, version, asset):
        found = self.assets.get(version, {}).get(asset)
        # With a token through the API; without one by the public download link, which costs no API quota.
        body = found and self._get(found["url" if self.token else "browser_download_url"], "application/octet-stream")
        if not body:
            raise BaselineError("release %s has no %s" % (text(version), asset))
        return body


def source(directory=None):
    return LocalReleases(directory) if directory else GitHubReleases()


# --- the baselines -------------------------------------------------------------------------------------------------


def _document(releases, version, asset):
    try:
        document = json.loads(releases.read(version, asset))
    except ValueError as e:
        raise BaselineError("%s of release %s is not JSON: %s" % (asset, text(version), e)) from e
    if not isinstance(document, dict):
        raise BaselineError("%s of release %s is not a JSON object" % (asset, text(version)))
    return document


def grouped(found):
    """[(version, document)] as Baselines, one for each different document: most releases change no contract."""
    kept = {}
    for version, document in found:
        digest = hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()
        kept.setdefault(digest, ([], document))[0].append(text(version))
    return tuple(Baseline(tuple(versions), document) for versions, document in kept.values())


def runner_window(releases, floor, lag, line=LINE):
    """The runner contracts of the releases on `line` that a server cut from this checkout may meet: at most `lag` patch
    releases behind the line's newest release, and from `floor` on."""
    shipped = releases.versions(line)
    if not shipped:
        return Window()
    major, minor, patch = shipped[-1]
    oldest = max(floor, (major, minor, max(0, patch - lag)))
    inside = [version for version in shipped if version >= oldest]
    with ThreadPoolExecutor(8) as pool:
        documents = list(pool.map(lambda version: _document(releases, version, RUNNER_ASSET), inside))
    found = []
    for version, document in zip(inside, documents, strict=True):
        if document.get("version") != text(version):
            raise BaselineError(
                "%s of release %s says it is %r" % (RUNNER_ASSET, text(version), document.get("version"))
            )
        if not all(isinstance(document.get(part), dict) for part in ("wire", "requests")):
            raise BaselineError("%s of release %s has no wire or requests" % (RUNNER_ASSET, text(version)))
        # Without the version, which every release changes, two releases of one contract are one baseline.
        found.append((version, {part: document[part] for part in ("wire", "requests")}))
    return Window(grouped(found))


def latest_api(releases):
    """The API document of the latest release, which `releases/latest/download/openapi-v2.json` serves."""
    version = releases.latest()
    if version is None or version[:2] < FIRST_LINE:
        # An older line can still be the one marked latest just after a new line's first release.
        version = max((v for v in releases.versions() if v[:2] >= FIRST_LINE), default=None)
    if version is None:
        return Window()
    document = _document(releases, version, API_ASSET)
    if not isinstance(document.get("paths"), dict):
        raise BaselineError("%s of release %s has no paths" % (API_ASSET, text(version)))
    return Window(grouped([(version, document)]))


# --- the runner asset ----------------------------------------------------------------------------------------------


def runner_contract(version, contract=ROOT / "contracts" / "runner"):
    """The `runner-contract.json` release `version` publishes."""
    parsed = re.fullmatch(r"v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)", version)
    if not parsed:
        raise SystemExit("%s is not a release version" % version)
    return {
        "version": parsed.group(1),
        "wire": json.loads((contract / "wire.json").read_text()),
        "requests": json.loads((contract / "requests.json").read_text()),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Write the runner contract a release publishes.")
    parser.add_argument("command", choices=["runner-contract"])
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(runner_contract(args.version), indent=1, sort_keys=True) + "\n")
    print("Wrote", args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
