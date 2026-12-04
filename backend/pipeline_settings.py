# pyright: strict
"""One record for a pipeline, its stages and their requirements (docs/dev/pipelines-v3.md, "Modules", "Stage settings").

The same record is what the editor shows, what the API and the hub send, and what MCP reads. This module is the only
writer of `pipelines`, `stages` and of the requirements set on a stage (`requirements.stage_id`).

- `read` gives the record. Only work stages are in `stages`, in order. Done and Closed come apart, under `done` and
  `closed`: every pipeline ends in them, so a caller can neither remove nor reorder them.
- `check` lists every problem with a record, as sentences. `save` refuses the first one.
- `save` creates or changes a pipeline. Stage and requirement ids are stable: a row in the record with an id is
  changed in place, a row without one is made. A stage left out is retired, a requirement left out is withdrawn, so
  history and answers stay readable. Each save raises `settings_version` by one and logs who changed what.
- `retire` takes a pipeline out of use once it holds no open task.
- `ensure_presets` makes each preset an org does not have yet. Of one the org has, it changes only what nobody set: an
  empty role, and wording that still reads a text the preset shipped with before (EARLIER); and it adds Engineering's
  QA stage once to a pipeline made before QA had one (`_add_qa`).

Every function takes the caller's open write transaction and never commits. Names and signatures are in
docs/dev/pipelines-v3-build.md.
"""

import copy
import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn, cast

from . import access as Access
from . import hubdb_core, pipeline_rights, source_actions, stage_pick, task_engine
from . import pipeline_presets_more as more
from . import pipeline_seats as S
from . import task_requirements as R
from .item_sources import github_release as GR
from .hubdb_core import TICO_ACTOR as SYSTEM
from .slugs import slugify

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

# hubdb_core is untyped: its actor helpers get their types here.
_core: Any = hubdb_core
is_bot: Callable[[object], bool] = _core.is_bot
is_human: Callable[[object], bool] = _core.is_human

PIPELINE_FIELDS = (
    "name",
    "goal",
    "prefix",
    "manager_id",
    "owner_id",
    "private",
    "factory_id",
    "preset",
    "max_snoozes",
    "max_snooze_hours",
)
# A pipeline's old limits on a bot's snooze, kept when a record leaves them out. The engine no longer reads them: a bot's
# snooze ends within task_engine.BOT_SNOOZE_DAYS and is held to the `task.snooze` limit (backend/limits.py).
SNOOZE_LIMITS = ("max_snoozes", "max_snooze_hours")
# The largest each limit may be (backend/api_schemas/pipelines.py publishes them): a number past these is a typo, and a
# far larger one would not fit the column or a date.
MOST_SNOOZES = 100
LONGEST_SNOOZE_HOURS = 24 * 366
SNOOZE_LIMITS_PEOPLE_ONLY = "Only a person changes how often or how long a bot may snooze a task here."
STAGE_FIELDS = (
    "name",
    "purpose",
    "owner",
    "side",
    "by_hand",
    "requests_move_on",
    "task_limit",
    "on_enter",
    "pick",
)
REQUIREMENT_FIELDS = (
    "kind",
    "source",
    "condition",
    "settings",
    "can_push_past",
    "who_oks",
    "person_id",
    "person_ids",
    "line",
)
WHO_OKS = ("none", "people_only", "people_with_exceptions")
OK_KINDS = ("ok", "page")  # the kinds whose "Who OKs" switch means something on a stage (kinds 2 and 3)
NAMES_PERSON = ("ok", "page")  # only a requirement met with a button names someone (C29): a person or a bot
# Routing on answers ("Only when", "Met when") is not built yet: a requirement that carries either is refused at save.
NOT_YET = ("only_when", "met_when")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BUILT_IN = ("done", "closed")
PREFIX = re.compile(r"^[A-Za-z]{1,2}$")
ASSIGNEE = "assignee"

PRESETS: dict[str, Row] = {
    "general": {
        "id": "general",
        "name": "General",
        "goal": "Where every task goes unless it belongs to another pipeline.",
        "prefix": "G",  # General numbers its tasks, as every pipeline with a prefix does
        "manager_id": None,  # the General Manager bot, when the org has one (ensure_presets)
        "owner_id": None,
        "private": False,
        "factory_id": None,
        "preset": "general",
        "stages": [
            {
                "id": "general-todo",
                "name": "To do",
                "purpose": "",
                "owner": ASSIGNEE,
                "by_hand": False,
                "requests_move_on": False,
                "task_limit": None,
                "on_enter": {},
                "requirements": [{"kind": "owner_done"}],
            }
        ],
        "done": {"id": "general-done"},
        "closed": {"id": "general-closed"},
    },
}
GENERAL_MANAGER = "general-manager"  # the built-in bot that manages General (backend/general_manager.py)


def _stage(sid: str, name: str, purpose: str, requirements: list[Row], **more: Any) -> Row:
    return {
        "id": sid,
        "name": name,
        "purpose": purpose,
        "owner": None,  # the stage's role (ROLES), filled by preset()
        "by_hand": False,
        "requests_move_on": False,
        "task_limit": None,
        "on_enter": {},
        "requirements": requirements,
        **more,
    }


def github(condition: str, **settings: object) -> Row:
    """A requirement of kind `item` on the task's GitHub PRs (backend/item_sources/github.py CONDITIONS)."""
    out: Row = {"kind": "item", "source": "github", "condition": condition}
    return {**out, "settings": settings} if settings else out


def _page(line: str, rubric: str, **settings: bool | str) -> Row:
    return {"kind": "page", "line": line, "settings": {"rubric": rubric, **settings}}


def _approval(document: str, rubric: str) -> Row:
    """A stage's document a person approves (task_requirements.APPROVED): the bot writing it in the stage submits it,
    the decision model checks it, then any person approves that version."""
    return {"kind": "page", "line": document, "settings": {"document": document, "rubric": rubric}}


def _people_only(requirement: Row) -> Row:
    """A person's OK no bot can give or push past: the two person sign-offs, on the spec and before release."""
    return {**requirement, "who_oks": "people_only"}


# A finding on the PR description has no line of the diff to point at: the guideline line it breaks (CONTRIBUTING.md
# for a missing Spec, Demo steps or Risk) is its place. Without saying so, the judge is unsure of a page whose one
# finding is that, though it has a place, a severity and why.
# A page with no blocking findings has nothing to place: the judge was unsure of ten such pages in one week (Nov 16 to
# 23), each of which the manager OK'd unchanged. It meets the check when each review names the commit and says what
# it read; its non-blocking notes need no file:line.
# Task #3970 (Chris, Nov 26, on #2913 and #3588): the second review needs only a different maker from the model that
# built the change, and the page names that model; the text Tico Team's Engineering Review stage runs, word for word.
# What a page with no blocking findings needs is asked in the findings part (pipeline_judges.CHECKS["two_reviews"]).
REVIEW_RUBRIC = (
    "Two reviews of the newest commit of every linked PR, each naming that commit and its model, and the page names "
    "the model that built the change: the second review's model is by a different maker than the builder's (it may "
    "share a maker with the first review), and say what each checked. Give each real defect its own finding with "
    "file:line, severity, and why it matters; a finding on the PR description may cite the file:line of the guideline "
    "it breaks. Skip style nits and diff summaries. Say when there are no findings."
)
# The combined Review rubric before the builder rule: the two reviews' models differ (EARLIER, `_follow`).
_REVIEW_RUBRIC_BEFORE_BUILDER = (
    "Two reviews of the newest commit of every linked PR, each naming that commit and its model: use different models "
    "and say what each checked. Give each real defect its own finding with file:line, severity, and why it matters; "
    "a finding on the PR description may cite the file:line of the guideline it breaks. Skip style nits and diff "
    "summaries. Say when there are no findings: a page with no blocking findings meets this when each review names "
    "the commit and says what it read, and its non-blocking notes need no file:line."
)
# The combined Review rubric before a page with no blocking findings was said to meet it (EARLIER, `_follow`).
_REVIEW_RUBRIC_BEFORE_NO_BLOCKERS = (
    "Two reviews of the newest commit of every linked PR, each naming that commit and its model: use different models "
    "and say what each checked. Give each real defect its own finding with file:line, severity, and why it matters; "
    "a finding on the PR description may cite the file:line of the guideline it breaks. Skip style nits and diff "
    "summaries. Say when there are no findings."
)
# The combined Review rubric before a PR-description finding could cite its guideline line (EARLIER, `_follow`).
_REVIEW_RUBRIC_BEFORE_DESCRIPTION = (
    "Two reviews of the newest commit of every linked PR, each naming that commit and its model: use different models "
    "and say what each checked. Give each real defect its own finding with file:line, severity, and why it matters. "
    "Skip style nits and diff summaries. Say when there are no findings."
)
# Every text the combined Review rubric has shipped with: asked as pipeline_judges.CHECKS["two_reviews"].
COMBINED_REVIEW_RUBRICS = (
    REVIEW_RUBRIC,
    _REVIEW_RUBRIC_BEFORE_BUILDER,
    _REVIEW_RUBRIC_BEFORE_NO_BLOCKERS,
    _REVIEW_RUBRIC_BEFORE_DESCRIPTION,
)
# The single-review line the presets shipped before the one Review stage (still recognised, EARLIER).
# Judged from the page alone (Jev is shown the linked PRs' newest commits beside it), and true of a good review of a
# correct change: one with nothing to fix says so. "What is wrong" alone made a clean review read as incomplete, and
# "not a summary" read against the summary every review page opens with (Acme, Nov 11: two good Review pages unsure).
LEGACY_REVIEW_RUBRIC = (
    "A review of the newest commit of every linked PR, naming that commit: what was read and run, what blocks and what "
    "to fix, or that nothing blocks. A summary of the change with nothing read, run or checked does not count."
)
# The QA page a person OKs before the change ships. Until QA had a stage of its own this was Fixes 2's Review page,
# and the numbers below are of that line (evals/pipeline_judge). "A QA page a person approves" and "proof it works:
# screenshots of the running app, or output" widen "output from how it was checked" so a page that proves a visible
# change with screenshots meets it as well; the rest is the calibrated line. The checks themselves are the stage's
# `checks_pass`; the page shows them. "With
# screenshots or output, and how it was checked" read as two things to show, and a clean pair of reviews as nothing found
# (Acme, Nov 11: a good page unsure, p 0.34); pages missing the reviews or the checks stay not met (p under 0.1).
# "On the commit they reviewed" (and the newest commits, now in the context) let a page that says the reviews were of an
# earlier commit than the checks be read as honest, not as missing reviews (rc.4, Nov 11: good pages 0.53 to 0.80).
# Four things and "only these four count" (stress run, Nov 12: six complete pages a person OK'd scored 0.13 to 0.70 on the
# line before, evals/pipeline_judge nov12-*). Jev sank a page for what is the person's or Tico's to handle, not a gap in
# it: CI still running or re-running when the page was written (the stage's own Checks pass holds it until they pass), a
# decision left to the person (keep the change, a target missed), a commit made after the reviews that Reviewer 2 reads
# before the person is asked, and no line restating the work its title and spec already name. Naming each brought those
# pages to 0.73 to 0.93 (the lowest, I08, says nothing of the change but its PR). "A line that only says it passed is
# not output" and "leaves any of them out" keep a page with no check output or without one reviewer under 0.3. Running
# is fine but "not failed", said both in the checks part and in the does-not-meet sentence: with the running clause
# alone a page reporting a red check scored 0.85 to 0.88; said once, either the red pages stayed unsure (about 0.55) or
# a good page with CI running fell to 0.55 to 0.75. Said twice, red pages 0.03 to 0.13, good pages 0.73 to 0.93.
# Task #389 added three things to the four: a verdict to read first, how the change works, and risk and rollback (Nov 14:
# five QA pages had none of them; Chris, Nov 13: "should look really, really clear", with architecture diagrams). The
# four calibrated parts read as they did; the three are CHECKS["qa"] strip, how and rollback. The line before it is
# _QA_RUBRIC_FOUR, in EARLIER, so a company's unedited line follows this one and is asked the same parts meanwhile.
_QA_RUBRIC_FOUR = (
    "A QA page a person approves before the change ships. Shows four things: what changed (the work's title and spec "
    "say what was asked, so naming the work or its PR is enough); proof it works: screenshots of the running app, or "
    "output from how it was checked (test counts, command output, a log line, numbers before and after; a line that "
    "only says it passed is not proof); the checks at the newest commit: passing, or still running or re-running when "
    "the page was written (fine, Tico waits for them), but not failed; and what Reviewer 1 and Reviewer 2 each found on "
    "the commit they reviewed, or that they found nothing to fix. Only these four count. A page that leaves any of them "
    "out, such as one reviewer's findings, or that reports a check failed at the newest commit, does not meet it. A "
    "page with all four meets it even when it reports a target missed, asks the person to decide something (whether "
    "to keep the change, a spec question), lists what was not checked, or says commits were made after the reviews "
    "and a reviewer has not read them yet: the person and Tico handle those. A page may tell only what changed since "
    "the reviews when it names the work or its PR."
)
_QA_RUBRIC_SEVEN = (
    "A QA page a person approves before the change ships. Shows seven things: a verdict to read first (criteria passed, "
    "the checks, open findings, the risk); what changed (the work's title and spec say what was asked, so naming the "
    "work or its PR is enough); proof it works: screenshots of the running app, or output from how it was checked (test "
    "counts, command output, a log line, numbers before and after; a line that only says it passed is not proof); how "
    "it works: a diagram of the parts it touches with the changed ones marked, and the files changed (one file may be "
    "named instead); the risk and the rollback: how to undo it and whether stored data changes; the checks at the newest "
    "commit: passing, or still running or re-running when the page was written (fine, Tico waits for them), but not "
    "failed; and what Reviewer 1 and Reviewer 2 each found on the commit they reviewed, or that they found nothing to "
    "fix. Only these seven count. A page that leaves any of them out, such as one reviewer's findings or the rollback, "
    "or that reports a check failed at the newest commit, does not meet it. A page with all seven meets it even when it "
    "reports a target missed, asks the person to decide something (whether to keep the change, a spec question), lists "
    "what was not checked, or says commits were made after the reviews and a reviewer has not read them yet: the person "
    "and Tico handle those. A page may tell only what changed since the reviews when it names the work or its PR."
)
# Task #6060 (the decision on General #4686): the reviews are the ones that ran. The primary review is by the reviewer the Review
# stage was assigned to, whatever that reviewer is called, and the second is the recorded independent review; each
# review's findings come with what became of them. The line before is _QA_RUBRIC_SEVEN, in EARLIER, so the live line
# is still asked the calibrated parts while `_follow` moves it.
QA_RUBRIC = (
    "A QA page a person approves before the change ships. Shows seven things: a verdict to read first (criteria passed, "
    "the checks, open findings, the risk); what changed (the work's title and spec say what was asked, so naming the "
    "work or its PR is enough); proof it works: screenshots of the running app, or output from how it was checked (test "
    "counts, command output, a log line, numbers before and after; a line that only says it passed is not proof); how "
    "it works: a diagram of the parts it touches with the changed ones marked, and the files changed (one file may be "
    "named instead); the risk and the rollback: how to undo it and whether stored data changes; the checks at the newest "
    "commit: passing, or still running or re-running when the page was written (fine, Tico waits for them), but not "
    "failed; and what the primary review (by the reviewer the Review stage was assigned to, whatever that reviewer is "
    "called) and the recorded independent second review each found on the commit they reviewed and what became of "
    "each finding (fixed, declined, or still open), or that they found nothing to fix. Only these seven count. A page "
    "that leaves any of them out, such as one review's findings or the rollback, or that reports a check failed at the "
    "newest commit, does not meet it. A page with all seven meets it even when it reports a target missed, asks the "
    "person to decide something (whether to keep the change, a spec question), lists what was not checked, or says "
    "commits were made after the reviews and a reviewer has not read them yet: the person and Tico handle those. A page "
    "may tell only what changed since the reviews when it names the work or its PR."
)
# A spec with no acceptance criteria passed the old line at p 0.72 to 0.81 (rc.4 eval, Nov 11); the scope's in and out
# and checkable criteria are what a builder builds from. "Only these three count" (rc.5, Nov 11): good specs of the
# length bots write (6,500 to 25,000 characters) scored 0.66 to 0.82 on the line without it, as if every extra section
# were a doubt; with it 0.88 to 0.95, and a spec with no criteria stays at 0.15 to 0.22.
SPEC_RUBRIC = (
    "States the goal, the scope (what is in and what is out), and what done looks like as acceptance criteria someone "
    "can check. Only these three count: a page with all three meets it however long it is and whatever else it holds."
)
# "What was run or looked at there, and what it gave" keeps a page that only says it works from passing (p 0.66 to 0.74
# on the old line), and a page that shows it scores higher.
VALIDATE_RUBRIC = (
    "Names the version production runs and shows the change working in that version: what was run or looked at there, "
    "and what it gave. If that version is older than the release that holds this work, it is not yet."
)
# The Release report a person approves before the PRs merge: what is shipping, judged from the report alone.
RELEASE_RUBRIC = (
    "Says what is shipping: the change in a few plain lines, the PRs it merges at their newest commits, and anything a "
    "person should know before it merges (a migration, a setting, what is left out)."
)
QA_STAGE = "engineering-qa"  # the QA report before the change ships (`_add_qa` brings it to a company)


