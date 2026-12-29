------------------------- MODULE CodexReleaseHost -------------------------
(***************************************************************************)
(* Handing a finished Codex process to the keeper for its thread's next    *)
(* turn: CodexHost::release (runner-rs/src/hosts/codex.rs) and Keeper      *)
(* (runner-rs/src/keeper.rs), with the caller that stops the host when     *)
(* release returns false (execute.rs, stop_host).                          *)
(*                                                                         *)
(* Attempt 1 ends its turn on a thread and releases its process s1.        *)
(* Attempt 2, the thread's next turn, may take s1 from the keeper or start *)
(* its own s2, and may park its process for the turn after. Attempt 1's    *)
(* lease can be lost at any time before release looks at it; attempt 2     *)
(* starts only after attempt 1 is done or has lost it (one turn per lane). *)
(*                                                                         *)
(* Promises: a process attempt 2 is running is never stopped by attempt 1  *)
(* (NoKillOfActiveAttempt2), and attempt 1 never takes out of the keeper   *)
(* an entry it did not put there (NoEvictForeignSession), and a process   *)
(* the keeper holds for the next turn is never stopped under it           *)
(* (NoParkedProcessKilled), and a process whose turn is still running is  *)
(* never parked (NeverParkWhileTurnStillRunning).                          *)
(*                                                                         *)
(* Attempt 1's turn (turn1) may still be running when release is called:  *)
(* a Stop interrupts it, and release waits up to INTERRUPT_WAIT for Codex  *)
(* to end it, else returns false; a turn nobody interrupted is never      *)
(* waited for.                                                             *)
(*                                                                         *)
(*   Interrupt1  CodexHost::interrupt: turn/interrupt answered             *)
(*   TurnEnds1   the turn's turn/completed arrives                         *)
(*   Refuse1     release: a turn running that was not interrupted: false   *)
(*   GiveUp1     release: INTERRUPT_WAIT passed with the turn still        *)
(*               running: false                                            *)
(*   Lose        the attempt's lease is lost (`lost` set)                  *)
(*   Park1       keeper.put(thread, ...): main parks, then reads `lost`;    *)
(*               the fix reads `lost` first and parks with put_tracked     *)
(*               in one step: release has no await between the read and   *)
(*               the keeper's insert, so attempt 2 could only fall between *)
(*               them by starting, running and parking a whole turn in     *)
(*               that synchronous gap.                                     *)
(*   LoseKept    the fix: the lease is lost after the insert               *)
(*   ReleaseIf   the fix's second read of `lost`: keeper.release_if stops  *)
(*               the kept entry only while it is still attempt 1's own     *)
(*   Check1      main: `if lost { keeper.release(thread); return false }`  *)
(*   Stop1       release returned false: the caller's stop_host(self)      *)
(*   Take2       attempt 2 takes the kept process for the thread           *)
(*   Fresh2      attempt 2 starts its own process                          *)
(*   Park2       attempt 2 releases its process to the keeper              *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-1, which already had the          *)
(* turn_running wait: NeverParkWhileTurnStillRunning holds in both.        *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS ApplyFixes

None == "none"

VARIABLES pc1, turn1, lost, parked, parkedBy, a2, killed, foreignEvicted

vars == <<pc1, turn1, lost, parked, parkedBy, a2, killed, foreignEvicted>>

TypeOK ==
  /\ pc1 \in {"running", "parked", "stopping", "releasing", "done"}
  /\ turn1 \in {"ended", "running", "interrupted"}
  /\ lost \in BOOLEAN
  /\ parked \in {None, "s1", "s2"}
  /\ parkedBy \in {None, "a1", "a2"}
  /\ a2 \in {"idle", "s1", "s2", "released"}
  /\ killed \subseteq {"s1", "s2"}
  /\ foreignEvicted \in BOOLEAN

Init ==
  /\ pc1 = "running"
  /\ turn1 \in {"ended", "running"}
  /\ lost = FALSE
  /\ parked = None
  /\ parkedBy = None
  /\ a2 = "idle"
  /\ killed = {}
  /\ foreignEvicted = FALSE

Lose ==
  /\ ~lost /\ pc1 \in {"running", "parked"}
  /\ lost' = TRUE
  /\ UNCHANGED <<pc1, turn1, parked, parkedBy, a2, killed, foreignEvicted>>

Park1 ==
  /\ pc1 = "running" /\ turn1 = "ended"
  /\ IF ApplyFixes /\ lost
     THEN (* lost before parking: nothing is kept, the host is attempt 1's own to stop *)
          /\ pc1' = "stopping"
          /\ UNCHANGED <<parked, parkedBy, foreignEvicted>>
     ELSE (* put replaces what is kept for the thread and stops it (keeper.rs take_out) *)
          /\ parked' = "s1"
          /\ parkedBy' = "a1"
          /\ foreignEvicted' = (foreignEvicted \/ parkedBy = "a2")
          /\ pc1' = IF ApplyFixes THEN "releasing" ELSE "parked"
  /\ UNCHANGED <<turn1, lost, a2, killed>>

(* main only: keeper.release(thread) takes out whatever is kept for the thread, then returns false. *)
Check1 ==
  /\ pc1 = "parked"
  /\ IF lost
     THEN /\ parked' = None
          /\ parkedBy' = None
          /\ foreignEvicted' = (foreignEvicted \/ parkedBy = "a2")
          /\ pc1' = "stopping"
     ELSE /\ pc1' = "done"
          /\ UNCHANGED <<parked, parkedBy, foreignEvicted>>
  /\ UNCHANGED <<turn1, lost, a2, killed>>

(* The fix, after put_tracked: a loss in time for the second read. *)
LoseKept ==
  /\ pc1 = "releasing" /\ ~lost
  /\ lost' = TRUE
  /\ UNCHANGED <<pc1, turn1, parked, parkedBy, a2, killed, foreignEvicted>>

(* `if lost { keeper.release_if(thread, id) }; true`: only attempt 1's own entry is stopped, and the caller stops
   nothing more. *)
ReleaseIf ==
  /\ pc1 = "releasing"
  /\ pc1' = "done"
  /\ IF lost /\ parked = "s1" /\ parkedBy = "a1"
     THEN /\ parked' = None
          /\ parkedBy' = None
          /\ killed' = killed \cup {"s1"}
     ELSE UNCHANGED <<parked, parkedBy, killed>>
  /\ UNCHANGED <<turn1, lost, a2, foreignEvicted>>

Interrupt1 ==
  /\ pc1 = "running" /\ turn1 = "running"
  /\ turn1' = "interrupted"
  /\ UNCHANGED <<pc1, lost, parked, parkedBy, a2, killed, foreignEvicted>>

TurnEnds1 ==
  /\ turn1 \in {"running", "interrupted"}
  /\ turn1' = "ended"
  /\ UNCHANGED <<pc1, lost, parked, parkedBy, a2, killed, foreignEvicted>>

(* `if turn_running { if !interrupted { return false } ... }`: the caller stops the host, turn and all. *)
Refuse1 ==
  /\ pc1 = "running" /\ turn1 = "running"
  /\ pc1' = "stopping"
  /\ UNCHANGED <<turn1, lost, parked, parkedBy, a2, killed, foreignEvicted>>

(* The wait for an interrupted turn ran out (or the process went): false. *)
GiveUp1 ==
  /\ pc1 = "running" /\ turn1 = "interrupted"
  /\ pc1' = "stopping"
  /\ UNCHANGED <<turn1, lost, parked, parkedBy, a2, killed, foreignEvicted>>

Stop1 ==
  /\ pc1 = "stopping"
  /\ pc1' = "done"
  /\ killed' = killed \cup {"s1"}
  /\ UNCHANGED <<turn1, lost, parked, parkedBy, a2, foreignEvicted>>

(* A lane runs one turn at a time (execute.rs): attempt 2 starts once attempt 1 is done or has lost its lease. *)
NextTurn == lost \/ pc1 = "done"

Take2 ==
  /\ a2 = "idle" /\ parked = "s1" /\ NextTurn
  /\ a2' = "s1"
  /\ parked' = None
  /\ parkedBy' = None
  /\ UNCHANGED <<pc1, turn1, lost, killed, foreignEvicted>>

Fresh2 ==
  /\ a2 = "idle" /\ parked = None /\ NextTurn
  /\ a2' = "s2"
  /\ UNCHANGED <<pc1, turn1, lost, parked, parkedBy, killed, foreignEvicted>>

Park2 ==
  /\ a2 \in {"s1", "s2"} /\ parked = None /\ a2 \notin killed
  /\ parked' = a2
  /\ parkedBy' = "a2"
  /\ a2' = "released"
  /\ UNCHANGED <<pc1, turn1, lost, killed, foreignEvicted>>

Next == Lose \/ Interrupt1 \/ TurnEnds1 \/ Refuse1 \/ GiveUp1 \/ Park1 \/ LoseKept \/ ReleaseIf \/ Check1 \/ Stop1 \/ Take2 \/ Fresh2 \/ Park2

Spec == Init /\ [][Next]_vars

NoKillOfActiveAttempt2 == a2 \in {"s1", "s2"} => a2 \notin killed
NoEvictForeignSession == ~foreignEvicted
NoParkedProcessKilled == parked = None \/ parked \notin killed
NeverParkWhileTurnStillRunning == (parked = "s1" /\ parkedBy = "a1") => turn1 = "ended"

=============================================================================
