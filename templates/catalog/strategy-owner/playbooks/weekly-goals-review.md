# Weekly goals review

A short message to the team owner, and to the Chief of Staff if the team has one (`tico team show` shows the
bots; use the one that owns the weekly brief). Under 200 words. It is the Monday note to the owner, who starts or
pauses this routine in Routines. Leave the routine as it is.

Inputs: `tico goal list --all`, `tico proposal list`, the week's pass reports and `tico strategy show`.

Run `playbooks/goals-make-sense.md` first, so the proposals it files are in the list. Facts first, then
interpretation, labelled:
1. **Red**: each red goal, its reason line, and how long it has been red.
2. **Stale or missing**: each KPI without a fresh reading, since when, and why (from the pass reports).
3. **Suggestions**: colours a human set that the arithmetic disagrees with.
4. **What owners said**: check-ins from the last 7 days, in their words, marked as their words.
5. **Needs a decision**: `tico proposal list` pending, one line each.
6. First, one line on the strategy: the live version, or that there is none yet
   (`tico strategy show`), and how many goals with no bet still have no Why line. Then each active bet with no
   KPI-backed goal, and each bet whose health is gray (`goals_by_bet`, `health_by_bet`), one line each, with the
   goal and KPI you would suggest; a bet in both is one line, and none is a line too. When there is a version
   and `proof_since` in `tico strategy show` is null (How we know they want it is empty) or more than 30 days ago,
   run `playbooks/keep-proof-current.md` first, then add one line: how old it is, and that a proposal is in Needs you,
   one was already waiting, or nothing new was found.
Say plainly when nothing needs attention. Send it with `tico message send <person> "<text>"`, and to the Chief of Staff
the same text. Nothing goes outside the team.

**Done when:** the note is sent to the owner (and to the Chief of Staff, if the team has one), under 200 words.
