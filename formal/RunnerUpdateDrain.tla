------------------------- MODULE RunnerUpdateDrain -------------------------
(***************************************************************************)
(* The runner's release follower, runner-rs/src/follow.rs: Follower::      *)
(* decide() (after each poll) and Follower::blocks_claims() (before each   *)
(* claim) share Inner under a lock, but decide() drops it across its       *)
(* .await on outcome() and blocks_claims() across defer_update().         *)
(*                                                                         *)
(* Promises: the updater is launched once (NoDoubleUpdaterLaunch); no work *)
(* is claimed while the updater runs (NoClaimWhileUpdating); `state` is    *)
(* "updating" exactly when `running` is set (FollowerStateConsistent).     *)
(*                                                                         *)
(*   DecideStart   decide() reads `desired` and starts outcome().await;    *)
(*                 its verdict is what updater_running() says now          *)
(*   DecideEnd     decide() writes pending/running/state                   *)
(*   IdleCheck     blocks_claims(false): running blocks; pending launches  *)
(*                 the updater (launch -> launched); else a claim goes out *)
(*   DrainStart    blocks_claims(true) past the drain timeout: reads       *)
(*                 pending, then defer_update() off the lock               *)
(*   DrainEnd      ... and writes pending = None and the deferred state    *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-1. The fix: launched() bumps an    *)
(* epoch, and decide() writes only when the epoch it started with is       *)
(* current; the drain-timeout write is skipped while `running`.            *)
(*                                                                         *)
(* Boundary: the runner's claim loop (runner.rs) calls blocks_claims() one *)
(* call at a time, and only blocks_claims(false) launches, so no launch    *)
(* lands between DrainStart and DrainEnd (IdleCheck needs bpc = "idle").   *)
(* The DrainEnd `running` guard is therefore unreachable here: this model  *)
(* is not coverage for it, only for the decide() epoch check.             *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS MaxDecides, ApplyFixes

VARIABLES pending, running, state, epoch, dpc, dEpoch, dVerdict, decides, bpc,
          launches, updaterAlive, claimedWhileUpdating

vars == <<pending, running, state, epoch, dpc, dEpoch, dVerdict, decides, bpc,
          launches, updaterAlive, claimedWhileUpdating>>

TypeOK ==
  /\ pending \in BOOLEAN
  /\ running \in BOOLEAN
  /\ state \in {"idle", "waiting", "updating", "deferred"}
  /\ epoch \in 0..2
  /\ dpc \in {"idle", "awaiting"}
  /\ dEpoch \in 0..2
  /\ dVerdict \in {"waiting", "updating"}
  /\ decides \in 0..MaxDecides
  /\ bpc \in {"idle", "deferring"}
  /\ launches \in 0..2
  /\ updaterAlive \in BOOLEAN
  /\ claimedWhileUpdating \in BOOLEAN

Init ==
  /\ pending = FALSE
  /\ running = FALSE
  /\ state = "idle"
  /\ epoch = 0
  /\ dpc = "idle"
  /\ dEpoch = 0
  /\ dVerdict = "waiting"
  /\ decides = 0
  /\ bpc = "idle"
  /\ launches = 0
  /\ updaterAlive = FALSE
  /\ claimedWhileUpdating = FALSE

Fixed == <<launches, updaterAlive, claimedWhileUpdating>>

(* The server names a newer release: decide() finds the runner behind. *)
DecideStart ==
  /\ dpc = "idle" /\ decides < MaxDecides
  /\ dpc' = "awaiting"
  /\ decides' = decides + 1
  /\ dEpoch' = epoch
  /\ dVerdict' = IF updaterAlive THEN "updating" ELSE "waiting"
  /\ UNCHANGED <<pending, running, state, epoch, bpc, launches, updaterAlive, claimedWhileUpdating>>

DecideEnd ==
  /\ dpc = "awaiting"
  /\ dpc' = "idle"
  /\ IF ApplyFixes /\ dEpoch # epoch
     THEN UNCHANGED <<pending, running, state>>
     ELSE /\ pending' = (dVerdict = "waiting")
          /\ running' = (dVerdict = "updating")
          /\ state' = dVerdict
  /\ UNCHANGED <<epoch, dEpoch, dVerdict, decides, bpc, launches, updaterAlive, claimedWhileUpdating>>

IdleCheck ==
  /\ bpc = "idle"
  /\ IF running
     THEN UNCHANGED vars
     ELSE IF pending /\ launches < 2
     THEN /\ launches' = launches + 1
          /\ updaterAlive' = TRUE
          /\ running' = TRUE
          /\ pending' = FALSE
          /\ state' = "updating"
          /\ epoch' = IF epoch < 2 THEN epoch + 1 ELSE epoch
          /\ UNCHANGED <<dpc, dEpoch, dVerdict, decides, bpc, claimedWhileUpdating>>
     ELSE /\ claimedWhileUpdating' = (claimedWhileUpdating \/ updaterAlive)
          /\ UNCHANGED <<pending, running, state, epoch, dpc, dEpoch, dVerdict, decides, bpc, launches, updaterAlive>>

DrainStart ==
  /\ bpc = "idle" /\ ~running /\ pending
  /\ bpc' = "deferring"
  /\ UNCHANGED <<pending, running, state, epoch, dpc, dEpoch, dVerdict, decides, launches, updaterAlive, claimedWhileUpdating>>

DrainEnd ==
  /\ bpc = "deferring"
  /\ bpc' = "idle"
  /\ IF ApplyFixes /\ running
     THEN UNCHANGED <<pending, state>>
     ELSE /\ pending' = FALSE
          /\ state' = "deferred"
  /\ UNCHANGED <<running, epoch, dpc, dEpoch, dVerdict, decides, launches, updaterAlive, claimedWhileUpdating>>

Next == DecideStart \/ DecideEnd \/ IdleCheck \/ DrainStart \/ DrainEnd

Spec == Init /\ [][Next]_vars

NoDoubleUpdaterLaunch == launches <= 1
NoClaimWhileUpdating == ~claimedWhileUpdating
FollowerStateConsistent == (state = "updating") <=> running

=============================================================================
