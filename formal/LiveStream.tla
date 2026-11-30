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
(* `timers` counts pending retry timers. clearTimeout(retryTimer) clears   *)
(* only the newest handle, so a timer set over a pending one is orphaned:  *)
(* each clear takes one off the count.                                     *)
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
(*   StopLive    stopLive()                                                *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-7: onerror and probe(true) set     *)
(* retryTimer without clearing it, probe(true) arms a reconnect after a    *)
(* sign-out, and startLive()'s re-entry after a sign-out does not arm the  *)
(* offline timer.                                                          *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS MaxTimers, MaxProbes, ApplyFixes

VARIABLES started, status, es, timers, probes, offlineTimer

vars == <<started, status, es, timers, probes, offlineTimer>>

Statuses == {"connecting", "live", "offline", "signedout"}

TypeOK ==
  /\ started \in BOOLEAN
  /\ status \in Statuses
  /\ es \in BOOLEAN
  /\ timers \in 0..MaxTimers
  /\ probes \in 0..MaxProbes
  /\ offlineTimer \in BOOLEAN

Init ==
  /\ started = FALSE
  /\ status = "connecting"
  /\ es = FALSE
  /\ timers = 0
  /\ probes = 0
  /\ offlineTimer = FALSE

Clear1(n) == IF n > 0 THEN n - 1 ELSE 0

(* setTimeout(connect, ...) for the retry: the fix clears the old handle first. *)
SetRetry == IF ApplyFixes THEN Clear1(timers) + 1 ELSE timers + 1

(* connect(): clearTimeout(retryTimer), then a new EventSource unless stopped or signed out. *)
ConnectFrom(n, open) ==
  /\ timers' = Clear1(n)
  /\ es' = open

(* down(source): the stream closed; live goes back to connecting, and connecting arms the offline timer. *)
DownStatus == IF status = "live" THEN "connecting" ELSE status
DownOffline == IF DownStatus = "connecting" THEN TRUE ELSE offlineTimer

StartLive ==
  IF ~started
  THEN /\ started' = TRUE
       /\ status' = "connecting"
       /\ offlineTimer' = TRUE
       /\ ConnectFrom(timers, TRUE)
       /\ UNCHANGED probes
  ELSE /\ status = "signedout"
       /\ UNCHANGED started
       /\ status' = "connecting"
       /\ offlineTimer' = (ApplyFixes \/ offlineTimer)
       /\ ConnectFrom(timers, TRUE)
       /\ UNCHANGED probes

Wake ==
  /\ started /\ status # "signedout"
  /\ ConnectFrom(timers, TRUE)
  /\ UNCHANGED <<started, status, probes, offlineTimer>>

(* The oldest pending timer fires; connect() then clears the newest handle. *)
RetryFire ==
  /\ timers > 0
  /\ ConnectFrom(timers - 1, started /\ status # "signedout")
  /\ UNCHANGED <<started, status, probes, offlineTimer>>

Ready ==
  /\ es /\ status \in {"connecting", "offline"}
  /\ status' = "live"
  /\ offlineTimer' = FALSE
  /\ UNCHANGED <<started, es, timers, probes>>

Error ==
  /\ es /\ status # "signedout"
  /\ SetRetry <= MaxTimers
  /\ es' = FALSE
  /\ status' = DownStatus
  /\ offlineTimer' = DownOffline
  /\ timers' = SetRetry
  /\ UNCHANGED <<started, probes>>

Expired ==
  /\ es /\ status # "signedout"
  /\ probes < MaxProbes
  /\ es' = FALSE
  /\ status' = DownStatus
  /\ offlineTimer' = DownOffline
  /\ probes' = probes + 1
  /\ UNCHANGED <<started, timers>>

(* `if (!started) return false; ... if (reconnect && !es) retryTimer = setTimeout(...)`; the fix also returns when
   signed out. *)
ProbeIn ==
  /\ probes > 0
  /\ probes' = probes - 1
  /\ IF started /\ ~es /\ ~(ApplyFixes /\ status = "signedout") /\ SetRetry <= MaxTimers
     THEN timers' = SetRetry
     ELSE UNCHANGED timers
  /\ UNCHANGED <<started, status, es, offlineTimer>>

(* A 401: signedOut() -> halt() clears the retry handle and the offline timer and closes the stream. *)
ProbeOut ==
  /\ probes > 0
  /\ probes' = probes - 1
  /\ IF started
     THEN /\ status' = "signedout"
          /\ timers' = Clear1(timers)
          /\ es' = FALSE
          /\ offlineTimer' = FALSE
     ELSE UNCHANGED <<status, timers, es, offlineTimer>>
  /\ UNCHANGED started

OfflineFire ==
  /\ offlineTimer
  /\ offlineTimer' = FALSE
  /\ status' = IF status = "connecting" THEN "offline" ELSE status
  /\ UNCHANGED <<started, es, timers, probes>>

StopLive ==
  /\ started
  /\ started' = FALSE
  /\ status' = "connecting"
  /\ timers' = Clear1(timers)
  /\ es' = FALSE
  /\ offlineTimer' = FALSE
  /\ UNCHANGED probes

Next ==
  \/ StartLive \/ Wake \/ RetryFire \/ Ready \/ Error \/ Expired
  \/ ProbeIn \/ ProbeOut \/ OfflineFire \/ StopLive

Spec == Init /\ [][Next]_vars

AtMostOneRetryTimer == timers <= 1
NoTimersAfterStop == ~started => (timers = 0 /\ ~offlineTimer)
SignedOutIsQuiet == status = "signedout" => (timers = 0 /\ ~es /\ ~offlineTimer)
ConnectingHasOfflineTimer == (started /\ status = "connecting") => offlineTimer

=============================================================================
