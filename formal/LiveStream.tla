---------------------------- MODULE LiveStream ----------------------------
(***************************************************************************)
(* The live event stream's connection loop in web/src/live/stream.ts.     *)
(*                                                                         *)
(* Promises: at most one retry timer is pending (AtMostOneRetryTimer);     *)
(* none is left after stopLive() (NoTimersAfterStop); a signed-out app     *)
(* has no stream and no timer (SignedOutIsQuiet); a started stream that    *)
(* is still connecting always has the offline timer that turns it to       *)
(* 'offline' (ConnectingHasOfflineTimer).                                  *)
(*                                                                         *)
(* `timers` counts pending retry timers and `handle` says whether the     *)
(* retryTimer handle still names one of them. clearTimeout(retryTimer)     *)
(* cancels only that one: a timer set over a pending handle is orphaned,   *)
(* and clearing the same handle again cancels nothing.                     *)
(*                                                                         *)
(*   StartLive   startLive(), first start and re-entry after sign-out      *)
(*   Wake        wake(): online, back from sleep, page cache               *)
(*   RetryFire   the retry timer fires: connect()                          *)
(*   Ready       the stream's 'ready' event -> isLive()                    *)
(*   Error       source.onerror: down(), then a retry timer                *)
(*   Expired     the 'expired' event: down(), then probe(true)             *)
(*   ProbeIn     probe(true) answers: still the same person                *)
(*   ProbeOut    probe answers 401: signedOut() -> halt()                  *)
(*   OfflineFire the offline timer fires while connecting                  *)
(*   Suspend     the iPhone app's page hidden a minute: suspend() closes   *)
(*               a live stream and it stays 'live' until shown (Wake)      *)
(*   StopLive    stopLive()                                                *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-7: onerror and probe(true) set     *)
(* retryTimer without clearing it, probe(true) arms a reconnect after a    *)
(* sign-out, and startLive()'s re-entry after a sign-out does not arm the  *)
(* offline timer.                                                          *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS MaxTimers, MaxProbes, ApplyFixes

VARIABLES started, status, es, timers, handle, probes, offlineTimer

vars == <<started, status, es, timers, handle, probes, offlineTimer>>

Statuses == {"connecting", "live", "offline", "signedout"}

TypeOK ==
  /\ started \in BOOLEAN
  /\ status \in Statuses
  /\ es \in BOOLEAN
  /\ timers \in 0..MaxTimers
  /\ handle \in BOOLEAN
  /\ handle => timers > 0
  /\ probes \in 0..MaxProbes
  /\ offlineTimer \in BOOLEAN

Init ==
  /\ started = FALSE
  /\ status = "connecting"
  /\ es = FALSE
  /\ timers = 0
  /\ handle = FALSE
  /\ probes = 0
  /\ offlineTimer = FALSE

(* clearTimeout(retryTimer): the count after it, when `n` timers are pending and `h` says the handle names one. *)
Cleared(n, h) == IF h THEN n - 1 ELSE n

Clear == timers' = Cleared(timers, handle) /\ handle' = FALSE

(* setTimeout(connect, ...) for the retry: the fix clears the old handle first. *)
SetRetry == IF ApplyFixes THEN Cleared(timers, handle) + 1 ELSE timers + 1

ArmRetry == timers' = SetRetry /\ handle' = TRUE

(* connect(): clearTimeout(retryTimer), then a new EventSource unless stopped or signed out. *)
ConnectFrom(n, h, open) ==
  /\ timers' = Cleared(n, h)
  /\ handle' = FALSE
  /\ es' = open

(* down(source): the stream closed; live goes back to connecting, and connecting arms the offline timer. *)
DownStatus == IF status = "live" THEN "connecting" ELSE status
DownOffline == IF DownStatus = "connecting" THEN TRUE ELSE offlineTimer

StartLive ==
  IF ~started
  THEN /\ started' = TRUE
       /\ status' = "connecting"
       /\ offlineTimer' = TRUE
       /\ ConnectFrom(timers, handle, TRUE)
       /\ UNCHANGED probes
  ELSE /\ status = "signedout"
       /\ UNCHANGED started
       /\ status' = "connecting"
       /\ offlineTimer' = (ApplyFixes \/ offlineTimer)
       /\ ConnectFrom(timers, handle, TRUE)
       /\ UNCHANGED probes

Wake ==
  /\ started /\ status # "signedout"
  /\ ConnectFrom(timers, handle, TRUE)
  /\ UNCHANGED <<started, status, probes, offlineTimer>>

(* A pending timer fires: the one the handle names, or an orphan (the handle then still names its own). connect()
   then clears the handle. *)
RetryFire ==
  /\ \/ handle /\ ConnectFrom(timers - 1, FALSE, started /\ status # "signedout")
     \/ timers > (IF handle THEN 1 ELSE 0) /\ ConnectFrom(timers - 1, handle, started /\ status # "signedout")
  /\ UNCHANGED <<started, status, probes, offlineTimer>>

Ready ==
  /\ es /\ status \in {"connecting", "offline"}
  /\ status' = "live"
  /\ offlineTimer' = FALSE
  /\ UNCHANGED <<started, es, timers, handle, probes>>

Error ==
  /\ es /\ status # "signedout"
  /\ SetRetry <= MaxTimers
  /\ es' = FALSE
  /\ status' = DownStatus
  /\ offlineTimer' = DownOffline
  /\ ArmRetry
  /\ UNCHANGED <<started, probes>>

Expired ==
  /\ es /\ status # "signedout"
  /\ probes < MaxProbes
  /\ es' = FALSE
  /\ status' = DownStatus
  /\ offlineTimer' = DownOffline
  /\ probes' = probes + 1
  /\ UNCHANGED <<started, timers, handle>>

(* `if (!started) return false; ... if (reconnect && !es) retryTimer = setTimeout(...)`; the fix also returns when
   signed out. *)
ProbeIn ==
  /\ probes > 0
  /\ probes' = probes - 1
  /\ IF started /\ ~es /\ ~(ApplyFixes /\ status = "signedout") /\ SetRetry <= MaxTimers
     THEN ArmRetry
     ELSE UNCHANGED <<timers, handle>>
  /\ UNCHANGED <<started, status, es, offlineTimer>>

(* A 401: signedOut() -> halt() clears the retry handle and the offline timer and closes the stream. *)
ProbeOut ==
  /\ probes > 0
  /\ probes' = probes - 1
  /\ IF started
     THEN /\ status' = "signedout"
          /\ Clear
          /\ es' = FALSE
          /\ offlineTimer' = FALSE
     ELSE UNCHANGED <<status, timers, handle, es, offlineTimer>>
  /\ UNCHANGED started

OfflineFire ==
  /\ offlineTimer
  /\ offlineTimer' = FALSE
  /\ status' = IF status = "connecting" THEN "offline" ELSE status
  /\ UNCHANGED <<started, es, timers, handle, probes>>

(* suspend(): only a live stream closes; nothing is armed, and showing the page again is Wake. *)
Suspend ==
  /\ started /\ es /\ status = "live"
  /\ es' = FALSE
  /\ UNCHANGED <<started, status, timers, handle, probes, offlineTimer>>

StopLive ==
  /\ started
  /\ started' = FALSE
  /\ status' = "connecting"
  /\ Clear
  /\ es' = FALSE
  /\ offlineTimer' = FALSE
  /\ UNCHANGED probes

Next ==
  \/ StartLive \/ Wake \/ RetryFire \/ Ready \/ Error \/ Expired
  \/ ProbeIn \/ ProbeOut \/ OfflineFire \/ Suspend \/ StopLive

Spec == Init /\ [][Next]_vars

AtMostOneRetryTimer == timers <= 1
NoTimersAfterStop == ~started => (timers = 0 /\ ~offlineTimer)
SignedOutIsQuiet == status = "signedout" => (timers = 0 /\ ~es /\ ~offlineTimer)
ConnectingHasOfflineTimer == (started /\ status = "connecting") => offlineTimer

=============================================================================
