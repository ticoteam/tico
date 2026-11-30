----------------------- MODULE TicoWebCallLifecycle -----------------------
(***************************************************************************)
(* The web app's call session, web/src/features/calls/session.ts: prime()  *)
(* asks for the microphone and loads LiveKit, join() waits for both, asks  *)
(* the server (joinCall) and connects; leave() hangs up. `gen` is the      *)
(* session's generation: leave() bumps it, and a join() that sees a newer  *)
(* one stops.                                                              *)
(*                                                                         *)
(* Promises: after a sign-out nothing of the call is left (no room, no     *)
(* microphone: NoCallAfterSignOut); the microphone is on only for the      *)
(* current call (NoLeakedMicTrack); the server thinks this person joined   *)
(* only while the current call holds them (NoGhostOnServer); a failed      *)
(* LiveKit load is not kept, so the next call can load it                  *)
(* (NoPoisonedLoader).                                                     *)
(*                                                                         *)
(*   Prime        prime() then join(): getUserMedia asked, phase joining   *)
(*   MicGranted   the getUserMedia promise resolves                        *)
(*   JoinAfterMic join(): `stream = await m` returns                       *)
(*   ServerJoined join(): `await joinCall(callId)` returns                 *)
(*   Connected    join(): r.connect() and publishTrack done: live          *)
(*   Leave        leave(): gen += 1, teardown(), leaveCall if it was live  *)
(*   SignOut      the session expires (401, stream status 'signed-out')    *)
(*   LoadFail     import('livekit-client') rejects                         *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-7: a sign-out leaves the call up,  *)
(* join() does not check gen after the microphone and prime() does not     *)
(* stop a stale stream, an overtaken joinCall is not undone and leave()    *)
(* during 'joining' does not tell the server, and loadLiveKit() keeps a    *)
(* rejected promise.                                                       *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS MaxGen, ApplyFixes

VARIABLES phase, gen, jg, jpc, mic, serverJoined, inRoom, signedOut, loading

vars == <<phase, gen, jg, jpc, mic, serverJoined, inRoom, signedOut, loading>>

TypeOK ==
  /\ phase \in {"idle", "joining", "live", "ended"}
  /\ gen \in 0..MaxGen
  /\ jg \in 0..MaxGen
  /\ jpc \in {"none", "mic", "server", "connect"}
  /\ mic \in {"none", "pending", "on", "stopped"}
  /\ serverJoined \in BOOLEAN
  /\ inRoom \in BOOLEAN
  /\ signedOut \in BOOLEAN
  /\ loading \in {"none", "rejected"}

Init ==
  /\ phase = "idle" /\ gen = 0 /\ jg = 0 /\ jpc = "none" /\ mic = "none"
  /\ serverJoined = FALSE /\ inRoom = FALSE /\ signedOut = FALSE /\ loading = "none"

Prime ==
  /\ phase \in {"idle", "ended"} /\ ~signedOut /\ gen < MaxGen /\ jpc = "none"
  /\ mic \in {"none", "stopped"}
  /\ gen' = gen + 1 /\ jg' = gen + 1
  /\ phase' = "joining" /\ jpc' = "mic" /\ mic' = "pending"
  /\ UNCHANGED <<serverJoined, inRoom, signedOut, loading>>

(* The fix: prime()'s stale-generation cleanup stops a stream that arrives for an abandoned call. *)
MicGranted ==
  /\ mic = "pending"
  /\ mic' = IF ApplyFixes /\ jg # gen THEN "stopped" ELSE "on"
  /\ UNCHANGED <<phase, gen, jg, jpc, serverJoined, inRoom, signedOut, loading>>

JoinAfterMic ==
  /\ jpc = "mic" /\ mic \in {"on", "stopped"}
  /\ IF jg # gen /\ (ApplyFixes \/ mic = "stopped")
     THEN /\ jpc' = "none"
          /\ mic' = "stopped"
     ELSE /\ jpc' = "server"
          /\ UNCHANGED mic
  /\ UNCHANGED <<phase, gen, jg, serverJoined, inRoom, signedOut, loading>>

(* `const j = await joinCall(callId); if (g !== gen) return;` the fix tells the server it left again. *)
ServerJoined ==
  /\ jpc = "server"
  /\ IF jg # gen
     THEN /\ jpc' = "none"
          /\ serverJoined' = ~ApplyFixes
          /\ mic' = IF ApplyFixes THEN "stopped" ELSE mic
     ELSE /\ jpc' = "connect"
          /\ serverJoined' = TRUE
          /\ UNCHANGED mic
  /\ UNCHANGED <<phase, gen, jg, inRoom, signedOut, loading>>

Connected ==
  /\ jpc = "connect"
  /\ jpc' = "none"
  /\ IF jg # gen
     THEN (* if (g !== gen) return void r.disconnect() *)
          /\ UNCHANGED <<phase, inRoom>>
          /\ serverJoined' = IF ApplyFixes THEN FALSE ELSE serverJoined
          /\ mic' = IF ApplyFixes THEN "stopped" ELSE mic
     ELSE /\ phase' = "live" /\ inRoom' = TRUE
          /\ UNCHANGED <<serverJoined, mic>>
  /\ UNCHANGED <<gen, jg, signedOut, loading>>

(* gen += 1; teardown() stops the stream it holds (one still pending is not held yet); leaveCall when it was live,
   and with the fix whenever the server was joined (joinedOnServer). *)
Hangup ==
  /\ gen' = gen + 1
  /\ mic' = IF mic = "on" THEN "stopped" ELSE mic
  /\ inRoom' = FALSE
  /\ phase' = "ended"
  /\ serverJoined' = IF phase = "live" \/ ApplyFixes THEN FALSE ELSE serverJoined

Leave ==
  /\ phase \in {"joining", "live"} /\ gen < MaxGen
  /\ Hangup
  /\ UNCHANGED <<jg, jpc, signedOut, loading>>

SignOut ==
  /\ ~signedOut
  /\ signedOut' = TRUE
  /\ IF ApplyFixes /\ phase \in {"joining", "live"} /\ gen < MaxGen
     THEN Hangup
     ELSE UNCHANGED <<phase, gen, mic, serverJoined, inRoom>>
  /\ UNCHANGED <<jg, jpc, loading>>

(* loading ??= import(...): main keeps the rejected promise; the fix clears `loading` on a rejection. *)
LoadFail ==
  /\ loading = "none"
  /\ loading' = IF ApplyFixes THEN "none" ELSE "rejected"
  /\ UNCHANGED <<phase, gen, jg, jpc, mic, serverJoined, inRoom, signedOut>>

Next == Prime \/ MicGranted \/ JoinAfterMic \/ ServerJoined \/ Connected \/ Leave \/ SignOut \/ LoadFail

Spec == Init /\ [][Next]_vars

Current == phase \in {"joining", "live"} /\ jg = gen

NoCallAfterSignOut == signedOut => (~inRoom /\ mic # "on")
NoLeakedMicTrack == mic = "on" => Current
NoGhostOnServer == serverJoined => Current
NoPoisonedLoader == loading # "rejected"

=============================================================================
