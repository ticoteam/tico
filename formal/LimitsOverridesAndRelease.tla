---- MODULE LimitsOverridesAndRelease ----
\* Formal safety model of Centralized Limits Wave 2 (backend/limits.py & backend/turn_budgets.py):
\*   1. Monotonic tombstone revision in `limit_overrides` (set_override, clear_override) prevents
\*      stale editors from overwriting or clearing a recreated override (ABA revision reuse).
\*   2. Incident-bound `turn_budgets.release(..., hold_id=...)` used by `POST /api/v2/limits/release`
\*      never clears a newer runaway hold after incident 1 is replaced by incident 2.
\*   3. `limits.defer_job` prunes the deferred job from other open `limited` holds so raising an
\*      earlier action (`bot.run`) never unholds a job later deferred under another action (`task.auto_run`).
\*   4. `limits.readmit_raised` stamps `raised_by` on overflow holds so subsequent `readmit_due`
\*      ticks close the hold as `released_how='raised'` by the human actor (while keeping the hold
\*      open as long as any linked job remains held, and clearing `raised_by` if a job re-defers
\*      onto the same hold).
\*
\* What this model leaves out:
\*   - Batch size abstraction: `READMIT_AT_MOST = 200` is reduced to batch 1 across 2 jobs.
\*   - Callers without optimistic locking: `turn_budgets.py` internal `set_override`/`clear_override`
\*     calls rely on `bot_config.revision` rather than `limit_overrides.expected_revision`.
\*   - Legacy bot-stop release route: `POST /api/v2/bots/{bot}/release` (`bot_stops.release`) calls
\*     `turn_budgets.release(c, actor, bot)` without `hold_id`; only `/api/v2/limits/release` binds `hold_id`.
\*   - Cross-subprotocol coupling between `PATCH /api/v2/limits` and `readmit_raised` is modeled as
\*     independent sub-machines to keep state-space exhaustive at small bounds.

EXTENDS Naturals

CONSTANTS
    MaxRev,
    ApplyFixes

VARIABLES
    \* (1) limit_overrides ABA revision safety (backend/limits.py: set_override, clear_override)
    ovVal,              \* 0 = default/cleared, 1 = value A, 2 = recreated value B, 3 = fresh save C
    ovRev,              \* 0..MaxRev
    staleReadRev,       \* 0 = none, 1 = editor snapshot at rev 1
    recreated,          \* TRUE once cleared and recreated with value B

    \* (2) Incident-bound runaway release (backend/turn_budgets.py: release via /api/v2/limits/release)
    runawayHold,        \* 0 = none, 1 = incident 1, 2 = incident 2
    viewerHoldId,       \* 0 = none, 1 = viewer captured hold_id = 1
    incident2Opened,    \* TRUE once incident 2 has opened
    incident2Authorized,\* TRUE only if a release was authorized for incident 2

    \* (3) Cross-hold defer_job pruning (backend/limits.py: defer_job, readmit_due, readmit_raised)
    j1State,            \* "init" | "held_bot" | "unheld" | "held_task" | "done"
    botHoldHasJ1,       \* TRUE iff j1 is listed in open bot.run limited hold details.jobs (j2 keeps hold open)
    taskHoldActive,     \* TRUE once j1 is held by task.auto_run (not released by raising bot.run)

    \* (4) Bounded readmit_raised overflow attribution (backend/limits.py: readmit_raised, defer_job, readmit_due)
    overflowHoldOpen,   \* TRUE while the overflow limited hold has released_at IS NULL
    overflowJobsLeft,   \* 0..2 (batch size abstracted from READMIT_AT_MOST=200 to 1)
    overflowRaisedBy,   \* "none" | "human" (mirrors details.raised_by)
    overflowWasRaised,  \* TRUE once readmit_raised started draining the overflow hold
    overflowRedeferred, \* TRUE if a released job re-deferred onto the same open hold (clearing raised_by)
    overflowClosedHow,  \* "none" | "raised" | "expired"
    overflowClosedBy    \* "none" | "human" | "keeper"

vars == <<
    ovVal, ovRev, staleReadRev, recreated,
    runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
    j1State, botHoldHasJ1, taskHoldActive,
    overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
    overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy
>>

Init ==
    /\ ovVal = 0
    /\ ovRev = 0
    /\ staleReadRev = 0
    /\ recreated = FALSE
    /\ runawayHold = 0
    /\ viewerHoldId = 0
    /\ incident2Opened = FALSE
    /\ incident2Authorized = FALSE
    /\ j1State = "init"
    /\ botHoldHasJ1 = FALSE
    /\ taskHoldActive = FALSE
    /\ overflowHoldOpen = FALSE
    /\ overflowJobsLeft = 0
    /\ overflowRaisedBy = "none"
    /\ overflowWasRaised = FALSE
    /\ overflowRedeferred = FALSE
    /\ overflowClosedHow = "none"
    /\ overflowClosedBy = "none"

\* ---- (1) limit_overrides set / snapshot / clear / recreate / stale & fresh edits ----