_QA_PURPOSE_BOTH_REVIEWERS = (
    "Write the QA report: what changed, before and after screenshots of the running app (or the output that proves a "
    "change with nothing to see), the checks at the newest commit and what both reviewers found. When it meets the bar "
    "the task goes to Release; no person signs it (the person's sign-off was the spec's Approval). To change it, write "
    "the next version."
)
# Task #6060: the live Engineering QA goal since settings v28 (Dec 3), which this preset now ships. The text before is
# _QA_PURPOSE_BOTH_REVIEWERS, in EARLIER.
QA_PURPOSE = (
    "Write the QA report: what changed, before and after screenshots of the running app (or the output that proves a "
    "change with nothing to see), and the checks at the newest commit. Use the recorded review by the assigned reviewer "
    "and the recorded independent second review. Name the commit each reviewed and account for each review's findings, "
    "fixes and open items, or state its clean outcome. Call out any missing review or outcome. When the report meets "
    "the bar the task goes to Release; no person signs it (the person's sign-off was the spec's Approval). To change "
    "it, write the next version."
)
# QA's purpose while a person approved the QA report: what `_add_qa` gives a QA whose page is still people only.
_QA_PURPOSE_PERSON = (
    "Write the QA report: what changed, before and after screenshots of the running app (or the output that proves a "
    "change with nothing to see), the checks at the newest commit and what both reviewers found. Writing it here "
    "submits it; a person approves it to ship. To change it, write the next version; Tico asks the person again when "
    "there are new commits."
)
# The texts of stages a company of the pair before Nov 26 keeps but the preset no longer has in that shape: Merge, and a
# QA a person still signs. `_follow` moves their unedited lines to these, where the stage's requirements (and which of
# them are people only) are these and every stage the text names is there (Merge's sends a task back to QA).
_MERGE_PURPOSE = (
    "The PRs are in the merge queue. If GitHub takes one out, queue it again, fix it on its branch, or send the task "
    "back to QA."
)
KEPT_TEXTS: dict[str, dict[str, tuple[str, list[tuple[str, bool]], tuple[str, ...]]]] = {
    "engineering": {
        "engineering-merge/purpose": (_MERGE_PURPOSE, [("item:github.pr_merged", False)], (QA_STAGE,)),
        "engineering-qa/purpose": (_QA_PURPOSE_PERSON, [("item:github.checks_pass", False), ("page", True)], ()),
    },
}
RELEASE_PURPOSE = (
    "Entering Release queues the PRs to merge. If GitHub takes one out, queue it again, fix it on its branch, or send "
    "the task back to QA. The task leaves when a published release holds the merge."
)


def _review(sid: str) -> Row:
    return _stage(
        sid,
        "Review",
        "Review the newest commit of every linked PR. File a subtask here with tico task child <id> --check-model "
        "<runtime>:<model> --role review --title \"Review: second opinion\", with the PRs and commits in --body. "
        "Choose a model by a different maker than the model that built the change, name the builder's model, and "
        "attach both reviews in one Review page.",
        [_page("Review page", REVIEW_RUBRIC, at_head=True), {"kind": "linked_done"}],
    )


# The Product and Engineering presets (docs/dev/pipelines-v3.md "Default pipelines"): Product decides, Engineering builds
# and ships. Every new company's that builds software (a blank answer is yes), once its setup is finished
# (ensure_presets). One person sign-off, the Spec's Approval; QA is the decision model's and Release queues the merge
# (Nov 26, as Tico Team runs them since Nov 18).
PRESETS["engineering"] = {
    "id": "engineering",
    "name": "Engineering",
    "goal": "From a task to a published release.",
    "prefix": "E",
    "manager_id": None,
    "owner_id": None,
    "private": False,
    "factory_id": "product",
    "preset": "engineering",
    "stages": [
        _stage("engineering-on-deck", "On deck", "Waits for room in Build, oldest first.", []),
        _stage(
            "engineering-build",
            "Build",
            "Build it in its own thread, open a PR and link it, and get the checks green.",
            [github("pr_open"), github("checks_pass")],
            task_limit=3,
        ),
        _review("engineering-review-1"),
        _stage(
            "engineering-fixes-1",
            "Fixes",
            "Fix what the review found, push, and say done once the checks are green.",
            [{"kind": "owner_done"}, github("checks_pass")],
        ),
        _stage(
            QA_STAGE,
            "QA",
            QA_PURPOSE,
            [
                github("checks_pass"),
                {**_approval("QA report", QA_RUBRIC), "who_oks": "none"},
            ],  # the decision model's alone
        ),
        _stage(
            "engineering-release",
            "Release",
            RELEASE_PURPOSE,
            [github("pr_merged"), github("in_release")],
            on_enter={"act": "github.queue"},  # Merge is folded in here
        ),
    ],
    "done": {"id": "engineering-done"},
    "closed": {"id": "engineering-closed"},
}
IDEAS_PURPOSE = "One line: what and why. Ideas rest here; the owner moves one to Spec when they pick it up."
_IDEAS_PURPOSE_ON_ROOM = (
    "Ideas move on to Spec by themselves when Spec has room, oldest first. Snooze one to park it; a bot's own idea "
    "starts snoozed."
)
SPEC_OK_STAGE = "product-spec-ok"  # the Spec's Approval: the one person sign-off of the pair
PRESETS["product"] = {
    "id": "product",
    "name": "Product",
    "goal": "Discerning, high-quality specs that ship",
    "prefix": "P",
    "manager_id": None,
    "owner_id": None,
    "private": False,
    "factory_id": "product",
    "preset": "product",
    "stages": [
        _stage(
            "product-ideas",
            "Ideas",
            IDEAS_PURPOSE,
            [],  # nothing to approve: a person or the owner moves an idea to Spec (backend/idea_checks.py)
            by_hand=True,
        ),
        _stage(
            "product-spec",
            "Spec",
            "A spec a builder can build from.",
            [{**_approval("Spec", SPEC_RUBRIC), "who_oks": "none"}],  # the decision model's; Approval is the person's
            task_limit=20,  # room for every owner
        ),
        _stage(
            SPEC_OK_STAGE,
            "Approval",
            "A person approves the spec. This is the only person sign-off; after it, Engineering builds, QAs and releases "
            "without asking again.",
            [_people_only(_approval("Spec", SPEC_RUBRIC))],
        ),
        _stage(
            "product-in-development",
            "In development",
            "Engineering builds it. This task leaves when every Engineering task filed for it is Done.",
            [{"kind": "linked_done"}],
            on_enter={"file_into": "engineering"},
        ),
        _stage(
            "product-validate",
            "Validate",
            "Check it in production and attach a Checked in production page that names the version production runs.",
            [_page("Checked in production", VALIDATE_RUBRIC, with_release=True, document="Checked in production")],
        ),
    ],
    "done": {"id": "product-done"},
    "closed": {"id": "product-closed"},
}
# Features (Nov 14, docs/dev/pipelines-v3.md "Features"): one pipeline from the Spec to production, under the id and name
# Product, the default for a company that built software from 0.6 until the pair came back as the default (Nov 26). It
# is LEGACY now: kept for the companies that have it, never made again. One feature owner, the task's assignee, holds it from Spec to Validate in one task and
# one session; the reviewers, the QA Owner and the Release Owner hold their stages as on Engineering. A feature starts as
# a chat and its first approval is the Spec (no pitch, Nov 16). Any person approves the Spec and the Release report
# (people only, nobody named), and a bot never does.
IDEAS_STAGE = "product-ideas"  # the pair's Ideas, and the Pitch stage Product had until Nov 16 (idea_checks)
# Related input (backend/related_input.py): Jev picks 1 to 2 bots over the bar, each adds one round of comments to the
# spec page; it never blocks and moves on after 4 hours.
RELATED_INPUT = "related_input"
FEATURES = "features"  # the preset's key and `preset` column: "product" is the Product of the pair
PRESETS[FEATURES] = {
    "id": "product",
    "name": "Product",
    "goal": "From a spec to something checked in production",
    "prefix": "P",
    "manager_id": None,
    "owner_id": None,
    "private": False,
    "factory_id": "product",
    "preset": FEATURES,
    "stages": [
        _stage(
            "product-spec",
            "Spec",
            "A feature starts as a chat. Write the Spec from it (skill write-the-spec): tico task attach <id> spec.html "
            "--doc Spec. The decision model checks it.",
            [_approval("Spec", SPEC_RUBRIC)],
            owner=ASSIGNEE,
        ),
        _stage(
            "product-related",
            "Related input",
            "The bots this touches add one round of comments to the spec page. Never blocks; moves on after 4 hours.",
            [{"kind": RELATED_INPUT}],
            owner=ASSIGNEE,
        ),
        _stage(
            "product-ok-spec",
            "OK spec",
            "Write the next version of the Spec with what the comments changed (skill write-the-spec): writing it here "
            "submits it. Any person approves it.",
            [_people_only(_approval("Spec", SPEC_RUBRIC))],
            owner=ASSIGNEE,
        ),
        _stage(
            "product-build",
            "Build",
            "Build it, open a PR, link it and get the checks green (skill build-and-open-a-pr), then hand it to review "
            "(skill hand-off-to-review).",
            [github("pr_open"), github("checks_pass")],
            owner=ASSIGNEE,
        ),
        _review("product-review-1"),
        _stage(
            "product-fixes-1",
            "Fixes",
            "Fix what the review found, push, and say done once the checks are green (skill fix-review-findings).",
            [{"kind": "owner_done"}, github("checks_pass")],
            owner=ASSIGNEE,
        ),
        _stage(
            "product-qa",
            "QA",
            "Write the QA report (skill make-the-qa-page): what changed, before and after screenshots of the running "
            "app (or the output that proves a change with nothing to see), the checks at the newest commit and what "
            "both reviewers found. Writing it here submits it; a person approves it. To change it, write the next "
            "version; Tico asks the person again when there are new commits.",
            [github("checks_pass"), _people_only(_approval("QA report", QA_RUBRIC))],
        ),
        _stage(
            "product-ok-release",
            "OK release",
            "Write the Release report: what is shipping. Writing it here submits it; any person approves it. Then it "
            "merges.",
            [_people_only(_approval("Release report", RELEASE_RUBRIC))],
            owner=ASSIGNEE,
        ),
        _stage(
            "product-merge",
            "Merge",
            "The PRs are in the merge queue. If GitHub takes one out, queue it again, fix it on its branch, or send "
            "the task back to QA.",
            [github("pr_merged")],
            on_enter={"act": "github.queue"},
        ),
        _stage(
            "product-validate",
            "Validate",
            "Check it in production and attach a Checked in production page that names the version production runs "
            "(skill validate-in-production).",
            [_page("Checked in production", VALIDATE_RUBRIC, with_release=True, document="Checked in production")],
            owner=ASSIGNEE,
        ),
    ],
    "done": {"id": "product-done"},
    "closed": {"id": "product-closed"},
}
# Every text a preset line shipped with before its current one, by where it sits (`preset_texts`). A company's line
# that still reads one of these was never edited, so `ensure_presets` moves it to the current text (`_follow`). When you
# change a preset line, add the text it had to its list here: backend/tests/test_preset_texts.py fails until you do.
_REVIEW_RC3 = (
    "A real review of the newest commit of every linked PR: what was read and run, what is wrong, and what to fix. Not a "
    "summary of the change."
)
# What Fixes 2 said and checked while the page a person OKs was on it, before QA had a stage of its own.
_FIXES_2_PURPOSE_QA = (
    "Fix what the second review found and attach a Review page that shows what was built, the checks at the newest "
    "commit and what both reviewers found. A person OKs that page: to change it, attach the new version; Tico asks the "
    "person. Never ask your own OK of it."
)
_FIXES_2_PURPOSE = (
    "Fix what the second review found, push, and say done once the checks are green. When it found nothing, "
    "say done at once."
)
_FIXES_2_RUBRIC_QA = (
    "Shows four things: what was built (the work's title and spec say what was asked, so naming the work or its PR "
    "is enough); output from how it was checked (test counts or command output; a line that only says it passed is "
    "not output); the checks at the newest commit: passing, or still running or re-running when the page was written "
    "(fine, Tico waits for them), but not failed; and what Reviewer 1 and Reviewer 2 each found on the commit they "
    "reviewed, or that they found nothing to fix. Only these four count. A page that leaves any of them out, such as "
    "one reviewer's findings, or that reports a check failed at the newest commit, does not meet it. A page with all "
    "four meets it even when it reports a target missed, asks the person to decide something (whether to keep the "
    "change, a spec question), lists what was not checked, or says commits were made after the reviews and a "
    "reviewer has not read them yet: the person and Tico handle those. A page may tell only what changed since the "
    "reviews when it names the work or its PR."
)
_FIXES_2_RUBRICS = (
    "Shows what was built, with screenshots or output, and how it was checked. Enough for a person to OK it "
    "without opening the code.",
    "Shows what was built, with screenshots or output, and how it was checked; that the checks pass at the newest "
    "commit; and what Reviewer 1 and Reviewer 2 found. Enough for a person to OK it without opening the code.",
    "Shows what was built, with output from how it was checked; that the checks pass at the newest commit; and what "
    "Reviewer 1 and Reviewer 2 found, or that they found nothing to fix. Enough for a person to OK it without opening "
    "the code.",
    "Shows what was built, with output from how it was checked; that the checks pass at the newest commit; and what "
    "Reviewer 1 and Reviewer 2 found on the commit they reviewed, or that they found nothing to fix. Enough for a person "
    "to OK it without opening the code.",
    _FIXES_2_RUBRIC_QA,
)
# The Review stage's purpose before the builder rule (task #3970): a second review by any different model.
_REVIEW_PURPOSE_BEFORE_BUILDER = (
    "Review the newest commit of every linked PR. File a subtask here with tico task child <id> --check-model "
    "<runtime>:<model> --role review --title \"Review: second opinion\", with the PRs and commits in --body. "
    "Choose a different model and attach both reviews in one Review page."
)
_REVIEW_PURPOSE_BEFORE_BODY = (
    "Review the newest commit of every linked PR. File a subtask here with tico task child <id> --check-model "
    "<runtime>:<model> --role review --title \"Review: second opinion\", with the PRs and commits in its message. "
    "Choose a different model and attach both reviews in one Review page."
)
EARLIER: dict[str, tuple[str, ...]] = {
    "product-ideas/purpose": (
        "Ideas wait here. Move one to Spec when it is worth a spec. Snooze one to park it.",
        _IDEAS_PURPOSE_ON_ROOM,
    ),
    "engineering-review-1/page/rubric": (
        LEGACY_REVIEW_RUBRIC,
        _REVIEW_RC3,
        _REVIEW_RUBRIC_BEFORE_DESCRIPTION,
        _REVIEW_RUBRIC_BEFORE_NO_BLOCKERS,
        _REVIEW_RUBRIC_BEFORE_BUILDER,
    ),
    "product-review-1/page/rubric": (
        LEGACY_REVIEW_RUBRIC,
        _REVIEW_RUBRIC_BEFORE_DESCRIPTION,
        _REVIEW_RUBRIC_BEFORE_NO_BLOCKERS,
        _REVIEW_RUBRIC_BEFORE_BUILDER,
    ),
    "engineering-review-1/purpose": (
        "Review the newest commit and attach a Review page.",
        _REVIEW_PURPOSE_BEFORE_BODY,
        _REVIEW_PURPOSE_BEFORE_BUILDER,
    ),
    "product-review-1/purpose": (
        "Review the newest commit and attach a Review page.",
        _REVIEW_PURPOSE_BEFORE_BODY,
        _REVIEW_PURPOSE_BEFORE_BUILDER,
    ),
    "engineering-fixes-2/purpose": (
        "Fix what the second review found and attach a Review page that shows what was built.",
        "Fix what the second review found and attach a Review page that shows what was built, the checks at the "
        "newest commit and what both reviewers found.",
        _FIXES_2_PURPOSE_QA,
    ),
    # The page a person OKs was Fixes 2's until QA had a stage of its own: `_add_qa` moves it there as it was, and
    # `_follow` then moves an unedited line and check to QA's.
    "engineering-qa/purpose": (
        "Build the QA page: what changed, before and after screenshots of the running app (or the output that proves a "
        "change with nothing to see), the checks at the newest commit and what both reviewers found. A person approves "
        "it to ship. To change it, attach the new version; Tico asks the person. Never ask your own OK of it.",
        "Build the QA page: what changed, before and after screenshots of the running app (or the output that proves a "
        "change with nothing to see), the checks at the newest commit and what both reviewers found. A person approves "
        "it to ship. To change it, attach the new version; Tico asks the person again when there are new commits or it "
        "is another page. Never ask your own OK of it.",
        _QA_PURPOSE_PERSON,
        _QA_PURPOSE_BOTH_REVIEWERS,
    ),
    # Nov 26: QA is the decision model's and Release queues the merge (Merge folded in). Neither follows onto a stage
    # whose requirements are not the preset's (`_follow`): a QA a person still signs keeps its line, as does a Release
    # after Merge.
    "engineering-release/purpose": ("Waits for a published release that holds the merge.",),
    # Nov 16: stage approvals name a document; Product has no pitch (a feature starts as a chat).
    "product/goal": ("From a pitch to something checked in production",),
    # Nov 18: the Spec skill is write-the-spec; write-a-spec never existed.
    "product-spec/purpose": (
        "Write the spec page with the person who OK'd the pitch (skill write-a-spec).",
        "A feature starts as a chat. Write the Spec from it (skill write-a-spec): tico task attach <id> spec.html "
        "--doc Spec. The decision model checks it.",
    ),
    "product-spec/page/line": ("Spec page",),
    "product-ok-spec/purpose": (
        "Attach the spec page with what the comments changed (skill write-a-spec). Any person OKs it.",
        "Write the next version of the Spec with what the comments changed (skill write-a-spec): writing it here "
        "submits it. Any person approves it.",
    ),
    "product-ok-spec/page/line": ("Spec page",),
    "product-qa/purpose": (
        "Build the QA page (skill make-the-qa-page): what changed, before and after screenshots of the running app (or "
        "the output that proves a change with nothing to see), the checks at the newest commit and what both reviewers "
        "found. A person approves it. To change it, attach the new version; Tico asks the person again when there are "
        "new commits or it is another page. Never ask your own OK of it.",
    ),
    "product-qa/page/line": ("QA page",),
    "product-ok-release/purpose": ("Any person OKs the release. Then it merges.",),
    "engineering-qa/page/line": ("Review page", "QA page"),
    "engineering-qa/page/rubric": (*_FIXES_2_RUBRICS, _QA_RUBRIC_FOUR, _QA_RUBRIC_SEVEN),
    "product-qa/page/rubric": (_QA_RUBRIC_FOUR, _QA_RUBRIC_SEVEN),
    "engineering-merge/purpose": (
        "The PRs are in the merge queue. If GitHub takes one out, queue it again, fix it on its branch, or send the "
        "task back to Fixes 2.",
    ),
    "product-spec/page/rubric": (
        "Covers goal, scope, what done looks like",
        "States the goal, the scope (what is in and what is out), and what done looks like as acceptance criteria "
        "someone can check.",
    ),
    "product-validate/page/rubric": (
        "Names the version production runs and shows the change working there. If that version is older than the "
        "release that holds this work, it is not yet.",
    ),
}
# Features, every new company's from 0.6 until the pair came back. Kept for the companies that have it, so their open
# tasks finish where they are and its upkeep (`_fill`, `_follow`) goes on; never made again, nor the pair beside it. A
# person adds Engineering and Product beside it (`add_preset`) and retires it once it holds no open task.
LEGACY = (FEATURES,)
PAIR = ("engineering", "product")  # Engineering first: Product files into it
SOFTWARE = (*PAIR, FEATURES)  # the presets only a company that builds software gets
FACTORY = {"id": "product", "name": "Product", "goal": "From an idea to something checked in production."}
# Who fills each preset's manager, its stage owners (including older stages), and which pages a person OKs (D5, D9).
ROLES: dict[str, Row] = {
    "engineering": {
        "manager": S.ENGINEERING_MANAGER,
        "stages": {
            "engineering-on-deck": S.BUILDER,
            "engineering-build": S.BUILDER,
            "engineering-review-1": S.REVIEWER_1,
            "engineering-fixes-1": S.BUILDER,
            "engineering-review-2": S.REVIEWER_2,
            "engineering-fixes-2": S.BUILDER,
            QA_STAGE: S.BUILDER,
            "engineering-merge": S.RELEASE_MANAGER,  # the stage Release took in, on companies that keep it
            "engineering-release": S.RELEASE_MANAGER,
        },
        "ok": (),  # no person signs anything on Engineering
    },
    "product": {
        "manager": S.PRODUCT_MANAGER,
        "stages": {
            "product-ideas": S.PRODUCT_OWNER,
            "product-spec": S.PRODUCT_OWNER,
            SPEC_OK_STAGE: S.PRODUCT_OWNER,
            "product-in-development": S.PRODUCT_OWNER,
            "product-validate": S.PRODUCT_OWNER,
        },
        "ok": (SPEC_OK_STAGE,),  # the Spec's Approval names its person; the Spec stage is the decision model's
    },
}
ROLES[FEATURES] = {
    "manager": S.PRODUCT_MANAGER,
    # Every other stage is the task's assignee's: its feature owner.
    "stages": {
        "product-review-1": S.REVIEWER_1,
        "product-review-2": S.REVIEWER_2,
        "product-qa": S.QA_OWNER,
        "product-merge": S.RELEASE_MANAGER,
    },
    "ok": ("product-qa",),  # the QA report's person, as on Engineering; the Spec and Release report name nobody
}
# Growth Experiments, Lead, Opportunity, Customer and Success Experiments, with their Growth and Success factories.
PRESETS.update(more.PRESETS)
ROLES.update(more.ROLES)
EARLIER.update(more.EARLIER)


