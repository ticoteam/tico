----------------------- MODULE ComputeReservations -----------------------
(* One work ID, two generations, a preferred provider and a fallback.     *)
(* Ledger.work/operate/lost retain an expired execution until teardown.  *)
(* Service.reserve/reconcile hold the paid request through an empty list. *)
(* The two machines can be different even if their host names match.     *)
(* A launch models one generation's bill, independently of the job race. *)
(* Assumes truthful stop/refusal and provider idempotency per request.   *)
(* Omits timing, resource quantities and prices. Broken removes the two  *)
(* guards to verify each invariant detects its corresponding race.       *)
EXTENDS Naturals, FiniteSets
CONSTANT ApplyFixes
VARIABLES current, lease, running, launch, paid
vars == <<current, lease, running, launch, paid>>

Init == /\ current = 1
        /\ lease = "free"
        /\ running = {}
        /\ launch = "new"
        /\ paid = {}

Hold == /\ lease = "free"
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
         /\ UNCHANGED <<running, launch, paid>>

LostReply == /\ launch = "new"
             /\ launch' = "unknown"
             /\ paid' = {"preferred"}
             /\ UNCHANGED <<current, lease, running>>

Refused == /\ launch = "new" /\ launch' = "refused"
           /\ UNCHANGED <<current, lease, running, paid>>

Poll == /\ launch = "unknown"
        /\ launch' \in {"found", IF ApplyFixes THEN "unknown" ELSE "refused"}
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
