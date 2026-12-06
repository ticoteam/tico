"""The preset pipelines a company already has get Engineering's QA stage and their unedited wording caught up, once.

Until this release every start ran two upkeep passes over each preset a company has (pipeline_settings.ensure_presets),
matching every text the presets ever shipped with on each database open. They run here once instead:

- QA (`_add_qa`): an Engineering pipeline made before QA had a stage of its own gets it after Fixes 2, owned by Fixes
  2's owner, with Checks pass and the page a person OKs moved from Fixes 2 as it was set (its person, its switches, its
  line and check). Fixes 2 gets Owner says done, and its shipped purpose stops asking for the page that moved. Passed
  over when the company ever had a QA stage (one it removed stays removed), has no Fixes 2 or no page a person OKs on
  it, or already has a live stage named QA.
- Wording (`follow`): a goal, stage purpose, requirement line or check line that still reads a text its preset shipped
  with before (PRESET_EARLIER, compared word by word) moves to the preset's current text. Anything else was edited and
  stays. A purpose follows only where the stage keeps the preset's requirements, each as people only as the preset's,
  and every stage the preset has is there (a purpose names the stages around it); KEPT_TEXTS are the purposes of the
  stages a company of the pair before Nov 26 keeps in a shape the preset no longer has.

Each pass that changes a pipeline logs Tico's `pipeline.save` of it (`added_stage`, `newer_preset_text`: the pipeline's
Log names them, backend/task_floor_routes.py) and raises its settings version, except on a preset still at version 1:
it reads as the preset still, so `_fill` keeps filling its roles. The presets are visited as the start visited them:
a retired software preset a company that builds software again gets back first, and an untouched one has its roles
filled before its wording follows (a people-only OK `_fill` restores is what lets a purpose follow).

A new database has no pipelines when this runs. Running it again changes nothing: QA is added only where no stage has
its id, and a line on the current text is not behind. A preset line changed after this release reaches the companies
still on its old text through a migration of its own that lists the old text in its `PRESET_EARLIER` and calls
`follow` (backend/tests/test_preset_texts.py fails until one does).
"""

from backend import hubdb as H
from backend import pipeline_settings as PS
from backend import task_engine
from backend import task_requirements as R

TEXT_SETTINGS = ("rubric",)  # a requirement's settings that are wording; the rest are choices a person makes