def _h() -> Any:
    from . import hubdb

    return hubdb


def _refuse(conn: "sqlite3.Connection", by: str, rule: str, detail: str) -> NoReturn:
    _h().refuse(conn, by, rule, detail)
    raise AssertionError("refuse() always raises")  # pragma: no cover


def _loads(value: object) -> Any:
    return _h()._json(value, {}) if isinstance(value, str) else value


def _as_dict(value: object) -> Row | None:
    """A dict with text keys, or None for anything that is not a dict."""
    if not isinstance(value, dict):
        return None
    return {str(k): v for k, v in cast("dict[object, Any]", value).items()}


# ----------------------------------------------------------------------------- read
def _requirement_out(row: Row) -> Row:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "source": row.get("source"),
        "condition": row.get("condition"),
        "settings": _loads(row.get("settings")) or {},
        "can_push_past": bool(row.get("can_push_past")),
        "who_oks": row.get("who_oks") or "none",
        "person_id": row.get("person_id"),
        "line": row.get("line") or "",
        **({"person_ids": list(R.approvers(row))} if R.shared(row) else {}),
    }


def _stage_out(conn: "sqlite3.Connection", row: Row) -> Row:
    return {
        "id": row["id"],
        "name": row["name"],
        "purpose": row.get("purpose") or "",
        "owner": row.get("owner"),
        "side": bool(row.get("side")),
        "by_hand": bool(row.get("by_hand")),
        "requests_move_on": bool(row.get("requests_move_on")),
        "task_limit": row.get("task_limit"),
        "on_enter": _loads(row.get("on_enter")) or {},
        "requirements": [_requirement_out(r) for r in R.on_stage(conn, row["id"])],
        **_pick_out(conn, row),
    }


def _pick_out(conn: "sqlite3.Connection", row: Row) -> Row:
    """A stage's "One of several" (backend/stage_pick.py): `pick` with the bots, Take turns or Random, Limit each,
    Prefer and whether the pick becomes the task's owner, each bot's model family, and `pick_next`, who gets the next
    task in one sentence. A stage with one owner has neither."""
    pick = stage_pick.config(row)
    if not pick:
        return {}
    families = {bot: stage_pick.family_name(stage_pick.family(conn, bot)) for bot in pick.bots}
    return {"pick": {**stage_pick.view(pick), "families": families}, "pick_next": stage_pick.next_line(conn, row)}


def read(conn: "sqlite3.Connection", pipeline_id: str) -> Row | None:
    """The record of one pipeline: its own fields, its work stages in order with their requirements, and its Done and
    Closed stages apart. None when there is no such pipeline. A retired one reads with `retired_at` set."""
    row = task_engine.pipeline(conn, pipeline_id)
    if not row:
        return None
    order = task_engine.stages(conn, pipeline_id)
    out: Row = {"id": row["id"], **{key: row.get(key) for key in PIPELINE_FIELDS}}
    out["goal"] = out["goal"] or ""
    out["private"] = bool(out["private"])
    out["settings_version"] = int(row.get("settings_version") or 1)
    out["retired_at"] = row.get("retired_at")
    out["stages"] = [_stage_out(conn, s) for s in order if s["kind"] == "work"]
    for kind in BUILT_IN:
        found = next((s for s in order if s["kind"] == kind), None)
        out[kind] = {"id": found["id"], "name": found["name"], "side": False} if found else None
    return out


def prime(conn: "sqlite3.Connection", pipeline_ids: list[str]) -> None:
    """Read what `read` takes of many pipelines together, for the `read` of each that follows in this snapshot: their
    rows, their stages and their stages' requirements, one statement a table however many pipelines."""
    task_engine.prime_parts(conn, (), pipeline_ids)
    task_engine.prime_stages(conn, pipeline_ids)
    R.prime_stages(
        conn, [s["id"] for pid in pipeline_ids for s in task_engine.stages(conn, pid) if s["kind"] == "work"]
    )


# ----------------------------------------------------------------------------- the shape of a record
def _text(value: object, what: str, problems: list[str]) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        problems.append(f"{what} must be text.")
        return ""
    return value.strip()


def _ref(value: object, what: str, problems: list[str]) -> str | None:
    return _text(value, what, problems) or None


