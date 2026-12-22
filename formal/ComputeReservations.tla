----------------------- MODULE ComputeReservations -----------------------
(* One work ID, two generations, a preferred provider and a fallback.     *)
(* Ledger.work and Service.lost retain an expired execution until teardown.  *)
(* Service.reserve/reconcile hold the paid request through an empty list. *)
(* The two machines can be different even if their host names match.     *)
(* Paid counts one generation. A new generation needs the old one done. *)
(* Assumes truthful stop/refusal and provider idempotency per request.   *)
(* Omits timing, resource quantities and prices. Broken removes the two  *)
(* guards to verify each invariant detects its corresponding race.       *)
EXTENDS Naturals, FiniteSets
CONSTANTS ApplyFixes
VARIABLES current, lease, running, launch, paid
vars == <<current, lease, running, launch, paid>>

Init == /\ current = 1
        /\ lease = "free"
        /\ running = {}
        /\ launch = "new"
        /\ paid = {}

Hold == /\ lease = "free" /\ launch \in {"new", "found"}
        /\ lease' = "held"
        /\ UNCHANGED <<current, running, launch, paid>>

Confirm == /\ lease = "held"
           /\ lease' = "confirmed"
           /\ running' = running \cup {current}
           /\ UNCHANGED <<current, launch, paid>>

Expire == /\ lease \in {"held", "confirmed"}
          /\ lease' = IF lease = "confirmed" /\ ApplyFixes THEN "fenced" ELSE "done"
          /\ UNCHANGED <<current, running, launch, paid>>

Teardown == /\ lease \in {"confirmed", "fenced"}
            /\ lease' = "done"
            /\ running' = running \ {current}
            /\ UNCHANGED <<current, launch, paid>>

Retry == /\ lease = "done" /\ current = 1
         /\ current' = 2 /\ lease' = "free"
         /\ launch' = "new" /\ paid' = {}
         /\ UNCHANGED running

(* A lost start response may conceal either a bill or a refusal. *)
LostReply == /\ lease = "free" /\ launch = "new"
             /\ launch' = "unknown"
             /\ paid' \in {{}, {"preferred"}}
             /\ UNCHANGED <<current, lease, running>>

Refused == /\ lease = "free" /\ launch = "new" /\ launch' = "refused"
           /\ UNCHANGED <<current, lease, running, paid>>

(* Empty inventory must leave the launch unknown. An explicit negative
   is possible only if there is no bill. The broken poll treats absence
   as refusal even when the preferred launch succeeded. *)
Poll == /\ launch = "unknown"
        /\ launch' \in (IF paid = {} THEN {"unknown", "refused"}
                        ELSE IF ApplyFixes THEN {"unknown", "found"}
                        ELSE {"unknown", "found", "refused"})
        /\ UNCHANGED <<current, lease, running, paid>>

Fallback == /\ launch = "refused" /\ launch' = "found"
            /\ paid' = paid \cup {"fallback"}
            /\ UNCHANGED <<current, lease, running>>

Next == Hold \/ Confirm \/ Expire \/ Teardown \/ Retry \/ LostReply \/ Refused \/ Poll \/ Fallback
Spec == Init /\ [][Next]_vars

TypeOK == /\ current \in {1,2} /\ running \subseteq {1,2}
          /\ lease \in {"free","held","confirmed","fenced","done"}
          /\ paid \subseteq {"preferred","fallback"}
          /\ launch \in {"new","unknown","refused","found"}
NoConcurrentExecution == Cardinality(running) <= 1
NoDoublePayment == Cardinality(paid) <= 1
=============================================================================
