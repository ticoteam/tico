"""Wait for jobs of this workflow run attempt to finish, and fail unless each succeeded (ci.yml's release waits).

    python3 scripts/ci/wait_for_jobs.py --prefix PREFIX [--contains TEXT]... --count N --minutes M --what WHAT

Reads this attempt's jobs in pages of 30 (GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, GH_TOKEN). The jobs
whose name starts with PREFIX and contains every TEXT are the required builds: exactly N must exist, and each must end
in success. Exits 0 once all N succeeded; 1 at once when one is missing or did not succeed, or at the deadline.

On attempt 2 of run 48444715106 (Dec 9) GitHub answered every 100-job request with HTTP 502 while 30-job pages of the
same attempt answered, and the old bash loop, bounded by a count of polls rather than by time, retried for nearly 30
minutes before the job was cancelled. Here M minutes is elapsed time from the start, each request is cut off at the
deadline, and when GitHub cannot be read until then the error says so, with the last failure, instead of claiming the
build was not made. A 4xx other than 429 is not transient (a missing permission): it fails at once.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

PER_PAGE = 30
REQUEST_SECONDS = 30
RETRY_SECONDS = 10
POLL_SECONDS = 5


class Lookup(Exception):
    """This attempt's jobs could not be read."""

    def __init__(self, reason, permanent=False):
        super().__init__(reason)
        self.permanent = permanent


def github_fetch(token):
    def fetch(url, timeout):
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return json.load(answer)

    return fetch


def _jobs(fetch, url, timeout):
    """Every job of the attempt, page by page; Lookup on any failed or malformed page."""
    jobs, page = [], 1
    while True:
        try:
            data = fetch(f"{url}?per_page={PER_PAGE}&page={page}", timeout())
            batch, total = data["jobs"], data["total_count"]
        except urllib.error.HTTPError as error:
            permanent = 400 <= error.code < 500 and error.code != 429
            raise Lookup(f"HTTP {error.code} {error.reason} on page {page}", permanent) from error
        except (OSError, ValueError, KeyError, TypeError) as error:  # URLError, timeouts, resets, bad JSON
            raise Lookup(f"{type(error).__name__}: {error} on page {page}") from error
        jobs += batch
        if len(batch) < PER_PAGE or len(jobs) >= total:
            return jobs
        page += 1


def wait(*, fetch, url, prefix, contains, count, minutes, what, clock=time):
    deadline = clock.monotonic() + minutes * 60
    label = " ".join([prefix.rstrip(" ("), *contains])
    last_error = None

    def remaining():
        return max(0.0, deadline - clock.monotonic())

    while True:
        try:
            jobs = _jobs(fetch, url, lambda: max(1.0, min(REQUEST_SECONDS, remaining())))
        except Lookup as error:
            if error.permanent:
                print(
                    f"::error::Could not read this run's jobs from GitHub: {error}. The {label} build was not checked."
                )
                return 1
            last_error = error
            print(f"::warning::Reading this run's jobs failed ({error}); trying again.")
            pause = RETRY_SECONDS
        else:
            last_error = None
            found = [job for job in jobs if job["name"].startswith(prefix) and all(t in job["name"] for t in contains)]
            if len(found) != count:
                print(
                    f"::error::The {label} build was not found."
                    if count == 1
                    else f"::error::Expected {count} {label} builds, found {len(found)}."
                )
                return 1
            done = [job for job in found if job["status"] == "completed"]
            if any(job["conclusion"] != "success" for job in done):
                print(f"::error::The {what} did not build.")
                return 1
            if len(done) == count:
                return 0
            pause = POLL_SECONDS
        if remaining() <= 0:
            break
        clock.sleep(min(pause, remaining()))
        if remaining() <= 0:
            break
    total = f"{minutes:g} minutes"
    if last_error is not None:
        print(
            f"::error::Could not read this run's jobs from GitHub for {total} (last: {last_error}); "
            f"the {label} build's result is unknown."
        )
    else:
        print(f"::error::The {what} were not built within {total}.")
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--contains", action="append", default=[])
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--minutes", type=float, required=True)
    parser.add_argument("--what", required=True)
    args = parser.parse_args(argv)
    env = os.environ
    api = env.get("GITHUB_API_URL", "https://api.github.com")
    url = f"{api}/repos/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}/attempts/{env['GITHUB_RUN_ATTEMPT']}/jobs"
    return wait(
        fetch=github_fetch(env["GH_TOKEN"]),
        url=url,
        prefix=args.prefix,
        contains=args.contains,
        count=args.count,
        minutes=args.minutes,
        what=args.what,
    )


if __name__ == "__main__":
    sys.exit(main())
