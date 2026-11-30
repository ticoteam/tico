------------------------- MODULE AcpHostLifecycle -------------------------
(***************************************************************************)
(* The generic ACP host's process lifecycle, runner-rs/src/hosts/          *)
(* acp_host.rs: configure() starts the agent process, end() stops it, and  *)
(* give_up_on(turn) retires a process whose cancelled turn never ended.    *)
(*                                                                         *)
(* Promises: at most one agent process is alive (AtMostOneLiveProcess);    *)
(* every live process is the one the host tracks (NoOrphanProcess); a      *)
(* stopped process leaves none of its group running                        *)
(* (NoLeakedProcessGroup); a stale cancel timer for a turn that already    *)
(* ended never drops the next turn (HealthyProcessNeverDropsTurnB).        *)
(*                                                                         *)
(*   CfgCheck(c)  configure() by caller c: is a process already there?     *)
(*   CfgSpawn(c)  configure() spawns and stores self.0.child               *)
(*   End          end(): main disconnects (stdin EOF) and drops the child; *)
(*                the fix terminates the group first, then reaps it        *)
(*   CancelA      turn A is cancelled: its give-up timer starts            *)
(*   FinishA      turn A ends (done_turns gets it)                         *)
(*   StartB       the next turn B starts on the same process               *)
(*   TimerA       give_up_on(A) fires: retiring.swap(true)                 *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-1: configure() is not serialized,  *)
(* end() disconnects before it signals, and give_up_on does not check      *)
(* done_turns first.                                                       *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS Callers, Procs, ApplyFixes

None == "none"

VARIABLES cfg, lock, child, live, used, leakedGroup, turnA, timerA, turnB

vars == <<cfg, lock, child, live, used, leakedGroup, turnA, timerA, turnB>>

TypeOK ==
  /\ cfg \in [Callers -> {"idle", "checked", "done"}]
  /\ lock \in Callers \cup {None}
  /\ child \in Procs \cup {None}
  /\ live \subseteq Procs
  /\ used \subseteq Procs
  /\ leakedGroup \in BOOLEAN
  /\ turnA \in {"running", "canceling", "done"}
  /\ timerA \in BOOLEAN
  /\ turnB \in {"none", "running", "dropped"}

Init ==
  /\ cfg = [c \in Callers |-> "idle"]
  /\ lock = None
  /\ child = None
  /\ live = {}
  /\ used = {}
  /\ leakedGroup = FALSE
  /\ turnA = "running"
  /\ timerA = FALSE
  /\ turnB = "none"

Turns == <<turnA, timerA, turnB>>

(* The fix holds a tokio Mutex from the check to the spawn. *)
CfgCheck(c) ==
  /\ cfg[c] = "idle"
  /\ ApplyFixes => lock = None
  /\ IF child # None
     THEN cfg' = [cfg EXCEPT ![c] = "done"] /\ UNCHANGED lock
     ELSE /\ cfg' = [cfg EXCEPT ![c] = "checked"]
          /\ lock' = IF ApplyFixes THEN c ELSE lock
  /\ UNCHANGED <<child, live, used, leakedGroup, turnA, timerA, turnB>>

CfgSpawn(c) ==
  /\ cfg[c] = "checked"
  /\ \E p \in Procs \ used :
       /\ live' = live \cup {p}
       /\ used' = used \cup {p}
       /\ child' = p
  /\ cfg' = [cfg EXCEPT ![c] = "done"]
  /\ lock' = IF lock = c THEN None ELSE lock
  /\ UNCHANGED <<leakedGroup, turnA, timerA, turnB>>

End ==
  /\ child # None
  /\ live' = live \ {child}
  /\ child' = None
  /\ leakedGroup' = (leakedGroup \/ ~ApplyFixes)
  /\ UNCHANGED <<cfg, lock, used, turnA, timerA, turnB>>

CancelA ==
  /\ turnA = "running"
  /\ turnA' = "canceling"
  /\ timerA' = TRUE
  /\ UNCHANGED <<cfg, lock, child, live, used, leakedGroup, turnB>>

FinishA ==
  /\ turnA \in {"running", "canceling"}
  /\ turnA' = "done"
  /\ UNCHANGED <<cfg, lock, child, live, used, leakedGroup, timerA, turnB>>

StartB ==
  /\ turnA = "done" /\ turnB = "none"
  /\ turnB' = "running"
  /\ UNCHANGED <<cfg, lock, child, live, used, leakedGroup, turnA, timerA>>

TimerA ==
  /\ timerA
  /\ timerA' = FALSE
  /\ turnB' = IF (ApplyFixes /\ turnA = "done") \/ turnB # "running" THEN turnB ELSE "dropped"
  /\ UNCHANGED <<cfg, lock, child, live, used, leakedGroup, turnA>>

Next ==
  \/ \E c \in Callers : CfgCheck(c) \/ CfgSpawn(c)
  \/ End \/ CancelA \/ FinishA \/ StartB \/ TimerA

Spec == Init /\ [][Next]_vars

AtMostOneLiveProcess == Cardinality(live) <= 1
NoOrphanProcess == live \subseteq {child}
NoLeakedProcessGroup == ~leakedGroup
HealthyProcessNeverDropsTurnB == turnB # "dropped"

=============================================================================