def _flag(value: object, what: str, problems: list[str], default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    problems.append(f"{what} is on or off.")
    return default


def _count(value: object, sentence: str, problems: list[str], most: int | None = None) -> int | None:
    """A whole number above zero (and at most `most`, when given), or None for nothing."""
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= (most or value):
        return value
    problems.append(sentence)
    return None


def _dict(value: object, sentence: str, problems: list[str]) -> Row:
    if value is None:
        return {}
    found = _as_dict(value)
    if found is None:
        problems.append(sentence)
        return {}
    return found


def _list(value: object, sentence: str, problems: list[str]) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        problems.append(sentence)
        return []
    return list(value)  # pyright: ignore[reportUnknownArgumentType]


def _requirement_in(raw: object, stage_name: str, problems: list[str]) -> Row:
    item = _dict(raw, f"A requirement on {stage_name} is not a requirement.", problems)
    kind = _text(item.get("kind"), f"A requirement's kind on {stage_name}", problems)
    source = _ref(item.get("source"), f"A requirement's source on {stage_name}", problems)
    condition = _ref(item.get("condition"), f"A requirement's condition on {stage_name}", problems)
    ok_kind = kind in OK_KINDS
    never = R.never_pushed_past({"kind": kind, "source": source, "condition": condition})
    push = _flag(item.get("can_push_past"), f"Can be pushed past on {stage_name}", problems, default=not never)
    who = _text(item.get("who_oks"), f"Who OKs on {stage_name}", problems) or (
        "people_with_exceptions" if ok_kind else "none"
    )
    return {
        "id": _ref(item.get("id"), f"A requirement id on {stage_name}", problems),
        "kind": kind,
        "source": source,
        "condition": condition,
        "settings": _dict(item.get("settings"), f"A requirement's settings on {stage_name} are not a set.", problems),
        "can_push_past": push,
        "who_oks": who,
        **_people_in(item, stage_name, problems),
        "line": _text(item.get("line"), f"A requirement's line on {stage_name}", problems),
        **{key: True for key in NOT_YET if item.get(key) is not None},
    }


def _people_in(item: Row, stage_name: str, problems: list[str]) -> Row:
    """Who answers a requirement: `person_ids`, the people who may each approve a page (the first answer settles it),
    kept as given, one person or none included (`_check` reads each one), with `person_id` the first of them; else
    `person_id` alone, one person or bot (the older input). An empty list names nobody: the page goes to the owner or
    an Admin (waiting_on.asked_of)."""
    person = _ref(item.get("person_id"), f"The person on a requirement on {stage_name}", problems)
    raw = item.get("person_ids")
    if raw is None:
        return {"person_id": person, "person_ids": None}
    listed = _list(raw, f"{BAD_PEOPLE}, in a list (on {stage_name}).", problems)
    if any(not isinstance(found, str) or not found.strip() for found in listed):
        problems.append(f"{BAD_PEOPLE}: none is empty (on {stage_name}).")
    people = list(dict.fromkeys(str(found).strip() for found in listed if isinstance(found, str) and found.strip()))
    return {"person_id": people[0] if people else None, "person_ids": people}


# The start of the problem a `person_ids` entry that is not a person's id makes: a malformed request (422), not a
# pipeline that can't be saved as it is.
BAD_PEOPLE = "Each person who approves a page is a person here, human:<id>"
# Only a stage's document approval (task_requirements.document_of) takes a list of approvers: also a 422.
DOCUMENT_ONLY = "Only a document approval names a list of people who approve it"
# A decision model check asks its rubric of the task: one with none, or only spaces, is a 422.
CHECK_NEEDS_RUBRIC = "A decision model check needs its question: write what the decision model checks"
# A stage with a Skip this stage when rule (stage_rules.skip_problem) cannot take what a skip would leave undone or
# open: an on-enter action, a requirement nobody pushes past or only a person OKs, or the first place. Also a 422.
SKIP_CONFLICT = "Retire the stage's Skip this stage when rule first"


def _stored_people(req: Row) -> str | None:
    """What `requirements.person_ids` holds: the list as given, or NULL when there is none."""
    people = req.get("person_ids")
    return None if people is None else _h()._dump(people)


# A stage has no expected time any more: a write that still sets one is refused with what holds a bot to time instead.
EXPECTED_MOVED = (
    "A stage has no expected time any more ({}): the pipeline limits how often and how long a bot snoozes a task "
    "(max_snoozes, max_snooze_hours)."
)


def _stage_in(raw: object, position: int, problems: list[str]) -> Row:
    item = _dict(raw, f"Stage {position + 1} is not a stage.", problems)
    name = _text(item.get("name"), f"Stage {position + 1}'s name", problems)
    label = name or f"stage {position + 1}"
    side = _flag(item.get("side"), f"Side stage on {label}", problems)
    if side and item.get("kind", "work") != "work":
        problems.append(f"Only a work stage can be a side stage ({label}).")
    if item.get("expected_minutes"):
        problems.append(EXPECTED_MOVED.format(label))
    return {
        "id": _ref(item.get("id"), f"The id of {label}", problems),
        "name": name,
        "purpose": _text(item.get("purpose"), f"The purpose of {label}", problems),
        "owner": _ref(item.get("owner"), f"The owner of {label}", problems),
        "pick": item.get("pick"),  # checked with the owner (`_check_pick`)
        "side": side,
        "by_hand": side or _flag(item.get("by_hand"), f"Tasks leave by hand on {label}", problems),
        "requests_move_on": not side
        and _flag(item.get("requests_move_on"), f"A person's request moves on, on {label}", problems),
        "task_limit": None
        if side
        else _count(item.get("task_limit"), f"The limit on {label} is a whole number above zero.", problems),
        "on_enter": _dict(
            item.get("on_enter"),
            f"On enter on {label} is nothing, file a linked task into a pipeline, or queue the PRs to merge.",
            problems,
        ),
        "requirements": [
            _requirement_in(r, label, problems)
            for r in _list(item.get("requirements"), f"The requirements on {label} are not a list.", problems)
        ],
        **({"skip_rule": _skip_rule_in(item["skip_rule"], label, problems)} if "skip_rule" in item else {}),
    }


# The longest Skip this stage when question (stage_rules_api.TEXT_MAX).
SKIP_QUESTION_MAX = 1000


def _skip_rule_in(raw: object, label: str, problems: list[str]) -> Row:
    """A stage's Skip this stage when, saved with the record (`_write_skip_rules`): null, or a question of "" or only
    spaces, retires the stage's rule; a question adds one or changes it. `rule_id` and `revision` are the rule as the
    editor read it (none: it read no rule), so a rule someone else added or changed since is refused, not overwritten."""
    if raw is None:
        return {"question": "", "rule_id": None, "revision": None, "checked": False}
    item = _dict(raw, f"Skip this stage when on {label} is a question, or null.", problems)
    question = _text(item.get("question"), f"Skip this stage when on {label}", problems)
    if len(question) > SKIP_QUESTION_MAX:
        problems.append(f"Skip this stage when on {label} is at most {SKIP_QUESTION_MAX} characters.")
    revision = item.get("revision")
    if revision is not None and (not isinstance(revision, int) or isinstance(revision, bool) or revision < 1):
        problems.append(f"The revision of Skip this stage when on {label} is a whole number.")
        revision = None
    return {
        "question": question,
        "rule_id": _ref(item.get("rule_id"), f"The rule of Skip this stage when on {label}", problems),
        "revision": revision,
        "checked": True,
    }


def _parse(record: object) -> tuple[Row, list[str]]:
    """The record with every field in its place and its defaults filled in, and the problems with its shape."""
    problems: list[str] = []
    item = _dict(record, "A pipeline record is a set of fields.", problems)
    prefix = _ref(item.get("prefix"), "The prefix", problems)
    out: Row = {
        "id": _ref(item.get("id"), "The pipeline's id", problems),
        "name": _text(item.get("name"), "The name", problems),
        "goal": _text(item.get("goal"), "The goal", problems),
        "prefix": prefix.upper() if prefix and PREFIX.match(prefix) else prefix,
        "manager_id": _ref(item.get("manager_id"), "The manager", problems),
        "owner_id": _ref(item.get("owner_id"), "The owner", problems),
        "private": _flag(item.get("private"), "Private", problems),
        "factory_id": _ref(item.get("factory_id"), "The factory", problems),
        "preset": _ref(item.get("preset"), "The preset", problems),
        "max_snoozes": _count(
            item.get("max_snoozes"),
            f"The most snoozes in a stage is a whole number from 1 to {MOST_SNOOZES}.",
            problems,
            MOST_SNOOZES,
        ),
        "max_snooze_hours": _count(
            item.get("max_snooze_hours"),
            f"The longest snooze is a whole number of hours from 1 to {LONGEST_SNOOZE_HOURS}.",
            problems,
            LONGEST_SNOOZE_HOURS,
        ),
    }
    out["stages"] = [
        _stage_in(s, i, problems)
        for i, s in enumerate(_list(item.get("stages"), "The stages are not a list.", problems))
    ]
    for kind in BUILT_IN:
        given = _as_dict(item.get(kind)) or {}
        if _flag(given.get("side"), f"Side stage on {kind.title()}", problems):
            problems.append(f"Only a work stage can be a side stage ({kind.title()}).")
        out[kind] = {"id": _ref(given.get("id"), f"The id of {kind}", problems)}
    return out, problems


# ----------------------------------------------------------------------------- check
def _actor_exists(conn: "sqlite3.Connection", actor: str) -> bool:
    """A bot that exists, or a person who is here and can act (not left, removed, or with sign-in off)."""
    if is_bot(actor):
        return _h().bot(conn, actor) is not None
    if is_human(actor):
        return R.active_person(conn, actor)
    return False


def _kind_name(req: Row) -> str:
    found = R.condition_of(req)
    return found.name if found else str(R.KIND_NAMES.get(req["kind"], req["kind"]))


def _check_settings(req: Row, label: str, problems: list[str]) -> None:
    """A requirement's settings: only its kind's keys, or its condition's (task_requirements.settings_of), each of its
    type."""
    name = _kind_name(req)
    for key in NOT_YET:
        if key in req["settings"] or req.get(key):
            problems.append(f"Only when and Met when are not ready yet. Remove {key} from {name} on {label}.")
    if req["kind"] == "related_input":
        from . import related_input

        problems.extend(related_input.check(req["settings"], label))
    for key, value in req["settings"].items():
        if key in NOT_YET:
            continue
        if key not in R.settings_of(req):
            problems.append(f"{name} has no setting {key} (on {label}).")
        elif key in ("at_head", "with_release", "prereleases") and not isinstance(value, bool):
            problems.append(f"{key} on {label} is on or off.")
        elif key == "document" and value not in R.APPROVED:
            problems.append(f"The document approved on {label} is one of {', '.join(R.APPROVED)}.")
        elif key == "rubric" and not isinstance(value, str):
            problems.append(f"What the Decision model checks on {label} must be text.")
        elif key == "release_repo" and (
            not isinstance(value, str) or (value.strip() and not REPO.match(value.strip()))
        ):
            problems.append(f"The release repo on {label} is owner/name, or empty for the server's.")
        elif key == "release_with" and not GR.valid(value):
            problems.append(
                f"Release with on {label} is workflow:<file>.yml (the workflow Tico runs), tag, or empty (the repo "
                "releases on its own)."
            )


def _check_requirement(conn: "sqlite3.Connection", stage: Row, req: Row, problems: list[str]) -> None:
    kind, label = req["kind"], stage["name"] or "a stage"
    if kind not in R.KINDS:
        problems.append(f"{kind or 'A blank kind'} is not a requirement kind (on {label}).")
        return
    if kind == "item" and R.condition_of(req) is None:
        what = f"{req['source']}.{req['condition']}" if req["source"] or req["condition"] else "A blank condition"
        problems.append(f"{what} is not a source's condition (on {label}).")
        return
    if kind != "item" and (req["source"] or req["condition"]):
        problems.append(f"Only an item requirement names a source and a condition (on {label}).")
    name = _kind_name(req)
    _check_settings(req, label, problems)
    if R.never_pushed_past(req) and req["can_push_past"]:
        problems.append(f"{name} can't be pushed past (C3), on {label}.")
    if kind == "check" and not str(req["settings"].get("rubric") or "").strip():
        problems.append(f"{CHECK_NEEDS_RUBRIC} (on {label}).")
    if req["who_oks"] not in WHO_OKS:
        problems.append(f"Who OKs on {label} is people only or people, with exceptions.")
    elif req["who_oks"] != "none" and kind not in OK_KINDS:
        problems.append(f"Who OKs is only for an OK or a page, not {name} (on {label}).")
    person = req["person_id"]
    people: list[str] | None = req.get("person_ids")
    if people is not None and not R.document_of(req):
        problems.append(f"{DOCUMENT_ONLY}, not {name} (on {label}).")
    for found in people or []:
        if not is_human(found) or not R.active_person(conn, found):
            problems.append(f"{BAD_PEOPLE}: {found} is not (on {label}).")
    if person and kind not in NAMES_PERSON:
        problems.append(
            f"Only a requirement a person can meet with a button can name a person (C29): not {name}, on {label}."
        )
    elif person and not _actor_exists(conn, person):
        problems.append(f"{person} is not a person or a bot here (on {label}).")  # removed, or left
    elif kind == "ok" and not person and req["who_oks"] != "people_only":
        # People only with nobody named is any person's OK, never a bot's.
        problems.append(f"An OK from someone on {label} names the person or bot who OKs it, or is people only.")
    if req["id"]:
        found = _h()._one(
            conn, "SELECT stage_id, visit_id, kind, source, condition FROM requirements WHERE id=?", (req["id"],)
        )
        if found and (found.get("visit_id") or found.get("stage_id") != stage["id"]):
            problems.append(f"Requirement {req['id']} belongs to another stage, not {label}.")
        elif found and (found["kind"], found["source"], found["condition"]) != (kind, req["source"], req["condition"]):
            problems.append(f"A requirement's kind can't change on {label}: remove it and add a new one.")


def _check_on_enter(conn: "sqlite3.Connection", record: Row, stage: Row, label: str, problems: list[str]) -> None:
    action = stage["on_enter"]
    if not action:
        return
    if list(action) == ["act"] and isinstance(action["act"], str) and source_actions.known(action["act"]):
        return  # a source's action: `github.queue`
    target = action.get("file_into") if list(action) == ["file_into"] else None
    if not isinstance(target, str) or not target:
        problems.append(
            f"On enter on {label} is nothing, file a linked task into a pipeline, or queue the PRs to merge."
        )
        return
    found = task_engine.pipeline(conn, target)
    if target != record["id"] and (not found or found.get("retired_at")):
        problems.append(f"{label} files into a pipeline that does not exist: {target}.")
    if not any(r["kind"] == "linked_done" for r in stage["requirements"]):
        problems.append(f"A stage that files a task always has Linked work done among its requirements ({label}).")


def _handoffs(conn: "sqlite3.Connection", leave_out: str | None) -> dict[str, set[str]]:
    """Every saved pipeline's handoffs: {pipeline id: the pipelines its stages file into}."""
    edges: dict[str, set[str]] = {}
    for pipeline_id, on_enter in conn.execute(
        "SELECT s.pipeline_id, s.on_enter FROM stages s JOIN pipelines p ON p.id = s.pipeline_id "
        "WHERE s.retired_at IS NULL AND p.retired_at IS NULL AND s.kind='work' AND s.on_enter <> '{}'"
    ).fetchall():
        target = (_as_dict(_loads(on_enter)) or {}).get("file_into")
        if pipeline_id != leave_out and isinstance(target, str):
            edges.setdefault(str(pipeline_id), set()).add(target)
    return edges


def _loop(conn: "sqlite3.Connection", record: Row) -> str | None:
    """The problem when the record's handoffs, with every saved pipeline's, form a loop back to it."""
    me = record["id"] or "\0new"
    edges = _handoffs(conn, record["id"])
    for stage in record["stages"]:
        target = stage["on_enter"].get("file_into")
        if isinstance(target, str) and target:
            edges.setdefault(me, set()).add(target)
    seen: set[str] = set()
    todo = [(t, [me, t]) for t in sorted(edges.get(me, set()))]
    while todo:
        here, path = todo.pop()
        if here == me:
            names = [
                record["name"] if p == me else ((task_engine.pipeline(conn, p) or {}).get("name") or p) for p in path
            ]
            return f"Filing {' into '.join(names)} would loop. A pipeline can't be saved if its handoffs form a loop."
        if here in seen:
            continue
        seen.add(here)
        todo.extend((t, [*path, t]) for t in sorted(edges.get(here, set())))
    return None


def _tasks(n: int) -> str:
    return f"{n} task" if n == 1 else f"{n} tasks"


def _open_tasks(conn: "sqlite3.Connection", stage_id: str) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE pipeline_id IS NOT NULL AND stage_id=? AND status='open'", (stage_id,)
        ).fetchone()[0]
    )


def _check_pick(conn: "sqlite3.Connection", stage: Row, label: str, problems: list[str]) -> None:
    """A stage whose owner is "One of several": its pick, checked and put in its stored shape. A record that leaves the
    pick out keeps the one the stage has (an older client that does not know it)."""
    raw = stage.get("pick")
    if raw is None and stage.get("id"):
        raw = stage_pick.view(stage_pick.config(task_engine.stage(conn, stage["id"])) or stage_pick.Pick(()))
    found = stage_pick.normalize(raw, label, problems)
    if found is None:
        return
    for bot in found["bots"]:
        if not is_bot(bot) or not _actor_exists(conn, bot):
            problems.append(f"{label} picks from bots only, and {bot} is not one here.")
    stage["pick"] = found


def _holds_private(conn: "sqlite3.Connection", pipeline_id: str) -> bool:
    """Whether an open task in the pipeline is private."""
    found = conn.execute(
        "SELECT 1 FROM tasks WHERE pipeline_id=? AND status='open' AND private=1 LIMIT 1", (pipeline_id,)
    ).fetchone()
    return found is not None


def _picks(conn: "sqlite3.Connection", pipeline_id: str) -> dict[str, Row | None]:
    """Each work stage's pick as stored, by stage id: what a bot may read and not change."""
    return {
        str(s["id"]): (stage_pick.view(p) if (p := stage_pick.config(s)) else None)
        for s in task_engine.stages(conn, pipeline_id)
        if s["kind"] == "work"
    }


def _problems(conn: "sqlite3.Connection", record: Row) -> list[str]:
    """What is wrong with a parsed record, against the database."""
    problems: list[str] = []
    pid = record["id"]
    existing = task_engine.pipeline(conn, pid) if pid else None
    if existing and existing.get("retired_at"):
        problems.append("This pipeline is retired.")
    problems.extend(_private_problems(conn, record, existing))
    name = record["name"]
    if not name:
        problems.append("A pipeline needs a name.")
    elif conn.execute(
        "SELECT 1 FROM pipelines WHERE name=? COLLATE NOCASE AND retired_at IS NULL AND id IS NOT ?", (name, pid)
    ).fetchone():
        problems.append(f"Another pipeline is called {name}.")
    prefix = record["prefix"]
    if prefix and not PREFIX.match(prefix):
        problems.append("A prefix is one or two letters.")
    elif (
        prefix
        and conn.execute(
            "SELECT 1 FROM pipelines WHERE prefix=? AND retired_at IS NULL AND id IS NOT ?", (prefix, pid)
        ).fetchone()
    ):
        problems.append(f"Another pipeline uses the prefix {prefix}.")
    for key, what in (("manager_id", "The manager"), ("owner_id", "The owner")):
        if record[key] and not _actor_exists(conn, record[key]):
            problems.append(f"{what} must be a bot or a person here, not {record[key]}.")
    if (
        record["factory_id"]
        and not conn.execute(
            "SELECT 1 FROM factories WHERE id=? AND retired_at IS NULL", (record["factory_id"],)
        ).fetchone()
    ):
        problems.append(f"There is no factory {record['factory_id']}.")
    stages: list[Row] = record["stages"]
    if not stages:
        problems.append("A pipeline needs at least one stage.")
    names: set[str] = set()
    ids: set[str] = set()
    # A requirement id is one row: listed on two stages, the second write would take the first stage's requirement.
    req_ids: set[str] = set()
    for position, stage in enumerate(stages):
        label = stage["name"] or f"Stage {position + 1}"
        if not stage["name"]:
            problems.append(f"Stage {position + 1} needs a name.")
        elif stage["name"].lower() in BUILT_IN:
            problems.append(f"Every pipeline ends in Done and Closed: call {stage['name']} something else.")
        elif stage["name"].lower() in names:
            problems.append(f"Two stages are called {stage['name']}.")
        names.add(stage["name"].lower())
        found = task_engine.stage(conn, stage["id"]) if stage["id"] else None
        if stage["id"]:
            if stage["id"] in ids:
                problems.append(f"Stage {stage['id']} is listed twice.")
            ids.add(stage["id"])
            if found and (found["pipeline_id"] != pid or found["kind"] != "work"):
                problems.append(f"Stage {stage['id']} is not a work stage of this pipeline.")
        owner = stage["owner"]
        if stage["side"] and (owner == stage_pick.PICK or stage["pick"] is not None):
            problems.append(f"A side stage cannot pick from a bot pool ({label}).")
        elif owner == stage_pick.PICK:
            _check_pick(conn, stage, label, problems)
        elif owner and owner != ASSIGNEE and not _actor_exists(conn, owner):
            problems.append(f"The owner of {label} must be a bot, a person or the task's assignee, not {owner}.")
        else:
            stage["pick"] = None
        if stage["side"]:
            if position == 0:
                problems.append(f"The first work stage of a pipeline cannot be a side stage ({label}).")
            if stage["on_enter"] or (found and _loads(found.get("on_enter"))):
                problems.append(f"Remove the stage's action before making it a side stage ({label}).")
            if stage["requirements"]:
                problems.append(f"A side stage cannot have requirements ({label}).")
            continue
        if position == 0 and stage["task_limit"]:
            problems.append(f"The first stage of a pipeline has no limit ({label}).")
        if stage["requests_move_on"] and not stage["by_hand"]:
            problems.append(f"A person's request moves on by itself only from a stage tasks leave by hand ({label}).")
        _check_on_enter(conn, record, stage, label, problems)
        for req in stage["requirements"]:
            if req["id"] and req["id"] in req_ids:
                problems.append(f"Requirement {req['id']} is listed twice.")
            if req["id"]:
                req_ids.add(req["id"])
            _check_requirement(conn, stage, req, problems)
        _check_skip_rule(conn, pid, stage, position, label, problems)
    if existing:
        for gone in task_engine.stages(conn, pid or ""):
            if gone["kind"] == "work" and gone["id"] not in ids:
                held = _open_tasks(conn, gone["id"])
                if held:
                    problems.append(f"{gone['name']} holds open tasks. Move its {_tasks(held)} first.")
    loop = _loop(conn, record)
    if loop:
        problems.append(loop)
    return problems


