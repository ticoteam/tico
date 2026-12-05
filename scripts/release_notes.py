# pyright: strict
"""Release notes for one candidate: the pull requests merged between a stable release and the candidate, grouped for
the people who approve it. scripts/release_train.py posts them as the body of the release's approval issue.

    text = build(api, "v0.6.262", "v0.6.263")

`api` needs get(path), which returns a REST GET's decoded JSON (release_train.GitHub.get). Read-only. Standard library
only; release_train loads this file by path, because the Actions checkout is sparse.

A pull request is in the notes when a commit in the range names it (a merge commit's subject, or a squash commit's
"(#N)") and that commit is the pull request's merge commit. A "(#N)" that names no pull request here (a commit on a
branch citing a ticket) is skipped: `api.get` raises an error whose `status` is 404 for it. Order: high risk, then user-facing (web/, desktop/, clients/),
then backend, then internal, which prints one line each. A block gives the Spec, the demo steps and the risk when they
are given (one line when none are), the checks only when one failed or none ran, the reviews and receipts, and the
areas its files touch.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import re
from typing import Any, Protocol


class Api(Protocol):
    def get(self, path: str) -> Any: ...


PAGE = 100
COMMIT_PAGES = 10  # a range of up to 1000 commits; a longer one is cut, and the notes say so
LIST_PAGES = 5  # the files, reviews, comments and check runs of one pull request
# Pull requests read side by side (about five GETs each, one after another): the train tags a candidate only after its
# notes are built, and v0.6.457's took about a minute read one at a time. A few at once stays far from GitHub's limits.
READERS = 4
MERGE_SUBJECT = re.compile(r"^Merge pull request #(\d+) from ")
SQUASH_SUBJECT = re.compile(r"\(#(\d+)\)\s*$")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
HEADING = re.compile(r"^##\s+(.+?)\s*$")
RISK = re.compile(r"^(high|medium|low)\b(?:\s+risk\b)?[\s:,.;—–-]*(.*)$", re.IGNORECASE)
RISK_LABELS = {"risk:high": "high", "high-risk": "high", "risk:medium": "medium", "risk:low": "low"}
RISK_RANK: dict[str, int] = {"": 0, "low": 1, "medium": 2, "high": 3}
RECEIPT = re.compile(r"^\s*[-*]?\s*\**(verdict|receipt)\**\s*:\s*(.+)$", re.IGNORECASE)
# The line Tico writes into a Dev ticket's pull request at merge: `Review page: <url>`, or `Review page: none (<reason>)`.
# A Dev ticket's pull request with no line at all shows `missing`; a pull request that names no Dev ticket is exempt.
REVIEW_PAGE = re.compile(r"^Review page:[ \t]*(.*?)[ \t]*$", re.M)
# How the server finds the Dev ticket a pull request names (backend/github.py TICKET_NAMED): "Dev 665", "Dev #665",
# "Dev ticket 665" or "dev-665" in the branch, title or body. Copied here because this file is loaded by path, alone.
DEV_TICKET = re.compile(r"(?<![A-Za-z0-9])dev(?:[ _-]ticket)?[ _#-]{1,2}(\d{1,9})(?!\d)", re.I)
FAILED = {"failure", "cancelled", "timed_out", "startup_failure", "action_required"}
NONE_RECORDED = "none recorded"  # checks_of's answer for a head commit with no check runs
NOTHING_GIVEN = "No spec, demo steps or risk given."
AREAS = (
    ("web/", "web"),
    ("desktop/", "desktop"),
    ("clients/", "clients"),
    ("backend/", "backend"),
    ("runner-rs/", "runner"),
    ("runner_support/", "runner"),
    ("templates/", "templates"),
    ("docs/", "docs"),
    ("scripts/", "scripts"),
    (".github/", "ci"),
)
USER_AREAS = frozenset({"web", "desktop", "clients"})
BACKEND_AREAS = frozenset({"backend", "runner", "templates"})
GROUPS = (("high", "High risk"), ("user", "User-facing"), ("backend", "Backend"), ("internal", "Internal"))
HIGH_RISK_HEADING = "## " + dict(GROUPS)["high"]
CUT_SHORT = "The range has more commits than these notes read; the list stops at the last one read."

# Per-pull-request evidence beyond the fields above. A provider takes the parsed pull request and returns the lines to
# add under its block (a demo recording's link, say). None is registered yet, so no block prints an evidence line.
EVIDENCE: list[Callable[[Pull], list[str]]] = []


@dataclass(frozen=True)
class Pull:
    number: int
    title: str
    url: str
    author: str
    merged_at: str
    risk: str  # high, medium or low; "" when the pull request does not say
    risk_text: str
    sections: dict[str, str]
    areas: tuple[str, ...]
    checks: str
    failed: tuple[str, ...]
    reviews: tuple[str, ...]
    review_page: str | None = None  # the body's Review page line: a URL or "none (...)"; None when there is no line
    dev_ticket: bool = False  # the branch, title or body names a Dev ticket: its line is due, so none shows "missing"


def area_of(path: str) -> str:
    """The area a changed file belongs to. Tests are their own area: a pull request that only touches tests is internal."""
    name = path.rsplit("/", 1)[-1]
    if "/tests/" in "/" + path or name.startswith("test_") or name == "conftest.py":
        return "tests"
    for prefix, area in AREAS:
        if path.startswith(prefix):
            return area
    return "other"


def group_of(pull: Pull) -> str:
    """high (whatever the area), user, backend or internal: the order the notes list them in."""
    if pull.risk == "high":
        return "high"
    areas = set(pull.areas)
    if areas & USER_AREAS:
        return "user"
    if areas & BACKEND_AREAS:
        return "backend"
    return "internal"


def login(item: dict[str, Any]) -> str:
    user: dict[str, Any] = item.get("user") or {}
    return str(user.get("login") or "")


def sections_of(body: str) -> dict[str, str]:
    """The body's `## ` sections by lower-case heading, with HTML comments (the template's prompts) taken out."""
    found: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in HTML_COMMENT.sub("", body).splitlines():
        heading = HEADING.match(line)
        if heading:
            current = found.setdefault(heading.group(1).lower(), [])
        elif current is not None:
            current.append(line)
    return {name: "\n".join(lines).strip() for name, lines in found.items()}


def risk_of(sections: dict[str, str], labels: list[str]) -> tuple[str, str]:
    """(level, the rest of the Risk section). Takes the highest severity across the Risk section and risk labels, so a
    `risk:high` or `high-risk` label is never downgraded by a lower `## Risk` section."""
    text = sections.get("risk", "")
    first = text.splitlines()[0] if text else ""
    found = RISK.match(first)
    section_level = found.group(1).lower() if found else ""
    rest = "\n".join([found.group(2)] + text.splitlines()[1:]).strip() if found else text
    label_level = ""
    for name in labels:
        level = RISK_LABELS.get(name.lower().replace(" ", ""))
        if level and RISK_RANK[level] > RISK_RANK[label_level]:
            label_level = level
    best = section_level if RISK_RANK[section_level] >= RISK_RANK[label_level] else label_level
    return best, rest


def checks_of(runs: list[dict[str, Any]]) -> tuple[str, tuple[str, ...]]:
    """(a summary such as "51 passed, 0 failed", the names of the failed checks) for the runs on a head commit."""
    if not runs:
        return NONE_RECORDED, ()
    passed, pending = 0, 0
    failed: list[str] = []
    for run in runs:
        if run.get("status") != "completed":
            pending += 1
        elif run.get("conclusion") == "success":
            passed += 1
        elif run.get("conclusion") in FAILED:
            failed.append(str(run.get("name") or "unnamed check"))
    text = "%d passed, %d failed" % (passed, len(failed))
    if pending:
        text += ", %d not finished" % pending
    return text, tuple(failed)


def reviews_of(reviews: list[dict[str, Any]], comments: list[dict[str, Any]]) -> tuple[str, ...]:
    """Review verdicts (approved, changes requested) and receipt lines (`Verdict:`, `Receipt:`) from reviews and comments."""
    found: list[str] = []
    for review in reviews:
        state = str(review.get("state") or "")
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            found.append("%s by @%s" % (state.lower().replace("_", " "), login(review)))
    for item in reviews + comments:
        for line in str(item.get("body") or "").splitlines():
            receipt = RECEIPT.match(line)
            if receipt:
                found.append("%s: %s" % (receipt.group(1).lower(), receipt.group(2).strip(" *")))
    return tuple(found[:6])


def paged(api: Api, path: str, key: str | None = None, pages: int = LIST_PAGES) -> list[dict[str, Any]]:
    """Every item of a REST list, PAGE at a time, up to `pages` pages."""
    items: list[dict[str, Any]] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, pages + 1):
        data = api.get("%s%sper_page=%d&page=%d" % (path, sep, PAGE, page))
        batch: list[dict[str, Any]] = data[key] if key else data
        items.extend(batch)
        if len(batch) < PAGE:
            break
    return items


def pr_numbers(commits: list[dict[str, Any]]) -> list[int]:
    """The pull request numbers the commits' subjects name, in the order they first appear."""
    numbers: list[int] = []
    for commit in commits:
        inner: dict[str, Any] = commit.get("commit") or {}
        message = str(inner.get("message") or "")
        subject = message.split("\n", 1)[0]
        found = MERGE_SUBJECT.match(subject) or SQUASH_SUBJECT.search(subject)
        if found and int(found.group(1)) not in numbers:
            numbers.append(int(found.group(1)))
    return numbers


