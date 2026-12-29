------------------------ MODULE TurnAdmissionAndProbes ------------------------
(***************************************************************************)
(* Three pieces of turn admission in backend/, checked side by side.       *)
(*                                                                         *)
(* 1. The company-wide stop (backend/start_places.py reserve and           *)
(*    backend/org_turns.py in_use). A claimed attempt asks for a start     *)
(*    place; above the stop it waits with wait_reason org_turns.REASON,    *)
(*    which in_use does not count. A turn already counted (waiting for     *)
(*    another reason) takes its place without raising the count.          *)
(*                                                                         *)
(*   Claim(a)        Execution.claim leases an attempt                     *)
(*   Reserve(a, r)   start_places.reserve: grant, or wait for r            *)
(*   Begin(a)        the runner starts the turn on its place               *)
(*   Finish(a)       the turn ends and gives its place back                *)
(*                                                                         *)
(* 2. The Gateway record of one attempt (gateway_connection.hand_out,      *)
(*    handed, forget). The claim hands the attempt out on a Tico model;    *)
(*    the completion reads the record to tell a Gateway error and its      *)
(*    cost (execution_complete.file_result).                               *)
(*                                                                         *)
(*   GLapse          Execution.expire of a running turn: 'uncertain'       *)
(*   GLateComplete   /complete after the lease lapsed: expire with         *)
(*                   completing=True, then file_result reads the record    *)
(*   GRestore        Execution.restore: the runner was back after all      *)
(*   GComplete       file_result of a running turn, which settles it       *)
(*   GDecide         execution_review._decide dismisses or requeues it     *)
(*                                                                         *)
(* 3. Probe slots: a bot held for failing runs (run_failures, holds        *)
(*    FAILING) lets one job try at probe_at; a login held for its usage    *)
(*    limit (login_holds) lets one probe job out at a time.                *)
(*                                                                         *)
(*   FClaim(j, g)    Execution.start_claimed on a failing-held bot; g: a   *)
(*                   later gate (dropped, meeting, payer, burst, finance)  *)
(*                   passes the job over                                   *)
(*   FPayerBack(j)   return_payer_claim hands the started probe back       *)
(*   FEnd(j)         the probe run ends (its result moves the hold on)     *)
(*   LClaim(j)       a claim takes the login's probe                       *)
(*   LPayerBack(j)   return_payer_claim hands the login's probe back       *)
(*   LEnd(j)         the probe run ends                                    *)
(*                                                                         *)
(* Left out: time (probe_at is "due" or "pushed out"; PROBE_STALE's 15     *)
(* minutes are the window the slot stays stranded), unmanaged leases, the  *)
(* bot, build and computer limits (one "other" wait stands for them), and  *)
(* a runner restart that requeues a live probe, which keeps its slot on    *)
(* purpose.                                                                *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-15: reserve counts any waiter,     *)
(* the stop's own included; expire forgets the Gateway record of every     *)
(* attempt; start_claimed takes the failing probe before its gates; and    *)
(* return_payer_claim leaves both probe slots taken.                       *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS Attempts, Jobs, Stop, ApplyFixes

None == "none"

VARIABLES ast, wait, placed,
          gst, meta, gLost,
          fjob, fprobe, fprobeJob,
          ljob, lprobeJob

orgVars == <<ast, wait, placed>>
gwVars == <<gst, meta, gLost>>
probeVars == <<fjob, fprobe, fprobeJob, ljob, lprobeJob>>
vars == <<orgVars, gwVars, probeVars>>

AttemptStates == {"none", "leased", "running"}
Waits == {"", "org", "other"}
GStates == {"running", "uncertain", "done"}
JobStates == {"queued", "running", "done"}

TypeOK ==
  /\ ast \in [Attempts -> AttemptStates]
  /\ wait \in [Attempts -> Waits]
  /\ placed \in [Attempts -> BOOLEAN]
  /\ gst \in GStates /\ meta \in BOOLEAN /\ gLost \in BOOLEAN
  /\ fjob \in [Jobs -> JobStates]
  /\ fprobe \in {"due", "pushed"}
  /\ fprobeJob \in Jobs \cup {None}
  /\ ljob \in [Jobs -> JobStates]
  /\ lprobeJob \in Jobs \cup {None}

Init ==
  /\ ast = [a \in Attempts |-> "none"]
  /\ wait = [a \in Attempts |-> ""]
  /\ placed = [a \in Attempts |-> FALSE]
  /\ gst = "running" /\ meta = TRUE /\ gLost = FALSE
  /\ fjob = [j \in Jobs |-> "queued"]
  /\ fprobe = "due" /\ fprobeJob = None
  /\ ljob = [j \in Jobs |-> "queued"]
  /\ lprobeJob = None

(* ---- 1. The company-wide stop ---- *)

(* org_turns.in_use: running turns, leased ones holding a start place, and leased waiters other than the stop's own. *)
InUse == Cardinality({a \in Attempts :
           \/ ast[a] = "running"
           \/ (ast[a] = "leased" /\ (placed[a] \/ wait[a] = "other"))})

Claim(a) ==
  /\ ast[a] = "none"
  /\ ast' = [ast EXCEPT ![a] = "leased"]
  /\ wait' = [wait EXCEPT ![a] = ""]
  /\ UNCHANGED <<placed, gwVars, probeVars>>

(* `counted = place and place['wait_reason']`; the fix leaves org_turns.REASON out of it. A counted waiter takes its
   place; any other turn waits for the stop while in_use is at it, else gets its place or waits for another limit. *)
Reserve(a, r) ==
  /\ ast[a] = "leased" /\ ~placed[a]
  /\ LET counted == wait[a] # "" /\ (wait[a] # "org" \/ ~ApplyFixes)
     IN IF ~counted /\ InUse >= Stop
        THEN /\ wait' = [wait EXCEPT ![a] = "org"]
             /\ UNCHANGED placed
        ELSE IF r = "other" /\ wait[a] = ""
             THEN /\ wait' = [wait EXCEPT ![a] = "other"]
                  /\ UNCHANGED placed
             ELSE /\ r = ""
                  /\ placed' = [placed EXCEPT ![a] = TRUE]
                  /\ wait' = [wait EXCEPT ![a] = ""]
  /\ UNCHANGED <<ast, gwVars, probeVars>>

Begin(a) ==
  /\ ast[a] = "leased" /\ placed[a]
  /\ ast' = [ast EXCEPT ![a] = "running"]
  /\ UNCHANGED <<wait, placed, gwVars, probeVars>>

Finish(a) ==
  /\ ast[a] = "running"
  /\ ast' = [ast EXCEPT ![a] = "none"]
  /\ placed' = [placed EXCEPT ![a] = FALSE]
  /\ wait' = [wait EXCEPT ![a] = ""]
  /\ UNCHANGED <<gwVars, probeVars>>

(* ---- 2. The Gateway record ---- *)

(* expire(): the fix forgets only when the attempt is neither completing nor held as 'uncertain'. *)
GLapse ==
  /\ gst = "running"
  /\ gst' = "uncertain"
  /\ meta' = (meta /\ ApplyFixes)
  /\ UNCHANGED <<gLost, orgVars, probeVars>>

(* A late /complete: expire(completing=True) first, then file_result reads the record and settles (forget). *)
GLateComplete ==
  /\ gst = "running"
  /\ LET seen == meta /\ ApplyFixes
     IN gLost' = (gLost \/ ~seen)
  /\ gst' = "done" /\ meta' = FALSE
  /\ UNCHANGED <<orgVars, probeVars>>

GRestore ==
  /\ gst = "uncertain"
  /\ gst' = "running"
  /\ UNCHANGED <<meta, gLost, orgVars, probeVars>>

GComplete ==
  /\ gst = "running"
  /\ gLost' = (gLost \/ ~meta)
  /\ gst' = "done" /\ meta' = FALSE
  /\ UNCHANGED <<orgVars, probeVars>>

(* A review dismisses or requeues the uncertain attempt; the fix forgets its record there. *)
GDecide ==
  /\ gst = "uncertain"
  /\ gst' = "done"
  /\ meta' = (meta /\ ~ApplyFixes)
  /\ UNCHANGED <<gLost, orgVars, probeVars>>

(* ---- 3. Probe slots ---- *)

(* Main takes the probe (pushing probe_at out 1h-8h) before the gates; the fix takes it only for a job that starts. *)
FClaim(j, g) ==
  /\ fprobe = "due" /\ fjob[j] = "queued"
  /\ IF g
     THEN /\ IF ApplyFixes THEN UNCHANGED <<fprobe, fprobeJob>>
             ELSE /\ fprobe' = "pushed" /\ fprobeJob' = j
          /\ UNCHANGED fjob
     ELSE /\ fprobe' = "pushed" /\ fprobeJob' = j
          /\ fjob' = [fjob EXCEPT ![j] = "running"]
  /\ UNCHANGED <<ljob, lprobeJob, orgVars, gwVars>>

(* The fix gives the probe back: probe_at = now, probe_job_id cleared. *)
FPayerBack(j) ==
  /\ fjob[j] = "running"
  /\ fjob' = [fjob EXCEPT ![j] = "queued"]
  /\ IF ApplyFixes /\ fprobeJob = j
     THEN fprobe' = "due" /\ fprobeJob' = None
     ELSE UNCHANGED <<fprobe, fprobeJob>>
  /\ UNCHANGED <<ljob, lprobeJob, orgVars, gwVars>>

(* The probe's run ends; a pass releases the hold, a failure pushes the next try out. Either way the slot is free. *)
FEnd(j) ==
  /\ fjob[j] = "running"
  /\ fjob' = [fjob EXCEPT ![j] = "done"]
  /\ fprobe' \in {"due", "pushed"}
  /\ fprobeJob' = None
  /\ UNCHANGED <<ljob, lprobeJob, orgVars, gwVars>>

LClaim(j) ==
  /\ lprobeJob = None /\ ljob[j] = "queued"
  /\ lprobeJob' = j
  /\ ljob' = [ljob EXCEPT ![j] = "running"]
  /\ UNCHANGED <<fjob, fprobe, fprobeJob, orgVars, gwVars>>

(* The fix clears probe_job_id (and probe_at) on the login's hold. *)
LPayerBack(j) ==
  /\ ljob[j] = "running"
  /\ ljob' = [ljob EXCEPT ![j] = "queued"]
  /\ lprobeJob' = IF ApplyFixes /\ lprobeJob = j THEN None ELSE lprobeJob
  /\ UNCHANGED <<fjob, fprobe, fprobeJob, orgVars, gwVars>>

LEnd(j) ==
  /\ ljob[j] = "running"
  /\ ljob' = [ljob EXCEPT ![j] = "done"]
  /\ lprobeJob' = IF lprobeJob = j THEN None ELSE lprobeJob
  /\ UNCHANGED <<fjob, fprobe, fprobeJob, orgVars, gwVars>>

Next ==
  \/ \E a \in Attempts : Claim(a) \/ Begin(a) \/ Finish(a) \/ \E r \in {"", "other"} : Reserve(a, r)
  \/ GLapse \/ GLateComplete \/ GRestore \/ GComplete \/ GDecide
  \/ \E j \in Jobs : \/ \E g \in BOOLEAN : FClaim(j, g)
                     \/ FPayerBack(j) \/ FEnd(j) \/ LClaim(j) \/ LPayerBack(j) \/ LEnd(j)

Spec == Init /\ [][Next]_vars

(* No turn gets a start place that takes the company past its stop. *)
OrgTurnsStopRespected == InUse <= Stop

(* The Gateway record lives exactly while the attempt may still complete, and no completion read it missing. *)
GatewayMetaParity == (meta <=> gst \in {"running", "uncertain"}) /\ ~gLost

(* A failing bot's probe is pushed out only by a job that really started. *)
FailingProbeNotBurned == fprobe = "pushed" /\ fprobeJob # None => fjob[fprobeJob] # "queued"

(* The login's probe slot is held only by a probe turn that is out, never by a job handed back to the queue. *)
LoginProbeLiveness == lprobeJob # None => ljob[lprobeJob] = "running"

=============================================================================