def _check_skip_rule(
    conn: "sqlite3.Connection", pid: str | None, stage: Row, position: int, label: str, problems: list[str]
) -> None:
    """A stage that keeps a Skip this stage when rule stays one it may be skipped: not first, no on-enter action, no
    requirement nobody pushes past or only a person OKs (stage_rules.skip_problem, read off the record as saved)."""
    from . import stage_skips

    given = stage.get("skip_rule")
    if given is not None and given["question"] and (stage["side"] or not stage["id"]):
        problems.append(f"{SKIP_CONFLICT} ({label}): Skip this stage when goes on a saved main stage.")
        return
    if not pid or not stage["id"]:
        return
    rule = stage_skips.rule_on(conn, pid, stage["id"])
    if given is not None:
        # The record says what the stage's rule will be: none (it is retired with the save), or this question.
        rule = {"name": (rule or {}).get("name") or "Skip this stage when"} if given["question"] else None
    if rule is None:
        return
    why = ""
    if position == 0:
        why = "it would be the pipeline's first stage"
    elif stage["on_enter"]:
        why = "it would do something when a task enters it"
    else:
        for req in stage["requirements"]:
            if R.never_pushed_past(req) or (req["kind"] in OK_KINDS and req["who_oks"] == "people_only"):
                why = f"it would have {_kind_name(req)}, which a skip never opens"
                break
    if why:
        problems.append(f"{SKIP_CONFLICT} ({rule['name']} on {label}): {why}.")


def _has_tasks(conn: "sqlite3.Connection", pipeline_id: str) -> bool:
    """Whether any task, open or ended, is in the pipeline. A deleted one is not: a restore into a private pipeline
    makes it private (task_engine.restore)."""
    return bool(
        conn.execute(
            "SELECT 1 FROM tasks WHERE pipeline_id IS NOT NULL AND pipeline_id=? LIMIT 1", (pipeline_id,)
        ).fetchone()
    )


def _private_problems(conn: "sqlite3.Connection", record: Row, existing: Row | None) -> list[str]:
    """A private pipeline (backend/private_pipelines.py) makes every task in it private, read by its manager and the
    company's owner. So it is chosen as it is made (a preset, or a brand-new pipeline) or while it is still empty, never
    changed on one that holds tasks, and its manager must be one who reads private tasks: never the General Manager."""
    problems: list[str] = []
    was = bool(existing and existing.get("private"))
    if existing and was != record["private"] and _has_tasks(conn, str(existing["id"])):
        problems.append(
            "A pipeline that holds tasks can't be made private or company-wide. Make a new pipeline instead."
        )
    if record["private"]:
        manager = record["manager_id"]
        if not manager:
            problems.append("A private pipeline needs a manager. Its tasks are read by its manager and the owner.")
        elif pipeline_rights.canonical(conn, manager) in {
            pipeline_rights.canonical(conn, f"bot:{GENERAL_MANAGER}"),
            pipeline_rights.canonical(conn, _general_manager(conn)),
        }:
            problems.append("The General Manager can't manage a private pipeline: it reads no private task.")
    return problems


def check(conn: "sqlite3.Connection", record: Row) -> list[str]:
    """Every problem with a record, as sentences. Empty means it can be saved."""
    parsed, problems = _parse(record)
    return problems + _problems(conn, parsed)


# ----------------------------------------------------------------------------- rights
OWNER_ADMINS_ONLY = "Only the company's owner and Admins choose who owns a board."
PRIVACY_ADMINS_ONLY = "Only the company's owner and Admins make a board private or company-wide."


def company_admin(conn: "sqlite3.Connection", by: str) -> bool:
    """The company's owner or an Admin (or the engine itself): who makes a pipeline and chooses who owns one."""
    if by == SYSTEM:
        return True
    if not is_human(by):
        return False
    found: Row = _h().human(conn, by) or {}
    email = str(found.get("email") or "").strip().lower()
    return bool(email) and email in set(Access.owner_and_admin_emails(conn))


def may_change(conn: "sqlite3.Connection", by: str, pipeline_row: Row | None, admin: bool | None = None) -> bool:
    """Who may change a pipeline: the company's owner and Admins, the pipeline's owner and its manager (a manager bot
    included: "Customers and manager bots can edit all of it"). Only the company's owner and Admins make a new one. The
    engine itself may do both. `admin` is `company_admin(conn, by)` when the caller has it already."""
    if company_admin(conn, by) if admin is None else admin:
        return True
    if not pipeline_row:
        return False
    me = pipeline_rights.canonical(conn, by)
    return bool(me) and me in (
        pipeline_rights.canonical(conn, pipeline_row.get("owner_id")),
        pipeline_rights.canonical(conn, pipeline_row.get("manager_id")),
    )


def _may_change(conn: "sqlite3.Connection", by: str, row: Row | None, seen_version: int | str | None) -> None:
    if not may_change(conn, by, row):
        if row:
            _refuse(conn, by, "task_settings", "Only the pipeline's owner, its manager and Admins can change it.")
        _refuse(conn, by, "task_settings", "Only the company's owner and Admins can make a pipeline.")
    if not row:
        return
    if seen_version is None:
        if is_bot(by):
            _refuse(conn, by, "task_changed", "Say which version of the pipeline you saw.")
        return
    if str(seen_version) != str(row.get("settings_version")):
        _refuse(conn, by, "task_changed", "The pipeline changed since you looked. Read it again.")


# ----------------------------------------------------------------------------- save
def _free_stage_id(conn: "sqlite3.Connection", base: str, taken: set[str]) -> str:
    """`base`, or `base-2`, `base-3`... the first that no stage has."""
    n, candidate = 1, base
    while candidate in taken or task_engine.stage(conn, candidate):
        n += 1
        candidate = f"{base}-{n}"
    taken.add(candidate)
    return candidate


def _saved_stage_ids(conn: "sqlite3.Connection", pipeline_id: str, ids: list[str]) -> dict[str, str]:
    """Each of a preset's stage ids, mapped to the id its stage has in `pipeline_id`: the same one, or the `-2`, `-3`...
    `_free_stage_id` gave it when `add_preset` made the preset beside a pipeline that had the id (Product beside
    Features: `product-spec-2`). An id with no stage maps to itself."""
    have = {str(s["id"]) for s in task_engine.stages(conn, pipeline_id)}
    saved: dict[str, str] = {}
    for sid in ids:
        suffixed = sorted(
            (h for h in have if h.startswith(sid + "-") and h[len(sid) + 1 :].isdigit()),
            key=lambda h: int(h[len(sid) + 1 :]),
        )
        saved[sid] = sid if sid in have else next(iter(suffixed), sid)
    return saved


def _flat(record: Row | None) -> Row:
    """A record as {path: value}, for the log of what changed."""
    if not record:
        return {}
    out: Row = {key: record.get(key) for key in PIPELINE_FIELDS}
    for i, stage in enumerate(record["stages"]):
        at = f"stages.{stage['id']}"
        out[f"{at}.position"] = i
        out.update({f"{at}.{key}": stage.get(key) for key in STAGE_FIELDS})
        for j, req in enumerate(stage["requirements"]):
            on = f"{at}.requirements.{req['id']}"
            out[f"{on}.position"] = j
            out.update({f"{on}.{key}": req.get(key) for key in REQUIREMENT_FIELDS})
    return out


def _changes(before: Row | None, after: Row | None) -> Row:
    old, new = _flat(before), _flat(after)
    return {key: [old.get(key), new.get(key)] for key in sorted({*old, *new}) if old.get(key) != new.get(key)}


def _write_pipeline(conn: "sqlite3.Connection", record: Row, existing: Row | None, ts: str) -> str:
    H = _h()
    values = [
        record["name"],
        record["goal"],
        record["prefix"],
        record["manager_id"],
        record["owner_id"],
        1 if record["private"] else 0,
        record["factory_id"],
        record["max_snoozes"],
        record["max_snooze_hours"],
    ]
    if existing:
        from . import paid_renders

        held = paid_renders.pipeline_holders(conn, str(existing["id"]))  # its owner or manager may be who they wait on
        conn.execute(
            "UPDATE pipelines SET name=?, goal=?, prefix=?, manager_id=?, owner_id=?, private=?, factory_id=?, "
            "max_snoozes=?, max_snooze_hours=?, settings_version = settings_version + 1, updated_at=? WHERE id=?",
            (*values, ts, existing["id"]),
        )
        for task_id, before in held.items():
            paid_renders.holder_moved(conn, task_id, before)
        return str(existing["id"])
    pid = record["id"] or H.new_id()
    conn.execute(
        "INSERT INTO pipelines (id, name, goal, prefix, manager_id, owner_id, private, factory_id, max_snoozes, "
        "max_snooze_hours, preset, settings_version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
        (pid, *values, record["preset"], ts, ts),
    )
    return pid


def _write_requirements(conn: "sqlite3.Connection", by: str, stage_id: str, reqs: list[Row], ts: str) -> bool:
    """Write a stage's requirements in order. Returns True when one was withdrawn. Everyone a page's approvers were
    or are now is told (waiting_on.tell): a change log trigger sees only an ask added to one visit."""
    H = _h()
    before = _approvers_on(conn, stage_id)
    kept: list[str] = []
    for position, req in enumerate(reqs):
        values = (
            req["kind"],
            req["source"],
            req["condition"],
            H._dump(req["settings"]),
            1 if req["can_push_past"] else 0,
            req["who_oks"],
            req["person_id"],
            _stored_people(req),
            req["line"],
            position,
        )
        found = req["id"] and conn.execute("SELECT 1 FROM requirements WHERE id=?", (req["id"],)).fetchone()
        if found:
            conn.execute(
                "UPDATE requirements SET kind=?, source=?, condition=?, settings=?, can_push_past=?, who_oks=?, "
                "person_id=?, person_ids=?, line=?, "
                "position=?, withdrawn_at=NULL WHERE id=?",
                (*values, req["id"]),
            )
            kept.append(req["id"])
            continue
        rid = req["id"] or H.new_id()
        conn.execute(
            "INSERT INTO requirements (kind, source, condition, settings, can_push_past, who_oks, person_id, "
            "person_ids, line, position, id, stage_id, added_by_id, by_bot, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*values, rid, stage_id, str(by), 1 if is_bot(by) else 0, ts),
        )
        kept.append(rid)
    marks = ",".join("?" * len(kept))
    gone = conn.execute(
        "UPDATE requirements SET withdrawn_at=? WHERE stage_id=? AND withdrawn_at IS NULL"
        + (f" AND id NOT IN ({marks})" if kept else ""),
        (ts, stage_id, *kept),
    ).rowcount
    after = _approvers_on(conn, stage_id)
    # Only a list of approvers needs this: one person's ask is told by the change log's own triggers, as before.
    moved = {
        rid
        for rid in before.keys() | after.keys()
        if before.get(rid) != after.get(rid) and any(found and found[0] for found in (before.get(rid), after.get(rid)))
    }
    if moved:
        from . import waiting_on

        told: list[str | None] = [
            who for rid in moved for found in (before.get(rid), after.get(rid)) if found for who in found[1]
        ]
        told.append(waiting_on.admin_person(conn))  # stands in when none of a list can act
        waiting_on.tell(conn, told)
    return gone > 0


def _approvers_on(conn: "sqlite3.Connection", stage_id: str) -> dict[str, tuple[bool, tuple[str, ...]]]:
    """{page requirement id: (whether it names a list, who it names)} for a stage's live requirements."""
    rows = conn.execute(
        "SELECT id, kind, person_id, person_ids FROM requirements WHERE stage_id=? AND kind='page' "
        "AND withdrawn_at IS NULL",
        (stage_id,),
    ).fetchall()
    out: dict[str, tuple[bool, tuple[str, ...]]] = {}
    for found in rows:
        req = {"kind": found[1], "person_id": found[2], "person_ids": found[3]}
        out[str(found[0])] = (R.shared(req), R.approvers(req))
    return out


def _write_stages(conn: "sqlite3.Connection", by: str, pid: str, record: Row, ts: str) -> bool:
    """Write the work stages in order, then Done and Closed after them. Returns True when the change could let a
    waiting task move on: a requirement withdrawn, a limit raised or lifted, a stage no longer by hand."""
    H = _h()
    before = {s["id"]: s for s in task_engine.stages(conn, pid)}
    old_rows = {
        r["id"]: r
        for r in H._rows(conn.execute("SELECT * FROM stages WHERE pipeline_id=?", (pid,)))  # retired ones too
    }
    wanted: list[str] = [s["id"] for s in record["stages"] if s["id"] and s["id"] in old_rows]
    loosened = False
    for sid, row in before.items():
        if row["kind"] == "work" and sid not in wanted:
            conn.execute("UPDATE stages SET retired_at=?, updated_at=? WHERE id=?", (ts, ts, sid))
    # Names are unique among a pipeline's live stages: park the kept ones on their ids first, so a swap of two names
    # never meets itself halfway. Not "\0": SQLite's NOCASE stops at a NUL, so "\0review-1" and "\0review-2" are one.
    for sid in wanted:
        conn.execute("UPDATE stages SET name=? WHERE id=?", ("\x01" + sid, sid))
    taken: set[str] = set()
    for position, stage in enumerate(record["stages"]):
        values = (
            position,
            stage["name"],
            stage["purpose"],
            stage["owner"],
            int(bool(stage.get("side"))),
            1 if stage["by_hand"] else 0,
            1 if stage["requests_move_on"] else 0,
            stage["task_limit"],
            H._dump(stage["on_enter"]),
            json.dumps(stage["pick"], sort_keys=True) if stage.get("pick") else None,
        )
        sid = stage["id"]
        old = old_rows.get(sid) if sid else None
        if old:
            conn.execute(
                "UPDATE stages SET position=?, name=?, purpose=?, owner=?, side=?, by_hand=?, requests_move_on=?, "
                "task_limit=?, on_enter=?, pick=?, updated_at=?, "
                "retired_at=NULL WHERE id=?",
                (*values, ts, sid),
            )
            limit, was = stage["task_limit"], old.get("task_limit")
            if (was and (not limit or limit > was)) or (old.get("by_hand") and not stage["by_hand"]):
                loosened = True
        else:
            sid = sid or _free_stage_id(conn, f"{pid}-{slugify(stage['name'], fallback='stage')}", taken)
            conn.execute(
                "INSERT INTO stages (position, name, purpose, owner, side, by_hand, requests_move_on, task_limit, "
                "on_enter, pick, id, pipeline_id, kind, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'work',?,?)",
                (*values, sid, pid, ts, ts),
            )
        loosened = _write_requirements(conn, by, sid, stage["requirements"], ts) or loosened
    end = len(record["stages"])
    for offset, kind in enumerate(BUILT_IN):
        found = next((s for s in before.values() if s["kind"] == kind), None)
        if found:
            conn.execute("UPDATE stages SET position=?, updated_at=? WHERE id=?", (end + offset, ts, found["id"]))
            continue
        given = record[kind].get("id")
        sid = given if given and not task_engine.stage(conn, given) else _free_stage_id(conn, f"{pid}-{kind}", taken)
        conn.execute(
            "INSERT INTO stages (id, pipeline_id, position, kind, name, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (sid, pid, end + offset, kind, kind.capitalize(), ts, ts),
        )
    return loosened


