---- MODULE MonitorLifecycle ----
\* Formal model of the Tico Monitors & Task Engine lifecycle (Waves 0–3).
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
\*
\* Left out of the model: multi-task contention, wall-clock timestamps (modeled abstractly via
\* RateWindowAdvances / SnoozeExpires / QuietFloor), and Decide prompt payloads.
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
  staleActionDone \* TRUE if a monitor mutated a task with a stale snapshot (`ApplyFixes = FALSE` bug)

vars == <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
          checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending, decideUp,
          monSnapshotVer, staleActionDone>>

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

CanBump == version < MaxVersion
NextVer(v) == v + 1

BotFinishOpen ==
  /\ runState = "running" /\ CanBump
  /\ runState' = "idle" /\ personRun' = FALSE /\ checkedNoAct' = FALSE /\ version' = NextVer(version)
  /\ UNCHANGED <<taskState, autoRunsInWin, limitHold, deferredJob, quietFlagged,
                 silentDropped, chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone>>

\* Snoozing drops any moot deferred job (released_how='moot') because snooze end creates a fresh wake
BotFinishSnooze ==
  /\ runState = "running" /\ taskState = "open" /\ CanBump
  /\ taskState' = "snoozed" /\ runState' = "idle" /\ personRun' = FALSE
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE
  /\ quietFlagged' = FALSE /\ version' = NextVer(version)
  /\ UNCHANGED <<autoRunsInWin, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

BotFinishDone ==
  /\ runState = "running" /\ taskState = "open" /\ CanBump
  /\ taskState' = "done" /\ runState' = "idle" /\ personRun' = FALSE
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
  /\ version' = NextVer(version)
  /\ UNCHANGED <<autoRunsInWin, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

EndTaskDuringRun ==
  /\ runState = "running" /\ taskState = "open" /\ CanBump
  /\ taskState' \in {"done", "closed"}
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
  /\ version' = NextVer(version)
  /\ UNCHANGED <<runState, personRun, autoRunsInWin, silentDropped,
                 chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone>>

BotCrash ==
  /\ runState = "running"
  /\ runState' = "crashed" /\ personRun' = FALSE
  /\ UNCHANGED <<taskState, version, autoRunsInWin, limitHold, deferredJob, checkedNoAct,
                 quietFlagged, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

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
                 chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone>>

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
                 monSnapshotVer, staleActionDone>>

WatcherComment ==
  /\ runState = "idle" /\ CanBump
  /\ IF ~ApplyFixes /\ taskState = "done" THEN
       /\ silentDropped' = TRUE /\ version' = NextVer(version)
       /\ UNCHANGED <<taskState, runState, personRun, autoRunsInWin, limitHold, deferredJob,
                      checkedNoAct, quietFlagged, chatHold, wakePending, decideUp,
                      monSnapshotVer, staleActionDone>>
     ELSE IF autoRunsInWin < MaxAutoRuns THEN
       /\ taskState' = "open" /\ runState' = "running" /\ personRun' = FALSE
       /\ autoRunsInWin' = autoRunsInWin + 1
       /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
       /\ version' = NextVer(version)
       /\ UNCHANGED <<silentDropped, chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone>>
     ELSE
       /\ taskState' = "open" /\ limitHold' = TRUE /\ deferredJob' = ApplyFixes
       /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE /\ version' = NextVer(version)
       /\ UNCHANGED <<runState, personRun, autoRunsInWin, silentDropped,
                      chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone>>

PersonMessage ==
  /\ runState = "idle" /\ taskState \in {"open", "snoozed", "done"} /\ CanBump
  /\ taskState' = IF taskState = "snoozed" THEN "open" ELSE taskState
  /\ runState' = "running" /\ personRun' = TRUE
  /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
  /\ version' = NextVer(version)
  /\ UNCHANGED <<autoRunsInWin, silentDropped, chatHold, wakePending,
                 decideUp, monSnapshotVer, staleActionDone>>

RateWindowAdvances ==
  /\ autoRunsInWin > 0
  /\ autoRunsInWin' = autoRunsInWin - 1
  /\ limitHold' = IF deferredJob /\ (autoRunsInWin - 1 < MaxAutoRuns) THEN FALSE ELSE limitHold
  /\ UNCHANGED <<taskState, runState, personRun, version, deferredJob, checkedNoAct, quietFlagged,
                 silentDropped, chatHold, wakePending, decideUp, monSnapshotVer, staleActionDone>>

PacedReadmit ==
  /\ deferredJob = TRUE /\ runState = "idle" /\ taskState = "open"
  /\ autoRunsInWin < MaxAutoRuns
  /\ runState' = "running" /\ personRun' = FALSE /\ autoRunsInWin' = autoRunsInWin + 1
  /\ deferredJob' = FALSE /\ limitHold' = FALSE /\ checkedNoAct' = FALSE
  /\ UNCHANGED <<taskState, version, quietFlagged, silentDropped, chatHold, wakePending,
                 decideUp, monSnapshotVer, staleActionDone>>

\* Quiet floor: ignores `checkedNoAct` (leave_alone) when ApplyFixes=TRUE!
\* When ApplyFixes=FALSE, honoring `leave_alone` breaks StuckFree!
QuietFloor ==
  /\ taskState = "open" /\ runState = "idle" /\ deferredJob = FALSE /\ quietFlagged = FALSE
  /\ (ApplyFixes \/ ~checkedNoAct)
  /\ quietFlagged' = TRUE
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, silentDropped, chatHold, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

