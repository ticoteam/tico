"""What blocks a pull request link: the check suites that went red on its head, kept until GitHub proves they cleared.

A link stores its checks by name and at most 100 of them, so another job of the same name can cover a cancelled one, and
a full link can drop it. The red suites are therefore kept beside the checks, one record each. Webhooks only add records:
they arrive late and out of order and cannot say that one run replaced another. A full read from GitHub clears a record,
and only on one of these proofs (`settle`):

- the suite itself finished again and passed, later than the record. This is how another App (CircleCI) recovers: it has
  one suite per commit, its new checks join that suite, and GitHub gives the suite the worst of its checks' results;
- GitHub Actions: the newest run of the same workflow, event and branch finished and passed.

Anything else leaves the record standing: a refused workflow list, an answer older than the record or missing some of a
suite's jobs, or a later check that only has the same name."""

from collections.abc import Collection
from typing import Any

Row = dict[str, Any]
Blocked = dict[str, Row]  # suite key: {"state": failing or cancelled, "at": when GitHub says it ended}

BLOCKED = "blocked_suites"  # a link's `detail` key for them
AWAITING = "awaiting_approval"  # `detail` key: the check run ids that wait for an approval
CONFIRM = "checks_confirm"  # `detail` key: only a record that may have cleared holds the link, so read it soon
ACTIONS = "github-actions"
RED = ("failing", "cancelled")
WORST_FIRST = ("failing", "approval", "pending", "cancelled", "passing", "skipped")
HELD = "#held"  # ends the key a record is judged under, beside the suite's own current state


def app_of(key: str) -> str:
    return key.removeprefix("suite:").partition("#")[0]


def id_of(key: str) -> int:
    number = key.partition("#")[2]
    return int(number) if number.isdigit() else 0


def add(blocked: Blocked, key: str, state: str, ended: str) -> None:
    """Record that suite `key` went red at `ended`; the later of two records stands."""
    known = blocked.get(key)
    if known is None or ended > known["at"]:
        blocked[key] = {"state": state, "at": ended}
    elif ended == known["at"] and state == "failing":
        known["state"] = state


def stored(detail: Row) -> Blocked:
    """A link's records. A red suite stored without one (a link from before records were kept) gets one with no time,
    which any full read settles."""
    blocked = {key: dict(record) for key, record in (detail.get(BLOCKED) or {}).items()}
    for key, state in (detail.get("checks") or {}).items():
        if key.startswith("suite:") and id_of(key) and state in RED and key not in blocked:
            blocked[key] = {"state": state, "at": ""}
    return blocked


def held(checks: dict[str, str], blocked: Blocked, awaiting: list[int]) -> dict[str, str]:
    """`checks` with every record beside them. A suite that is running again shows as running."""
    seen = dict(checks)
    for key, record in blocked.items():
        if checks.get(key) != "pending":
            seen[key + HELD] = record["state"]
    if awaiting:
        seen["Approval" + HELD] = "approval"
    return seen


def in_doubt(checks: dict[str, str], blocked: Blocked, names: dict[str, list[str]], most_names: int) -> set[str]:
    """The records that may have cleared: the suite passed since, or a newer suite of its App can be the same workflow's
    (a shared job name, or names that are not all known). A workflow whose jobs were renamed shares
    none: a link is read for any newer suite, but only these keep it silent until then."""

    def tied(key: str, other: str) -> bool:
        mine, theirs = names.get(key) or [], names.get(other) or []
        return not mine or not theirs or len(mine) >= most_names or bool(set(mine) & set(theirs))

    return {
        key
        for key in blocked
        if checks.get(key) == "passing" or any(tied(key, other) for other in newer(key, {*checks, *names}))
    }


def newer(key: str, suites: Collection[str]) -> set[str]:
    """The suites among `suites` that the App of suite `key` started after it."""
    return {s for s in suites if s.startswith("suite:") and app_of(s) == app_of(key) and id_of(s) > id_of(key)}


def without(seen: dict[str, str], suites: set[str], names: dict[str, list[str]], most_names: int) -> dict[str, str]:
    """`seen` as it would be judged had `suites` cleared, with their red jobs. A red job of another suite still counts
    through that suite's own record."""
    jobs = {name for key in suites for name in names.get(key) or []}
    unknown = any(len(names.get(key) or []) >= most_names for key in suites)  # more jobs than the link has names for

    def gone(key: str) -> bool:
        return key.removesuffix(HELD) in suites or key in jobs or unknown and not key.startswith("suite:")

    return {key: state for key, state in seen.items() if state not in RED or not gone(key)}