LOOSENS = "This change loosens the person's OK on {}. A person must make it."
LOOSENS_NAMED = "This change loosens the person's OK on {}. Only the person it names or an Admin can make it."


def _loosens_people_only(
    conn: "sqlite3.Connection", pipeline_id: str, parsed: Row, named: str | None = None
) -> str | None:
    """The stage whose people-only OK the record would loosen, or None when it keeps every one. Loosening is: removing
    the OK (or its stage), moving it to another stage, changing what it checks, opening it to bots or giving it to a
    bot, or letting work run ahead of it: a stage that came after it now before it, or an on-enter action (filing a
    linked task, queueing the PRs) added or changed on its stage or one before it. A bot that manages a pipeline may
    change the rest of it (an OK's rubric included), never a person's sign-off. A board owner or manager who is a
    person and not an Admin is held the same way, except on an OK that names them (`named`), and also may not change
    its settings (a page's document or bar, an item's numbers): what someone else's approval checks is theirs."""
    me = pipeline_rights.canonical(conn, named) if named else ""
    old = [s for s in task_engine.stages(conn, pipeline_id) if s["kind"] == "work"]
    new: list[Row] = parsed["stages"]
    placed = {req["id"]: (stage, req) for stage in new for req in stage["requirements"] if req["id"]}
    was_enter: dict[str, object] = {str(s["id"]): _loads(s.get("on_enter")) or {} for s in old}
    for at, stage in enumerate(old):
        for req in R.on_stage(conn, stage["id"]):
            if not R.people_only(req):
                continue
            if me and me in _named_on(conn, req):
                continue
            found = placed.get(req["id"])
            if not found or found[0]["id"] != stage["id"]:
                return str(stage["name"])
            now = found[1]
            if (
                now["who_oks"] != "people_only"
                or any(now.get(key) != req.get(key) for key in ("kind", "source", "condition"))
                or (
                    named is not None
                    and (_as_dict(_loads(now.get("settings"))) or {}) != (_as_dict(_loads(req.get("settings"))) or {})
                )
            ):
                return str(stage["name"])
            person: object = now.get("person_id")
            if person != req.get("person_id") and not is_human(person):
                return str(stage["name"])
            if me and _named_on(conn, now) != _named_on(conn, req):
                # A person held here takes no OK off the people it names, even to give it to someone else: the next
                # save could then remove it under the new name.
                return str(stage["name"])
            later = {s["id"] for s in old[at + 1 :]}
            upto = new[: next(i for i, s in enumerate(new) if s["id"] == stage["id"]) + 1]
            for ahead in upto:
                if ahead["id"] in later:
                    return str(stage["name"])
                if ahead["on_enter"] and ahead["on_enter"] != was_enter.get(ahead["id"] or "", {}):
                    return str(stage["name"])
    return None


def _named_on(conn: "sqlite3.Connection", req: Row) -> set[str]:
    """Everyone a requirement names to answer it, as one id each (`pipeline_rights.canonical`)."""
    return {pipeline_rights.canonical(conn, p) for p in R.approvers(req)}


# How a release is cut and which releases count (In a release's settings): a person's call. A bot that could set
# Release with could make Tico run a workflow or create a tag on a repo whose releases a person cuts.
RELEASE_PEOPLE_ONLY = (
    "Only a person changes how releases are cut: Release with, Pre-releases count and the release repo on {}."
)


def _release_way(settings: object) -> tuple[str, bool, str]:
    found = _as_dict(_loads(settings)) or {}
    return (
        str(found.get("release_with") or "").strip(),
        found.get("prereleases", True) is not False,
        str(found.get("release_repo") or "").strip().lower(),
    )


def _changes_release(conn: "sqlite3.Connection", pipeline_id: str, parsed: Row) -> str | None:
    """The stage on which the record sets or changes a release setting (`_release_way`), or None. A new requirement
    counts as a change when it sets one to anything but its default; removing a requirement does not."""
    old = {
        str(req["id"]): _release_way(req.get("settings"))
        for stage in task_engine.stages(conn, pipeline_id)
        if stage["kind"] == "work"
        for req in R.on_stage(conn, stage["id"])
    }
    for stage in parsed["stages"]:
        for req in stage["requirements"]:
            before = old.get(str(req["id"])) if req["id"] else None
            if _release_way(req["settings"]) != (before or _release_way({})):
                return str(stage["name"] or "a stage")
    return None


def holding(conn: "sqlite3.Connection", record: Row) -> list[Row]:
    """The work stages a save of `record` removes that still hold open tasks, each as {"id", "name", "tasks"}, in the
    pipeline's order. Empty for a new pipeline."""
    parsed, _ = _parse(record)
    pid = str(parsed["id"] or "")
    if not pid or not task_engine.pipeline(conn, pid):
        return []
    kept = {str(s["id"]) for s in parsed["stages"] if s["id"]}
    out: list[Row] = []
    for gone in task_engine.stages(conn, pid):
        if gone["kind"] == "work" and gone["id"] not in kept:
            held = _open_tasks(conn, gone["id"])
            if held:
                out.append({"id": gone["id"], "name": gone["name"], "tasks": held})
    return out


def move_to_hint(conn: "sqlite3.Connection", record: Row) -> Row | None:
    """Where the tasks of the stages a save removes would go by default: the kept stage before the first one removed,
    else the first kept stage, as {"pipeline", "stage"}."""
    parsed, _ = _parse(record)
    pid = str(parsed["id"] or "")
    kept = {str(s["id"]) for s in parsed["stages"] if s["id"]}
    order = [s for s in task_engine.stages(conn, pid) if s["kind"] == "work"]
    before: Row | None = None
    for stage in order:
        if stage["id"] not in kept:
            break
        if task_engine.is_main_work(stage):
            before = stage
    found = before or next((s for s in order if s["id"] in kept and task_engine.is_main_work(s)), None)
    return {"pipeline": pid, "stage": found["id"]} if found else None


def _move_out(conn: "sqlite3.Connection", by: str, pid: str, gone: list[Row], to: Row) -> None:
    """Move the open tasks of the stages a save removes to `to` ({"pipeline", "stage"}, each an id or a name): a stage of
    this pipeline that stays, or of any other (task_engine.refile). Any task that cannot go (a bot's turn on it runs, no
    room, one the saver can't read) refuses the whole save."""
    target = str(to.get("stage") or "").strip() or None
    pipe = task_engine.pipeline_named(conn, by, str(to.get("pipeline") or ""))
    leaving = {str(g["id"]) for g in gone} | {str(g["name"]).lower() for g in gone}
    if pipe["id"] == pid and (not target or target in leaving or target.lower() in leaving):
        # The first stage, when none is named, is one that stays: only a named one that goes is refused.
        first = next((s for s in task_engine.stages(conn, pid) if task_engine.is_main_work(s)), None)
        if target or (first and first["id"] in leaving):
            _refuse(conn, by, "task_settings", "Move the tasks to a stage that stays.")
    for stage in gone:
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM tasks WHERE pipeline_id IS NOT NULL AND stage_id=? AND status='open' ORDER BY created_at, id",
                (stage["id"],),
            )
        ]
        for task_id in ids:
            row = task_engine.task(conn, task_id) or {}
            if by != task_engine.SYSTEM and not _h().task_private_readable(conn, by, row):
                # Changing the pipeline is not reading its tasks: one they can't read is moved by someone who can.
                _refuse(
                    conn,
                    by,
                    "task_settings",
                    f"{stage['name']} holds a task you can't read. Ask someone who can to move it.",
                )
            task_engine.refile(
                conn, task_id, str(pipe["id"]), target, by, f"{stage['name']} was removed", row.get("version")
            )


def save(
    conn: "sqlite3.Connection",
    by: str,
    record: Row,
    seen_version: int | str | None = None,
    move_tasks_to: Row | None = None,
) -> Row:
    """Create a pipeline (no id, or an id that does not exist yet) or change one. Returns the record as `read` gives
    it. Refuses `task_settings` with the first problem `check` finds, and `task_changed` when `seen_version` is not the
    pipeline's `settings_version`; a bot must give it to change a pipeline, a person may leave it out. A stage it
    removes that holds open tasks is refused, unless `move_tasks_to` ({"pipeline", "stage"}) says where they go: they
    move there first (`_move_out`)."""
    parsed, problems = _parse(record)
    existing = task_engine.pipeline(conn, parsed["id"]) if parsed["id"] else None
    _may_change(conn, by, existing, seen_version)
    for key in SNOOZE_LIMITS:
        if existing and key not in record:
            parsed[key] = existing.get(key)  # a record that leaves the limits out (an older client) keeps them
    if is_bot(by) and any(parsed[key] != (existing or {}).get(key) for key in SNOOZE_LIMITS):
        _refuse(conn, by, "task_settings", SNOOZE_LIMITS_PEOPLE_ONLY)
    if (
        existing
        and pipeline_rights.canonical(conn, parsed["owner_id"]) != pipeline_rights.canonical(conn, existing["owner_id"])
        and not company_admin(conn, by)
    ):
        _refuse(conn, by, "task_settings", OWNER_ADMINS_ONLY)
    if existing and existing.get("owner_id") and is_human(by) and not company_admin(conn, by):
        # Only on a board with an owner: on one without, who may change what is as before (a manager keeps it all).
        sign_off = _loosens_people_only(conn, str(existing["id"]), parsed, named=by)
        if sign_off:
            _refuse(conn, by, "task_settings", LOOSENS_NAMED.format(sign_off))
    if existing and existing.get("private") and not parsed["private"] and is_bot(by):
        _refuse(conn, by, "task_settings", "Only a person makes a private pipeline company-wide.")
    if existing and is_bot(by):
        sign_off = _loosens_people_only(conn, str(existing["id"]), parsed)
        if sign_off:
            _refuse(conn, by, "task_settings", LOOSENS.format(sign_off))
        release = _changes_release(conn, str(existing["id"]), parsed)
        if release:
            _refuse(conn, by, "task_settings", RELEASE_PEOPLE_ONLY.format(release))
    if existing and move_tasks_to:
        gone = holding(conn, record)
        if gone:
            _move_out(conn, by, str(existing["id"]), gone, move_tasks_to)
    problems += _problems(conn, parsed)
    malformed = next(
        (p for p in problems if p.startswith((BAD_PEOPLE, DOCUMENT_ONLY, CHECK_NEEDS_RUBRIC, SKIP_CONFLICT))), None
    )
    if malformed:
        from .store import Problem

        raise Problem("invalid_request", malformed, 422)
    if problems:
        _refuse(conn, by, "task_settings", problems[0])
    # After what the record itself gets wrong (a private board needs a manager), so that is said first.
    if existing and bool(existing.get("private")) != bool(parsed["private"]) and not company_admin(conn, by):
        _refuse(conn, by, "task_settings", PRIVACY_ADMINS_ONLY)
    if is_bot(by):
        # Who a stage picks from is a person's to set: a bot reads it and cannot change it.
        had = _picks(conn, str(existing["id"])) if existing else {}
        for stage in parsed["stages"]:
            if stage.get("pick") != had.get(str(stage.get("id") or "")):
                _refuse(conn, by, "task_settings", f"Only a person changes who {stage['name']} picks from.")
        # The bot that holds a stage reads the pipeline's private tasks while it holds it (task_engine.names): on a
        # pipeline that holds one, who holds a stage is a person's to change, and their change is in its history.
        if existing and _holds_private(conn, str(existing["id"])):
            owners: dict[str, object] = {
                str(s["id"]): s.get("owner") for s in task_engine.stages(conn, str(existing["id"]))
            }
            for stage in parsed["stages"]:
                sid = str(stage.get("id") or "")
                if sid in owners and stage.get("owner") != owners[sid]:
                    _refuse(
                        conn,
                        by,
                        "task_settings",
                        f"Only a person changes who holds {stage['name']} while {existing['name']} holds a private "
                        "task.",
                    )
    before = read(conn, existing["id"]) if existing else None
    ts = _h().now()
    pid = _write_pipeline(conn, parsed, existing, ts)
    loosened = _write_stages(conn, by, pid, parsed, ts)
    # Before any task moves on (fill_open_slots below): a task a looser gate lets go meets the stage's new skip rule.
    _write_skip_rules(conn, by, pid, parsed)
    if existing and parsed["prefix"] and not existing.get("prefix"):
        # The tasks it already holds are numbered now, oldest first (number_pipeline), as new ones are when made.
        _h().number_pipeline(conn, by, pid, f"Numbered when {parsed['name']} got the prefix {parsed['prefix']}")
    after = read(conn, pid)
    assert after is not None
    changes = _changes(before, after)
    _h().event(
        conn,
        by,
        "pipeline.save",
        pid,
        {"version": after["settings_version"], "made": existing is None, "changes": changes},
    )
    if existing and changes:
        from . import pipeline_changes

        _tell_owner_and_manager(conn, by, after, pipeline_changes.sentence(conn, by, pid, {"changes": changes})[0])
    if existing and loosened:
        task_engine.fill_open_slots(conn, [s["id"] for s in after["stages"]])
        after = read(conn, pid)
        assert after is not None
    return after


def _write_skip_rules(conn: "sqlite3.Connection", by: str, pid: str, parsed: Row) -> None:
    """Each stage's Skip this stage when the record carries, in the save's own transaction: retired, changed or added
    (stage_rules, which checks the stage as just written). The rule as the editor read it must be the rule there now:
    one added, changed or retired by someone else since is refused (409), and the whole save with it."""
    from . import stage_rules as SR
    from . import stage_skips
    from .store import Problem

    for stage in parsed["stages"]:
        given = stage.get("skip_rule")
        if given is None or not stage["id"]:
            continue
        rule = stage_skips.rule_on(conn, pid, stage["id"])
        seen = (given["rule_id"], given["revision"]) if given["rule_id"] else None
        if given["checked"] and seen != ((rule["id"], rule["revision"]) if rule else None):
            raise Problem(
                "rule_changed",
                f"Someone changed Skip this stage when on {stage['name']} since you read it. Read it again.",
                409,
            )
        question = given["question"]
        if rule is not None and not question:
            SR.retire(conn, by, rule["id"])
        elif rule is not None and question != (rule.get("jev") or "").strip():
            SR.edit(conn, by, rule["id"], {"jev": question}, rule["revision"])
        elif rule is None and question:
            fields = {"name": f"Skip {stage['name']}", "pipeline_id": pid, "stages": [stage["id"]]}
            SR.add(conn, by, {**fields, "event": "enters", "cond": {}, "jev": question, "then": "skip"})


RULE_FIELDS = ("name", "stages", "event", "timer", "cond", "jev", "then", "then_params", "reason")


