---- MODULE MonitorLifecycle ----
\* Formal model of the Tico Monitors & Task Engine lifecycle (Waves 0–4).
\*
\* Action -> code mapping:
\*   BotFinishOpen / BotFinishSnooze / BotFinishDone / EndTaskDuringRun -> backend/task_engine.py
\*   BotCrash / MechanicalCrashRetry -> backend/execution_lapses.py
\*   SnoozeExpires -> backend/stage_rule_timers.py (snoozes_ended)
\*   WatcherComment -> backend/task_engine.py (watcher reopen on Done / wake)
\*   PersonMessage -> backend/turn_budgets.py (typed_by_person bypasses task.auto_run)
\*   RateWindowAdvances / PacedReadmit -> backend/limits.py + backend/execution.py
\*   QuietFloor -> backend/monitor_core.py (72h Quiet floor; ignores leave_alone)
\*   MonitorStartSweep / MonitorLeaveAlone / MonitorApplyWake / MonitorAbortsOnDecideDown ->
\*       backend/monitor_core.py + backend/monitor_actions.py (snapshot-version staleness guard)
\*   WakeMonitorEnqueue / WakeMonitorSettleNote / WakeMonitorSettleWake -> backend/rules.py
\*   ChatMonitorEnqueue / ChatMonitorAllow / ChatMonitorHoldOrDecideDown /
\*       HumanResolvesChatHold / ChatHoldExpiresUnsent -> backend/org_rule_check.py
\*   EnterGatedStage / SkipVetoed / EnterSideStage / LeaveSideStage / CheckPass / AdvanceFromGate /
\*       PersonApproveOK -> backend/stage_skips.py (assess, resolve_next) + backend/stage_rules.py
\*       (skip_problem) + backend/task_verdicts.py (run, nudge) + backend/rules.py (_move) +
\*       backend/task_engine.py (advance, move, _may_push_past)
\*
\* Left out of the model: multi-task contention, wall-clock timestamps (modeled abstractly via
\* RateWindowAdvances / SnoozeExpires / QuietFloor), Decide prompt payloads, human overrides that are
\* legitimately outside MoveForwardNeverPassesPersonOK (a person's push-past with a reason, a person's
\* manual move past a gate, Agent Ops acting on a person's request — treated as PersonApproveOK), and
\* moving back from "past" into an earlier stage / new visit.
EXTENDS Integers

CONSTANTS MaxAutoRuns, MaxVersion, ApplyFixes

VARIABLES
  taskState,      \* "open" | "snoozed" | "done" | "closed"
  runState,       \* "idle" | "running" | "crashed"
  personRun,      \* TRUE when active run was started by typed_by_person (may run on Done)
  version,        \* task activity version (0..MaxVersion)
  autoRunsInWin,  \* rolling-window auto runs (0..MaxAutoRuns)
  limitHold,      \* FALSE | TRUE (visible `limited` hold with until_at)
  deferredJob,    \* FALSE | TRUE (`jobs.held = 1, hold_until = readmit_at`)
  checkedNoAct,   \* TRUE after Monitor returned leave_alone (must NOT suppress QuietFloor!)
  quietFlagged,   \* FALSE | TRUE (72h Quiet floor raised Needs-you to readable person)
  silentDropped,  \* TRUE if a watcher event on Done was silently canceled (`ApplyFixes = FALSE` bug)
  chatHold,       \* "none" | "evaluating" | "held_human" | "delivered" | "canceled"
  wakePending,    \* "none" | "pending" | "settled"
  decideUp,       \* TRUE | FALSE (Decide available vs down/over-cap)
  monSnapshotVer, \* -1 when idle, else version captured before async Decide sweep
  staleActionDone,\* TRUE if a monitor mutated a task with a stale snapshot (`ApplyFixes = FALSE` bug)
  stage,          \* "before_gate" | "side_before" | "gated" | "side_gated" | "past"
  personOk,       \* "none" | "person" (real human OK on the gated stage)
  checkVerdict    \* "none" | "pass" (task_verdicts `check` requirement pass on the gated stage)

vars == <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
          checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
          monSnapshotVer, staleActionDone, stage, personOk, checkVerdict>>

stageVars == <<stage, personOk, checkVerdict>>

Init ==
  /\ taskState = "open"
  /\ runState = "idle"
  /\ personRun = FALSE
  /\ version = 0
  /\ autoRunsInWin = 0
  /\ limitHold = FALSE
  /\ deferredJob = FALSE
  /\ checkedNoAct = FALSE
  /\ quietFlagged = FALSE
  /\ silentDropped = FALSE
  /\ chatHold = "none"
  /\ wakePending = "none"
  /\ decideUp = TRUE
  /\ monSnapshotVer = -1
  /\ staleActionDone = FALSE
  /\ stage = "before_gate"
  /\ personOk = "none"
  /\ checkVerdict = "none"

CanBump == version < MaxVersion
NextVer(v) == v + 1

BotFinishOpen ==
  /\ runState = "running" /\ CanBump
  /\ runState' = "idle" /\ personRun' = FALSE /\ checkedNoAct' = FALSE /\ version' = NextVer(version)
  /\ UNCHANGED <<taskState, autoRunsInWin, limitHold, deferredJob, quietFlagged,
                 silentDropped, chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone, stageVars>>

\* Snoozing drops any moot deferred job (released_how='moot') because snooze end creates a fresh wake
BotFinishSnooze ==
  /\ runState = "running" /\ taskState = "open" /\ CanBump
  /\ taskState' = "snoozed" /\ runState' = "idle" /\ personRun' = FALSE
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE
  /\ quietFlagged' = FALSE /\ version' = NextVer(version)
  /\ UNCHANGED <<autoRunsInWin, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

BotFinishDone ==
  /\ runState = "running" /\ taskState = "open" /\ CanBump
  /\ taskState' = "done" /\ runState' = "idle" /\ personRun' = FALSE
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
  /\ version' = NextVer(version)
  /\ UNCHANGED <<autoRunsInWin, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

EndTaskDuringRun ==
  /\ runState = "running" /\ taskState = "open" /\ CanBump
  /\ taskState' \in {"done", "closed"}
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
  /\ version' = NextVer(version)
  /\ UNCHANGED <<runState, personRun, autoRunsInWin, silentDropped,
                 chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone, stageVars>>

BotCrash ==
  /\ runState = "running"
  /\ runState' = "crashed" /\ personRun' = FALSE
  /\ UNCHANGED <<taskState, version, autoRunsInWin, limitHold, deferredJob, checkedNoAct,
                 quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

MechanicalCrashRetry ==
  /\ runState = "crashed"
  /\ IF taskState # "open" THEN
       /\ runState' = "idle" /\ UNCHANGED <<autoRunsInWin, limitHold, deferredJob>>
     ELSE IF autoRunsInWin < MaxAutoRuns THEN
       /\ runState' = "running" /\ autoRunsInWin' = autoRunsInWin + 1
       /\ limitHold' = FALSE /\ deferredJob' = FALSE
     ELSE
       /\ runState' = "idle" /\ limitHold' = TRUE /\ deferredJob' = TRUE
       /\ UNCHANGED autoRunsInWin
  /\ UNCHANGED <<taskState, personRun, version, checkedNoAct, quietFlagged, silentDropped,
                 chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone, stageVars>>

SnoozeExpires ==
  /\ taskState = "snoozed" /\ runState = "idle" /\ CanBump
  /\ taskState' = "open" /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE /\ version' = NextVer(version)
  /\ IF autoRunsInWin < MaxAutoRuns THEN
       /\ runState' = "running" /\ autoRunsInWin' = autoRunsInWin + 1
       /\ limitHold' = FALSE /\ deferredJob' = FALSE
     ELSE
       /\ limitHold' = TRUE /\ deferredJob' = TRUE
       /\ UNCHANGED <<runState, autoRunsInWin>>
  /\ UNCHANGED <<personRun, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

WatcherComment ==
  /\ runState = "idle" /\ CanBump
  /\ IF ~ApplyFixes /\ taskState = "done" THEN
       /\ silentDropped' = TRUE /\ version' = NextVer(version)
       /\ UNCHANGED <<taskState, runState, personRun, autoRunsInWin, limitHold, deferredJob,
                      checkedNoAct, quietFlagged, chatHold, wakePending, decideUp,
                      monSnapshotVer, staleActionDone, stageVars>>
     ELSE IF autoRunsInWin < MaxAutoRuns THEN
       /\ taskState' = "open" /\ runState' = "running" /\ personRun' = FALSE
       /\ autoRunsInWin' = autoRunsInWin + 1
       /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
       /\ version' = NextVer(version)
       /\ UNCHANGED <<silentDropped, chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone, stageVars>>
     ELSE
       /\ taskState' = "open" /\ limitHold' = TRUE /\ deferredJob' = ApplyFixes
       /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE /\ version' = NextVer(version)
       /\ UNCHANGED <<runState, personRun, autoRunsInWin, silentDropped,
                      chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone, stageVars>>

PersonMessage ==
  /\ runState = "idle" /\ taskState \in {"open", "snoozed", "done"} /\ CanBump
  /\ taskState' = IF taskState = "snoozed" THEN "open" ELSE taskState
  /\ runState' = "running" /\ personRun' = TRUE
  /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
  /\ version' = NextVer(version)
  /\ UNCHANGED <<autoRunsInWin, silentDropped, chatHold, wakePending,
                 decideUp, monSnapshotVer, staleActionDone, stageVars>>

RateWindowAdvances ==
  /\ autoRunsInWin > 0
  /\ autoRunsInWin' = autoRunsInWin - 1
  /\ limitHold' = IF deferredJob /\ (autoRunsInWin - 1 < MaxAutoRuns) THEN FALSE ELSE limitHold
  /\ UNCHANGED <<taskState, runState, personRun, version, deferredJob, checkedNoAct, quietFlagged,
                 silentDropped, chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone, stageVars>>

PacedReadmit ==
  /\ deferredJob = TRUE /\ runState = "idle" /\ taskState = "open"
  /\ autoRunsInWin < MaxAutoRuns
  /\ runState' = "running" /\ personRun' = FALSE /\ autoRunsInWin' = autoRunsInWin + 1
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE
  /\ UNCHANGED <<taskState, version, quietFlagged, silentDropped, chatHold, wakePending,
                 decideUp, monSnapshotVer, staleActionDone, stageVars>>

\* Quiet floor: ignores `checkedNoAct` (leave_alone) when ApplyFixes=TRUE!
\* When ApplyFixes=FALSE, honoring `leave_alone` breaks StuckFree!
QuietFloor ==
  /\ taskState = "open" /\ runState = "idle" /\ deferredJob = FALSE /\ quietFlagged = FALSE
  /\ (ApplyFixes \/ ~checkedNoAct)
  /\ quietFlagged' = TRUE
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

MonitorStartSweep ==
  /\ monSnapshotVer = -1 /\ taskState \in {"open", "snoozed"}
  /\ monSnapshotVer' = version
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending,
                 decideUp, staleActionDone, stageVars>>

\* Monitor decides `leave_alone(recheck)`: sets checkedNoAct, changes no task state
MonitorLeaveAlone ==
  /\ monSnapshotVer # -1 /\ decideUp = TRUE
  /\ monSnapshotVer' = -1
  /\ checkedNoAct' = TRUE
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 quietFlagged, silentDropped, chatHold, wakePending, decideUp, staleActionDone, stageVars>>

MonitorApplyWake ==
  /\ monSnapshotVer # -1 /\ decideUp = TRUE
  /\ monSnapshotVer' = -1
  /\ IF monSnapshotVer # version THEN
       IF ~ApplyFixes THEN
         /\ staleActionDone' = TRUE
         /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold,
                        deferredJob, checkedNoAct, quietFlagged, silentDropped, chatHold,
                        wakePending, decideUp, stageVars>>
       ELSE
         UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold,
                     deferredJob, checkedNoAct, quietFlagged, silentDropped, chatHold,
                     wakePending, decideUp, staleActionDone, stageVars>>
     ELSE IF runState = "idle" /\ taskState \in {"open", "snoozed"} /\ CanBump THEN
       IF autoRunsInWin < MaxAutoRuns THEN
         /\ taskState' = "open" /\ runState' = "running" /\ personRun' = FALSE
         /\ autoRunsInWin' = autoRunsInWin + 1
         /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
         /\ version' = NextVer(version)
         /\ UNCHANGED <<silentDropped, chatHold, wakePending, decideUp, staleActionDone, stageVars>>
       ELSE
         /\ taskState' = "open" /\ limitHold' = TRUE /\ deferredJob' = TRUE
         /\ UNCHANGED <<runState, personRun, version, autoRunsInWin, checkedNoAct,
                        quietFlagged, silentDropped, chatHold, wakePending, decideUp, staleActionDone, stageVars>>
     ELSE
       UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold,
                   deferredJob, checkedNoAct, quietFlagged, silentDropped, chatHold,
                   wakePending, decideUp, staleActionDone, stageVars>>

MonitorAbortsOnDecideDown ==
  /\ monSnapshotVer # -1 /\ decideUp = FALSE
  /\ monSnapshotVer' = -1
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending,
                 decideUp, staleActionDone, stageVars>>

WakeMonitorEnqueue ==
  /\ wakePending \in {"none", "settled"}
  /\ wakePending' = "pending"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

WakeMonitorSettleNote ==
  /\ wakePending = "pending"
  /\ wakePending' = "settled"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

WakeMonitorSettleWake ==
  /\ wakePending = "pending" /\ taskState = "open" /\ runState = "idle"
  /\ wakePending' = "settled"
  /\ IF autoRunsInWin < MaxAutoRuns THEN
       /\ runState' = "running" /\ personRun' = FALSE /\ autoRunsInWin' = autoRunsInWin + 1
       /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
     ELSE
       /\ limitHold' = TRUE /\ deferredJob' = TRUE
       /\ UNCHANGED <<runState, personRun, autoRunsInWin, checkedNoAct, quietFlagged>>
  /\ UNCHANGED <<taskState, version, silentDropped, chatHold, decideUp, monSnapshotVer, staleActionDone, stageVars>>

ChatMonitorEnqueue ==
  /\ chatHold \in {"none", "delivered", "canceled"}
  /\ chatHold' = "evaluating"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

ChatMonitorAllow ==
  /\ chatHold = "evaluating" /\ decideUp = TRUE
  /\ chatHold' = "delivered"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

ChatMonitorHoldOrDecideDown ==
  /\ chatHold = "evaluating"
  /\ chatHold' = "held_human"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

ChatMonitorSettle == ChatMonitorAllow \/ ChatMonitorHoldOrDecideDown

HumanResolvesChatHold ==
  /\ chatHold = "held_human"
  /\ chatHold' \in {"delivered", "canceled"}
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

ChatHoldExpiresUnsent ==
  /\ chatHold = "held_human"
  /\ chatHold' = "canceled"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stageVars>>

ToggleDecide ==
  /\ decideUp' = ~decideUp
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending,
                 monSnapshotVer, staleActionDone, stageVars>>

\* Task leaves the pre-gate stage and enters the stage that requires a Person OK (new visit clears checkVerdict).
\* Also represents a vetoed `then_do='skip'` (`stage_skips.assess` returns VETOED before asking Decide, so
\* `resolve_next` stops at the Person OK stage).
EnterGatedStage ==
  /\ taskState = "open" /\ stage = "before_gate"
  /\ stage' = "gated" /\ checkVerdict' = "none"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, personOk>>

\* Bot or rule moves an open task into a side stage (e.g. Rejected / Release hold) while its Person OK is unmet.
EnterSideStage ==
  /\ taskState = "open"
  /\ stage \in {"before_gate", "gated"}
  /\ personOk = "none"
  /\ stage' = IF stage = "before_gate" THEN "side_before" ELSE "side_gated"
  /\ checkVerdict' = "none"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, personOk>>

\* Bot or rule (`rules.py:_move` -> `task_engine.py:move`) leaves a side stage.
\* Before the fix (`ApplyFixes = FALSE`, main before Step 7), `task_engine.py:move` skipped `_may_push_past`
\* for `side` moves, allowing a bot/rule to jump from a side stage past an unmet Person OK stage into "past".
\* With `ApplyFixes = TRUE`, `task_engine.py:move` refuses with `task_needs_person` so a non-human can only
\* return to the pre-gate or gated stage.
LeaveSideStage ==
  /\ taskState = "open" /\ stage \in {"side_before", "side_gated"}
  /\ IF ApplyFixes THEN
       stage' = IF stage = "side_before" THEN "before_gate" ELSE "gated"
     ELSE
       stage' \in {"before_gate", "gated", "past"}
  /\ checkVerdict' = "none"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, personOk>>

\* Decide returns `pass` on a stage `check` requirement (`task_verdicts.run`) once the Person OK is met.
CheckPass ==
  /\ taskState = "open" /\ decideUp = TRUE
  /\ stage = "gated" /\ personOk = "person" /\ checkVerdict = "none"
  /\ checkVerdict' = "pass"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stage, personOk>>

\* `task_engine.advance` (called directly or via `task_verdicts.nudge`) leaves the gated stage only when
\* every requirement — including the person's OK (`personOk = "person"`) — is met.
AdvanceFromGate ==
  /\ taskState = "open" /\ stage = "gated" /\ personOk = "person" /\ checkVerdict = "pass"
  /\ stage' = "past" /\ checkVerdict' = "none"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, personOk>>

\* A real person satisfies the stage's `people_only` OK requirement (`task_engine.answer`).
PersonApproveOK ==
  /\ taskState = "open" /\ stage = "gated" /\ personOk = "none"
  /\ personOk' = "person"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone, stage, checkVerdict>>

Next ==
  \/ BotFinishOpen \/ BotFinishSnooze \/ BotFinishDone \/ EndTaskDuringRun
  \/ BotCrash \/ MechanicalCrashRetry
  \/ SnoozeExpires \/ WatcherComment \/ PersonMessage
  \/ RateWindowAdvances \/ PacedReadmit \/ QuietFloor
  \/ MonitorStartSweep \/ MonitorLeaveAlone \/ MonitorApplyWake \/ MonitorAbortsOnDecideDown
  \/ WakeMonitorEnqueue \/ WakeMonitorSettleNote \/ WakeMonitorSettleWake
  \/ ChatMonitorEnqueue \/ ChatMonitorAllow \/ ChatMonitorHoldOrDecideDown
  \/ HumanResolvesChatHold \/ ChatHoldExpiresUnsent
  \/ ToggleDecide
  \/ EnterGatedStage \/ EnterSideStage \/ LeaveSideStage \/ CheckPass \/ AdvanceFromGate \/ PersonApproveOK

TypeOK ==
  /\ taskState \in {"open", "snoozed", "done", "closed"}
  /\ runState \in {"idle", "running", "crashed"}
  /\ autoRunsInWin <= MaxAutoRuns
  /\ chatHold \in {"none", "evaluating", "held_human", "delivered", "canceled"}
  /\ wakePending \in {"none", "pending", "settled"}
  /\ stage \in {"before_gate", "side_before", "gated", "side_gated", "past"}
  /\ personOk \in {"none", "person"}
  /\ checkVerdict \in {"none", "pass"}

NoSilentDrop == silentDropped = FALSE
NoStaleMonitorAction == staleActionDone = FALSE
LimitHoldImpliesDeferred == limitHold => deferredJob
MoveForwardNeverPassesPersonOK == stage = "past" => personOk = "person"

Fairness ==
  /\ WF_vars(MechanicalCrashRetry)
  /\ WF_vars(RateWindowAdvances)
  /\ WF_vars(PacedReadmit)
  /\ WF_vars(QuietFloor)
  /\ WF_vars(WakeMonitorSettleNote)
  /\ WF_vars(ChatMonitorSettle)
  /\ WF_vars(ChatHoldExpiresUnsent)

StuckFree ==
  []((taskState = "open" /\ runState = "idle") ~>
     (runState = "running" \/ taskState # "open" \/ quietFlagged \/ deferredJob))

HoldsResolve ==
  /\ [](chatHold = "held_human" ~> chatHold \in {"delivered", "canceled"})
  /\ [](limitHold ~> ~limitHold)
  /\ [](deferredJob ~> (~deferredJob \/ taskState \in {"done", "closed"}))
  /\ [](wakePending = "pending" ~> wakePending = "settled")

Spec == Init /\ [][Next]_vars /\ Fairness
====
