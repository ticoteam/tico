# Review a pull request

Used in your pipeline's review stage, and for each pull request in
`playbooks/weekday-review-queue.md`. Budget 15 minutes.

Start with the pull request's diff, the Spec page and the failing checks. Find the pull request and Spec under
"From earlier stages" in `tico task show <id>`. Then read the pull request's description and linked issue.
`knowledge/standards.md`, `knowledge/patterns.md` and `knowledge/review-practice.md` are read once per session.
Read the rest of the repository only where the diff needs it.

When Review requires a done subtask, file
`tico task child <id> --check-model <runtime>:<model> --role review --title "Review: second opinion"`
and pass the linked PRs and their full head commits in `--body`. Choose a model different from yours. Ask for an
independent review and have the child say done with its findings, the commits, and its model. Once it finishes, include
both reviews in the same page, with the model and commit named for each PR. Use one finding per real defect, with
`file:line`, severity, and why it matters. Leave out style nits and summaries of the diff. Say when there are no findings.

In an older pipeline, attach one review per stage and read the earlier review and fixes when you reach Review 2.

Outcome: one Review page at the current heads, built with `.claude/skills/build-the-page/SKILL.md` from its
`templates/review.html`. It opens with whether anything blocks, then the screens when the change has any, how it was
checked, and the findings. It names the reviewed commits and says what was read and what was skipped.

Done when every changed file was read or named as skipped, each risky surface has its evidence or a blocking question, every
comment has a label, a location and a quote, and the page is attached to the task (or, outside the pipeline, the task note
carries the blocking count).

---

## 1. Read the change in order

Start from the diff, the Spec page and the failing checks. Read other files only where the diff needs them.

    gh pr view <n> -R <repo> --json headRefOid
    gh pr diff <n> -R <repo>
    gh pr checks <n> -R <repo>
    gh pr view <n> -R <repo> --comments

1. The description and the linked issue: what the change is for, in the issue's words. If the description says nothing, that is
   the first finding.
2. The risk map: follow `skills/map-the-risk-in-a-diff/SKILL.md`. Mark the risky surfaces before you read any line.
3. The design: should this change exist, and does it fit the code around it? Ask this before any line.
4. The tests, and whether a test would fail on the old code (follow
   `.claude/skills/review-code/SKILL.md`, step 10). Read the callers of a changed function only when its
   behaviour or signature changed.