def rule_changed(conn: "sqlite3.Connection", by: str, before: Row | None, after: Row | None) -> None:
    """A person's change to a rule in force on a pipeline (stage_rules: add, edit, retire, accept), such as a timer's
    hours: the pipeline's Log records it (`pipeline.rule`, {path: [old, new]} as a save does) and its owner and
    manager are told, as for a save. A rule that moves off a pipeline (to another, or to the whole company) is a removal
    on the one it left and an addition on the one it joined. A company rule, Tico's own write and a change that changed
    nothing say nothing."""
    was = str((before or {}).get("pipeline_id") or "")
    now = str((after or {}).get("pipeline_id") or "")
    if before and after and was != now:
        if was:
            _rule_logged(conn, by, was, before, None, removed=True)
        if now:
            _rule_logged(conn, by, now, None, after)
        return
    _rule_logged(conn, by, now or was, before, after)


def _rule_logged(
    conn: "sqlite3.Connection", by: str, pid: str, before: Row | None, after: Row | None, removed: bool = False
) -> None:
    """One pipeline's Log line and notice for a rule change on it (`rule_changed`)."""
    from . import pipeline_changes

    rule = after or before
    if by == SYSTEM or not rule or not pid or rule.get("target_id"):
        return
    live = [r if r and r.get("status") == "active" and not r.get("retired_at") else None for r in (before, after)]
    if live[0] is None and live[1] is None:
        return
    changes: Row = {
        key: [old, new] for key in RULE_FIELDS if (old := (live[0] or {}).get(key)) != (new := (live[1] or {}).get(key))
    }
    if live[0] is None or live[1] is None:
        changes = {("removed" if removed else "retired") if live[1] is None else "added": [None, True]}
    if not changes:
        return
    detail: Row = {"rule": rule["id"], "name": rule.get("name"), "stages": rule.get("stages") or [], "changes": changes}
    _h().event(conn, by, "pipeline.rule", pid, detail)
    board = task_engine.pipeline(conn, pid)
    if board:
        _tell_owner_and_manager(conn, by, board, pipeline_changes.rule_sentence(conn, by, pid, detail)[0])


def _tell_owner_and_manager(conn: "sqlite3.Connection", by: str, after: Row, text: str) -> None:
    """A change by someone else tells the board's owner and its manager, once each, its Log line and where the Log is.
    Whoever changed it is told nothing, nor is anyone for Tico's own changes. A bot reads it on its next run (quiet):
    a board change is news, not work."""
    if by == SYSTEM:
        return
    pid, name = str(after["id"]), str(after["name"])
    me = pipeline_rights.canonical(conn, by)
    told: set[str] = set()
    for ref in (after.get("owner_id"), after.get("manager_id")):
        to = pipeline_rights.canonical(conn, ref)
        if not to or to == me or to in told:
            continue
        told.add(to)
        try:
            _h().say(
                conn,
                SYSTEM,
                to,
                f"{text} on {name}. [See {name}](/tasks/{pid})",
                kind="notice",
                refs={"quiet": True} if is_bot(to) else None,
            )
        except _h().Refused:  # pragma: no cover - one who can't be reached (left, retired) never stops the save
            continue


NEAR_BAR = (
    "The {line} bar on {stage} is close to Tico's {bar} bar but not the same, so it is now judged as one whole question, "
    "not as Tico's {parts} calibrated parts. To keep the calibrated check, save Tico's text for this bar: tico "
    "requirement update {requirement} --rubric {text}"
)


def near_bar_notes(record: Row) -> list[str]:
    """What a save says, and never refuses, about each page bar that is close to one of Tico's bars but not the same
    (pipeline_judges.near_bar): it is judged whole from now on, and how to put Tico's text back. Nothing is changed."""
    from . import pipeline_judges as PJ

    notes: list[str] = []
    for stage in cast("list[Row]", record.get("stages") or []):
        for req in cast("list[Row]", stage.get("requirements") or []):
            if req.get("kind") != "page":
                continue
            settings = cast(Row, req.get("settings") or {})
            near = PJ.near_bar(settings.get("rubric"))
            if near is None:
                continue
            check = near[0]
            notes.append(
                NEAR_BAR.format(
                    line=req.get("line") or "page",
                    stage=stage.get("name") or "a stage",
                    bar=PJ.BAR_NAMES[check],
                    parts=len(PJ.CHECKS[check]),
                    requirement=req.get("id") or "<requirement>",
                    text=json.dumps(near[1], ensure_ascii=False),
                )
            )
    return notes


def retire(
    conn: "sqlite3.Connection",
    by: str,
    pipeline_id: str,
    seen_version: int | str | None = None,
    move_tasks_to: Row | None = None,
) -> Row:
    """Take a pipeline out of use. Its tasks that ended stay where they are. Refused while it holds an open task, unless
    `move_tasks_to` ({"pipeline", "stage"}: another pipeline) says where they go, or while another pipeline files tasks
    into it."""
    row = task_engine.pipeline(conn, pipeline_id)
    if not row:
        _refuse(conn, by, "not-found", "No such pipeline")
    _may_change(conn, by, row, seen_version)
    if move_tasks_to and not row.get("retired_at"):
        if task_engine.pipeline_named(conn, by, str(move_tasks_to.get("pipeline") or ""))["id"] == pipeline_id:
            _refuse(conn, by, "task_settings", "Move the tasks to another pipeline.")
        gone = [
            {"id": s["id"], "name": s["name"]} for s in task_engine.stages(conn, pipeline_id) if s["kind"] == "work"
        ]
        _move_out(conn, by, pipeline_id, gone, move_tasks_to)
    if not row.get("retired_at") and is_bot(by):
        for stage in task_engine.stages(conn, pipeline_id):
            if any(R.people_only(r) for r in R.on_stage(conn, stage["id"])):
                _refuse(conn, by, "task_settings", LOOSENS.format(stage["name"]))
    if not row.get("retired_at"):
        held = int(
            conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE pipeline_id IS NOT NULL AND pipeline_id=? AND status='open'",
                (pipeline_id,),
            ).fetchone()[0]
        )
        if held:
            _refuse(conn, by, "task_settings", f"{row['name']} holds open tasks. Move its {_tasks(held)} first.")
        into = [p for p, targets in _handoffs(conn, pipeline_id).items() if pipeline_id in targets]
        if into:
            names = ", ".join((task_engine.pipeline(conn, p) or {}).get("name") or p for p in sorted(into))
            _refuse(conn, by, "task_settings", f"{names} files tasks into {row['name']}. Change that first.")
        ts = _h().now()
        conn.execute(
            "UPDATE pipelines SET retired_at=?, updated_at=?, settings_version = settings_version + 1 WHERE id=?",
            (ts, ts, pipeline_id),
        )
        _h().event(conn, by, "pipeline.retire", pipeline_id, {"version": int(row["settings_version"]) + 1})
    out = read(conn, pipeline_id)
    assert out is not None
    return out


# ----------------------------------------------------------------------------- presets
def _general_manager(conn: "sqlite3.Connection") -> str | None:
    """The built-in General Manager bot's actor, when the org has one that is not archived."""
    found = _h().bot(conn, GENERAL_MANAGER)
    if not found or str(found.get("state") or "active") == "archived":
        return None
    return f"bot:{found['id']}"


def _onboarding(conn: "sqlite3.Connection") -> Row:
    """The setup record's answers and whether setup finished (backend/onboarding.py `load`), read raw: this module
    runs at every start, before the rest of the app is loaded."""
    found = conn.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
    return _as_dict(_loads(found[0]) if found else None) or {}


def makes_software(conn: "sqlite3.Connection") -> bool:
    """Whether the company builds software: its answer to "Software is the product" is not "no" (a blank is yes, D7)."""
    answers = _as_dict(_onboarding(conn).get("answers")) or {}
    return str(answers.get("software_product") or "").strip().lower() != "no"


def _set_up(conn: "sqlite3.Connection") -> bool:
    """Whether the company finished its setup, so its answers and its bots are known."""
    return bool(_onboarding(conn).get("completed"))


def preset(conn: "sqlite3.Connection", key: str) -> Row:
    """A preset's record for this org, ready to save: its manager, its stage owners and the person on its people OKs
    filled in from the bots and people the org has (pipeline_seats). No work stage is left without an owner: a role
    nobody fills goes up the ladder, a stage's to the pipeline's manager and a manager's to the General Manager, until the
    role's bot appears (`_fill`). A private preset's ladder stops at its manager: never the General Manager."""
    record = copy.deepcopy(PRESETS[key])
    if key == "general":
        record["manager_id"] = _general_manager(conn)
    roles = ROLES.get(key)
    if not roles:
        return record
    who = {**S.resolve(conn), **more.resolve(conn)}
    # A private preset never falls to the General Manager, which reads no private task: no bot, no manager (and then
    # ensure_presets does not make it).
    stand_in = None if record["private"] else _general_manager(conn)
    record["manager_id"] = who.get(roles["manager"]) or stand_in
    person = S.ok_person(conn, record["manager_id"])
    for stage in record["stages"]:
        role = roles["stages"].get(stage["id"])
        stage["owner"] = (who.get(role) or record["manager_id"]) if role else stage["owner"]
        if stage["id"] in roles["ok"]:
            for req in stage["requirements"]:
                if req["kind"] == "page":
                    req["person_id"] = person
    return record


