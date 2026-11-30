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
(*   KillGroup    stopper.terminate(): the process group is signalled    *)
(*   End          end(): disconnect (stdin EOF), reap, drop the child;     *)
(*                the fix signals the group first, main need not          *)
(*   CancelA      turn A is cancelled: its give-up timer starts            *)
(*   FinishA      turn A ends (done_turns gets it)                         *)
(*   StartB       the next turn B starts on the same process               *)
(*   TimerA       give_up_on(A) fires: retiring.swap(true); if A had not  *)
(*                ended, retire() signals the group, the child stays      *)
(*                (alive() is false) until it is reaped                   *)
(*   Reap         retire(): the retired process exits and is dropped      *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-1: configure() is not serialized,  *)
(* end() disconnects before it signals, and give_up_on does not check      *)
(* done_turns first (it retires a healthy process and drops turn B).       *)
(*                                                                         *)
(* `group` is the processes whose group still has members running; a      *)
(* member that outlives its leader is the leak.                            *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS Callers, Procs, ApplyFixes

None == "none"

VARIABLES cfg, lock, child, retiring, live, group, used, turnA, timerA, turnB

vars == <<cfg, lock, child, retiring, live, group, used, turnA, timerA, turnB>>

TypeOK ==
  /\ cfg \in [Callers -> {"idle", "checked", "done"}]
  /\ lock \in Callers \cup {None}
  /\ child \in Procs \cup {None}
  /\ retiring \in BOOLEAN
  /\ live \subseteq Procs
  /\ group \subseteq Procs
  /\ used \subseteq Procs
  /\ turnA \in {"running", "canceling", "done"}
  /\ timerA \in BOOLEAN
  /\ turnB \in {"none", "running", "dropped"}

Init ==
  /\ cfg = [c \in Callers |-> "idle"]
  /\ lock = None
  /\ child = None
  /\ retiring = FALSE
  /\ live = {}
  /\ group = {}
  /\ used = {}
  /\ turnA = "running"
  /\ timerA = FALSE
  /\ turnB = "none"

Turns == <<turnA, timerA, turnB>>

(* The fix holds a tokio Mutex from the check to the spawn. A retiring child is not reused: configure waits for its
   exit (Reap). *)
CfgCheck(c) ==
  /\ cfg[c] = "idle"
  /\ ApplyFixes => lock = None
  /\ ~retiring
  /\ IF child # None
     THEN cfg' = [cfg EXCEPT ![c] = "done"] /\ UNCHANGED lock
     ELSE /\ cfg' = [cfg EXCEPT ![c] = "checked"]
          /\ lock' = IF ApplyFixes THEN c ELSE lock
  /\ UNCHANGED <<child, retiring, live, group, used, turnA, timerA, turnB>>

CfgSpawn(c) ==
  /\ cfg[c] = "checked"
  /\ \E p \in Procs \ used :
       /\ live' = live \cup {p}
       /\ group' = group \cup {p}
       /\ used' = used \cup {p}
       /\ child' = p
  /\ cfg' = [cfg EXCEPT ![c] = "done"]
  /\ lock' = IF lock = c THEN None ELSE lock
  /\ UNCHANGED <<retiring, turnA, timerA, turnB>>

KillGroup ==
  /\ child \in group
  /\ group' = group \ {child}
  /\ UNCHANGED <<cfg, lock, child, retiring, live, used, turnA, timerA, turnB>>

(* The leader exits on its closed input and is reaped: with its group still running, what it started outlives it. *)
Drop ==
  /\ live' = live \ {child}
  /\ child' = None
  /\ retiring' = FALSE

End ==
  /\ child # None
  /\ ApplyFixes => child \notin group
  /\ Drop
  /\ UNCHANGED <<cfg, lock, group, used, turnA, timerA, turnB>>

Reap ==
  /\ retiring /\ child # None
  /\ Drop
  /\ UNCHANGED <<cfg, lock, group, used, turnA, timerA, turnB>>

CancelA ==
  /\ turnA = "running"
  /\ turnA' = "canceling"
  /\ timerA' = TRUE
  /\ UNCHANGED <<cfg, lock, child, retiring, live, group, used, turnB>>

FinishA ==
  /\ turnA \in {"running", "canceling"}
  /\ turnA' = "done"
  /\ UNCHANGED <<cfg, lock, child, retiring, live, group, used, timerA, turnB>>

StartB ==
  /\ turnA = "done" /\ turnB = "none" /\ ~retiring
  /\ turnB' = "running"
  /\ UNCHANGED <<cfg, lock, child, retiring, live, group, used, turnA, timerA>>

(* The fix gives up only on a turn that has not ended; main gives up on the process whatever its turns did. Retiring
   signals the group first (retire()), and the child stays until Reap. *)
TimerA ==
  /\ timerA
  /\ timerA' = FALSE
  /\ IF (ApplyFixes /\ turnA = "done") \/ child = None
     THEN UNCHANGED <<retiring, group, turnB>>
     ELSE /\ retiring' = TRUE
          /\ group' = group \ {child}
          /\ turnB' = IF turnB = "running" THEN "dropped" ELSE turnB
  /\ UNCHANGED <<cfg, lock, child, live, used, turnA>>

Next ==
  \/ \E c \in Callers : CfgCheck(c) \/ CfgSpawn(c)
  \/ KillGroup \/ End \/ Reap \/ CancelA \/ FinishA \/ StartB \/ TimerA

Spec == Init /\ [][Next]_vars

AtMostOneLiveProcess == Cardinality(live) <= 1
NoOrphanProcess == live \subseteq {child}
NoLeakedProcessGroup == group \subseteq live
HealthyProcessNeverDropsTurnB == turnB # "dropped"

=============================================================================