def names_dev_ticket(data: dict[str, Any]) -> bool:
    """Whether the pull request's branch, title or body names a Dev ticket (DEV_TICKET)."""
    head_ref: dict[str, Any] = data.get("head") or {}
    text = "\n".join(str(item or "") for item in (head_ref.get("ref"), data.get("title"), data.get("body")))
    return DEV_TICKET.search(text) is not None


def load(api: Api, number: int, shas: set[str]) -> Pull | None:
    """The pull request, when it is merged and its merge commit is in the range (`shas`)."""
    try:
        data: dict[str, Any] = api.get("pulls/%d" % number)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return None  # "(#N)" cited a ticket or an issue, not a pull request in this repository
        raise
    if not data.get("merged_at") or str(data.get("merge_commit_sha") or "") not in shas:
        return None
    raw_labels: list[dict[str, Any]] = data.get("labels") or []
    labels = [str(label.get("name") or "") for label in raw_labels]
    sections = sections_of(str(data.get("body") or ""))
    level, rest = risk_of(sections, labels)
    files = paged(api, "pulls/%d/files" % number)
    areas = sorted({area_of(str(item.get("filename") or "")) for item in files} - {"tests"})
    head_ref: dict[str, Any] = data.get("head") or {}
    head = str(head_ref.get("sha") or "")
    runs = paged(api, "commits/%s/check-runs" % head, key="check_runs") if head else []
    checks, failed = checks_of(runs)
    reviews = paged(api, "pulls/%d/reviews" % number)
    comments = paged(api, "issues/%d/comments" % number)
    return Pull(
        number=number,
        title=str(data.get("title") or ""),
        url=str(data.get("html_url") or ""),
        author=login(data),
        merged_at=str(data.get("merged_at") or ""),
        risk=level,
        risk_text=rest,
        sections=sections,
        areas=tuple(areas),
        checks=checks,
        failed=failed,
        reviews=reviews_of(reviews, comments),
        review_page=review_page_of(str(data.get("body") or "")),
        dev_ticket=names_dev_ticket(data),
    )