def _untouched(conn: "sqlite3.Connection", pipeline_id: str) -> bool:
    """A preset nobody changed: still at its first settings version and not retired."""
    found = conn.execute("SELECT settings_version, retired_at FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
    return bool(found) and int(found[0] or 1) == 1 and not found[1]


def _fill(conn: "sqlite3.Connection", key: str, pipeline_id: str) -> None:
    """An untouched preset made before its roles' bots existed gets them once they do: an empty manager, an empty
    stage owner, an empty person on a stage's people OK, and a people-only OK the preset now has. Nothing a person set
    is changed, and the settings version stays 1, so the next bot that appears is filled in too. A stand-in up the
    ladder (`preset`: the General Manager for a manager, the manager for a stage) gives way to the role's bot once it
    exists."""
    record = preset(conn, key)
    ts = _h().now()
    found = conn.execute("SELECT manager_id, private FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
    if found and found[1] and not record.get("manager_id"):
        return  # a private pipeline whose owner bot is gone keeps its manager: nobody stands in
    stand_ins = (found[0] if found else None, _general_manager(conn))
    if record.get("manager_id"):
        conn.execute(
            "UPDATE pipelines SET manager_id=?, updated_at=? WHERE id=? AND (manager_id IS NULL OR manager_id=?)",
            (record["manager_id"], ts, pipeline_id, stand_ins[1]),
        )
    roles = ROLES.get(key)
    if not roles:
        return
    saved = _saved_stage_ids(conn, pipeline_id, [stage["id"] for stage in record["stages"]])
    owners = {stage["id"]: stage.get("owner") for stage in record["stages"]}
    legacy = roles["stages"].keys() - owners.keys()
    if legacy:
        legacy &= {s["id"] for s in task_engine.stages(conn, pipeline_id)}
    if legacy:
        who = S.resolve(conn)
        owners.update({sid: who.get(roles["stages"][sid]) or record["manager_id"] for sid in legacy})
    for sid, owner in owners.items():
        if owner:
            conn.execute(
                "UPDATE stages SET owner=?, updated_at=? WHERE id=? AND pipeline_id=? "
                "AND (owner IS NULL OR owner=? OR owner=?)",
                (owner, ts, saved.get(sid, sid), pipeline_id, *stand_ins),
            )
    present = {str(s["id"]) for s in task_engine.stages(conn, pipeline_id)}
    for stage in record["stages"]:
        sid = saved[stage["id"]]
        if sid not in present:
            continue  # a stage this pipeline does not have: a stage of that id is another pipeline's
        for req in stage["requirements"]:
            if req.get("person_id"):
                conn.execute(
                    "UPDATE requirements SET person_id=? WHERE stage_id=? AND kind=? AND person_id IS NULL "
                    "AND withdrawn_at IS NULL AND visit_id IS NULL",
                    (req["person_id"], sid, req["kind"]),
                )
            if req.get("who_oks") == "people_only":
                # A preset made before its sign-offs were people only gets them: a tightening, never a loosening.
                conn.execute(
                    "UPDATE requirements SET who_oks='people_only' WHERE stage_id=? AND kind=? "
                    "AND who_oks<>'people_only' AND withdrawn_at IS NULL AND visit_id IS NULL",
                    (sid, req["kind"]),
                )


TEXT_SETTINGS = ("rubric",)  # a requirement's settings that are wording; the rest are choices a person makes


def requirement_key(req: Row) -> str:
    """Which requirement of its stage this is, the same in every company: its kind, and an item's source and
    condition."""
    kind = str(req.get("kind") or "")
    if kind == "item":
        return f"item:{req.get('source')}.{req.get('condition')}"
    return kind


def preset_texts(key: str) -> dict[str, str]:
    """Every line of wording in a preset, by where it sits: `<pipeline>/goal`, `<stage>/purpose`,
    `<stage>/<requirement>/line` and `<stage>/<requirement>/<setting>` (TEXT_SETTINGS)."""
    record = PRESETS[key]
    out = {f"{record['id']}/goal": str(record["goal"])}
    for stage in record["stages"]:
        out[f"{stage['id']}/purpose"] = str(stage["purpose"])
        for req in stage["requirements"]:
            at = f"{stage['id']}/{requirement_key(req)}"
            if req.get("line"):
                out[f"{at}/line"] = str(req["line"])
            settings: Row = req.get("settings") or {}
            out.update(
                {f"{at}/{name}": settings[name] for name in TEXT_SETTINGS if isinstance(settings.get(name), str)}
            )
    return out


def _same(a: object, b: object) -> bool:
    return isinstance(a, str) and isinstance(b, str) and a.split() == b.split()


def _behind(path: str, text: object, now: str) -> bool:
    """Whether a company's line still reads a text its preset shipped with before (EARLIER), so nobody edited it."""
    return not _same(text, now) and any(_same(text, old) for old in EARLIER.get(path, ()))


def _follow(conn: "sqlite3.Connection", key: str, pipeline_id: str) -> list[str]:
    """A preset's lines a company never edited move to the preset's current text: its goal, its stages' purposes, its
    requirements' lines and wording (`preset_texts`). A line that reads anything but an earlier shipped text (EARLIER)
    was edited and stays. Stages and requirements are found by their preset ids and keys, never by position: one the
    company removed is passed over, as is a requirement that is not the only one of its key on both sides, and a
    purpose follows only where the stage keeps the preset's requirements and every stage the preset has is there (a
    purpose names the stages around it). Nothing is made, removed or moved, and no setting changes. Returns the paths
    that moved, logged once as Tico's save. The settings version goes up as a save's does, except on a preset still at
    version 1: it reads as the preset still, so it stays untouched (`_untouched`)."""
    texts = preset_texts(key)
    if not any(path in EARLIER for path in texts):
        return []
    row = task_engine.pipeline(conn, pipeline_id)
    if not row or row.get("retired_at"):
        return []
    record = PRESETS[key]
    work = {str(s["id"]): s for s in task_engine.stages(conn, pipeline_id) if s["kind"] == "work"}
    second_review = {"engineering-review-1": "engineering-review-2", "product-review-1": "product-review-2"}
    whole = all(s["id"] in work for s in record["stages"])
    ts = _h().now()
    paths: list[str] = []
    writes: list[tuple[str, tuple[object, ...]]] = []
    goal = f"{record['id']}/goal"
    if _behind(goal, row.get("goal"), texts[goal]):
        paths.append(goal)
        writes.append(("UPDATE pipelines SET goal=? WHERE id=?", (texts[goal], pipeline_id)))
    for stage in record["stages"]:
        have = work.get(stage["id"])
        if not have:
            continue
        reqs = R.on_stage(conn, stage["id"])
        keys = [requirement_key(r) for r in reqs]
        wanted = [requirement_key(r) for r in stage["requirements"]]
        # A purpose says who signs off: it follows only where the same requirements are people only.
        signed = sorted((requirement_key(r), R.people_only(r)) for r in reqs)
        signs = sorted((requirement_key(r), r.get("who_oks") == "people_only") for r in stage["requirements"])
        # The combined Review rubric goes with the subtask gate in a pipeline with one review stage.
        if stage["id"] in second_review and (
            second_review[stage["id"]] in work or have["name"] != stage["name"] or "linked_done" not in keys
        ):
            continue
        purpose = f"{stage['id']}/purpose"
        if whole and signed == signs and _behind(purpose, have.get("purpose"), texts[purpose]):
            paths.append(purpose)
            writes.append(("UPDATE stages SET purpose=?, updated_at=? WHERE id=?", (texts[purpose], ts, stage["id"])))
        for k in wanted:
            if wanted.count(k) != 1 or keys.count(k) != 1:
                continue
            mine, at = reqs[keys.index(k)], f"{stage['id']}/{k}"
            if f"{at}/line" in texts and _behind(f"{at}/line", mine.get("line"), texts[f"{at}/line"]):
                paths.append(f"{at}/line")
                writes.append(("UPDATE requirements SET line=? WHERE id=?", (texts[f"{at}/line"], mine["id"])))
            settings: Row = dict(mine.get("settings") or {})
            moved = [n for n in TEXT_SETTINGS if f"{at}/{n}" in texts]
            moved = [n for n in moved if _behind(f"{at}/{n}", settings.get(n), texts[f"{at}/{n}"])]
            if moved:
                settings.update({n: texts[f"{at}/{n}"] for n in moved})
                paths.extend(f"{at}/{n}" for n in moved)
                writes.append(("UPDATE requirements SET settings=? WHERE id=?", (_h()._dump(settings), mine["id"])))
    for path, (text, wanted_signs, named) in KEPT_TEXTS.get(key, {}).items():
        sid = path.partition("/")[0]
        have = work.get(sid)
        if not have or path in paths or any(n not in work for n in named):
            continue
        signed = sorted((requirement_key(r), R.people_only(r)) for r in R.on_stage(conn, sid))
        if signed == sorted(wanted_signs) and _behind(path, have.get("purpose"), text):
            paths.append(path)
            writes.append(("UPDATE stages SET purpose=?, updated_at=? WHERE id=?", (text, ts, sid)))
    if not paths:
        return []
    before = read(conn, pipeline_id)
    for sql, args in writes:
        conn.execute(sql, args)
    bump = 1 if int(row.get("settings_version") or 1) > 1 else 0
    conn.execute(
        "UPDATE pipelines SET settings_version = settings_version + ?, updated_at=? WHERE id=?", (bump, ts, pipeline_id)
    )
    after = read(conn, pipeline_id)
    assert after is not None
    detail = {"version": after["settings_version"], "made": False, "changes": _changes(before, after)}
    _h().event(conn, SYSTEM, "pipeline.save", pipeline_id, {**detail, "newer_preset_text": paths})
    return paths


def _add_qa(conn: "sqlite3.Connection", pipeline_id: str) -> bool:
    """An Engineering pipeline made before QA had a stage of its own gets it, once: QA goes in after Fixes 2, owned by
    Fixes 2's owner, with Checks pass and the page a person OKs, which leaves Fixes 2 as it was set (its person, its
    switches, its line and check: `_follow` then moves an unedited line and check to QA's). Fixes 2 gets Owner says done,
    as Fixes 1 has, and its shipped purpose stops asking for the page that moved. A task in Fixes 2 now waits on its
    owner's done, so the never-stuck check wakes the Builder, which says done and the task moves on to QA.
    Passed over when the company ever had a QA stage (one it removed stays
    removed), has no Fixes 2 or no page a person OKs on it, or already has a live stage named QA. The settings version
    goes up as a save's does, except on a preset still at version 1 (`_follow`). Returns whether it added QA."""
    row = task_engine.pipeline(conn, pipeline_id)
    if not row or row.get("retired_at") or conn.execute("SELECT 1 FROM stages WHERE id=?", (QA_STAGE,)).fetchone():
        return False
    record = read(conn, pipeline_id)
    assert record is not None
    stages: list[Row] = record["stages"]
    at = next((i for i, s in enumerate(stages) if s["id"] == "engineering-fixes-2"), None)
    if at is None or any(str(s["name"]).strip().lower() == "qa" for s in stages):
        return False
    fixes = stages[at]
    page = next((r for r in fixes["requirements"] if r["kind"] == "page" and R.people_only(r)), None)
    if page is None:
        return False
    fixes["requirements"] = [r for r in fixes["requirements"] if r is not page]
    if not any(r["kind"] == "owner_done" for r in fixes["requirements"]):
        fixes["requirements"].insert(0, _requirement_in({"kind": "owner_done"}, "Fixes 2", []))
    if (
        any(s["id"] == "engineering-review-2" for s in stages)
        and sorted(requirement_key(r) for r in fixes["requirements"]) == ["item:github.checks_pass", "owner_done"]
        and _behind("engineering-fixes-2/purpose", fixes["purpose"], _FIXES_2_PURPOSE)
    ):
        fixes["purpose"] = _FIXES_2_PURPOSE
    shipped = next(s for s in PRESETS["engineering"]["stages"] if s["id"] == QA_STAGE)
    stages.insert(
        at + 1,
        {
            **{key: shipped.get(key) for key in STAGE_FIELDS},
            "purpose": _QA_PURPOSE_PERSON,  # the page that moves is still a person's to approve
            "id": QA_STAGE,
            "owner": fixes["owner"],
            "pick": None,  # Fixes 2's owner, as one bot; a person can make it One of several afterwards
            "requirements": [_requirement_in(github("checks_pass"), "QA", []), {**page, "id": None}],
        },
    )
    before = read(conn, pipeline_id)
    ts = _h().now()
    _write_stages(conn, SYSTEM, pipeline_id, record, ts)
    bump = 1 if int(row.get("settings_version") or 1) > 1 else 0
    conn.execute(
        "UPDATE pipelines SET settings_version = settings_version + ?, updated_at=? WHERE id=?", (bump, ts, pipeline_id)
    )
    after = read(conn, pipeline_id)
    assert after is not None
    detail = {"version": after["settings_version"], "made": False, "changes": _changes(before, after)}
    _h().event(conn, SYSTEM, "pipeline.save", pipeline_id, {**detail, "added_stage": QA_STAGE})
    return True


def _ensure_factory(conn: "sqlite3.Connection") -> None:
    """The Product factory that holds Product and Engineering (S12), made when missing."""
    if conn.execute("SELECT 1 FROM factories WHERE id=?", (FACTORY["id"],)).fetchone():
        return
    ts = _h().now()
    position = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM factories WHERE retired_at IS NULL").fetchone()
    conn.execute(
        "INSERT INTO factories (id, name, goal, position, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (FACTORY["id"], FACTORY["name"], FACTORY["goal"], int(position[0]), ts, ts),
    )


def _held(conn: "sqlite3.Connection", pipeline_id: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM tasks WHERE pipeline_id IS NOT NULL AND pipeline_id=? AND status='open' LIMIT 1",
            (pipeline_id,),
        ).fetchone()
    )


def _made_from(conn: "sqlite3.Connection", key: str) -> str | None:
    """The id of the pipeline a preset made here, retired or not: the one whose `preset` it is, else one with the
    preset's id and no preset recorded. A pipeline that only has the preset's id is another preset's (Product of the
    pair Product replaced has the id `product`): never this one's."""
    found = conn.execute(
        "SELECT id FROM pipelines WHERE preset=? OR (preset IS NULL AND id=?) "
        "ORDER BY preset IS NULL, created_at, id LIMIT 1",
        (key, PRESETS[key]["id"]),
    ).fetchone()
    return str(found[0]) if found else None


def _retire_software(conn: "sqlite3.Connection") -> list[str]:
    """A company that says it builds no software: its untouched Product (and the Product and Engineering pair before
    it), holding no open task, are retired. The settings version stays 1, so they come back if the answer turns to yes.
    Product first: Engineering stays while a pipeline still in use files into it. Returns the ids retired."""
    retired: list[str] = []
    for key in reversed(SOFTWARE):
        pid = _made_from(conn, key)
        if not pid or not _untouched(conn, pid) or _held(conn, pid):
            continue
        if any(pid in targets for targets in _handoffs(conn, pid).values()):
            continue
        ts = _h().now()
        conn.execute("UPDATE pipelines SET retired_at=?, updated_at=? WHERE id=?", (ts, ts, pid))
        _h().event(conn, SYSTEM, "pipeline.retire", pid, {"version": 1, "why": "no software"})
        retired.append(pid)
    return retired


def _bring_back(conn: "sqlite3.Connection", pipeline_id: str) -> bool:
    """A preset retired because the company said it builds no software (retired at version 1), now that it says yes:
    in use again, unless another pipeline took its name or prefix meanwhile."""
    found = conn.execute(
        "SELECT name, prefix, settings_version, retired_at FROM pipelines WHERE id=?", (pipeline_id,)
    ).fetchone()
    if not found or not found[3] or int(found[2] or 1) != 1:
        return False
    if conn.execute(
        "SELECT 1 FROM pipelines WHERE id<>? AND retired_at IS NULL AND (name=? COLLATE NOCASE OR prefix=?)",
        (pipeline_id, found[0], found[1]),
    ).fetchone():
        return False
    conn.execute("UPDATE pipelines SET retired_at=NULL, updated_at=? WHERE id=?", (_h().now(), pipeline_id))
    return True


def ensure_presets(conn: "sqlite3.Connection") -> list[str]:
    """Every start, and the end of setup (onboarding.complete_company): make each preset pipeline the org does not
    have yet. Returns the ids it made.

    - General is made for every company, at the first start.
    - Engineering and Product (PAIR) are made for a company that builds software (`makes_software`: a blank answer is
      yes), once its setup finished, so its roles find the bots setup made. With them comes the Product factory. A
      company that says no gets its untouched ones retired; saying yes again brings them back. A company that has
      Features (LEGACY, every new company's from 0.6) keeps it and its upkeep, and gets neither half of the pair made
      beside it: Features holds the id `product`. A person adds the pair there (`add_preset`).
    - Growth Experiments, Lead, Opportunity, Customer and Success Experiments (pipeline_presets_more) are made for every
      company once its setup finished, each with its Growth or Success factory. A company set up before they existed
      gets them at its next start. Growth and Success Monitoring are made with them, only where their factory's
      Experiments pipeline is (live).
    - Legal and Finance, private, in the Corporate factory, likewise, but only once their owner bot exists (the Legal
      Owner, the Finance Owner): never with the General Manager standing in. `ensure_private` makes them when that bot is
      made.
    - A preset the org has (`_made_from`) is never changed, nor one it retired, with two exceptions:
      while nobody has changed it (settings version 1), an empty manager, stage owner or person on a people OK is
      filled in once the bot or person for it exists (`_fill`); and a line of its wording nobody edited, one that still
      reads a text the preset shipped with before, moves to the preset's current text (`_follow`). An Engineering
      pipeline made before QA had a stage of its own gets it once, edited or not (`_add_qa`).
    - A preset whose id, name or prefix another pipeline already uses is left out, so a start never fails on it."""
    made: list[str] = []
    software = makes_software(conn)
    if not software:
        _retire_software(conn)
    for key in PRESETS:
        if key in SOFTWARE and not software:
            continue
        have = _made_from(conn, key)
        if have:
            if key in SOFTWARE:
                _bring_back(conn, have)
            if key == "engineering":
                _add_qa(conn, have)
            if _untouched(conn, have):
                _fill(conn, key, have)
            _follow(conn, key, have)
            continue
        if key in LEGACY or conn.execute("SELECT 1 FROM pipelines WHERE id=?", (PRESETS[key]["id"],)).fetchone():
            continue  # never made again; or its id is another pipeline's (Features' `product`)
        if key in PAIR and _made_from(conn, FEATURES):
            continue  # a company with Features, retired or not, gets no Engineering beside it either
        if key in SOFTWARE:
            if not _set_up(conn):
                continue
            _ensure_factory(conn)
        elif key in more.PRESETS:
            if not _set_up(conn):
                continue
            paired = more.WITH.get(key)
            if (
                paired
                and not conn.execute(
                    "SELECT 1 FROM pipelines WHERE (id=? OR preset=?) AND retired_at IS NULL", (paired, paired)
                ).fetchone()
            ):
                continue  # Monitoring goes with its factory's Experiments: not made where that one is not
            if key in more.PRIVATE and not preset(conn, key)["manager_id"]:
                continue  # made once its owner bot exists (ensure_private), its factory with it
            more.ensure_factory(conn, PRESETS[key]["factory_id"], _h().now())
        record = preset(conn, key)
        if check(conn, record):
            continue
        made.append(save(conn, SYSTEM, record)["id"])
    from . import stage_rules as _stage_rules

    stage_rules: Any = _stage_rules  # untyped module

    stage_rules.ensure_defaults(conn)  # each default stage rule once, on the pipelines the company has
    return made


def add_preset(
    conn: "sqlite3.Connection",
    by: str,
    key: str,
    pipeline_id: str | None = None,
    name: str | None = None,
    prefix: str | None = None,
) -> Row:
    """Make a preset in a company that does not have it, by hand: Engineering, then Product, beside the Features
    pipeline (LEGACY) a company set up from 0.6 has, whose open tasks finish where they are. The record is the one
    `ensure_presets` would make (`preset`: its roles' bots, its people OK's person), under `pipeline_id`, `name` and
    `prefix` when given (Features holds `product`, its name and P while it is in use). A stage id another pipeline has
    gets the first free one after it (`product-spec-2`). Product files into the company's Engineering, whatever its id.
    Its factory is made when missing. Only the company's owner and Admins (a new pipeline's save). Refused
    (`task_settings`) for General, Features (LEGACY), a preset the company has, an id in use, and anything a new
    pipeline's save refuses. Returns the record as `read` gives it."""
    if key not in PRESETS or key in LEGACY or key == "general":
        _refuse(
            conn,
            by,
            "task_settings",
            f"{key} is not a preset to add. Add {' or '.join(PAIR)}, or one of {', '.join(more.PRESETS)}.",
        )
    have = _made_from(conn, key)
    if have:
        _refuse(conn, by, "task_settings", f"The company has {PRESETS[key]['name']} already: {have}.")
    _may_change(conn, by, None, None)
    record = preset(conn, key)
    record["id"] = pipeline_id or record["id"]
    if task_engine.pipeline(conn, record["id"]):
        _refuse(conn, by, "task_settings", f"A pipeline {record['id']} is there already. Give another id.")
    if name:
        record["name"] = name
    if prefix is not None:
        record["prefix"] = prefix or None
    taken: set[str] = set()
    for stage in record["stages"]:
        stage["id"] = _free_stage_id(conn, stage["id"], taken)
    for kind in BUILT_IN:
        record[kind]["id"] = _free_stage_id(conn, record[kind]["id"], taken)
    engineering = _made_from(conn, "engineering")
    for stage in record["stages"]:
        if engineering and stage["on_enter"].get("file_into") == "engineering":
            stage["on_enter"] = {**stage["on_enter"], "file_into": engineering}
    if key in SOFTWARE:
        _ensure_factory(conn)
    elif record.get("factory_id"):
        more.ensure_factory(conn, record["factory_id"], _h().now())
    return save(conn, by, record)


def ensure_private(conn: "sqlite3.Connection") -> list[str]:
    """Legal and Finance (pipeline_presets_more.PRIVATE), made the moment their owner bot is: a bot made
    (settings_admin.create_bot) and the Finance Owner's ensure call this. It is the whole `ensure_presets` pass, the same
    one every start runs, so the factories keep their order (Corporate after the others). Returns the private ids it
    made."""
    return [pid for pid in ensure_presets(conn) if pid in more.PRIVATE]


def from_preset(conn: "sqlite3.Connection") -> list[str]:
    """The pipelines a company has only because every company of its kind gets them: presets nobody changed that hold
    no task. `company_import.new_company` passes over them."""
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT p.id FROM pipelines p WHERE p.preset IS NOT NULL AND p.settings_version=1 "
            "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.pipeline_id = p.id)"
        ).fetchall()
    ]
