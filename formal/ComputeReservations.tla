----------------------- MODULE ComputeReservations -----------------------
(* One work ID, two generations, a preferred provider and a fallback.
   Ledger.work and Service.lost fence a missing execution until teardown.
   Service._observe waits for the provider settle window AND a successful
   inventory. A late machine can incur a real bill even then. 'funded'
   models outstanding launch authorizations, not final provider charges.
   Service._discard requests stop on discovery, before any late ready.
   Abstracts resource quantities, provider latency and repeated stop calls. *)
EXTENDS Naturals, FiniteSets
CONSTANTS ApplyFixes
VARIABLES current, lease, running, launch, funded, late
vars == <<current, lease, running, launch, funded, late>>

Init == /\ current = 1 /\ lease = "free" /\ running = {}
        /\ launch = "new" /\ funded = {} /\ late = "none"

Hold == /\ lease = "free" /\ launch \in {"new", "found"}
        /\ lease' = "held"
        /\ UNCHANGED <<current, running, launch, funded, late>>

Confirm == /\ lease = "held" /\ lease' = "confirmed"
           /\ running' = running \cup {current}
           /\ UNCHANGED <<current, launch, funded, late>>

Expire == /\ lease \in {"held", "confirmed"}
          /\ lease' = IF lease = "confirmed" /\ ApplyFixes THEN "fenced" ELSE "done"
          /\ UNCHANGED <<current, running, launch, funded, late>>

Teardown == /\ lease \in {"confirmed", "fenced"} /\ lease' = "done"
            /\ running' = running \ {current}
            /\ UNCHANGED <<current, launch, funded, late>>

Retry == /\ lease = "done" /\ current = 1
         /\ current' = 2 /\ lease' = "free"
         /\ launch' = "new" /\ funded' = {}
         /\ UNCHANGED <<running, late>>

LostReply == /\ lease = "free" /\ launch = "new"
             /\ launch' = "unknown" /\ funded' = {"preferred"}
             /\ UNCHANGED <<current, lease, running, late>>

Poll == /\ launch = "unknown"
        /\ launch' \in (IF ApplyFixes THEN {"unknown", "found", "elapsed"}
                        ELSE {"unknown", "found", "elapsed", "refused"})
        /\ UNCHANGED <<current, lease, running, funded, late>>

(* A failed read leaves the state unchanged. This step is a complete read. *)
NotSeen == /\ launch = "elapsed" /\ launch' = "refused"
           /\ funded' = {} /\ late' = "possible"
           /\ UNCHANGED <<current, lease, running>>

Fallback == /\ launch = "refused" /\ launch' = "found"
            /\ funded' = funded \cup {"fallback"}
            /\ UNCHANGED <<current, lease, running, late>>

LateArrival == /\ late = "possible" /\ "fallback" \in funded
               /\ late' = IF ApplyFixes THEN "stopping" ELSE "admitted"
               /\ UNCHANGED <<current, lease, running, launch, funded>>

StopObserved == /\ late = "stopping" /\ late' = "stopped"
                /\ UNCHANGED <<current, lease, running, launch, funded>>

Next == Hold \/ Confirm \/ Expire \/ Teardown \/ Retry \/ LostReply \/ Poll
        \/ NotSeen \/ Fallback \/ LateArrival \/ StopObserved
Spec == Init /\ [][Next]_vars

TypeOK == /\ current \in {1,2} /\ running \subseteq {1,2}
          /\ lease \in {"free","held","confirmed","fenced","done"}
          /\ funded \subseteq {"preferred","fallback"}
          /\ late \in {"none","possible","stopping","stopped","admitted"}
          /\ launch \in {"new","unknown","elapsed","refused","found"}
NoConcurrentExecution == Cardinality(running) <= 1
NoDoubleDebit == Cardinality(funded) <= 1
LateArrivalQuarantined == late /= "admitted"
=============================================================================
