------------------------ MODULE TicoMeetCallAccess ------------------------
(***************************************************************************)
(* Who is in a Tico Meet call's LiveKit room, and the call's recorder:     *)
(* backend/modules/channels/calls/calls.py (join, leave, _keep_to_thread   *)
(* on an access change, drop_pending -> _remove_from_room, start_call ->   *)
(* begin_media, end_call).                                                 *)
(*                                                                         *)
(* One participant. `left`, `removed` and `mediaRemoved` are the row's     *)
(* left_at, removed_at and media_removed_at; `inRoom` is the LiveKit       *)
(* connection, which the client reopens by itself with its token while     *)
(* its row is neither left nor removed.                                    *)
(*                                                                         *)
(* Promises: a person without access who is still in the room is one       *)
(* drop_pending will remove (RevokedParticipantIsEjected); a person who    *)
(* rejoined is never removed by a stale sweep (NoEjectOfAllowedMember);    *)
(* an ended call has no recorder (NoZombieRecorder) and a live one at most *)
(* one (AtMostOneRecorder).                                                *)
(*                                                                         *)
(*   Join / Leave / Reconnect   join_call, leave_call, LiveKit's reconnect *)
(*   Revoke / Regrant           access lost (_keep_to_thread) / given back *)
(*   DropRead                   drop_pending's read of pending departures  *)
(*   DropCheck / DropRemove     _remove_from_room: the row re-check, then  *)
(*                              media.remove and the media_removed_at write *)
(*   StartCall / Replay         start_call, and its idempotent replay      *)
(*   RecorderUp                 begin_media's start_recorder() returns      *)
(*   EndCall                    end_call: the recorders it knows stop      *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-6: _remove_from_room does not      *)
(* re-check left/removed before media.remove (the fix re-checks under the  *)
(* participant's call_lock, which a rejoin also takes, so no join commits  *)
(* between the check and media.remove), _keep_to_thread leaves             *)
(* media_removed_at set, a replayed start_call begins media again, and     *)
(* begin_media does not re-check the call after start_recorder().         *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS MaxRecorders, ApplyFixes

VARIABLES allowed, left, removed, mediaRemoved, inRoom, dropPc, kickedAllowed,
          call, starting, recorders

vars == <<allowed, left, removed, mediaRemoved, inRoom, dropPc, kickedAllowed, call, starting, recorders>>

Room == <<allowed, left, removed, mediaRemoved, inRoom, dropPc, kickedAllowed>>
Rec == <<call, starting, recorders>>

TypeOK ==
  /\ allowed \in BOOLEAN /\ left \in BOOLEAN /\ removed \in BOOLEAN
  /\ mediaRemoved \in BOOLEAN /\ inRoom \in BOOLEAN
  /\ dropPc \in {"idle", "removing", "calling"}
  /\ kickedAllowed \in BOOLEAN
  /\ call \in {"none", "live", "ended"}
  /\ starting \in 0..MaxRecorders
  /\ recorders \in 0..MaxRecorders

Init ==
  /\ allowed = TRUE /\ left = TRUE /\ removed = FALSE /\ mediaRemoved = TRUE /\ inRoom = FALSE
  /\ dropPc = "idle" /\ kickedAllowed = FALSE
  /\ call = "none" /\ starting = 0 /\ recorders = 0

(* ON CONFLICT DO UPDATE SET left_at=NULL,removed_at=NULL,media_removed_at=NULL,in_call=1. join_call asks only that
   the thread is readable, whatever the row says; the fix's call_lock holds it off while a removal is out. *)
Join ==
  /\ allowed /\ call = "live"
  /\ ApplyFixes => dropPc # "calling"
  /\ left' = FALSE /\ removed' = FALSE /\ mediaRemoved' = FALSE /\ inRoom' = TRUE
  /\ UNCHANGED <<allowed, dropPc, kickedAllowed>> /\ UNCHANGED Rec

Leave ==
  /\ ~left
  /\ left' = TRUE /\ mediaRemoved' = FALSE
  /\ UNCHANGED <<allowed, removed, inRoom, dropPc, kickedAllowed>> /\ UNCHANGED Rec

Reconnect ==
  /\ ~inRoom /\ ~left /\ ~removed /\ call = "live"
  /\ inRoom' = TRUE
  /\ UNCHANGED <<allowed, left, removed, mediaRemoved, dropPc, kickedAllowed>> /\ UNCHANGED Rec

(* SET removed_at=?,in_call=0 ... AND left_at IS NULL AND removed_at IS NULL; the fix also sets media_removed_at=NULL *)
Revoke ==
  /\ allowed
  /\ allowed' = FALSE
  /\ IF ~left /\ ~removed
     THEN /\ removed' = TRUE
          /\ mediaRemoved' = IF ApplyFixes THEN FALSE ELSE mediaRemoved
     ELSE UNCHANGED <<removed, mediaRemoved>>
  /\ UNCHANGED <<left, inRoom, dropPc, kickedAllowed>> /\ UNCHANGED Rec

Regrant ==
  /\ ~allowed
  /\ allowed' = TRUE
  /\ UNCHANGED <<left, removed, mediaRemoved, inRoom, dropPc, kickedAllowed>> /\ UNCHANGED Rec

(* SELECT actor ... WHERE media_removed_at IS NULL AND (left_at IS NOT NULL OR removed_at IS NOT NULL) *)
DropRead ==
  /\ dropPc = "idle" /\ ~mediaRemoved /\ (left \/ removed)
  /\ dropPc' = "removing"
  /\ UNCHANGED <<allowed, left, removed, mediaRemoved, inRoom, kickedAllowed>> /\ UNCHANGED Rec

(* The fix takes call_lock and re-reads the row: a participant who rejoined since is left alone. *)
DropCheck ==
  /\ dropPc = "removing"
  /\ dropPc' = IF ApplyFixes /\ ~(left \/ removed) THEN "idle" ELSE "calling"
  /\ UNCHANGED <<allowed, left, removed, mediaRemoved, inRoom, kickedAllowed>> /\ UNCHANGED Rec

(* media.remove(room, actor), then UPDATE ... SET media_removed_at=? (the fix: only while the row is that departure). *)
DropRemove ==
  /\ dropPc = "calling"
  /\ dropPc' = "idle"
  /\ inRoom' = FALSE
  /\ mediaRemoved' = IF ApplyFixes THEN (mediaRemoved \/ left \/ removed) ELSE TRUE
  /\ kickedAllowed' = (kickedAllowed \/ (inRoom /\ ~left /\ ~removed))
  /\ UNCHANGED <<allowed, left, removed>> /\ UNCHANGED Rec

StartCall ==
  /\ call = "none"
  /\ call' = "live" /\ starting' = 1
  /\ UNCHANGED recorders /\ UNCHANGED Room

(* The same Idempotency-Key again: main calls begin_media() a second time; the fix skips it on a replay. *)
Replay ==
  /\ call = "live" /\ ~ApplyFixes /\ starting + recorders < MaxRecorders
  /\ starting' = starting + 1
  /\ UNCHANGED <<call, recorders>> /\ UNCHANGED Room

(* start_recorder() returned; the fix stops it again when the call ended meanwhile. *)
RecorderUp ==
  /\ starting > 0
  /\ starting' = starting - 1
  /\ recorders' = IF ApplyFixes /\ call # "live" THEN recorders ELSE recorders + 1
  /\ UNCHANGED call /\ UNCHANGED Room

EndCall ==
  /\ call = "live"
  /\ call' = "ended" /\ recorders' = 0
  /\ UNCHANGED starting /\ UNCHANGED Room

Next ==
  \/ Join \/ Leave \/ Reconnect \/ Revoke \/ Regrant \/ DropRead \/ DropCheck \/ DropRemove
  \/ StartCall \/ Replay \/ RecorderUp \/ EndCall

Spec == Init /\ [][Next]_vars

RevokedParticipantIsEjected == (~allowed /\ inRoom) => ((left \/ removed) /\ (~mediaRemoved \/ dropPc # "idle"))
NoEjectOfAllowedMember == ~kickedAllowed
NoZombieRecorder == call = "ended" => recorders = 0
AtMostOneRecorder == recorders <= 1

=============================================================================
