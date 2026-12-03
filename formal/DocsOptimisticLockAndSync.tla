---------------------- MODULE DocsOptimisticLockAndSync ----------------------
(***************************************************************************)
(* Saving a doc: the server's version check in backend/docs.py Docs.edit,  *)
(* the web app's saveDoc (web/src/features/library/queries.ts) through     *)
(* write() (web/src/data/optimistic.ts), and sign-out (held.ts clearHeld). *)
(*                                                                         *)
(* A doc's body and title are modelled as the set of writes they hold: a   *)
(* full save sends the text the person saw plus their change, an append    *)
(* adds to what the server has, and a title is replaced by the one the     *)
(* writer saw plus their change. A write is lost when the doc no longer    *)
(* holds it although nobody who saw it replaced it.                        *)
(*                                                                         *)
(* Writers: the person's tab saves Local writes (a body or a title, each   *)
(* from the doc it shows), and a bot (Bot) appends, with or without a      *)
(* title, on the version it read (PATCH with append[, title]).             *)
(*                                                                         *)
(* Promises:                                                               *)
(*   NoLostUpdate        every accepted write is still in the doc (Bug 2:  *)
(*                       a stale append with a title rebased over a newer  *)
(*                       title; Bug 5: a made-up version lets a stale full *)
(*                       save replace a write it never saw)                *)
(*   NoSpuriousConflict  a save is refused (409) only when the server has  *)
(*                       a write the person never saw, never for the tab's *)
(*                       own earlier save (Bug 5)                          *)
(*   PendingEditsShown   a save still out shows in the open doc: an        *)
(*                       earlier save's answer does not put the old text   *)
(*                       back (Bug 5)                                      *)
(*   NoConfirmedRollback the open doc never shows an older version than    *)
(*                       one the server already confirmed to it (Bug 5)    *)
(*   VersionsListFresh   the versions list is read again after a save the  *)
(*                       server confirmed (Bug 5, docVersionsQuery)        *)
(*   NoCrossSessionData  what the cache holds after a sign-out is never    *)
(*                       the signed-out session's answer (Bug 6)           *)
(*                                                                         *)
(* Actions and the code they stand for:                                    *)
(*   Open          a read of the doc (docQuery) and its versions           *)
(*   Save(w, k)    saveDoc: the optimistic update, then the PATCH          *)
(*   Arrive(w)     Docs.edit handles the PATCH (one transaction)           *)
(*   Settle(w)     write() after the answer: settle() into the cache       *)
(*   Refused(w)    write() after a 409: revert and read again              *)
(*   BotRead/Send  a bot reads the doc, later PATCHes an append (+ title)  *)
(*   SignOut       clearHeld() / 'signed-out': the cache is emptied        *)
(*   ReadVersions  docVersionsQuery read again after an invalidate         *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-17: Docs.edit rebases any partial  *)
(* edit whose target is unchanged, title or not, on any other version;     *)
(* saveDoc shows version + 1, sends every save at once, settles each       *)
(* answer over the cache whatever came after, and never invalidates the    *)
(* versions list; write() settles after a sign-out.                        *)
(* ApplyFixes = TRUE: only a body-only partial edit on an older version    *)
(* is rebased; saveDoc keeps the version it read, sends one save per doc   *)
(* at a time (a queued one goes on the version the last answer             *)
(* confirmed), settles an answer over the text only when no newer save     *)
(* is out, and invalidates the versions list; write() drops an answer      *)
(* whose session epoch is gone.                                            *)
(*                                                                         *)
(* Left out: sections (an append's target is always unchanged), archive,   *)
(* lock and own_version_only, the docs list, restoreDoc (its versions      *)
(* invalidate is the same step), and a read landing while a save is out    *)
(* (write() cancels reads in flight when it shows a change).               *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS Local, Bot, MaxSessions, ApplyFixes

Writes == Local \cup {Bot}
MaxVer == 1 + Cardinality(Writes)
Kinds == {"body", "title"}
Out == {"queued", "sent", "answered", "refusedResp"}

VARIABLES
  sver, sbody, stitle, accepted,                (* the server's doc *)
  sess, cSess, cVer, cBody, cTitle, cStale, cConf, vList, vStale,  (* the tab's cache *)
  wst, wKind, wBase, wText, wSeen, wSess, wAns,  (* each local save *)
  bst, bKind, bVer, bTitle,                      (* the bot's write *)
  spurious                                       (* a 409 on nothing the person had not seen *)

vars == <<sver, sbody, stitle, accepted, sess, cSess, cVer, cBody, cTitle, cStale, cConf, vList, vStale,
          wst, wKind, wBase, wText, wSeen, wSess, wAns, bst, bKind, bVer, bTitle, spurious>>

Answer == [ver : 0..MaxVer, body : SUBSET Writes, title : SUBSET Writes]
NoAnswer == [ver |-> 0, body |-> {}, title |-> {}]

TypeOK ==
  /\ sver \in 1..MaxVer
  /\ sbody \subseteq Writes /\ stitle \subseteq Writes /\ accepted \subseteq Writes
  /\ sess \in 1..MaxSessions
  /\ cSess \in 0..MaxSessions
  /\ cVer \in 0..(MaxVer + Cardinality(Local))
  /\ cBody \subseteq Writes /\ cTitle \subseteq Writes
  /\ cStale \in BOOLEAN
  /\ cConf \in 0..MaxVer
  /\ vList \in 0..MaxVer
  /\ vStale \in BOOLEAN
  /\ wst \in [Local -> {"idle", "dropped", "done"} \cup Out]
  /\ wKind \in [Local -> Kinds]
  /\ wBase \in [Local -> 0..(MaxVer + Cardinality(Local))]
  /\ wText \in [Local -> SUBSET Writes]
  /\ wSeen \in [Local -> SUBSET Writes]
  /\ wSess \in [Local -> 0..MaxSessions]
  /\ wAns \in [Local -> Answer]
  /\ bst \in {"idle", "read", "done"}
  /\ bKind \in {"append", "appendTitle"}
  /\ bVer \in 0..MaxVer
  /\ bTitle \subseteq Writes
  /\ spurious \in BOOLEAN

Init ==
  /\ sver = 1 /\ sbody = {} /\ stitle = {} /\ accepted = {}
  /\ sess = 1 /\ cSess = 0 /\ cVer = 0 /\ cBody = {} /\ cTitle = {} /\ cStale = FALSE /\ cConf = 0
  /\ vList = 0 /\ vStale = FALSE
  /\ wst = [w \in Local |-> "idle"]
  /\ wKind = [w \in Local |-> "body"]
  /\ wBase = [w \in Local |-> 0]
  /\ wText = [w \in Local |-> {}]
  /\ wSeen = [w \in Local |-> {}]
  /\ wSess = [w \in Local |-> 0]
  /\ wAns = [w \in Local |-> NoAnswer]
  /\ bst = "idle" /\ bKind = "append" /\ bVer = 0 /\ bTitle = {}
  /\ spurious = FALSE

Server == <<sver, sbody, stitle, accepted>>
Bots == <<bst, bKind, bVer, bTitle>>
Cache == <<cSess, cVer, cBody, cTitle, cStale, cConf, vList, vStale>>
Saves == <<wst, wKind, wBase, wText, wSeen, wSess, wAns>>

(* A save of this session still out: the per-doc queue of the fix. *)
Busy == \E w \in Local : wst[w] \in Out /\ wSess[w] = sess

(* A read of the doc and its versions: on open, or after an invalidate. *)
Open ==
  /\ cSess = 0 \/ cStale
  /\ ~Busy
  /\ cSess' = sess /\ cVer' = sver /\ cBody' = sbody /\ cTitle' = stitle /\ cStale' = FALSE
  /\ cConf' = IF cSess = sess THEN cConf ELSE 0
  /\ vList' = sver /\ vStale' = FALSE
  /\ UNCHANGED <<Server, sess, Saves, Bots, spurious>>

ReadVersions ==
  /\ vStale /\ cSess = sess
  /\ vList' = sver /\ vStale' = FALSE
  /\ UNCHANGED <<Server, sess, cSess, cVer, cBody, cTitle, cStale, cConf, Saves, Bots, spurious>>

(* saveDoc(id, {version, body | title}): the optimistic change, then the PATCH (queued behind a save out, in the fix).*)
Save(w, k) ==
  /\ wst[w] = "idle" /\ cSess = sess
  /\ LET text == (IF k = "body" THEN cBody ELSE cTitle) \cup {w}
     IN /\ wText' = [wText EXCEPT ![w] = text]
        /\ cBody' = IF k = "body" THEN text ELSE cBody
        /\ cTitle' = IF k = "title" THEN text ELSE cTitle
  /\ wKind' = [wKind EXCEPT ![w] = k]
  /\ wSeen' = [wSeen EXCEPT ![w] = cBody \cup cTitle \cup {w}]
  /\ wBase' = [wBase EXCEPT ![w] = cVer]
  /\ wSess' = [wSess EXCEPT ![w] = sess]
  /\ wst' = [wst EXCEPT ![w] = IF ApplyFixes /\ Busy THEN "queued" ELSE "sent"]
  /\ cVer' = IF ApplyFixes THEN cVer ELSE cVer + 1   (* main: `version: change.version + 1` *)
  /\ UNCHANGED <<Server, sess, cSess, cStale, cConf, vList, vStale, wAns, Bots, spurious>>

(* Docs.edit for a full save (body or title): only on the latest version. *)
Arrive(w) ==
  /\ wst[w] = "sent"
  /\ IF wBase[w] = sver
     THEN /\ sver' = sver + 1
          /\ sbody' = IF wKind[w] = "body" THEN wText[w] ELSE sbody
          /\ stitle' = IF wKind[w] = "title" THEN wText[w] ELSE stitle
          /\ accepted' = accepted \cup {w}
          /\ wst' = [wst EXCEPT ![w] = "answered"]
          /\ wAns' = [wAns EXCEPT ![w] = [ver |-> sver + 1, body |-> sbody', title |-> stitle']]
          /\ UNCHANGED spurious
     ELSE /\ wst' = [wst EXCEPT ![w] = "refusedResp"]
          (* a refusal the person could not have avoided: the server holds nothing they had not seen *)
          /\ spurious' = (spurious \/ (sbody \cup stitle) \subseteq wSeen[w])
          /\ UNCHANGED <<sver, sbody, stitle, accepted, wAns>>
  /\ UNCHANGED <<sess, Cache, wKind, wBase, wText, wSeen, wSess, Bots>>

(* The fix: the next save queued for this doc goes out on the version the server last confirmed.*)
Release(st) ==
  IF ApplyFixes /\ \E q \in Local : st[q] = "queued"
  THEN LET q == CHOOSE q \in Local : st[q] = "queued"
       IN /\ wst' = [st EXCEPT ![q] = "sent"]
          /\ wBase' = [wBase EXCEPT ![q] = cVer']
  ELSE /\ wst' = st
       /\ UNCHANGED wBase

Newer(w) == \E q \in Local \ {w} : wst[q] \in Out /\ wSess[q] = sess

(* write() after the answer: settle(cur, answer) on the doc's key. *)
Settle(w) ==
  /\ wst[w] = "answered"
  /\ IF ApplyFixes /\ wSess[w] # sess
     THEN (* the fix: the session this write began in is gone; touch nothing *)
          /\ UNCHANGED Cache
     ELSE /\ cConf' = IF wSess[w] = sess THEN (IF wAns[w].ver > cConf THEN wAns[w].ver ELSE cConf) ELSE cConf
          /\ IF ~ApplyFixes
             THEN (* main: `cur && answer.doc`, over whatever the cache shows now *)
                  /\ cSess' = IF cSess # 0 THEN wSess[w] ELSE 0
                  /\ cVer' = IF cSess # 0 THEN wAns[w].ver ELSE cVer
                  /\ cBody' = IF cSess # 0 THEN wAns[w].body ELSE cBody
                  /\ cTitle' = IF cSess # 0 THEN wAns[w].title ELSE cTitle
                  /\ UNCHANGED <<vList, vStale>>
             ELSE (* the fix: keep a newer save's text; take the confirmed version; read the versions again *)
                  /\ cSess' = IF cSess # 0 THEN wSess[w] ELSE 0
                  /\ cVer' = IF cSess # 0 /\ wAns[w].ver > cVer THEN wAns[w].ver ELSE cVer
                  /\ cBody' = IF cSess # 0 /\ ~Newer(w) THEN wAns[w].body ELSE cBody
                  /\ cTitle' = IF cSess # 0 /\ ~Newer(w) THEN wAns[w].title ELSE cTitle
                  /\ vStale' = (cSess # 0)
                  /\ UNCHANGED vList
          /\ UNCHANGED cStale
  /\ Release([wst EXCEPT ![w] = "done"])
  /\ UNCHANGED <<Server, sess, wKind, wText, wSeen, wSess, wAns, Bots, spurious>>

(* write() after a 409: the change is taken back and the doc read again (invalidateQueries).*)
Refused(w) ==
  /\ wst[w] = "refusedResp"
  /\ IF ApplyFixes /\ wSess[w] # sess
     THEN UNCHANGED Cache
     ELSE /\ cStale' = (cSess # 0)
          /\ UNCHANGED <<cSess, cVer, cBody, cTitle, cConf, vList, vStale>>
  /\ Release([wst EXCEPT ![w] = "done"])
  /\ UNCHANGED <<Server, sess, wKind, wText, wSeen, wSess, wAns, Bots, spurious>>

BotRead(k) ==
  /\ bst = "idle"
  /\ bst' = "read" /\ bKind' = k /\ bVer' = sver /\ bTitle' = stitle
  /\ UNCHANGED <<Server, sess, Cache, Saves, spurious>>

(* Docs.edit for PATCH {version, body, append[, title]}: a partial edit, rebased onto the latest version when
   allowed. Its target, an append, is always unchanged (target_unchanged). *)
BotSend ==
  /\ bst = "read"
  /\ bst' = "done"
  /\ LET rebase == IF ApplyFixes THEN bKind = "append" /\ bVer < sver   (* the fix: body only, an older version *)
                   ELSE bVer # sver                                     (* main: any partial edit *)
     IN IF bVer = sver \/ rebase
        THEN /\ sver' = sver + 1
             /\ sbody' = sbody \cup {Bot}
             /\ stitle' = IF bKind = "appendTitle" THEN bTitle \cup {Bot} ELSE stitle
             /\ accepted' = accepted \cup {Bot}
        ELSE UNCHANGED <<sver, sbody, stitle, accepted>>
  /\ UNCHANGED <<bKind, bVer, bTitle, sess, Cache, Saves, spurious>>

(* Sign-out: the cache is emptied, a queued save is dropped; a save already sent keeps going.*)
SignOut ==
  /\ sess < MaxSessions
  /\ sess' = sess + 1
  /\ cSess' = 0 /\ cVer' = 0 /\ cBody' = {} /\ cTitle' = {} /\ cStale' = FALSE /\ cConf' = 0
  /\ vList' = 0 /\ vStale' = FALSE
  /\ wst' = [w \in Local |-> IF wst[w] = "queued" THEN "dropped" ELSE wst[w]]
  /\ UNCHANGED <<Server, wKind, wBase, wText, wSeen, wSess, wAns, Bots, spurious>>

Next ==
  \/ Open \/ ReadVersions \/ BotSend \/ SignOut
  \/ \E k \in {"append", "appendTitle"} : BotRead(k)
  \/ \E w \in Local : \/ \E k \in Kinds : Save(w, k)
                      \/ Arrive(w) \/ Settle(w) \/ Refused(w)

Spec == Init /\ [][Next]_vars

TouchesBody(w) == w = Bot \/ (w \in Local /\ wKind[w] = "body")
TouchesTitle(w) == (w = Bot /\ bKind = "appendTitle") \/ (w \in Local /\ wKind[w] = "title")

NoLostUpdate ==
  \A w \in accepted : (TouchesBody(w) => w \in sbody) /\ (TouchesTitle(w) => w \in stitle)

NoSpuriousConflict == ~spurious

PendingEditsShown ==
  \A w \in Local :
    (wst[w] \in Out /\ wSess[w] = sess /\ cSess = sess /\ ~cStale) => w \in cBody \cup cTitle

NoConfirmedRollback == (cSess = sess /\ ~cStale) => cVer >= cConf

VersionsListFresh == (vList # 0 /\ ~vStale) => vList >= cConf

NoCrossSessionData == cSess \in {0, sess}

=============================================================================