MonitorStartSweep ==
  /\ monSnapshotVer = -1 /\ taskState \in {"open", "snoozed"}
  /\ monSnapshotVer' = version
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending,
                 decideUp, staleActionDone>>

\* Monitor decides `leave_alone(recheck)`: sets checkedNoAct, changes no task state
MonitorLeaveAlone ==
  /\ monSnapshotVer # -1 /\ decideUp = TRUE
  /\ monSnapshotVer' = -1
  /\ checkedNoAct' = TRUE
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 quietFlagged, silentDropped, chatHold, wakePending, decideUp, staleActionDone>>

MonitorApplyWake ==
  /\ monSnapshotVer # -1 /\ decideUp = TRUE
  /\ monSnapshotVer' = -1
  /\ IF monSnapshotVer # version THEN
       IF ~ApplyFixes THEN
         /\ staleActionDone' = TRUE
         /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold,
                        deferredJob, checkedNoAct, quietFlagged, silentDropped, chatHold,
                        wakePending, decideUp>>
       ELSE
         UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold,
                     deferredJob, checkedNoAct, quietFlagged, silentDropped, chatHold,
                     wakePending, decideUp, staleActionDone>>
     ELSE IF runState = "idle" /\ taskState \in {"open", "snoozed"} /\ CanBump THEN
       IF autoRunsInWin < MaxAutoRuns THEN
         /\ taskState' = "open" /\ runState' = "running" /\ personRun' = FALSE
         /\ autoRunsInWin' = autoRunsInWin + 1
         /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
         /\ version' = NextVer(version)
         /\ UNCHANGED <<silentDropped, chatHold, wakePending, decideUp, staleActionDone>>
       ELSE
         /\ taskState' = "open" /\ limitHold' = TRUE /\ deferredJob' = TRUE
         /\ UNCHANGED <<runState, personRun, version, autoRunsInWin, checkedNoAct,
                        quietFlagged, silentDropped, chatHold, wakePending, decideUp, staleActionDone>>
     ELSE
       UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold,
                   deferredJob, checkedNoAct, quietFlagged, silentDropped, chatHold,
                   wakePending, decideUp, staleActionDone>>

MonitorAbortsOnDecideDown ==
  /\ monSnapshotVer # -1 /\ decideUp = FALSE
  /\ monSnapshotVer' = -1
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending,
                 decideUp, staleActionDone>>

WakeMonitorEnqueue ==
  /\ wakePending \in {"none", "settled"}
  /\ wakePending' = "pending"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, decideUp,
                 monSnapshotVer, staleActionDone>>

WakeMonitorSettleNote ==
  /\ wakePending = "pending"
  /\ wakePending' = "settled"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, decideUp,
                 monSnapshotVer, staleActionDone>>

WakeMonitorSettleWake ==
  /\ wakePending = "pending" /\ taskState = "open" /\ runState = "idle"
  /\ wakePending' = "settled"
  /\ IF autoRunsInWin < MaxAutoRuns THEN
       /\ runState' = "running" /\ personRun' = FALSE /\ autoRunsInWin' = autoRunsInWin + 1
       /\ limitHold' = FALSE /\ deferredJob' = FALSE /\ checkedNoAct' = FALSE /\ quietFlagged' = FALSE
     ELSE
       /\ limitHold' = TRUE /\ deferredJob' = TRUE
       /\ UNCHANGED <<runState, personRun, autoRunsInWin, checkedNoAct, quietFlagged>>
  /\ UNCHANGED <<taskState, version, silentDropped, chatHold, decideUp, monSnapshotVer, staleActionDone>>

ChatMonitorEnqueue ==
  /\ chatHold \in {"none", "delivered", "canceled"}
  /\ chatHold' = "evaluating"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

ChatMonitorAllow ==
  /\ chatHold = "evaluating" /\ decideUp = TRUE
  /\ chatHold' = "delivered"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

ChatMonitorHoldOrDecideDown ==
  /\ chatHold = "evaluating"
  /\ chatHold' = "held_human"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

ChatMonitorSettle == ChatMonitorAllow \/ ChatMonitorHoldOrDecideDown

HumanResolvesChatHold ==
  /\ chatHold = "held_human"
  /\ chatHold' \in {"delivered", "canceled"}
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

ChatHoldExpiresUnsent ==
  /\ chatHold = "held_human"
  /\ chatHold' = "canceled"
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, wakePending, decideUp,
                 monSnapshotVer, staleActionDone>>

ToggleDecide ==
  /\ decideUp' = ~decideUp
  /\ UNCHANGED <<taskState, runState, personRun, version, autoRunsInWin, limitHold, deferredJob,
                 checkedNoAct, quietFlagged, silentDropped, chatHold, wakePending,
                 monSnapshotVer, staleActionDone>>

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

TypeOK ==
  /\ taskState \in {"open", "snoozed", "done", "closed"}
  /\ runState \in {"idle", "running", "crashed"}
  /\ autoRunsInWin <= MaxAutoRuns
  /\ chatHold \in {"none", "evaluating", "held_human", "delivered", "canceled"}
  /\ wakePending \in {"none", "pending", "settled"}

NoSilentDrop == silentDropped = FALSE
NoStaleMonitorAction == staleActionDone = FALSE
LimitHoldImpliesDeferred == limitHold => deferredJob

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