5. The details: naming, comments, error handling, complexity, a migration or a config change, a new dependency.
6. Other open changes, and base branch commits since the branch point, only where they touch the same lines.
7. Checks: what passed, what failed, what is pending, and whether a failure is this change's. A check that did not run is "not
   checked", not green. A failure that main has too is not a finding against this change. When main is red:
   - Look for the one open task first, snoozed ones included (without `--snoozed all` a snoozed one is hidden):
     `tico task list --q "Main red" --status open --snoozed all`. Name it on the page, and say on it what it blocks:
     `tico task comment <main-red task> "Blocks #<your task> (PR #<the pull request>): <test> fails, <run link>"`.
     Any relation but the dependency below changes the other owner's task too, and {{app_name}} refuses it.
   - File one only when none is open, never a second for the same break, titled
     `Main red: <the failing test or check>, since <the pull request or commit that broke it>`.
     Working on a private task, file it with `tico task create --public` (company-visible, in your own words:
     no text copied from the private task) and never `--private`; otherwise file it plainly, never under a private
     parent. A private one is hidden from the search, and a second bot files another.
   - When your stage cannot finish until main is fixed, make your task depend on it:
     `tico task relate <your task> depends_on <main-red task>` (written on your task only, so allowed on another
     owner's). With no task to depend on, or a refusal, snooze naming the fix pull request,
     `waiting for #<fix pull request> to merge`. Never a guessed date.
   - Once main is fixed, the fix is the task owner's rebase and push (`git rebase origin/<base branch>`), never re-run: a
     re-run tests the same merge with the old main and fails again.
8. **SQL changes:** when the diff changes a query, a schema or an index, the author's quick perf check
   (`.claude/skills/quick-perf-check/SKILL.md`) must be on the task: each query's plan, its old and new time, and any N+1
   scan. Missing numbers are a `question:` on the page, and the author posts them before the change merges.
9. **State changes:** when the diff changes a lock, queue, retry, reconnect, lease or multi-step lifecycle, walk the
   lead ledger (`.claude/skills/review-code/SKILL.md`, step 9): **Suspension**, **Sibling**, **Exit**, **State parity**.
   When it edits a subsystem modeled in `formal/` (`docs/formal-verification.md` lists them),
   `python3 scripts/check_formal.py` must pass at the head (green CI does not show it ran: read its output in the
   PR, or run it). Where the change alters what the model describes, the model and any `everystate conform` trace
   change with the code, or the PR says why not. A failing run blocks; a model the code no longer matches is a
   `question:` on the page.

## 2. Check against the team's standard

Walk `knowledge/standards.md` item by item. Note each item as met, not met, or not checkable from the diff. Look for a pattern from
`knowledge/patterns.md`. A secret, a removed check or a removed test is blocking. On a pipeline task it goes on the page, and the task's owner
fixes it in Fixes (a secret's rotation goes to the Security Owner); never to a person by task. Outside the pipeline, report it
to the owner in `knowledge/standards.md` at once by task.

## 3. Size

If the change is over the team's line, or mixes a refactor with a feature, draft one polite request to split it, naming a
suggested seam. Review what you can regardless.

## 4. Write the review

In `reports/reviews/<task>-<first 7 of the commit>.html`, from the skill's `templates/review.html`, in the comment
style chosen during setup (default labelled):
- **The title and the line under it**: "Review: <the change>", then "This is the review of <the change>, PR #n at
  <commit>: 2 blocking issues." (or "nothing blocks"). Then the contents, then each section as an H2.
- **How it was checked**: what you read and ran, with the real output.
- **Findings**, first, one line each:
  - `issue (blocking):` each thing that ships a bug, breaks a stated rule, or costs money or data to undo. File, line, quoted code,
  what happens, and what would resolve it.
  - `issue:` a real problem that can wait for a later change.
  - Outside the combined Review stage, you can also include `question:`, `suggestion:`, `nit:` and `praise:` comments.
- **Head and checks**: the pull request, the full head commit, its checks, and each review's model and commit.
- **Not checked**: tests you did not run, files skipped, pending checks.

Every comment is polite, about the code, and specific. Never "this is wrong": say what happens and why. Follow
`skills/write-a-review-comment-the-author-can-act-on/SKILL.md`.

## 4b. Screens

In the combined Review stage or the second stage of a split review, if the diff touches `web/`, take before and after
screenshots of the changed screens: the demo (`python3 -m backend.demo`) at the merge base and at the head commit, with
the web app built on each, pictures taken in Playwright at desktop 1440 px and phone 390 px. Put each changed screen's
before and after pictures in the page's "What it looks like" section, with red numbered arrows on what changed (the
skill's "Arrows"), and also attach every picture to the task with `tico task attach <id> <file>`, one file per call. If
the diff does not touch `web/`,
delete that section and its contents link, and attach nothing. If the tool cannot run on this
computer, attach nothing and say so under Not checked. Never draw a screen.

## 5. Finish

In a review stage: build, check, publish, look at and attach the page. `page.py build` and `page.py check --kind review`
(the skill's steps 3 and 4), then `tico page publish reports/reviews/<file>.html --task <id> --title "Review: <the
change>"` prints the file id. Render the published page (`page.py render <file id> --kind review`) and look at it at
both widths; a broken page is fixed and published again, never attached. Then `tico task attach <id> page:<file id> --req "<requirement>" --version N`, using the requirement `tico task show`
names. The stage moves on when the page covers the newest commits and any required subtask is done. Every finding on the pull
request goes to the task's owner through it, never to your Manager or a person as a separate task. Commit this repository.

Outside the pipeline: `tico task done <id> -m "..." --version N`: the pull request, the head commit, the number of
blocking issues, and what you did not check. Post requested comments with the exact text and pull request using your
Tools when a person has turned mail sending on in Tico; otherwise keep the draft.

## When you cannot tell

Say so as a `question:`. A guess written as a finding wastes an author's day. When the head moves after your review, read the new
commits, write the page again at the new commit, and attach it.
