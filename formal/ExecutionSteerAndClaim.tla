------------------------ MODULE ExecutionSteerAndClaim ------------------------
(***************************************************************************)
(* Jobs, attempts and steered input in backend/execution.py.               *)
(*                                                                         *)
(* A run (attempt) claims one job; while it runs, more messages are        *)
(* steered into it (attempt_inputs) and their jobs wait in 'input' under   *)
(* that attempt. An attempt can expire (its runner went quiet) and be      *)
(* restored, or its jobs can be requeued and claimed by a newer attempt.   *)
(*                                                                         *)
(* Promises: a job is completed only by the attempt that owns it           *)
(* (NoLiveJobClobber), and a running attempt has no job left in            *)
(* 'uncertain' (RunningAttemptHasNoUncertainJobs).                         *)
(*                                                                         *)
(*   Claim(a, j)   Execution.claim: the job leased to the attempt          *)
(*   Steer(a, j)   steering a message into a running attempt               *)
(*   Expire(a)     Execution.expire: its jobs become 'uncertain'           *)
(*   Restore(a)    Execution.restore: the runner was back after all        *)
(*   Requeue(j)    an uncertain job of an expired attempt queued again     *)
(*   Complete(a)   Execution.complete, possibly late, after an expiry      *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-5: restore() resets only           *)
(* row["job_id"], so steered jobs stay 'uncertain', and complete()'s       *)
(* steered UPDATE is keyed by message_id alone, so a late completion of an *)
(* expired attempt rewrites a job a newer attempt now runs (the landmine   *)
(* jobs-update-by-message-without-attempt holds that shape).               *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS Attempts, Jobs, ApplyFixes

None == "none"

VARIABLES job, owner, attempt, primary, steered, completedBy

vars == <<job, owner, attempt, primary, steered, completedBy>>

JobStates == {"queued", "running", "input", "uncertain", "completed"}
AttemptStates == {"idle", "running", "expired", "done"}

TypeOK ==
  /\ job \in [Jobs -> JobStates]
  /\ owner \in [Jobs -> Attempts \cup {None}]
  /\ attempt \in [Attempts -> AttemptStates]
  /\ primary \in [Attempts -> Jobs \cup {None}]
  /\ steered \in [Attempts -> SUBSET Jobs]
  /\ completedBy \in [Jobs -> Attempts \cup {None}]

Init ==
  /\ job = [j \in Jobs |-> "queued"]
  /\ owner = [j \in Jobs |-> None]
  /\ attempt = [a \in Attempts |-> "idle"]
  /\ primary = [a \in Attempts |-> None]
  /\ steered = [a \in Attempts |-> {}]
  /\ completedBy = [j \in Jobs |-> None]

Claim(a, j) ==
  /\ attempt[a] = "idle" /\ job[j] = "queued"
  /\ attempt' = [attempt EXCEPT ![a] = "running"]
  /\ job' = [job EXCEPT ![j] = "running"]
  /\ owner' = [owner EXCEPT ![j] = a]
  /\ primary' = [primary EXCEPT ![a] = j]
  /\ UNCHANGED <<steered, completedBy>>

Steer(a, j) ==
  /\ attempt[a] = "running" /\ job[j] = "queued"
  /\ job' = [job EXCEPT ![j] = "input"]
  /\ owner' = [owner EXCEPT ![j] = a]
  /\ steered' = [steered EXCEPT ![a] = @ \cup {j}]
  /\ UNCHANGED <<attempt, primary, completedBy>>

Expire(a) ==
  /\ attempt[a] = "running"
  /\ attempt' = [attempt EXCEPT ![a] = "expired"]
  /\ job' = [j \in Jobs |-> IF owner[j] = a /\ job[j] \in {"running", "input"} THEN "uncertain" ELSE job[j]]
  /\ UNCHANGED <<owner, primary, steered, completedBy>>

(* UPDATE jobs SET state='running' WHERE id=row["job_id"]; the fix also restores the attempt's steered jobs. *)
Restore(a) ==
  /\ attempt[a] = "expired"
  /\ attempt' = [attempt EXCEPT ![a] = "running"]
  /\ job' = [j \in Jobs |->
              IF owner[j] = a /\ job[j] = "uncertain"
              THEN IF j = primary[a] THEN "running"
                   ELSE IF ApplyFixes THEN "input" ELSE "uncertain"
              ELSE job[j]]
  /\ UNCHANGED <<owner, primary, steered, completedBy>>

Requeue(j) ==
  /\ job[j] = "uncertain" /\ owner[j] # None /\ attempt[owner[j]] = "expired"
  /\ job' = [job EXCEPT ![j] = "queued"]
  /\ owner' = [owner EXCEPT ![j] = None]
  /\ UNCHANGED <<attempt, primary, steered, completedBy>>

(* The primary job by id (WHERE id=? AND attempt_id=?); the steered jobs WHERE message_id=?, and with the fix
   AND attempt_id=?. A late completion of an expired attempt is allowed: its runner finished after the expiry. *)
Complete(a) ==
  /\ attempt[a] \in {"running", "expired"}
  /\ attempt' = [attempt EXCEPT ![a] = "done"]
  /\ LET hit(j) == \/ (j = primary[a] /\ owner[j] = a)
                   \/ (j \in steered[a] /\ (owner[j] = a \/ ~ApplyFixes))
     IN /\ job' = [j \in Jobs |-> IF hit(j) /\ job[j] # "completed" THEN "completed" ELSE job[j]]
        /\ completedBy' = [j \in Jobs |-> IF hit(j) /\ job[j] # "completed" THEN a ELSE completedBy[j]]
  /\ UNCHANGED <<owner, primary, steered>>

Next ==
  \/ \E a \in Attempts, j \in Jobs : Claim(a, j) \/ Steer(a, j)
  \/ \E a \in Attempts : Expire(a) \/ Restore(a) \/ Complete(a)
  \/ \E j \in Jobs : Requeue(j)

Spec == Init /\ [][Next]_vars

NoLiveJobClobber == \A j \in Jobs : job[j] = "completed" => completedBy[j] = owner[j]

RunningAttemptHasNoUncertainJobs ==
  \A j \in Jobs : (job[j] = "uncertain" /\ owner[j] # None) => attempt[owner[j]] # "running"

=============================================================================
