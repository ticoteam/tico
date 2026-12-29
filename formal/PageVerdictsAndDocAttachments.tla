-------------------- MODULE PageVerdictsAndDocAttachments --------------------
(***************************************************************************)
(* The pages a task's document approval waits on (backend/task_pages.py,   *)
(* backend/file_library.py purge_rows) and the Jev verdicts owed on them   *)
(* (backend/page_verdicts.py owe, run).                                    *)
(*                                                                         *)
(* A page version pinned to a task's open visit is a requirement_pages     *)
(* row with replaced_at NULL: `open[p]` is the version of page p's open    *)
(* row, 0 for none. The Jev step judges a verdict only while such a row    *)
(* waits on it (page_verdicts._waiting); one no row waits on is an orphan, *)
(* put off ORPHAN_WAIT_H (24 h). `due` is next_try_at <= now.              *)
(*                                                                         *)
(* Promises:                                                               *)
(*   NoStalledVerdict  an owed verdict a pinned page waits on, never tried,*)
(*                     is due now: never put off 24 h behind the task.     *)
(*   NoGhostWaiter     a page pinned to the visit (replaced_at NULL) is    *)
(*                     one the task still has: linked, not archived, not   *)
(*                     deleted. Otherwise Jev judges and nudges the task   *)
(*                     on a page it no longer has.                         *)
(*                                                                         *)
(* Actions and the code they stand for:                                    *)
(*   Attach(p, v)   task_pages.attach of page:p@v: _replace_submitted      *)
(*                  unlinks the other pages submitted on the visit, _pin   *)
(*                  replaces p's own older row and calls owe()             *)
(*   Publish(p)     a new version of a linked page: submit_linked pins it  *)
(*   Unlink(p)      page_links.unlink, then submit_linked(version None)    *)
(*   Archive(p)     Files.edit archived, then submit_linked(version None)  *)
(*   Purge(p)       file_library.purge_rows: the file and its links go     *)
(*   Read           run(): owed() and _waiting() in one read: jobs, orphans*)
(*   Defer          run(): the orphans put off in a later transaction      *)
(*   Give/Fail(k)   run(): record() for one job, after the model call      *)
(*   Tick(k)        time passes: a put-off verdict is due again            *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-17:                                *)
(*   owe() returns an existing row as it is, so a page put off as an       *)
(*   orphan and attached again waits 24 h; run() defers its orphans on     *)
(*   what it read before the model calls, so an attach in between is put   *)
(*   off too; _replace_submitted, _submit_pages (unlink, archive) and      *)
(*   purge_rows leave the page's requirement_pages row open.               *)
(* ApplyFixes = TRUE: owe() makes an untried owed row due again; run()     *)
(* re-reads _waiting inside the deferring transaction; each of the four    *)
(* sets replaced_at on the rows of pages the task no longer has.           *)
(*                                                                         *)
(* Left out: rubric hashes (one per page version here), several tasks and  *)
(* visits, TRIES above one, and who may attach.                            *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS Pages, MaxVersion, ApplyFixes

Versions == 1..MaxVersion
Keys == Pages \X Versions

VARIABLES doc, docVer, open, verdict, tries, due, runPc, jobs, orphans

vars == <<doc, docVer, open, verdict, tries, due, runPc, jobs, orphans>>

TypeOK ==
  /\ doc \in [Pages -> {"off", "on", "archived", "purged"}]
  /\ docVer \in [Pages -> Versions]
  /\ open \in [Pages -> 0..MaxVersion]
  /\ verdict \in [Keys -> {"absent", "owed", "given"}]
  /\ tries \in [Keys -> 0..1]
  /\ due \in [Keys -> BOOLEAN]
  /\ runPc \in {"idle", "read"}
  /\ jobs \subseteq Keys
  /\ orphans \subseteq Keys

Init ==
  /\ doc = [p \in Pages |-> "off"]
  /\ docVer = [p \in Pages |-> 1]
  /\ open = [p \in Pages |-> 0]
  /\ verdict = [k \in Keys |-> "absent"]
  /\ tries = [k \in Keys |-> 0]
  /\ due = [k \in Keys |-> FALSE]
  /\ runPc = "idle"
  /\ jobs = {}
  /\ orphans = {}

Waiting(k) == open[k[1]] = k[2]

(* owe(): the verdict row for a page version, made owed and due when there is none.*)
Owe(k) ==
  IF verdict[k] = "absent"
  THEN /\ verdict' = [verdict EXCEPT ![k] = "owed"]
       /\ due' = [due EXCEPT ![k] = TRUE]
       /\ UNCHANGED tries
  ELSE /\ UNCHANGED <<verdict, tries>>
       /\ IF ApplyFixes /\ verdict[k] = "owed" /\ tries[k] = 0
          THEN due' = [due EXCEPT ![k] = TRUE]   (* the fix: next_try_at = now *)
          ELSE UNCHANGED due

(* A page the task no longer has: its open row, if any, is replaced (the fix) or left (main).*)
Gone(p, set) == IF ApplyFixes /\ p \in set THEN 0 ELSE open[p]

(* task_pages.attach of page:p@v. Another page already submitted is unlinked unless p is in the set already.*)
Attach(p, v) ==
  /\ doc[p] \in {"off", "on"}
  /\ v <= docVer[p]
  /\ LET replaced == IF open[p] # 0 THEN {} ELSE {q \in Pages \ {p} : open[q] # 0}
     IN /\ doc' = [q \in Pages |-> IF q = p THEN "on" ELSE IF q \in replaced THEN "off" ELSE doc[q]]
        /\ open' = [q \in Pages |-> IF q = p THEN v ELSE Gone(q, replaced)]
  /\ Owe(<<p, v>>)
  /\ UNCHANGED <<docVer, runPc, jobs, orphans>>

(* A new version of a page: on a task that has it, submit_linked pins it (replacing p's older row in both).*)
Publish(p) ==
  /\ docVer[p] < MaxVersion
  /\ doc[p] \in {"off", "on"}
  /\ docVer' = [docVer EXCEPT ![p] = @ + 1]
  /\ IF doc[p] = "on"
     THEN /\ open' = [open EXCEPT ![p] = docVer[p] + 1]
          /\ Owe(<<p, docVer[p] + 1>>)
     ELSE UNCHANGED <<open, verdict, tries, due>>
  /\ UNCHANGED <<doc, runPc, jobs, orphans>>

(* The page leaves the task's live documents: unlinked, archived or deleted.*)
Leave(p, to) ==
  /\ doc' = [doc EXCEPT ![p] = to]
  /\ open' = [q \in Pages |-> Gone(q, {p})]
  /\ UNCHANGED <<docVer, verdict, tries, due, runPc, jobs, orphans>>

Unlink(p) == doc[p] = "on" /\ Leave(p, "off")
Archive(p) == doc[p] = "on" /\ Leave(p, "archived")
Purge(p) == doc[p] # "purged" /\ Leave(p, "purged")

(* run(): one short read of the due owed verdicts, each sorted by whether a pinned page waits on it.*)
Read ==
  /\ runPc = "idle"
  /\ LET owedNow == {k \in Keys : verdict[k] = "owed" /\ due[k]}
     IN /\ jobs' = {k \in owedNow : Waiting(k)}
        /\ orphans' = {k \in owedNow : ~Waiting(k)}
  /\ runPc' = "read"
  /\ UNCHANGED <<doc, docVer, open, verdict, tries, due>>

(* run(): the orphans put off ORPHAN_WAIT_H in their own transaction (UPDATE ... AND verdict IS NULL).*)
Defer ==
  /\ runPc = "read" /\ orphans # {}
  /\ due' = [k \in Keys |->
               IF k \in orphans /\ verdict[k] = "owed" /\ ~(ApplyFixes /\ Waiting(k)) THEN FALSE ELSE due[k]]
  /\ orphans' = {}
  /\ UNCHANGED <<doc, docVer, open, verdict, tries, runPc, jobs>>

Give(k) ==
  /\ runPc = "read" /\ k \in jobs
  /\ jobs' = jobs \ {k}
  /\ verdict' = IF verdict[k] = "owed" THEN [verdict EXCEPT ![k] = "given"] ELSE verdict
  /\ UNCHANGED <<doc, docVer, open, tries, due, runPc, orphans>>

(* The model call failed: one try counted, retried after RETRY_S. *)
Fail(k) ==
  /\ runPc = "read" /\ k \in jobs
  /\ jobs' = jobs \ {k}
  /\ IF verdict[k] = "owed"
     THEN /\ tries' = [tries EXCEPT ![k] = 1]
          /\ due' = [due EXCEPT ![k] = FALSE]
     ELSE UNCHANGED <<tries, due>>
  /\ UNCHANGED <<doc, docVer, open, verdict, runPc, orphans>>

Finish ==
  /\ runPc = "read" /\ jobs = {} /\ orphans = {}
  /\ runPc' = "idle"
  /\ UNCHANGED <<doc, docVer, open, verdict, tries, due, jobs, orphans>>

Tick(k) ==
  /\ verdict[k] = "owed" /\ ~due[k]
  /\ due' = [due EXCEPT ![k] = TRUE]
  /\ UNCHANGED <<doc, docVer, open, verdict, tries, runPc, jobs, orphans>>

Next ==
  \/ \E p \in Pages, v \in Versions : Attach(p, v)
  \/ \E p \in Pages : Publish(p) \/ Unlink(p) \/ Archive(p) \/ Purge(p)
  \/ Read
  \/ Defer
  \/ Finish
  \/ \E k \in Keys : Give(k) \/ Fail(k) \/ Tick(k)

Spec == Init /\ [][Next]_vars

(* An owed verdict a pinned page waits on, never tried yet, is due: the Jev step takes it on its next beat.*)
NoStalledVerdict ==
  \A k \in Keys : (Waiting(k) /\ verdict[k] = "owed" /\ tries[k] = 0) => due[k]

(* A page pinned to the open visit is one the task still has. *)
NoGhostWaiter ==
  \A p \in Pages : open[p] # 0 => doc[p] = "on"

=============================================================================
