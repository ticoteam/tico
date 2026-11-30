---------------------- MODULE MergeQueueSourceActions ----------------------
(***************************************************************************)
(* The Merge stage's source actions on one PR: backend/source_actions.py   *)
(* (`run`, `_record`, `_failed_call`), backend/item_sources/github.py      *)
(* (`carry_out`, `recorded`, `_wanted_again`, `gave_up`, `tracked`,        *)
(* `answer_merge_group`), the delete path (backend/task_engine.py          *)
(* `on_delete`, backend/task_delete.py) and the merge order               *)
(* (backend/merge_order.py) of a second task L that goes after this one.   *)
(*                                                                         *)
(* Visit 1 queues the PR at head 1. The task may go back to Build          *)
(* (`Back`: an owed queue is moot, a done one owes its undo) and come      *)
(* again with a pushed head (`Again`: visit 2 owes the queue at head 2),   *)
(* or be deleted (`Delete`). The Heartbeat reads a batch of owed actions   *)
(* (`ReadBatch`) and carries them out one at a time with no transaction    *)
(* held (`CarryAct`, `Enqueued`, `EnqueueRefused`, `CarryUndo`).           *)
(*                                                                         *)
(*   CarryAct        `carry_out` queue: post tico/merge-ok success on the  *)
(*                   pinned head, then the enqueue call is out             *)
(*   Enqueued        GitHub queued it; `_record` (an act mooted meanwhile  *)
(*                   owes its undo)                                        *)
(*   EnqueueRefused  GitHub said no or the call failed: tried again, then  *)
(*                   failed                                                *)
(*   CarryUndo       `carry_out` undo: the failure post and the dequeue,   *)
(*                   each of which may fail (5xx) before or after GitHub   *)
(*                   acted; then `_record`/`recorded` or `_failed_call`    *)
(*   GroupMerge      GitHub merges the queued PR when its merge group's    *)
(*                   tico/merge-ok passes (`answer_merge_group`: success   *)
(*                   when an open visit queued that head; neutral, which   *)
(*                   passes, for a PR no Tico task tracks)                 *)
(*   LaterRead       L is read again (a PR webhook, `release_one`)         *)
(*                                                                         *)
(* Promises: GitHub never merges the PR unless an open Merge visit of the  *)
(* live task queued that head (NoMergeOfUnapprovedOrDeletedTask); Tico     *)
(* never leaves tico/merge-ok success on a head it is not queuing          *)
(* (NoStaleMergeOkGreen); once nothing is owed, an open visit whose queue  *)
(* is done has its head queued (NoStrandedActiveVisit); L is queued by     *)
(* Tico only after this task merged (MergeOrderPreserved).                 *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-14:                                *)
(*   bug 1   a delete removes the visits and their actions (no undo: the   *)
(*           PR stays queued, untracked, and its group passes as neutral)  *)
(*           and the `after` order (L is queued as if this task merged)    *)
(*   bug 2a  `run` carries out an action mooted since the batch was read   *)
(*   bug 2b  a refused or failed enqueue leaves the success posted         *)
(*   bug 4   the undo dequeues before it posts; a post that fails makes    *)
(*           the retry find the PR `absent`, which owes nothing again      *)
(* The fixes: the delete owes the undo and keeps the visit with its        *)
(* actions, `tracked` counts a PR whose undo is owed or failed, and a      *)
(* deleted unmerged earlier task ends the order for L's owner; `run`       *)
(* re-reads each action before its call; `_take_back` fails the success    *)
(* again; the undo posts first, a retry that finds the PR absent and an    *)
(* undo given up both owe the open visit's queue again (`_wanted_again`),  *)
(* but only once a try of that undo called the dequeue (`dequeue_tried`,   *)
(* here `dtried`): a PR a person took out stays out (that removal is       *)
(* checked by test_merge_queue_undo_intent.py, not modelled).              *)
(* NoStaleMergeOkGreen allows two successes Tico leaves standing: one an   *)
(* undo given up leaves (its PR's merge group fails, `tracked`), and one   *)
(* on a queue `_wanted_again` owed again (its success still posted) that   *)
(* a move back or a delete then moots before its call: `undo` moots an     *)
(* owed act and owes no undo for it. That second one is on main before     *)
(* FV-14 too (`reowed` marks it) and is left to a task of its own.         *)
(*                                                                         *)
(* Boundary: one Heartbeat at a time. The re-read and the call's first     *)
(* post are one step, as are GitHub's answer and its `_record` (a move or  *)
(* a merge group landing between them is not modelled). `undo_moot` is     *)
(* never true here: each visit pins its own head. GitHub never removes the *)
(* PR by itself, and a person never queues L.                              *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS ApplyFixes, MaxTries

Visits == {1, 2}
Heads == {1, 2}
Pin(v) == v                          \* visit 2 comes after a push: its own head
Effects == {<<"act", v>> : v \in Visits} \cup {<<"undo", v>> : v \in Visits}

VARIABLES vst, deleted, act, undo, atries, utries, dtried, reowed, batch, wpc, wv, queued,
          mergeOk, merged, later, badMerge

vars == <<vst, deleted, act, undo, atries, utries, dtried, reowed, batch, wpc, wv, queued,
          mergeOk, merged, later, badMerge>>

States == {"none", "owed", "done", "moot", "failed"}

TypeOK ==
  /\ vst \in [Visits -> {"none", "open", "left", "gone"}]
  /\ deleted \in BOOLEAN
  /\ act \in [Visits -> States]
  /\ undo \in [Visits -> States]
  /\ atries \in [Visits -> 0..MaxTries]
  /\ utries \in [Visits -> 0..MaxTries]
  /\ dtried \in [Visits -> BOOLEAN]
  /\ reowed \in [Visits -> BOOLEAN]
  /\ batch \subseteq Effects
  /\ wpc \in {"idle", "enqueuing"}
  /\ wv \in Visits
  /\ queued \in 0..2
  /\ mergeOk \in [Heads -> {"none", "success", "failure"}]
  /\ merged \in BOOLEAN
  /\ later \in {"held", "queued", "told"}
  /\ badMerge \in BOOLEAN

Init ==
  /\ vst = [v \in Visits |-> IF v = 1 THEN "open" ELSE "none"]
  /\ deleted = FALSE
  /\ act = [v \in Visits |-> IF v = 1 THEN "owed" ELSE "none"]
  /\ undo = [v \in Visits |-> "none"]
  /\ atries = [v \in Visits |-> 0]
  /\ utries = [v \in Visits |-> 0]
  /\ dtried = [v \in Visits |-> FALSE]
  /\ reowed = [v \in Visits |-> FALSE]
  /\ batch = {}
  /\ wpc = "idle"
  /\ wv = 1
  /\ queued = 0
  /\ mergeOk = [h \in Heads |-> "none"]
  /\ merged = FALSE
  /\ later = "held"
  /\ badMerge = FALSE

Wanted(v) == vst[v] = "open" /\ act[v] = "owed" /\ ~deleted

(* `source_actions.undo`: an owed act is moot, a done one owes its undo. *)
UndoVisit(v) ==
  /\ act' = [act EXCEPT ![v] = IF @ = "owed" THEN "moot" ELSE @]
  /\ undo' = [undo EXCEPT ![v] = IF act[v] = "done" /\ @ = "none" THEN "owed" ELSE @]

(* `_wanted_again`: each open visit's done queue (not taken back) is owed again. *)
WantedAgain(v) ==
  [w \in Visits |-> IF w # v /\ vst[w] = "open" /\ act[w] = "done" /\ undo[w] = "none"
                    THEN "owed" ELSE act[w]]

Back ==
  /\ vst[1] = "open" /\ ~deleted /\ ~merged
  /\ vst' = [vst EXCEPT ![1] = "left"]
  /\ UndoVisit(1)
  /\ UNCHANGED <<deleted, atries, utries, dtried, reowed, batch, wpc, wv, queued, mergeOk, merged, later, badMerge>>

Again ==
  /\ vst[1] = "left" /\ vst[2] = "none" /\ ~deleted /\ ~merged
  /\ vst' = [vst EXCEPT ![2] = "open"]
  /\ act' = [act EXCEPT ![2] = "owed"]
  /\ UNCHANGED <<deleted, undo, atries, utries, dtried, reowed, batch, wpc, wv, queued, mergeOk, merged, later, badMerge>>

Delete ==
  /\ ~deleted /\ ~merged
  /\ deleted' = TRUE
  /\ IF ApplyFixes
     THEN \* the open visit's undo is owed; visits with actions stay, ended
          /\ vst' = [v \in Visits |-> IF vst[v] = "open" THEN "left" ELSE vst[v]]
          /\ act' = [v \in Visits |-> IF vst[v] = "open" /\ act[v] = "owed" THEN "moot" ELSE act[v]]
          /\ undo' = [v \in Visits |-> IF vst[v] = "open" /\ act[v] = "done" /\ undo[v] = "none"
                                       THEN "owed" ELSE undo[v]]
     ELSE \* the visits and every action they owed are deleted
          /\ vst' = [v \in Visits |-> IF vst[v] = "none" THEN "none" ELSE "gone"]
          /\ act' = [v \in Visits |-> "none"]
          /\ undo' = [v \in Visits |-> "none"]
  /\ UNCHANGED <<atries, utries, dtried, reowed, batch, wpc, wv, queued, mergeOk, merged, later, badMerge>>

ReadBatch ==
  /\ wpc = "idle" /\ batch = {}
  /\ LET owed == {e \in Effects : IF e[1] = "act" THEN act[e[2]] = "owed" ELSE undo[e[2]] = "owed"}
     IN /\ owed # {}
        /\ batch' = owed
  /\ UNCHANGED <<vst, deleted, act, undo, atries, utries, dtried, reowed, wpc, wv, queued, mergeOk, merged, later, badMerge>>

(* `run` re-reads the action (fixed) and, when it is still owed, posts success and calls enqueue. *)
CarryAct ==
  /\ wpc = "idle"
  /\ \E v \in Visits :
       /\ <<"act", v>> \in batch
       /\ batch' = batch \ {<<"act", v>>}
       /\ IF ApplyFixes /\ ~Wanted(v)
          THEN UNCHANGED <<wpc, wv, mergeOk, reowed>>
          ELSE /\ mergeOk' = [mergeOk EXCEPT ![Pin(v)] = "success"]
               /\ reowed' = [reowed EXCEPT ![v] = FALSE]
               /\ wpc' = "enqueuing"
               /\ wv' = v
  /\ UNCHANGED <<vst, deleted, act, undo, atries, utries, dtried, queued, merged, later, badMerge>>

Enqueued ==
  /\ wpc = "enqueuing"
  /\ wpc' = "idle"
  /\ queued' = Pin(wv)
  /\ act' = [act EXCEPT ![wv] = IF @ = "owed" THEN "done" ELSE @]
  \* `_record`: an act mooted while its call was out owes its undo (main: none for a deleted visit's row)
  /\ undo' = [undo EXCEPT ![wv] = IF act[wv] # "owed" /\ vst[wv] # "gone" /\ @ = "none" THEN "owed" ELSE @]
  /\ UNCHANGED <<vst, deleted, atries, utries, dtried, reowed, batch, wv, mergeOk, merged, later, badMerge>>

EnqueueRefused ==
  /\ wpc = "enqueuing"
  /\ wpc' = "idle"
  /\ mergeOk' = IF ApplyFixes THEN [mergeOk EXCEPT ![Pin(wv)] = "failure"] ELSE mergeOk   \* `_take_back`
  /\ atries' = [atries EXCEPT ![wv] = IF act[wv] = "owed" THEN @ + 1 ELSE @]
  /\ act' = [act EXCEPT ![wv] = IF @ = "owed" /\ atries[wv] + 1 >= MaxTries THEN "failed" ELSE @]
  /\ UNCHANGED <<vst, deleted, undo, utries, dtried, reowed, batch, wv, queued, merged, later, badMerge>>

(* One try of an undo: two calls, each "ok", "lost" (GitHub acted, then a 5xx) or "refused" (a 5xx before it acted).
   The second call runs only when the first answered ok. *)
Landed(o) == o \in {"ok", "lost"}
Outcomes == {"ok", "lost", "refused"}

UndoTry(v, o1, o2) ==
  LET firstLanded == Landed(o1)
      secondLanded == o1 = "ok" /\ Landed(o2)
      postDone == IF ApplyFixes THEN firstLanded ELSE secondLanded
      dequeueDone == IF ApplyFixes THEN secondLanded ELSE firstLanded
      calledDequeue == IF ApplyFixes THEN o1 = "ok" ELSE TRUE
      how == IF queued # 0 THEN "dequeued" ELSE "absent"
      \* `recorded`: absent on a retry owes again only after an earlier try called the dequeue (`dequeue_tried`)
      again == how = "dequeued" \/ (ApplyFixes /\ dtried[v])
      tries == utries[v] + 1
  IN /\ mergeOk' = IF postDone THEN [mergeOk EXCEPT ![Pin(v)] = "failure"] ELSE mergeOk
     /\ dtried' = [dtried EXCEPT ![v] = @ \/ calledDequeue]
     /\ queued' = IF dequeueDone THEN 0 ELSE queued
     /\ IF o1 = "ok" /\ o2 = "ok"
        THEN \* `_record` and `recorded`
             /\ undo' = [undo EXCEPT ![v] = IF @ = "owed" THEN "done" ELSE @]
             /\ act' = IF again THEN WantedAgain(v) ELSE act
             /\ UNCHANGED <<utries, atries>>
        ELSE \* `_failed_call`; given up after a try called the dequeue, `gave_up` owes the open visit's queue
             \* again (fixed)
             /\ utries' = [utries EXCEPT ![v] = IF undo[v] = "owed" THEN tries ELSE @]
             /\ undo' = [undo EXCEPT ![v] = IF @ = "owed" /\ tries >= MaxTries THEN "failed" ELSE @]
             /\ act' = IF ApplyFixes /\ undo[v] = "owed" /\ tries >= MaxTries /\ (dtried[v] \/ calledDequeue)
                       THEN WantedAgain(v) ELSE act
             /\ UNCHANGED atries
     /\ reowed' = [w \in Visits |-> reowed[w] \/ (act[w] = "done" /\ act'[w] = "owed")]

CarryUndo ==
  /\ wpc = "idle"
  /\ \E v \in Visits :
       /\ <<"undo", v>> \in batch
       /\ batch' = batch \ {<<"undo", v>>}
       /\ IF ApplyFixes /\ undo[v] # "owed"
          THEN UNCHANGED <<act, undo, atries, utries, dtried, reowed, queued, mergeOk>>
          ELSE \E o1, o2 \in Outcomes : UndoTry(v, o1, o2)
  /\ UNCHANGED <<vst, deleted, wpc, wv, merged, later, badMerge>>

(* `queued_by_tico`: an open visit of the live task queues that head (owed or done) and has not taken it back. *)
QueuedByTico(h) == \E v \in Visits :
  vst[v] = "open" /\ ~deleted /\ act[v] \in {"owed", "done"} /\ undo[v] = "none" /\ Pin(v) = h

(* `tracked`: an open task links the PR; fixed, also while Tico owes taking it out or gave up on that. *)
Tracked == ~deleted \/ (ApplyFixes /\ \E v \in Visits : undo[v] \in {"owed", "failed"})

GroupMerge ==
  /\ queued # 0 /\ ~merged
  /\ QueuedByTico(queued) \/ ~Tracked        \* success, or neutral for a PR nobody tracks
  /\ merged' = TRUE
  /\ badMerge' = (badMerge \/ ~QueuedByTico(queued))
  /\ queued' = 0
  /\ UNCHANGED <<vst, deleted, act, undo, atries, utries, dtried, reowed, batch, wpc, wv, mergeOk, later>>

(* `merge_order.release_one`: main lost the order with the delete and queued L; fixed, L is its owner's. *)
LaterRead ==
  /\ later = "held"
  /\ later' = IF merged THEN "queued"
              ELSE IF deleted THEN (IF ApplyFixes THEN "told" ELSE "queued")
              ELSE "held"
  /\ later' # later
  /\ UNCHANGED <<vst, deleted, act, undo, atries, utries, dtried, reowed, batch, wpc, wv, queued, mergeOk, merged, badMerge>>

Next == Back \/ Again \/ Delete \/ ReadBatch \/ CarryAct \/ Enqueued \/ EnqueueRefused \/ CarryUndo
        \/ GroupMerge \/ LaterRead

Spec == Init /\ [][Next]_vars

Quiet == wpc = "idle" /\ batch = {} /\ \A v \in Visits : act[v] # "owed" /\ undo[v] # "owed"

NoMergeOfUnapprovedOrDeletedTask == ~badMerge
(* A head with success is one Tico queues, or one whose enqueue call is out or whose undo is owed. An undo given up
   (every try failed) may leave it: `tracked` then fails the PR's merge group, and a person takes it from there. *)
Settling(h) ==
  \/ wpc = "enqueuing" /\ Pin(wv) = h
  \/ \E v \in Visits : Pin(v) = h /\ undo[v] \in {"owed", "failed"}
  \/ \E v \in Visits : Pin(v) = h /\ act[v] = "moot" /\ reowed[v]   \* main's gap, kept: see the header
NoStaleMergeOkGreen == \A h \in Heads : mergeOk[h] = "success" => QueuedByTico(h) \/ Settling(h)
NoStrandedActiveVisit ==
  Quiet => \A v \in Visits : (vst[v] = "open" /\ ~deleted /\ act[v] = "done" /\ ~merged) => queued = Pin(v)
MergeOrderPreserved == later = "queued" => merged

=============================================================================