def pulls_between(api: Api, base: str, head: str) -> tuple[list[Pull], bool]:
    """The merged pull requests from base (exclusive) to head, and whether the commit range was cut short."""
    commits = paged(api, "compare/%s...%s" % (base, head), key="commits", pages=COMMIT_PAGES)
    shas = {str(commit.get("sha") or "") for commit in commits}
    numbers = pr_numbers(commits)
    with ThreadPoolExecutor(max_workers=READERS) as pool:
        # In the commits' order; the first failure in that order is raised, as when they were read one at a time.
        loaded = list(pool.map(lambda number: load(api, number, shas), numbers))
    pulls = [pull for pull in loaded if pull is not None]
    return pulls, len(commits) >= PAGE * COMMIT_PAGES


def review_page_of(body: str) -> str | None:
    """The body's Review page value (a URL, or `none (reason)`), or None when the body has no such line."""
    found = REVIEW_PAGE.search(body)
    return found.group(1) if found else None


def has_review_page(pull: Pull) -> bool:
    """Whether the notes show a Review page line for the pull request: it has one, or it is a Dev ticket's."""
    return pull.review_page is not None or pull.dev_ticket


def review_page_text(pull: Pull) -> str:
    """The Review page line's value as the notes say it: the link, why there is none, or `missing` when a Dev ticket's
    body never got its line."""
    if pull.review_page is None:
        return "missing"
    return pull.review_page or "none recorded"


