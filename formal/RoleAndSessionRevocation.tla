---------------------- MODULE RoleAndSessionRevocation ----------------------
(***************************************************************************)
(* What one person may still do after their role or sign-in is taken      *)
(* away: backend/auth.py (validate_identity, fresh_identity,               *)
(* authenticate's assistant fallback, tico_principal), the owner and Admin *)
(* routes that write under the store's lock (access_routes.py,             *)
(* people_routes.py, groups.py, app_view.py), the live event stream        *)
(* (events.py) and webhook delivery (webhook_delivery.py, access.leave).   *)
(*                                                                         *)
(* One person. `role` and `standing` are what the database says now: the  *)
(* owner (access.load_owner), an Admin, or a member; signed in normally,   *)
(* sign-in turned off, or left. `reqRole` is the role a request computed   *)
(* when it began, before it waited for the write lock.                     *)
(*                                                                         *)
(* Promises: a write gated on owner or Admin commits only while the person *)
(* is owner or Admin now (NoStaleRoleEscalation); a person whose sign-in   *)
(* is off writes nothing because they were the owner when the request     *)
(* began (NoSuspendedOwnerBypass); an Assistant turn for a person who left *)
(* or was turned off acts for no one (NoAssistantReElevation); the live    *)
(* stream and webhooks deliver nothing to a person after revocation        *)
(* (NoPostRevocationStreamDelivery, NoPostRevocationWebhookDelivery).      *)
(*                                                                         *)
(*   Demote / Promote        an Admin made a member / a member made Admin *)
(*   HandOver                owner transfer: the owner becomes an Admin    *)
(*   TurnOff / Leave / Restore  sign-in off (never the live owner), left, *)
(*                           sign-in back on; with the fix the first two   *)
(*                           also pause the person's webhooks and cancel   *)
(*                           their queued sends (access.leave)             *)
(*   ReqStart / ReqCommit    a privileged route: the role read at the     *)
(*                           start, then validate_identity and the admin  *)
(*                           gate under the write lock                     *)
(*   TurnStart / TurnCall    an Assistant turn for the person, and one of *)
(*                           its tool calls (authenticate, tico_principal) *)
(*   StreamOpen              the event stream's first sign-in check       *)
(*   StreamCheck / StreamRead / StreamExpire  main: the cached re-check,   *)
(*                           the change read in its own transaction, and   *)
(*                           the 5 s cache running out                     *)
(*   StreamTick              the fix: check and read in one snapshot       *)
(*   Enqueue / Deliver       a webhook send queued for the person's        *)
(*                           endpoint, and its delivery                    *)
(*                                                                         *)
(* Left out: which rows a delivery shows (view_for, the calendar filter)   *)
(* and the owner marked as left, which the fix refuses in person_update.   *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-16: the privileged routes gate on  *)
(* the role read at the start, validate_identity lets a request that began *)
(* as owner past a sign-in that is off, a gone person's Assistant turn     *)
(* falls back to acting as the Assistant bot, the stream re-checks only    *)
(* every 5 s and in another transaction than its read, and leaving keeps   *)
(* the person's webhooks on and delivers what was queued.                  *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS MaxSends, ApplyFixes

VARIABLES role, standing, reqPc, reqRole, turn, stream, hook, sends,
          escalated, bypassed, reElevated, streamLeak, hookLeak

vars == <<role, standing, reqPc, reqRole, turn, stream, hook, sends,
          escalated, bypassed, reElevated, streamLeak, hookLeak>>

Who == <<role, standing>>
Req == <<reqPc, reqRole>>
Watch == <<escalated, bypassed, reElevated, streamLeak, hookLeak>>

Revoked == standing # "ok"
Privileged(r) == r \in {"owner", "admin"}

TypeOK ==
  /\ role \in {"owner", "admin", "member"}
  /\ standing \in {"ok", "off", "left"}
  /\ reqPc \in {"idle", "waiting"}
  /\ reqRole \in {"owner", "admin", "member"}
  /\ turn \in {"none", "running"}
  /\ stream \in {"closed", "open", "checked"}
  /\ hook \in {"on", "off"}
  /\ sends \in 0..MaxSends
  /\ escalated \in BOOLEAN /\ bypassed \in BOOLEAN /\ reElevated \in BOOLEAN
  /\ streamLeak \in BOOLEAN /\ hookLeak \in BOOLEAN

Init ==
  /\ role = "owner" /\ standing = "ok"
  /\ reqPc = "idle" /\ reqRole = "member"
  /\ turn = "none" /\ stream = "closed" /\ hook = "on" /\ sends = 0
  /\ escalated = FALSE /\ bypassed = FALSE /\ reElevated = FALSE
  /\ streamLeak = FALSE /\ hookLeak = FALSE

Demote ==
  /\ role = "admin"
  /\ role' = "member"
  /\ UNCHANGED <<standing, turn, stream, hook, sends>> /\ UNCHANGED Req /\ UNCHANGED Watch

Promote ==
  /\ role = "member"
  /\ role' = "admin"
  /\ UNCHANGED <<standing, turn, stream, hook, sends>> /\ UNCHANGED Req /\ UNCHANGED Watch

HandOver ==
  /\ role = "owner"
  /\ role' = "admin"
  /\ UNCHANGED <<standing, turn, stream, hook, sends>> /\ UNCHANGED Req /\ UNCHANGED Watch

(* Nobody turns the live owner's sign-in off (access.edit_person). The fix pauses the person's endpoints and
   cancels their queued sends in the same write. *)
TurnOff ==
  /\ standing = "ok" /\ role # "owner"
  /\ standing' = "off"
  /\ hook' = IF ApplyFixes THEN "off" ELSE hook
  /\ sends' = IF ApplyFixes THEN 0 ELSE sends
  /\ UNCHANGED <<role, turn, stream>> /\ UNCHANGED Req /\ UNCHANGED Watch

Leave ==
  /\ standing # "left" /\ role # "owner"
  /\ standing' = "left"
  /\ hook' = IF ApplyFixes THEN "off" ELSE hook
  /\ sends' = IF ApplyFixes THEN 0 ELSE sends
  /\ UNCHANGED <<role, turn, stream>> /\ UNCHANGED Req /\ UNCHANGED Watch

(* Sign-in turned back on. Endpoints the fix paused stay paused until their maker turns them on. *)
Restore ==
  /\ standing = "off"
  /\ standing' = "ok"
  /\ UNCHANGED <<role, turn, stream, hook, sends>> /\ UNCHANGED Req /\ UNCHANGED Watch

(* The request's identity, read before it queues for the write lock: it passes the admin gate as it is now. *)
ReqStart ==
  /\ reqPc = "idle" /\ standing = "ok" /\ Privileged(role)
  /\ reqPc' = "waiting" /\ reqRole' = role
  /\ UNCHANGED Who /\ UNCHANGED <<turn, stream, hook, sends>> /\ UNCHANGED Watch

(* Under the lock. Main: validate_identity refuses a left person, and a person whose sign-in is off unless the
   request began as owner; the admin gate reads the start's role. The fix: fresh_identity reads the role again and
   validate_identity asks access.load_owner who the owner is now. A refused request writes nothing. *)
ReqCommit ==
  /\ reqPc = "waiting"
  /\ LET live == IF ApplyFixes THEN role ELSE reqRole
         passes == /\ standing # "left"
                   /\ (standing = "off" => live = "owner")
                   /\ Privileged(live)
     IN /\ escalated' = (escalated \/ (passes /\ ~Privileged(role)))
        /\ bypassed' = (bypassed \/ (passes /\ standing = "off"))
  /\ reqPc' = "idle"
  /\ UNCHANGED reqRole /\ UNCHANGED Who /\ UNCHANGED <<turn, stream, hook, sends>>
  /\ UNCHANGED <<reElevated, streamLeak, hookLeak>>

TurnStart ==
  /\ turn = "none" /\ standing = "ok"
  /\ turn' = "running"
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<stream, hook, sends>> /\ UNCHANGED Watch

(* A tool call of the turn. Main: assistant_principal finds no one to act for and authenticate keeps the
   bot:assistant identity, and tico_principal asks only that the person is on the roster; either way the call
   acts. The fix refuses it (403) and the turn has no one to act for. *)
TurnCall ==
  /\ turn = "running"
  /\ IF ApplyFixes /\ Revoked
     THEN /\ turn' = "none" /\ UNCHANGED reElevated
     ELSE /\ reElevated' = (reElevated \/ Revoked) /\ UNCHANGED turn
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<stream, hook, sends>>
  /\ UNCHANGED <<escalated, bypassed, streamLeak, hookLeak>>

StreamOpen ==
  /\ stream = "closed" /\ standing = "ok"
  /\ stream' = "open"
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<turn, hook, sends>> /\ UNCHANGED Watch

(* Main: the sign-in re-check, in its own transaction; a pass is trusted for 5 s. *)
StreamCheck ==
  /\ ~ApplyFixes /\ stream = "open"
  /\ stream' = IF Revoked THEN "closed" ELSE "checked"
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<turn, hook, sends>> /\ UNCHANGED Watch

(* Main: read_in sends the new changes on the strength of the last pass. *)
StreamRead ==
  /\ stream = "checked"
  /\ streamLeak' = (streamLeak \/ Revoked)
  /\ UNCHANGED stream
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<turn, hook, sends>>
  /\ UNCHANGED <<escalated, bypassed, reElevated, hookLeak>>

StreamExpire ==
  /\ stream = "checked"
  /\ stream' = "open"
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<turn, hook, sends>> /\ UNCHANGED Watch

(* The fix: the check and read_in share one BEGIN snapshot, so a revocation is seen by the read it precedes. *)
StreamTick ==
  /\ ApplyFixes /\ stream = "open"
  /\ stream' = IF Revoked THEN "closed" ELSE "open"
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<turn, hook, sends>> /\ UNCHANGED Watch

Enqueue ==
  /\ hook = "on" /\ sends < MaxSends
  /\ sends' = sends + 1
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<turn, stream, hook>> /\ UNCHANGED Watch

(* Main posts what was queued. The fix re-checks the maker's standing first and cancels the send when it fails. *)
Deliver ==
  /\ sends > 0
  /\ sends' = sends - 1
  /\ hookLeak' = (hookLeak \/ (Revoked /\ ~ApplyFixes))
  /\ UNCHANGED Who /\ UNCHANGED Req /\ UNCHANGED <<turn, stream, hook>>
  /\ UNCHANGED <<escalated, bypassed, reElevated, streamLeak>>

Next ==
  \/ Demote \/ Promote \/ HandOver \/ TurnOff \/ Leave \/ Restore
  \/ ReqStart \/ ReqCommit \/ TurnStart \/ TurnCall
  \/ StreamOpen \/ StreamCheck \/ StreamRead \/ StreamExpire \/ StreamTick
  \/ Enqueue \/ Deliver

Spec == Init /\ [][Next]_vars

NoStaleRoleEscalation == ~escalated
NoSuspendedOwnerBypass == ~bypassed
NoAssistantReElevation == ~reElevated
NoPostRevocationStreamDelivery == ~streamLeak
NoPostRevocationWebhookDelivery == ~hookLeak

=============================================================================