OverrideCreate ==
    /\ ovVal = 0
    /\ ovRev = 0
    /\ ovVal' = 1
    /\ ovRev' = 1
    /\ UNCHANGED <<staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

EditorSnapshot ==
    /\ ovVal = 1
    /\ ovRev = 1
    /\ staleReadRev = 0
    /\ staleReadRev' = 1
    /\ UNCHANGED <<ovVal, ovRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* clear_override: ApplyFixes writes tombstone (ceiling=NULL, revision=revision+1);
\* simulated regression deletes the row (resetting revision to 0).
OverrideClear ==
    /\ ovVal = 1
    /\ staleReadRev = 1
    /\ ~recreated
    /\ ovRev < MaxRev
    /\ ovVal' = 0
    /\ ovRev' = IF ApplyFixes THEN ovRev + 1 ELSE 0
    /\ UNCHANGED <<staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

OverrideRecreate ==
    /\ ovVal = 0
    /\ staleReadRev = 1
    /\ ~recreated
    /\ ovRev < MaxRev
    /\ ovVal' = 2
    /\ ovRev' = ovRev + 1
    /\ recreated' = TRUE
    /\ UNCHANGED <<staleReadRev,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

StaleEditorSave ==
    /\ staleReadRev = 1
    /\ recreated
    /\ ovRev = staleReadRev
    /\ ovRev < MaxRev
    /\ ovVal' = 1
    /\ ovRev' = ovRev + 1
    /\ UNCHANGED <<staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

StaleEditorClear ==
    /\ staleReadRev = 1
    /\ recreated
    /\ ovRev = staleReadRev
    /\ ovRev < MaxRev
    /\ ovVal' = 0
    /\ ovRev' = IF ApplyFixes THEN ovRev + 1 ELSE 0
    /\ UNCHANGED <<staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

FreshEditorSave ==
    /\ recreated
    /\ ovVal = 2
    /\ ovRev < MaxRev
    /\ ovVal' = 3
    /\ ovRev' = ovRev + 1
    /\ UNCHANGED <<staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* ---- (2) Runaway incident release bound to hold_id ----

RunawayTrip1 ==
    /\ runawayHold = 0
    /\ viewerHoldId = 0
    /\ ~incident2Opened
    /\ runawayHold' = 1
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

ViewerReadRunaway ==
    /\ runawayHold = 1
    /\ viewerHoldId = 0
    /\ viewerHoldId' = 1
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

Incident1Cleared ==
    /\ runawayHold = 1
    /\ viewerHoldId = 1
    /\ ~incident2Opened
    /\ runawayHold' = 0
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

RunawayTrip2 ==
    /\ runawayHold = 0
    /\ viewerHoldId = 1
    /\ ~incident2Opened
    /\ runawayHold' = 2
    /\ incident2Opened' = TRUE
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   viewerHoldId, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* turn_budgets.release via /api/v2/limits/release: ApplyFixes checks hold_id matches open runaway hold.
ViewerClickRelease ==
    /\ viewerHoldId = 1
    /\ runawayHold /= 0
    /\ IF ApplyFixes THEN
           IF runawayHold = viewerHoldId THEN
               runawayHold' = 0
           ELSE
               UNCHANGED runawayHold
       ELSE
           runawayHold' = 0
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* ---- (3) Cross-hold defer_job pruning via readmit_due -> claim -> defer_job ----

DeferJ1BotRun ==
    /\ j1State = "init"
    /\ j1State' = "held_bot"
    /\ botHoldHasJ1' = TRUE
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* readmit_due frees j1 back to the claim picker while another job j2 keeps bot.run's hold open.
ReadmitDueJ1 ==
    /\ j1State = "held_bot"
    /\ j1State' = "unheld"
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* Claim re-defers j1 under task.auto_run: ApplyFixes prunes j1 from other open limited holds.
DeferJ1TaskAuto ==
    /\ j1State = "unheld"
    /\ botHoldHasJ1
    /\ j1State' = "held_task"
    /\ taskHoldActive' = TRUE
    /\ botHoldHasJ1' = IF ApplyFixes THEN FALSE ELSE botHoldHasJ1
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

RaiseBotRun ==
    /\ botHoldHasJ1
    /\ j1State \in {"held_bot", "held_task"}
    /\ botHoldHasJ1' = FALSE
    /\ j1State' = "done"
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   taskHoldActive,
                   overflowHoldOpen, overflowJobsLeft, overflowRaisedBy,
                   overflowWasRaised, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* ---- (4) Bounded readmit_raised overflow attribution & re-deferral ----

OpenOverflowHold ==
    /\ ~overflowHoldOpen
    /\ overflowClosedHow = "none"
    /\ overflowHoldOpen' = TRUE
    /\ overflowJobsLeft' = 2
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowRaisedBy, overflowWasRaised, overflowRedeferred,
                   overflowClosedHow, overflowClosedBy>>