class Listing:
    """One full read of a commit. `suites`: {key: {state, at, jobs: how many it has}}. `jobs`: [{id, suite, name, state}]. `flows`: GitHub's workflow runs by suite key, or None when they are unread or refused."""

    def __init__(self, suites: dict[str, Row], jobs: list[Row], statuses: dict[str, str]) -> None:
        self.suites, self.jobs, self.statuses = suites, jobs, statuses
        self.flows: dict[str, Row] | None = None

    def needs_flows(self) -> bool:
        return any(app_of(key) == ACTIONS and suite["state"] in RED for key, suite in self.suites.items())

    def checks(self, replaced: Collection[str] = ()) -> dict[str, str]:
        """Every check by key, without the suites `replaced` and their jobs; jobs of one name count as the worst."""
        out = {key: suite["state"] for key, suite in self.suites.items() if key not in replaced}
        for job in self.jobs:
            if job["suite"] not in replaced:
                out[job["name"]] = min(out.get(job["name"], "skipped"), job["state"], key=WORST_FIRST.index)
        return {**out, **self.statuses}

    def awaiting(self) -> list[int]:
        return [job["id"] for job in self.jobs if job["state"] == "approval" and job["id"]]

    def behind(self, blocked: Blocked, heard: dict[str, str]) -> set[str]:
        """The records whose recovery the link has `heard` of by webhook, and this read does not show yet."""
        return {
            key
            for key in blocked
            if heard.get(key) == "passing"
            and self.suites.get(key, {}).get("state") != "passing"
            or newer(key, heard) - set(self.suites)
        }

    def settle(self, known: Blocked) -> tuple[set[str], Blocked, set[str]]:
        """(the red suites that newer ones replaced, the records that stand, those of them this read cannot decide)."""
        blocked = {key: dict(record) for key, record in known.items()}
        for key, suite in self.suites.items():
            if id_of(key) and suite["state"] in RED:
                add(blocked, key, suite["state"], suite["at"])
        cleared = {key for key, record in blocked.items() if self._cleared(key, record["at"])}
        standing = {key: record for key, record in blocked.items() if key not in cleared}
        replaced = {key for key in cleared if self.suites[key]["state"] in RED}
        return replaced, standing, {key for key, record in standing.items() if not self._stands(key, record["at"])}

    def _ended(self, key: str) -> list[str] | None:
        """How the jobs of suite `key` ended, or None unless all of them are listed and none is unfinished: GitHub's
        lists are separate, and the one of jobs can be behind the one of suites."""
        states = [job["state"] for job in self.jobs if job["suite"] == key]
        many = self.suites[key]["jobs"]
        whole = many is not None and len(states) >= many
        return states if whole and not {"pending", "approval"} & set(states) else None

    def _passed(self, key: str) -> bool:
        """Whether suite `key` is listed as passed, with all its jobs and none of them red."""
        if self.suites.get(key, {}).get("state") != "passing":
            return False
        states = self._ended(key)
        return bool(states) and not set(RED) & set(states or ())

    def _cleared(self, key: str, at: str) -> bool:
        suite = self.suites.get(key)
        if suite is None:
            return False
        if self._passed(key):
            return suite["at"] > at
        if suite["state"] not in RED or suite["at"] < at or self._ended(key) is None:
            return False  # running again, older than the record, or not all there
        newest = self._newest(key, at)
        return newest is not None and newest != key and self._flow_passed(newest) and self._passed(newest)

    def _newest(self, key: str, at: str) -> str | None:
        """The suite of the newest run of the workflow that suite `key` ran, or None when the list does not say."""
        mine = (self.flows or {}).get(key)
        if mine is None or mine["status"] != "completed" or mine["at"] < at:
            return None
        same = {k: f for k, f in (self.flows or {}).items() if f["workflow"] == mine["workflow"]}
        return max(same, key=lambda k: (same[k]["began"], same[k]["id"]))

    def _flow_passed(self, key: str) -> bool:
        flow = (self.flows or {})[key]
        return flow["conclusion"] == "success" and flow["at"] >= self.suites.get(key, {}).get("at", "")

    def _stands(self, key: str, at: str) -> bool:
        """Whether this read shows for certain that the red suite `key` still counts."""
        suite = self.suites.get(key)
        if suite is None or suite["state"] not in RED or suite["at"] < at:
            return False
        if app_of(key) != ACTIONS:
            return True
        listed = all(k in (self.flows or {}) for k in self.suites if app_of(k) == ACTIONS)
        return listed and self._newest(key, at) == key