def field(name: str, text: str) -> list[str]:
    parts = [part for part in text.splitlines() if part.strip()]
    if len(parts) == 1:
        return ["- %s: %s" % (name, parts[0].strip())]
    return ["- %s:" % name] + ["  " + part.rstrip() for part in parts]


def risk_line(pull: Pull) -> str:
    rest = " ".join(pull.risk_text.split())
    if not pull.risk:
        return "- Risk: not stated"
    return "- Risk: " + " — ".join(part for part in (pull.risk, rest) if part)


def block(pull: Pull) -> list[str]:
    lines = [
        "### #%d %s" % (pull.number, pull.title),
        "%s · @%s · merged %s" % (pull.url, pull.author, pull.merged_at[:10]),
        "",
    ]
    spec = pull.sections.get("spec", "")
    demo = pull.sections.get("demo steps", "")
    if not (spec or demo or pull.risk):
        lines.append(NOTHING_GIVEN)
    else:
        if spec:
            lines += field("Spec", spec)
        if demo:
            lines += field("Demo steps", demo)
        lines.append(risk_line(pull))
    if pull.failed or pull.checks == NONE_RECORDED:
        checks = "- Checks: %s" % pull.checks
        if pull.failed:
            checks += " (failed: %s)" % ", ".join(pull.failed)
        lines.append(checks)
    if pull.reviews:
        lines.append("- Review: " + "; ".join(pull.reviews))
    if has_review_page(pull):
        lines.append("- Review page: " + review_page_text(pull))
    lines.append("- Touches: " + (", ".join(pull.areas) or "tests only"))
    for provider in EVIDENCE:
        lines += ["- " + line for line in provider(pull)]
    return lines + [""]


def build(api: Api, base: str, head: str) -> str:
    """The notes for head, the changes since base, as Markdown."""
    pulls, truncated = pulls_between(api, base, head)
    count = {key: sum(1 for pull in pulls if group_of(pull) == key) for key, _ in GROUPS}
    lines = [
        "Changes since %s: %d user-facing, %d high risk, %d backend, %d internal"
        % (base, count["user"], count["high"], count["backend"], count["internal"]),
        "",
    ]
    paged = [pull for pull in pulls if has_review_page(pull)]
    if paged:
        linked = sum(1 for pull in paged if (pull.review_page or "").startswith("http"))
        lines += ["Review pages: %d of %d" % (linked, len(paged)), ""]
    if truncated:
        lines += [CUT_SHORT, ""]
    if not pulls:
        lines.append("No merged pull request names a commit in this range.")
    order = [key for key, _ in GROUPS]
    ordered = sorted(pulls, key=lambda pull: (order.index(group_of(pull)), pull.number))
    for key, title in GROUPS:
        group = [pull for pull in ordered if group_of(pull) == key]
        if not group:
            continue
        lines += ["## " + title, ""]
        for pull in group:
            if key == "internal":
                suffix = " · Review page: " + review_page_text(pull) if has_review_page(pull) else ""
                lines.append("- #%d %s (@%s)%s" % (pull.number, pull.title, pull.author, suffix))
            else:
                lines += block(pull)
    return "\n".join(lines).rstrip() + "\n"


def high_risk(text: str) -> bool:
    """Whether notes built here (alone, or inside an approval issue's body) list a High risk item: a pull request whose
    Risk section or label says high. scripts/release_train.py reads it to decide whether a release needs a person."""
    return any(line.strip() == HIGH_RISK_HEADING for line in text.splitlines())


def high_risk_prs(text: str) -> set[int]:
    """The pull requests listed in the generated High risk section of the notes."""
    in_section = False
    numbers = set()
    for line in text.splitlines():
        if line.startswith("## ") or line == "---":
            if in_section:
                break
            in_section = line == HIGH_RISK_HEADING
        if in_section and (match := re.match(r"^### #([0-9]+) ", line)):
            numbers.add(int(match[1]))
    return numbers


def cut_short(text: str) -> bool:
    """Whether the notes stopped before the end of their range, so a High risk item may be missing from them."""
    return CUT_SHORT in text
