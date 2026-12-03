# QA

Triggered when a task you own enters QA. The stage leaves when the checks pass at the head commit and
the QA page is attached: Jev checks it, then a person approves it, and approving it ships the change to production.

---

## 1. Run the checks

The bar: a person who reads the page is confident enough in your QA to skip their own. They see what was checked, how,
and the proof, without running anything.

1. The plan is the spec's acceptance criteria (`tico task show` lists the Spec page under "From earlier stages"): one
   row each, with its number. Add any check the change needs that the spec did not name (another screen that uses the
   same code, a permission, a data change on a copy), and say why.
2. Run each one at the head commit, where it really runs: the repository's demo or a preview for a screen (Tico: the demo,
   `python3 -m backend.demo`, with the web app built, pictures taken in Playwright; reuse shots from the Review page
   when they are at the head), the tests for logic (name the ones that fail on the old code), the real call or
   job for a change with no screen. A change that touches a screen or how the product is deployed (storage, CORS,
   environment, build or hosting config) also gets one run in a real browser on staging, with screenshots at 390
   and 1280 px on the QA page. With no staging, the row says "not checked on staging: none exists".
3. Each check gets a result: pass, fail, or not checked with why. A pass has its proof on the page: a screenshot with
   red numbered arrows at 390 and 1280 px, or the command as run and its real output (test names and counts, the call
   and its response, the query and its rows). "Looks good" is not proof, and a check with none is not checked.
4. A check that fails is yours to fix before the page goes out: fix, push, and run the checks it touches again
   (the bot that wrote the latest Review page reads the new commit before the person is asked). Keep what you found
   and fixed under the findings. Anything that does not block the change becomes its own task, a follow-up:
   `tico task relate <follow-up id> follow_up <this task id>` (never
   `depends_on`).

## 2. Build the page

Follow `.claude/skills/build-the-page/SKILL.md` with its `templates/qa.html`, in `reports/<task id>-qa.html`, at the head
commit:

- The title: "QA: " and the task's title, word for word, so the review screen names it once. Nothing else in it.
- The line under it: "This is the QA page for <what changed, for whom>, at <commit>: <5 of 5 checks pass>." It is
  the summary; what was not checked goes in its own section.
- Contents linking every section, then each section as an H2, in the template's order.
- Verdict: four tiles (criteria passed of those due before release, checks at the head, open review findings, risk
  in five words or fewer) inside `<section id="strip">`—never prepend a `<p>Verdict:...</p>` line before `<!doctype html>`.
- Checks and results: the table, one row per check in the spec's order, each with how it was checked (its proof's
  letter or arrow) and pass, fail or after launch.
- Proof: the screenshots and the output, lettered to match the table. A change with no screen has no pictures; the
  proof is the output. Output over 10 lines (a test run, the CI job list) goes in a `<details>`.
- How it works: the parts the change touches as boxes, the changed ones highlighted (`class="box changed"`), and the
  files changed with their lines and a total (`git diff --stat <merge base>..<head>`). A one-file change names its file
  instead of a diagram.
- Risk and rollback: what could go wrong and for whom; how to undo it, and whether stored data changes.
- Findings: what failed and was fixed in this round, and the follow-ups filed, each in one line with `file:line` and
  what became of it. Or "None."
- Where it ran (the demo or preview, the pull request link and the full head commit, the checks at that head), the
  reviews (what each found at its commit and what you did about it), and what was not checked, with why and what
  would check it.
- One-line bullets throughout, no paragraphs; the eight rules in the skill apply.

A check only a person can do (a physical device, a reply someone owes) goes under not checked with why. The page never
asks its reader to test.

    python3 .claude/skills/build-the-page/page.py build reports/<task id>-qa-draft.html --out reports/<task id>-qa.html
    python3 .claude/skills/build-the-page/page.py check reports/<task id>-qa.html --kind qa
    tico page publish reports/<task id>-qa.html --task <id> --title "QA: <the task's title>"
    python3 .claude/skills/build-the-page/page.py render <file id> --kind qa
    tico task attach <id> page:<file id> --req "<requirement>" --version N

`tico page publish` prints the file id. Look at both pictures `render` names before you attach: a page that does not
draw, or has a broken picture, is fixed and published again, never attached. The requirement's name is the one
`tico task show` lists for QA. Then end the turn: Jev checks it, then the stage asks a person to approve it.

## 3. When it comes back

- **Jev sent it back:** the reasons are in `tico task show`. Fix the page (or the change), publish again and attach the
  new version.
- **The person sent it back:** their notes are on the task. Fix what they asked, push, publish the page again and attach
  it. The last reviewer reads new commits before the person is asked again. Say so on the page, with the
  new head.
- **Jev is unsure, or you want the person's OK:** attach the new version; Tico asks the person. Never ask your own OK
  of this page, or a yes/no that shows it ("OK to merge?"): Tico refuses it, and an answer to it passes nothing.
- **New commits after the OK:** the page is for one head. A rebase that changes the same lines keeps the OK; other new
  commits go to the last reviewer, and the person is asked again only if the reviewer sends them back. Publish a new version
  for the new head and attach it.
- **Sent back from Merge:** the reason names what failed in the merge queue. Fix it on the same branch, push, and attach
  a new page for the new head.