# The single-review line before the one Review stage, and the combined Review lines before the current one.
LEGACY_REVIEW_RUBRIC = (
    "A review of the newest commit of every linked PR, naming that commit: what was read and run, what blocks and what "
    "to fix, or that nothing blocks. A summary of the change with nothing read, run or checked does not count."
)
REVIEW_RC3 = (
    "A real review of the newest commit of every linked PR: what was read and run, what is wrong, and what to fix. Not a "
    "summary of the change."
)
REVIEW_RUBRIC_BEFORE_DESCRIPTION = (
    "Two reviews of the newest commit of every linked PR, each naming that commit and its model: use different models "
    "and say what each checked. Give each real defect its own finding with file:line, severity, and why it matters. "
    "Skip style nits and diff summaries. Say when there are no findings."
)
REVIEW_RUBRIC_BEFORE_NO_BLOCKERS = (
    "Two reviews of the newest commit of every linked PR, each naming that commit and its model: use different models "
    "and say what each checked. Give each real defect its own finding with file:line, severity, and why it matters; "
    "a finding on the PR description may cite the file:line of the guideline it breaks. Skip style nits and diff "
    "summaries. Say when there are no findings."
)
REVIEW_RUBRIC_BEFORE_BUILDER = (
    "Two reviews of the newest commit of every linked PR, each naming that commit and its model: use different models "
    "and say what each checked. Give each real defect its own finding with file:line, severity, and why it matters; "
    "a finding on the PR description may cite the file:line of the guideline it breaks. Skip style nits and diff "
    "summaries. Say when there are no findings: a page with no blocking findings meets this when each review names "
    "the commit and says what it read, and its non-blocking notes need no file:line."
)
REVIEW_PURPOSE_BEFORE_BODY = (
    "Review the newest commit of every linked PR. File a subtask here with tico task child <id> --check-model "
    "<runtime>:<model> --role review --title \"Review: second opinion\", with the PRs and commits in its message. "
    "Choose a different model and attach both reviews in one Review page."
)
REVIEW_PURPOSE_BEFORE_BUILDER = (
    "Review the newest commit of every linked PR. File a subtask here with tico task child <id> --check-model "
    "<runtime>:<model> --role review --title \"Review: second opinion\", with the PRs and commits in --body. "
    "Choose a different model and attach both reviews in one Review page."
)
# What Fixes 2 said and checked while the page a person OKs was on it, before QA had a stage of its own.
FIXES_2_PURPOSE_QA = (
    "Fix what the second review found and attach a Review page that shows what was built, the checks at the newest "
    "commit and what both reviewers found. A person OKs that page: to change it, attach the new version; Tico asks the "
    "person. Never ask your own OK of it."
)
FIXES_2_PURPOSE = (
    "Fix what the second review found, push, and say done once the checks are green. When it found nothing, "
    "say done at once."
)
FIXES_2_RUBRIC_QA = (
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
FIXES_2_RUBRICS = (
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
    FIXES_2_RUBRIC_QA,
)
# The QA report's check before it named the three parts task #389 added, and before task #6060's primary review.
QA_RUBRIC_FOUR = (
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
QA_RUBRIC_SEVEN = (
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
QA_PURPOSE_BOTH_REVIEWERS = (
    "Write the QA report: what changed, before and after screenshots of the running app (or the output that proves a "
    "change with nothing to see), the checks at the newest commit and what both reviewers found. When it meets the bar "
    "the task goes to Release; no person signs it (the person's sign-off was the spec's Approval). To change it, write "
    "the next version."
)
# QA's purpose while a person approved the QA report: what `_add_qa` gives a QA whose page is still people only.
QA_PURPOSE_PERSON = (
    "Write the QA report: what changed, before and after screenshots of the running app (or the output that proves a "
    "change with nothing to see), the checks at the newest commit and what both reviewers found. Writing it here "
    "submits it; a person approves it to ship. To change it, write the next version; Tico asks the person again when "
    "there are new commits."
)
MERGE_PURPOSE = (
    "The PRs are in the merge queue. If GitHub takes one out, queue it again, fix it on its branch, or send the task "
    "back to QA."
)
RELEASE_PURPOSE_BEFORE_MERGE_IN = "Waits for a published release that holds the merge."
IDEAS_PURPOSE_ON_ROOM = (
    "Ideas move on to Spec by themselves when Spec has room, oldest first. Snooze one to park it; a bot's own idea "
    "starts snoozed."
)
# The Growth and Success Experiments lines before. The 0.6.0-rc.3 Experiments had On deck and Measuring and no
# Building, so a company still on that shape keeps these: a purpose follows only where every stage the preset has is.
IDEAS_RC3 = "Ideas wait here. Move one to On deck when it is worth trying. Snooze one to park it."
RUNNING_RC3 = "Run it as planned. Say done once it has run long enough to measure."
GO_LIVE_RC6 = (
    "Shows the thing as it will look when it goes live (the email, the page change, the ad), and names the metric it "
    "moves, the prediction as a number, the cost, how long it runs and when to stop it early. Says the brand check "
    "passed."
)
GO_LIVE_NOV11 = (
    "Shows the thing that goes live, its copy or a picture of it (the email, the page change, the ad), and names the "
    "metric it moves, the prediction as a number, the cost, how long it runs and when to stop it early. Says the brand "
    "check passed."
)
GO_LIVE_BEFORE_BOUNDS = (
    "Shows the thing that goes live, its copy or a picture of it (the email, the page change, the ad), and names the "
    "metric it moves, the prediction as a number, the cost, how long it runs and when to stop it early. Says how it "
    "fits the brand card and that the brand check passed, or says plainly that no brand card is published yet."
)
RESULTS_RC6 = (
    "Gives the number before and after, each with its dates and its source, and the result, tagged result:failed, "
    "result:worked-once or result:watching. Worked means the baseline was beaten and at least 60% of the predicted "
    "change was reached. On result:watching it links the Monitoring task filed as this task's follow-up."
)
RESULTS_NO_LIVE_DATE = (
    "It worked when the baseline was beaten and at least 60% of the predicted change was reached. Gives the number "
    "before and after, each with its dates and its source, and the result, tagged result:failed when it did not work, "
    "or, when it worked, result:watching (what was kept needs watching) or result:worked-once (nothing to watch). On "
    "result:watching it names the Monitoring task filed as this task's follow-up."
)
RUNNING_ATTACH_RESULTS_PAGE = (
    "Put it live and snooze this task to its end date. When it wakes, measure it, tag the result and attach a Results "
    "page. If it is kept and watched, file a Monitoring task as its follow-up first."
)
# Success Experiments' Running purpose, which Growth Experiments' had before it named the idea:live label.
RUNNING_WRITE_RESULTS = (
    "Put it live and snooze this task to its end date. When it wakes, measure it, tag the result and write its Results. "
    "If it is kept and watched, file a Monitoring task as its follow-up first."
)

# Every text a preset line shipped with before this release's, by where it sits (`preset_texts`).
PRESET_EARLIER: dict[str, tuple[str, ...]] = {
    "product-ideas/purpose": (
        "Ideas wait here. Move one to Spec when it is worth a spec. Snooze one to park it.",
        IDEAS_PURPOSE_ON_ROOM,
    ),
    "engineering-review-1/page/rubric": (
        LEGACY_REVIEW_RUBRIC,
        REVIEW_RC3,
        REVIEW_RUBRIC_BEFORE_DESCRIPTION,
        REVIEW_RUBRIC_BEFORE_NO_BLOCKERS,
        REVIEW_RUBRIC_BEFORE_BUILDER,
    ),
    "product-review-1/page/rubric": (
        LEGACY_REVIEW_RUBRIC,
        REVIEW_RUBRIC_BEFORE_DESCRIPTION,
        REVIEW_RUBRIC_BEFORE_NO_BLOCKERS,
        REVIEW_RUBRIC_BEFORE_BUILDER,
    ),
    "engineering-review-1/purpose": (
        "Review the newest commit and attach a Review page.",
        REVIEW_PURPOSE_BEFORE_BODY,
        REVIEW_PURPOSE_BEFORE_BUILDER,
    ),
    "product-review-1/purpose": (
        "Review the newest commit and attach a Review page.",
        REVIEW_PURPOSE_BEFORE_BODY,
        REVIEW_PURPOSE_BEFORE_BUILDER,
    ),
    "engineering-fixes-2/purpose": (
        "Fix what the second review found and attach a Review page that shows what was built.",
        "Fix what the second review found and attach a Review page that shows what was built, the checks at the "
        "newest commit and what both reviewers found.",
        FIXES_2_PURPOSE_QA,
    ),
    # The page a person OKs was Fixes 2's until QA had a stage of its own: `_add_qa` moves it there as it was, and
    # `follow` then moves an unedited line and check to QA's.
    "engineering-qa/purpose": (
        "Build the QA page: what changed, before and after screenshots of the running app (or the output that proves a "
        "change with nothing to see), the checks at the newest commit and what both reviewers found. A person approves "
        "it to ship. To change it, attach the new version; Tico asks the person. Never ask your own OK of it.",
        "Build the QA page: what changed, before and after screenshots of the running app (or the output that proves a "
        "change with nothing to see), the checks at the newest commit and what both reviewers found. A person approves "
        "it to ship. To change it, attach the new version; Tico asks the person again when there are new commits or it "
        "is another page. Never ask your own OK of it.",
        QA_PURPOSE_PERSON,
        QA_PURPOSE_BOTH_REVIEWERS,
    ),
    # Nov 26: QA is the decision model's and Release queues the merge (Merge folded in). Neither follows onto a stage
    # whose requirements are not the preset's: a QA a person still signs keeps its line, as does a Release after Merge.
    "engineering-release/purpose": (RELEASE_PURPOSE_BEFORE_MERGE_IN,),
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
    "engineering-qa/page/rubric": (*FIXES_2_RUBRICS, QA_RUBRIC_FOUR, QA_RUBRIC_SEVEN),
    "product-qa/page/rubric": (QA_RUBRIC_FOUR, QA_RUBRIC_SEVEN),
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
    **{
        f"{pid}-{stage}": texts
        for pid in ("growth-experiments", "success-experiments")
        for stage, texts in (
            ("ideas/purpose", (IDEAS_RC3,)),
            ("running/purpose", (RUNNING_RC3, RUNNING_ATTACH_RESULTS_PAGE, RUNNING_WRITE_RESULTS)),
            ("building/page/rubric", (GO_LIVE_RC6, GO_LIVE_NOV11, GO_LIVE_BEFORE_BOUNDS)),
            # Nov 16: the stage approves the Release report, a task document, not a page attached by hand.
            ("building/page/line", ("Go-live page",)),
            # Nov 18: Results is a document; its line read "Results page" before.
            ("running/page/line", ("Results page",)),
            (
                "building/purpose",
                (
                    "Make the real thing, not yet live: the email, the page change, the ad. Attach a Go-live page. A "
                    "person OKs it before it goes live.",
                ),
            ),
            ("running/page/rubric", (RESULTS_RC6, RESULTS_NO_LIVE_DATE)),
        )
    },
}
# The texts of stages a company of the pair before Nov 26 keeps but the preset no longer has in that shape: Merge, and a
# QA a person still signs. An unedited line moves to these where the stage's requirements (and which of them are people
# only) are these and every stage the text names is there (Merge's sends a task back to QA).
KEPT_TEXTS: dict[str, dict[str, tuple[str, list[tuple[str, bool]], tuple[str, ...]]]] = {
    "engineering": {
        "engineering-merge/purpose": (MERGE_PURPOSE, [("item:github.pr_merged", False)], (PS.QA_STAGE,)),
        "engineering-qa/purpose": (QA_PURPOSE_PERSON, [("item:github.checks_pass", False), ("page", True)], ()),
    },
}


def requirement_key(req):
    """Which requirement of its stage this is, the same in every company: its kind, and an item's source and
    condition."""
    kind = str(req.get("kind") or "")
    if kind == "item":
        return f"item:{req.get('source')}.{req.get('condition')}"
    return kind


def preset_texts(key):
    """Every line of wording in a preset, by where it sits: `<pipeline>/goal`, `<stage>/purpose`,
    `<stage>/<requirement>/line` and `<stage>/<requirement>/<setting>` (TEXT_SETTINGS)."""
    record = PS.PRESETS[key]
    out = {f"{record['id']}/goal": str(record["goal"])}
    for stage in record["stages"]:
        out[f"{stage['id']}/purpose"] = str(stage["purpose"])
        for req in stage["requirements"]:
            at = f"{stage['id']}/{requirement_key(req)}"
            if req.get("line"):
                out[f"{at}/line"] = str(req["line"])
            settings = req.get("settings") or {}
            out.update(
                {f"{at}/{name}": settings[name] for name in TEXT_SETTINGS if isinstance(settings.get(name), str)}
            )
    return out


def _same(a, b):
    return isinstance(a, str) and isinstance(b, str) and a.split() == b.split()


def _behind(earlier, path, text, now):
    """Whether a company's line still reads a text its preset shipped with before, so nobody edited it."""
    return not _same(text, now) and any(_same(text, old) for old in earlier.get(path, ()))


def _saved(conn, pipeline_id, row, before, ts, mark):
    """Tico's save of a pipeline it changed: the settings version up by one unless it is still 1, and the Log's event."""
    bump = 1 if int(row.get("settings_version") or 1) > 1 else 0
    conn.execute(
        "UPDATE pipelines SET settings_version = settings_version + ?, updated_at=? WHERE id=?", (bump, ts, pipeline_id)
    )
    after = PS.read(conn, pipeline_id)
    assert after is not None
    detail = {"version": after["settings_version"], "made": False, "changes": PS._changes(before, after)}
    H.event(conn, PS.SYSTEM, "pipeline.save", pipeline_id, {**detail, **mark})


def follow(conn, key, pipeline_id, earlier, kept=None):
    """A preset's lines a company never edited move to the preset's current text: its goal, its stages' purposes, its
    requirements' lines and wording (`preset_texts`). A line that reads anything but an earlier shipped text (`earlier`)
    was edited and stays. Stages and requirements are found by their preset ids and keys, never by position: one the
    company removed is passed over, as is a requirement that is not the only one of its key on both sides, and a
    purpose follows only where the stage keeps the preset's requirements and every stage the preset has is there.
    Nothing is made, removed or moved, and no setting changes. `kept` (KEPT_TEXTS' shape) moves a purpose to a text the
    preset no longer has where the stage is in that shape. Returns the paths that moved, logged once as Tico's save."""
    texts = preset_texts(key)
    if not any(path in earlier for path in texts):
        return []
    row = task_engine.pipeline(conn, pipeline_id)
    if not row or row.get("retired_at"):
        return []
    record = PS.PRESETS[key]
    work = {str(s["id"]): s for s in task_engine.stages(conn, pipeline_id) if s["kind"] == "work"}
    second_review = {"engineering-review-1": "engineering-review-2", "product-review-1": "product-review-2"}
    whole = all(s["id"] in work for s in record["stages"])
    ts = H.now()
    paths = []
    writes = []
    goal = f"{record['id']}/goal"
    if _behind(earlier, goal, row.get("goal"), texts[goal]):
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
        if whole and signed == signs and _behind(earlier, purpose, have.get("purpose"), texts[purpose]):
            paths.append(purpose)
            writes.append(("UPDATE stages SET purpose=?, updated_at=? WHERE id=?", (texts[purpose], ts, stage["id"])))
        for k in wanted:
            if wanted.count(k) != 1 or keys.count(k) != 1:
                continue
            mine, at = reqs[keys.index(k)], f"{stage['id']}/{k}"
            if f"{at}/line" in texts and _behind(earlier, f"{at}/line", mine.get("line"), texts[f"{at}/line"]):
                paths.append(f"{at}/line")
                writes.append(("UPDATE requirements SET line=? WHERE id=?", (texts[f"{at}/line"], mine["id"])))
            settings = dict(mine.get("settings") or {})
            moved = [n for n in TEXT_SETTINGS if f"{at}/{n}" in texts]
            moved = [n for n in moved if _behind(earlier, f"{at}/{n}", settings.get(n), texts[f"{at}/{n}"])]
            if moved:
                settings.update({n: texts[f"{at}/{n}"] for n in moved})
                paths.extend(f"{at}/{n}" for n in moved)
                writes.append(("UPDATE requirements SET settings=? WHERE id=?", (H._dump(settings), mine["id"])))
    for path, (text, wanted_signs, named) in (kept or {}).get(key, {}).items():
        sid = path.partition("/")[0]
        have = work.get(sid)
        if not have or path in paths or any(n not in work for n in named):
            continue
        signed = sorted((requirement_key(r), R.people_only(r)) for r in R.on_stage(conn, sid))
        if signed == sorted(wanted_signs) and _behind(earlier, path, have.get("purpose"), text):
            paths.append(path)
            writes.append(("UPDATE stages SET purpose=?, updated_at=? WHERE id=?", (text, ts, sid)))
    if not paths:
        return []
    before = PS.read(conn, pipeline_id)
    for sql, args in writes:
        conn.execute(sql, args)
    _saved(conn, pipeline_id, row, before, ts, {"newer_preset_text": paths})
    return paths


def _add_qa(conn, pipeline_id):
    """An Engineering pipeline made before QA had a stage of its own gets it (the module's docstring). A task in Fixes 2
    then waits on its owner's done, so the never-stuck check wakes the Builder, which says done and the task moves on
    to QA. Returns whether it added QA."""
    row = task_engine.pipeline(conn, pipeline_id)
    if not row or row.get("retired_at") or conn.execute("SELECT 1 FROM stages WHERE id=?", (PS.QA_STAGE,)).fetchone():
        return False
    record = PS.read(conn, pipeline_id)
    assert record is not None
    stages = record["stages"]
    at = next((i for i, s in enumerate(stages) if s["id"] == "engineering-fixes-2"), None)
    if at is None or any(str(s["name"]).strip().lower() == "qa" for s in stages):
        return False
    fixes = stages[at]
    page = next((r for r in fixes["requirements"] if r["kind"] == "page" and R.people_only(r)), None)
    if page is None:
        return False
    fixes["requirements"] = [r for r in fixes["requirements"] if r is not page]
    if not any(r["kind"] == "owner_done" for r in fixes["requirements"]):
        fixes["requirements"].insert(0, PS._requirement_in({"kind": "owner_done"}, "Fixes 2", []))
    if (
        any(s["id"] == "engineering-review-2" for s in stages)
        and sorted(requirement_key(r) for r in fixes["requirements"]) == ["item:github.checks_pass", "owner_done"]
        and _behind(PRESET_EARLIER, "engineering-fixes-2/purpose", fixes["purpose"], FIXES_2_PURPOSE)
    ):
        fixes["purpose"] = FIXES_2_PURPOSE
    shipped = next(s for s in PS.PRESETS["engineering"]["stages"] if s["id"] == PS.QA_STAGE)
    stages.insert(
        at + 1,
        {
            **{key: shipped.get(key) for key in PS.STAGE_FIELDS},
            "purpose": QA_PURPOSE_PERSON,  # the page that moves is still a person's to approve
            "id": PS.QA_STAGE,
            "owner": fixes["owner"],
            "pick": None,  # Fixes 2's owner, as one bot; a person can make it One of several afterwards
            "requirements": [PS._requirement_in(PS.github("checks_pass"), "QA", []), {**page, "id": None}],
        },
    )
    before = PS.read(conn, pipeline_id)
    ts = H.now()
    PS._write_stages(conn, PS.SYSTEM, pipeline_id, record, ts)
    _saved(conn, pipeline_id, row, before, ts, {"added_stage": PS.QA_STAGE})
    return True


def up(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pipelines'").fetchone():
        return
    software = PS.makes_software(conn)
    # As each start visited them (pipeline_settings.ensure_presets): what it does to a preset the company has.
    for key in PS.PRESETS:
        if key in PS.SOFTWARE and not software:
            continue
        have = PS._made_from(conn, key)
        if not have:
            continue
        if key in PS.SOFTWARE:
            PS._bring_back(conn, have)
        if key == "engineering":
            _add_qa(conn, have)
        if PS._untouched(conn, have):
            PS._fill(conn, key, have)
        follow(conn, key, have, PRESET_EARLIER, KEPT_TEXTS)
