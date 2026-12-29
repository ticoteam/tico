-------------------- MODULE DesktopShellAndCallLifecycle --------------------
(***************************************************************************)
(* The desktop app's one window and its small call window                  *)
(* (desktop/src/main/shell.ts, callWindow.ts) and the page's view of the   *)
(* call window (web/src/desktop/index.ts). Three parts that share only     *)
(* the quit:                                                               *)
(*                                                                         *)
(* The call window. One company with a small call window. Its page may     *)
(* hold unsent writes (web/src/data/held.ts), whose beforeunload asks to   *)
(* stay; Electron then cancels a close() silently unless                   *)
(* 'will-prevent-unload' is prevented. The company page keeps `rId` and    *)
(* `rOpen` (callWin in index.ts) from the 'open'/'closed' events the main  *)
(* process sends (`inbox`, in order) and the reply to its open() call      *)
(* (`pending`), which comes after those events.                            *)
(*                                                                         *)
(*   OpenCall     openCallWindow(id): callWin.id = id, then the main       *)
(*                process's open(): a window already out is replaced       *)
(*   Deliver      the page's onState listener reads the next event         *)
(*   Reply        `await t.callWindow.open(id)` returns                    *)
(*   HoldWrite    the call page holds a write (its beforeunload asks)      *)
(*   SendWrites   the held writes are sent                                 *)
(*   Leave        Leave the call: CallWindow.close('closed')               *)
(*   Remove       Shell.remove(): the call window goes, then the session   *)
(*                is cleared (signingOut is the same without the clear)    *)
(*   Quit         app.quit() / quitAndInstall(): before-quit, then every   *)
(*                window closes                                            *)
(*                                                                         *)
(* The Cannot reach page (the local view). `localPage` is what it has      *)
(* loaded: while it is unreachable.html its `online` handler can call      *)
(* local:retry, even hidden.                                               *)
(*                                                                         *)
(*   LoadFails    did-fail-load on the active company: Cannot reach shows  *)
(*   Recovers     did-finish-load (a quiet retry): hideLocal()             *)
(*   Unload       unloadExtra() unloads the company (it is not on screen)  *)
(*   Show         the company is shown again and loads where it was        *)
(*   Online       the page's window 'online' event: retryLocal()           *)
(*                                                                         *)
(* The server check on Add company (Shell.addServer): its 8 second         *)
(* checkServer() await, and the person leaving the page meanwhile.         *)
(*                                                                         *)
(*   StartAdd     "Use a server address": the check starts                 *)
(*   LeavePage    showLocal / hideLocal / cancelLocal / switchTo           *)
(*   CheckAnswers checkServer() returns a healthy server                   *)
(*                                                                         *)
(* Promises: no call window outlives its company's removal                 *)
(* (NoZombieCallWindow); the page shows the call that is out once the      *)
(* messages settle (RendererCallIdParity); nothing reloads a company that  *)
(* is not failing (NoUnsolicitedReloadOfLiveCompany); an add the person    *)
(* left never adds its server (CancelledAddNeverCommits); a quit never     *)
(* stops half way with a call window still up (NoLatchedQuitWithLiveCall). *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-18: close() is used where a page   *)
(* can hold it, a same-company replacement sends 'closed' before 'open'    *)
(* and the page does not re-apply its id, hideLocal() only hides the page, *)
(* retryLocal() reads a hidden page's state, and addServer() adds whatever *)
(* the page did meanwhile.                                                 *)
(*                                                                         *)
(* Left out: more than one company (another company's replacement is the   *)
(* same as Leave for the old one), the dialog of the window's own close    *)
(* button, and timing beyond the order of steps.                           *)
(***************************************************************************)
EXTENDS Naturals, Sequences

CONSTANTS MaxCalls, MaxGen, ApplyFixes

Calls == 1..MaxCalls

VARIABLES
  company, win, holds, mainCall, rId, rOpen, inbox, pending, nextCall, quitting,
  failed, loaded, localVisible, localPage, unsolicited,
  addPhase, addGen, localGen, added, cancelledAdd

callVars == <<company, win, holds, mainCall, rId, rOpen, inbox, pending, nextCall, quitting>>
localVars == <<failed, loaded, localVisible, localPage, unsolicited>>
addVars == <<addPhase, addGen, localGen, added, cancelledAdd>>
vars == <<callVars, localVars, addVars>>

(* Each part's steps leave the other parts as they are. *)
CallOnly == UNCHANGED <<localVars, addVars>>
LocalOnly == UNCHANGED <<callVars, addVars>>
AddOnly == UNCHANGED <<callVars, localVars>>

TypeOK ==
  /\ company \in {"present", "removed"}
  /\ win \in {"none", "open"}
  /\ holds \in BOOLEAN
  /\ mainCall \in 0..MaxCalls
  /\ rId \in 0..MaxCalls
  /\ rOpen \in BOOLEAN
  /\ inbox \in Seq({"open", "closed"})
  /\ pending \in 0..MaxCalls
  /\ nextCall \in 1..(MaxCalls + 1)
  /\ quitting \in BOOLEAN
  /\ failed \in BOOLEAN
  /\ loaded \in BOOLEAN
  /\ localVisible \in BOOLEAN
  /\ localPage \in {"blank", "unreachable"}
  /\ unsolicited \in BOOLEAN
  /\ addPhase \in {"idle", "checking", "done"}
  /\ addGen \in 0..MaxGen
  /\ localGen \in 0..MaxGen
  /\ added \in BOOLEAN
  /\ cancelledAdd \in BOOLEAN

Init ==
  /\ company = "present" /\ win = "none" /\ holds = FALSE /\ mainCall = 0
  /\ rId = 0 /\ rOpen = FALSE /\ inbox = <<>> /\ pending = 0 /\ nextCall = 1 /\ quitting = FALSE
  /\ failed = FALSE /\ loaded = TRUE /\ localVisible = FALSE /\ localPage = "blank" /\ unsolicited = FALSE
  /\ addPhase = "idle" /\ addGen = 0 /\ localGen = 0 /\ added = FALSE /\ cancelledAdd = FALSE

(* ------------------------------------------------------------------ the call window *)

(* The page sets callWin.id, then the main process opens: a window already out (the same company, another call) goes
   with old.destroy(); main told the page 'closed' for it before 'open'. The fix tells only another company. *)
OpenCall ==
  /\ company = "present" /\ ~quitting /\ pending = 0 /\ nextCall <= MaxCalls
  /\ rId' = nextCall
  /\ inbox' = inbox \o (IF win = "open" /\ ~ApplyFixes THEN <<"closed", "open">> ELSE <<"open">>)
  /\ win' = "open" /\ holds' = FALSE /\ mainCall' = nextCall
  /\ pending' = nextCall /\ nextCall' = nextCall + 1
  /\ UNCHANGED <<company, rOpen, quitting>>
  /\ CallOnly

Deliver ==
  /\ inbox # <<>>
  /\ inbox' = Tail(inbox)
  /\ IF Head(inbox) = "open"
     THEN rOpen' = TRUE /\ UNCHANGED rId
     ELSE rOpen' = FALSE /\ rId' = 0
  /\ UNCHANGED <<company, win, holds, mainCall, pending, nextCall, quitting>>
  /\ CallOnly

(* The reply comes after the events main sent while it opened. The fix re-applies { id, open: true }. *)
Reply ==
  /\ pending # 0 /\ inbox = <<>>
  /\ pending' = 0
  /\ IF ApplyFixes /\ company = "present" THEN rId' = pending /\ rOpen' = TRUE ELSE UNCHANGED <<rId, rOpen>>
  /\ UNCHANGED <<company, win, holds, mainCall, inbox, nextCall, quitting>>
  /\ CallOnly

HoldWrite ==
  /\ win = "open" /\ ~holds
  /\ holds' = TRUE
  /\ UNCHANGED <<company, win, mainCall, rId, rOpen, inbox, pending, nextCall, quitting>>
  /\ CallOnly

SendWrites ==
  /\ holds
  /\ holds' = FALSE
  /\ UNCHANGED <<company, win, mainCall, rId, rOpen, inbox, pending, nextCall, quitting>>
  /\ CallOnly

(* The window goes and its page hears 'closed'. *)
WindowGone ==
  /\ win' = "none" /\ holds' = FALSE /\ mainCall' = 0
  /\ inbox' = IF company = "present" THEN Append(inbox, "closed") ELSE inbox

(* close() with `ending` set. Main: a page with held writes cancels it silently. The fix prevents
   'will-prevent-unload' while ending. *)
Closes == ApplyFixes \/ ~holds

Leave ==
  /\ win = "open" /\ company = "present" /\ ~quitting
  /\ IF Closes THEN WindowGone ELSE UNCHANGED <<win, holds, mainCall, inbox>>
  /\ UNCHANGED <<company, rId, rOpen, pending, nextCall, quitting>>
  /\ CallOnly

(* Main: close('closed'), which the page can hold, then clearStorageData() all the same. The fix: destroy(). *)
Remove ==
  /\ company = "present" /\ ~quitting
  /\ company' = "removed"
  /\ IF win = "open" /\ Closes THEN WindowGone ELSE UNCHANGED <<win, holds, mainCall, inbox>>
  /\ UNCHANGED <<rId, rOpen, pending, nextCall, quitting>>
  /\ CallOnly

(* before-quit sets `quitting`, then each window closes; a held close cancels the quit, and `quitting` stays set.
   The fix prevents 'will-prevent-unload' while quitting. A server check under way is cancelled by the quit. *)
Quit ==
  /\ ~quitting
  /\ quitting' = TRUE
  /\ IF win = "open" /\ Closes THEN WindowGone ELSE UNCHANGED <<win, holds, mainCall, inbox>>
  /\ cancelledAdd' = (cancelledAdd \/ addPhase = "checking")
  /\ UNCHANGED <<company, rId, rOpen, pending, nextCall>>
  /\ UNCHANGED localVars
  /\ UNCHANGED <<addPhase, addGen, localGen, added>>

(* ------------------------------------------------------------------ the Cannot reach page *)

LoadFails ==
  /\ loaded /\ ~failed
  /\ failed' = TRUE /\ localVisible' = TRUE /\ localPage' = "unreachable"
  /\ UNCHANGED <<loaded, unsolicited>>
  /\ LocalOnly

(* hideLocal(). Main hides the view and leaves its page loaded; the fix unloads it to about:blank. *)
HideLocal ==
  /\ localVisible' = FALSE
  /\ localPage' = IF ApplyFixes THEN "blank" ELSE localPage

Recovers ==
  /\ failed
  /\ failed' = FALSE
  /\ IF localVisible THEN HideLocal ELSE UNCHANGED <<localVisible, localPage>>
  /\ UNCHANGED <<loaded, unsolicited>>
  /\ LocalOnly

(* unloadExtra() never unloads the company on screen: Cannot reach is not showing for it. *)
Unload ==
  /\ loaded /\ ~localVisible
  /\ loaded' = FALSE /\ failed' = FALSE
  /\ UNCHANGED <<localVisible, localPage, unsolicited>>
  /\ LocalOnly

Show ==
  /\ ~loaded
  /\ loaded' = TRUE
  /\ UNCHANGED <<failed, localVisible, localPage, unsolicited>>
  /\ LocalOnly

(* The page's `online` handler calls local:retry. Main accepts it from a hidden page and reloads whatever company the
   state names; the fix needs the page shown and the company still failing and loaded. *)
Online ==
  /\ localPage = "unreachable"
  /\ IF ApplyFixes => (localVisible /\ failed /\ loaded)
     THEN /\ unsolicited' = (unsolicited \/ ~failed \/ ~loaded)
          /\ failed' = FALSE /\ loaded' = TRUE
          /\ HideLocal
     ELSE UNCHANGED localVars
  /\ LocalOnly

(* ------------------------------------------------------------------ the server check *)

StartAdd ==
  /\ addPhase = "idle" /\ ~quitting
  /\ addPhase' = "checking" /\ addGen' = localGen
  /\ UNCHANGED <<localGen, added, cancelledAdd>>
  /\ AddOnly

LeavePage ==
  /\ localGen < MaxGen
  /\ localGen' = localGen + 1
  /\ cancelledAdd' = (cancelledAdd \/ addPhase = "checking")
  /\ UNCHANGED <<addPhase, addGen, added>>
  /\ AddOnly

(* After `await checkServer()`. Main adds the server; the fix adds it only under the same generation, not quitting. *)
CheckAnswers ==
  /\ addPhase = "checking"
  /\ addPhase' = "done"
  /\ added' = (added \/ ~ApplyFixes \/ (addGen = localGen /\ ~quitting))
  /\ UNCHANGED <<addGen, localGen, cancelledAdd>>
  /\ AddOnly

(* ------------------------------------------------------------------ *)

Next ==
  \/ OpenCall \/ Deliver \/ Reply \/ HoldWrite \/ SendWrites \/ Leave \/ Remove \/ Quit
  \/ LoadFails \/ Recovers \/ Unload \/ Show \/ Online
  \/ StartAdd \/ LeavePage \/ CheckAnswers

Spec == Init /\ [][Next]_vars

NoZombieCallWindow == company = "removed" => win = "none"
RendererCallIdParity ==
  (company = "present" /\ win = "open" /\ pending = 0 /\ inbox = <<>>) => (rId = mainCall /\ rOpen)
NoUnsolicitedReloadOfLiveCompany == ~unsolicited
CancelledAddNeverCommits == added => ~cancelledAdd
NoLatchedQuitWithLiveCall == quitting => win = "none"

=============================================================================