\* readmit_raised releases batch=1, leaving 1 overflow job; ApplyFixes stamps raised_by="human".
ReadmitRaisedBatch ==
    /\ overflowHoldOpen
    /\ overflowJobsLeft = 2
    /\ ~overflowWasRaised
    /\ overflowJobsLeft' = 1
    /\ overflowWasRaised' = TRUE
    /\ overflowRaisedBy' = IF ApplyFixes THEN "human" ELSE "none"
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowRedeferred, overflowClosedHow, overflowClosedBy>>

\* A readmitted job hits the ceiling again and re-defers onto the same open hold (limits.py:445 clears raised_by).
ReadmitRedefer ==
    /\ overflowHoldOpen
    /\ overflowWasRaised
    /\ ~overflowRedeferred
    /\ overflowJobsLeft = 1
    /\ overflowJobsLeft' = 2
    /\ overflowRaisedBy' = "none"
    /\ overflowRedeferred' = TRUE
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowHoldOpen, overflowWasRaised, overflowClosedHow, overflowClosedBy>>

\* readmit_due drains one overflow job per tick and closes the hold only when 0 linked jobs remain held.
ReadmitDueDrainOne ==
    /\ overflowHoldOpen
    /\ overflowWasRaised
    /\ overflowJobsLeft > 0
    /\ overflowJobsLeft' = overflowJobsLeft - 1
    /\ IF overflowJobsLeft = 1 THEN
           /\ overflowHoldOpen' = FALSE
           /\ overflowClosedHow' = IF overflowRaisedBy = "human" THEN "raised" ELSE "expired"
           /\ overflowClosedBy' = IF overflowRaisedBy = "human" THEN "human" ELSE "keeper"
       ELSE
           /\ UNCHANGED <<overflowHoldOpen, overflowClosedHow, overflowClosedBy>>
    /\ UNCHANGED <<ovVal, ovRev, staleReadRev, recreated,
                   runawayHold, viewerHoldId, incident2Opened, incident2Authorized,
                   j1State, botHoldHasJ1, taskHoldActive,
                   overflowRaisedBy, overflowWasRaised, overflowRedeferred>>

Next ==
    \/ OverrideCreate
    \/ EditorSnapshot
    \/ OverrideClear
    \/ OverrideRecreate
    \/ StaleEditorSave
    \/ StaleEditorClear
    \/ FreshEditorSave
    \/ RunawayTrip1
    \/ ViewerReadRunaway
    \/ Incident1Cleared
    \/ RunawayTrip2
    \/ ViewerClickRelease
    \/ DeferJ1BotRun
    \/ ReadmitDueJ1
    \/ DeferJ1TaskAuto
    \/ RaiseBotRun
    \/ OpenOverflowHold
    \/ ReadmitRaisedBatch
    \/ ReadmitRedefer
    \/ ReadmitDueDrainOne

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ ovVal \in {0, 1, 2, 3}
    /\ ovRev \in 0..MaxRev
    /\ staleReadRev \in {0, 1}
    /\ recreated \in BOOLEAN
    /\ runawayHold \in {0, 1, 2}
    /\ viewerHoldId \in {0, 1}
    /\ incident2Opened \in BOOLEAN
    /\ incident2Authorized \in BOOLEAN
    /\ j1State \in {"init", "held_bot", "unheld", "held_task", "done"}
    /\ botHoldHasJ1 \in BOOLEAN
    /\ taskHoldActive \in BOOLEAN
    /\ overflowHoldOpen \in BOOLEAN
    /\ overflowJobsLeft \in 0..2
    /\ overflowRaisedBy \in {"none", "human"}
    /\ overflowWasRaised \in BOOLEAN
    /\ overflowRedeferred \in BOOLEAN
    /\ overflowClosedHow \in {"none", "raised", "expired"}
    /\ overflowClosedBy \in {"none", "human", "keeper"}

\* Once recreated with value B (or freshly updated to C), a stale rev=1 editor never overwrites or clears it.
NoAbaOverwrite ==
    recreated => ovVal \in {2, 3}

\* Once incident 2 opens without an authorized release for incident 2, a stale hold_id=1 click never clears it.
NoStaleRunawayRelease ==
    (incident2Opened /\ ~incident2Authorized) => (runawayHold = 2)

\* Once j1 is held by task.auto_run, raising bot.run never unholds it.
NoCrossHoldUnhold ==
    taskHoldActive => (j1State = "held_task")

\* A limited hold never closes while any of its linked jobs remain held.
HoldStaysOpenWhileJobsHeld ==
    (overflowJobsLeft > 0) => overflowHoldOpen

\* An overflow hold drained without re-deferral closes as `raised` by the human actor; if a job re-defers onto
\* the same hold (clearing `raised_by`), it closes as `expired` by `keeper`.
OverflowPreservesRaisedAttribution ==
    (~overflowHoldOpen /\ overflowClosedHow /= "none" /\ overflowWasRaised)
        => IF overflowRedeferred
           THEN (overflowClosedHow = "expired" /\ overflowClosedBy = "keeper")
           ELSE (overflowClosedHow = "raised" /\ overflowClosedBy = "human")

====
