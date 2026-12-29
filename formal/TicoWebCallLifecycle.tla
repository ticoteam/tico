----------------------- MODULE TicoWebCallLifecycle -----------------------
(***************************************************************************)
(* The web app's call session, web/src/features/calls/session.ts: prime()  *)
(* asks for the microphone and loads LiveKit, join() waits for both, asks  *)
(* the server (joinCall) and connects; leave() hangs up. `gen` is the      *)
(* session's generation: leave() bumps it, and a join() that sees a newer  *)
(* one stops. Each prime() starts a join for a new call (a press on the    *)
(* same active call returns early and is left out); a prime() may come     *)
(* while an earlier join() still awaits the microphone, the server or      *)
(* LiveKit, so each generation g keeps its own step (pc[g]) and stream     *)
(* (mic[g]), and `held` is the generation whose stream `stream` holds:     *)
(* the one teardown() stops.                                               *)
(*                                                                         *)
(* Promises: after a sign-out nothing of the call is left (no room, no     *)
(* microphone: NoCallAfterSignOut); the microphone is on only for the      *)
(* current call (NoLeakedMicTrack); the server thinks this person joined   *)
(* only while the current call holds them (NoGhostOnServer); a failed      *)
(* LiveKit load is not kept, so the next call can load it                  *)
(* (NoPoisonedLoader).                                                     *)
(*                                                                         *)
(*   Prime        prime() then join(): hang up any call, gen += 1,         *)
(*                getUserMedia asked, phase joining                        *)
(*   MicGranted   the getUserMedia promise resolves (the fix's .then keeps *)
(*                a current stream and stops a stale one)                  *)
(*   JoinAfterMic join(): `await m` returns (main: `stream = await m`)     *)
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

Gens == 1..MaxGen

VARIABLES phase, gen, pc, mic, held, server, inRoom, signedOut, loading

vars == <<phase, gen, pc, mic, held, server, inRoom, signedOut, loading>>

TypeOK ==
  /\ phase \in {"idle", "joining", "live", "ended"}
  /\ gen \in 0..MaxGen
  /\ pc \in [Gens -> {"none", "mic", "server", "connect"}]
  /\ mic \in [Gens -> {"none", "pending", "on", "stopped"}]
  /\ held \in 0..MaxGen
  /\ server \subseteq Gens
  /\ inRoom \in BOOLEAN
  /\ signedOut \in BOOLEAN
  /\ loading \in {"none", "rejected"}

Init ==
  /\ phase = "idle" /\ gen = 0 /\ pc = [g \in Gens |-> "none"] /\ mic = [g \in Gens |-> "none"]
  /\ held = 0 /\ server = {} /\ inRoom = FALSE /\ signedOut = FALSE /\ loading = "none"

Active == phase \in {"joining", "live"}

(* gen += 1 and teardown(): out of the room, the held stream stopped (one still pending is not held yet). The server
   is told when the call was live; the fix tells it whenever it was joined there (joinedOnServer). *)
TornDown == IF held # 0 /\ mic[held] = "on" THEN [mic EXCEPT ![held] = "stopped"] ELSE mic

Hangup ==
  /\ gen' = gen + 1
  /\ held' = 0
  /\ inRoom' = FALSE
  /\ server' = IF phase = "live" \/ ApplyFixes THEN server \ {gen} ELSE server

(* gen + 1 < MaxGen: the bound leaves room for the hang-up that ends the last call. *)
Prime ==
  /\ ~signedOut /\ gen + 1 < MaxGen
  /\ Hangup
  /\ mic' = [TornDown EXCEPT ![gen + 1] = "pending"]
  /\ phase' = "joining"
  /\ pc' = [pc EXCEPT ![gen + 1] = "mic"]
  /\ UNCHANGED <<signedOut, loading>>

MicGranted(g) ==
  /\ mic[g] = "pending"
  /\ IF ApplyFixes
     THEN IF g = gen THEN mic' = [mic EXCEPT ![g] = "on"] /\ held' = g
                     ELSE mic' = [mic EXCEPT ![g] = "stopped"] /\ UNCHANGED held
     ELSE mic' = [mic EXCEPT ![g] = "on"] /\ UNCHANGED held
  /\ UNCHANGED <<phase, gen, pc, server, inRoom, signedOut, loading>>

(* The fix checks gen after the microphone and stops a stale stream; main assigns `stream` whatever gen says. *)
JoinAfterMic(g) ==
  /\ pc[g] = "mic" /\ mic[g] \in {"on", "stopped"}
  /\ IF ApplyFixes /\ g # gen
     THEN /\ pc' = [pc EXCEPT ![g] = "none"]
          /\ mic' = [mic EXCEPT ![g] = "stopped"]
          /\ UNCHANGED held
     ELSE /\ pc' = [pc EXCEPT ![g] = "server"]
          /\ held' = g
          /\ UNCHANGED mic
  /\ UNCHANGED <<phase, gen, server, inRoom, signedOut, loading>>

(* `const j = await joinCall(callId); if (g !== gen) return;` the server has the join either way; the fix tells it
   the overtaken join left. *)
ServerJoined(g) ==
  /\ pc[g] = "server"
  /\ IF g # gen
     THEN /\ pc' = [pc EXCEPT ![g] = "none"]
          /\ server' = IF ApplyFixes THEN server ELSE server \cup {g}
     ELSE /\ pc' = [pc EXCEPT ![g] = "connect"]
          /\ server' = server \cup {g}
  /\ UNCHANGED <<phase, gen, mic, held, inRoom, signedOut, loading>>

(* r.connect() and publishTrack: `if (g !== gen) return void r.disconnect()`, else live. *)
Connected(g) ==
  /\ pc[g] = "connect"
  /\ pc' = [pc EXCEPT ![g] = "none"]
  /\ IF g # gen
     THEN UNCHANGED <<phase, inRoom>>
     ELSE phase' = "live" /\ inRoom' = TRUE
  /\ UNCHANGED <<gen, mic, held, server, signedOut, loading>>

Leave ==
  /\ Active
  /\ Hangup /\ mic' = TornDown
  /\ phase' = "ended"
  /\ UNCHANGED <<pc, signedOut, loading>>

SignOut ==
  /\ ~signedOut
  /\ signedOut' = TRUE
  /\ IF ApplyFixes /\ Active
     THEN Hangup /\ mic' = TornDown /\ phase' = "ended"
     ELSE UNCHANGED <<phase, gen, mic, held, server, inRoom>>
  /\ UNCHANGED <<pc, loading>>

(* loading ??= import(...): main keeps the rejected promise; the fix clears `loading` on a rejection. *)
LoadFail ==
  /\ loading = "none"
  /\ loading' = IF ApplyFixes THEN "none" ELSE "rejected"
  /\ UNCHANGED <<phase, gen, pc, mic, held, server, inRoom, signedOut>>

Next ==
  \/ Prime \/ Leave \/ SignOut \/ LoadFail
  \/ \E g \in Gens : MicGranted(g) \/ JoinAfterMic(g) \/ ServerJoined(g) \/ Connected(g)

Spec == Init /\ [][Next]_vars

Current(g) == Active /\ g = gen

NoCallAfterSignOut == signedOut => (~inRoom /\ \A g \in Gens : mic[g] # "on")
NoLeakedMicTrack == \A g \in Gens : mic[g] = "on" => Current(g)
NoGhostOnServer == \A g \in server : Current(g)
NoPoisonedLoader == loading # "rejected"

=============================================================================
