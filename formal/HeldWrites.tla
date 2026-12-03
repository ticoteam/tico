---------------------------- MODULE HeldWrites ----------------------------
(***************************************************************************)
(* The offline write queue in web/src/data/held.ts.                        *)
(*                                                                         *)
(* Promise: a held write is never dropped silently. Until its promise      *)
(* settles it is either still held or being sent (NoSilentDrop), and the   *)
(* queue sends in order (SentInOrder).                                     *)
(*                                                                         *)
(* Actions and the code they stand for:                                    *)
(*   Hold(w)        hold(send)                                             *)
(*   StartFlush     connectionChanged('live') -> flushHeld(): first send   *)
(*   SendOk         `item.resolve(await item.send())`, shift, next send    *)
(*   SendRefused    the send throws a non-network error: item.reject       *)
(*   SendNetFail    the send throws a network error: flushHeld returns     *)
(*   ClearHeld      clearHeld() (sign-out): rejects and drops all held     *)
(*                                                                         *)
(* ApplyFixes = FALSE is main before FV-7: flushHeld shifts items[0] after *)
(* a send settles even when clearHeld() emptied the queue meanwhile and a  *)
(* new write was held, so that write is removed unsent and its promise     *)
(* never settles. ApplyFixes = TRUE is the fix: clearHeld bumps a          *)
(* generation and the flush stops, leaving the queue alone, when its       *)
(* generation is stale or items[0] is not the item it sent.                *)
(*                                                                         *)
(* `held` is Len(items), what heldCount() returns, and `sent` the writes  *)
(* whose send was called: the conform trace logs both with `outcome`      *)
(* (scripts/check_formal.py, web/src/data/held.trace.test.ts).          *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Writes, MaxClears, ApplyFixes

None == "none"

VARIABLES items, held, outcome, sent, inflight, flushing, gen, flushGen

vars == <<items, held, outcome, sent, inflight, flushing, gen, flushGen>>

Range(s) == {s[i] : i \in DOMAIN s}

TypeOK ==
  /\ items \in Seq(Writes)
  /\ held = Len(items)
  /\ outcome \in [Writes -> {"none", "pending", "resolved", "rejected"}]
  /\ sent \subseteq Writes
  /\ inflight \in Writes \cup {None}
  /\ flushing \in BOOLEAN
  /\ gen \in 0..MaxClears
  /\ flushGen \in 0..MaxClears

Init ==
  /\ items = <<>>
  /\ held = 0
  /\ outcome = [w \in Writes |-> "none"]
  /\ sent = {}
  /\ inflight = None
  /\ flushing = FALSE
  /\ gen = 0
  /\ flushGen = 0

SetItems(s) == items' = s /\ held' = Len(s)

Settle(w, how) ==
  outcome' = [outcome EXCEPT ![w] = IF @ = "pending" THEN how ELSE @]

(* hold(send): a write is held once. *)
Hold(w) ==
  /\ outcome[w] = "none"
  /\ SetItems(Append(items, w))
  /\ outcome' = [outcome EXCEPT ![w] = "pending"]
  /\ UNCHANGED <<sent, inflight, flushing, gen, flushGen>>

(* flushHeld() when not already flushing: send items[0]. *)
StartFlush ==
  /\ ~flushing
  /\ items # <<>>
  /\ flushing' = TRUE
  /\ inflight' = Head(items)
  /\ sent' = sent \cup {Head(items)}
  /\ flushGen' = gen
  /\ UNCHANGED <<items, held, outcome, gen>>

(* After a send settled: drop it from the queue and send the next one, or stop. *)
Continue(rest) ==
  IF rest # <<>> THEN /\ inflight' = Head(rest)
                      /\ sent' = sent \cup {Head(rest)}
                      /\ UNCHANGED flushing
                 ELSE /\ inflight' = None
                      /\ flushing' = FALSE
                      /\ UNCHANGED sent

AfterSettle ==
  IF ApplyFixes /\ (flushGen # gen \/ items = <<>> \/ Head(items) # inflight)
  THEN (* the fix: the queue changed under the send, leave it and stop *)
       /\ UNCHANGED <<items, held, sent>>
       /\ inflight' = None
       /\ flushing' = FALSE
  ELSE (* main: items.shift() takes whatever is first now *)
       /\ SetItems(IF items = <<>> THEN <<>> ELSE Tail(items))
       /\ Continue(IF items = <<>> THEN <<>> ELSE Tail(items))

SendOk ==
  /\ flushing /\ inflight # None
  /\ Settle(inflight, "resolved")
  /\ AfterSettle
  /\ UNCHANGED <<gen, flushGen>>

SendRefused ==
  /\ flushing /\ inflight # None
  /\ Settle(inflight, "rejected")
  /\ AfterSettle
  /\ UNCHANGED <<gen, flushGen>>

(* A network error: the write stays first in the queue for the next return to live. *)
SendNetFail ==
  /\ flushing /\ inflight # None
  /\ inflight' = None
  /\ flushing' = FALSE
  /\ UNCHANGED <<items, held, outcome, sent, gen, flushGen>>

(* clearHeld(): reject everything held and empty the queue (the send in flight keeps running). *)
ClearHeld ==
  /\ gen < MaxClears
  /\ outcome' = [w \in Writes |-> IF w \in Range(items) /\ outcome[w] = "pending" THEN "rejected" ELSE outcome[w]]
  /\ SetItems(<<>>)
  /\ gen' = gen + 1
  /\ UNCHANGED <<sent, inflight, flushing, flushGen>>

Next ==
  \/ \E w \in Writes : Hold(w)
  \/ StartFlush
  \/ SendOk
  \/ SendRefused
  \/ SendNetFail
  \/ ClearHeld

Spec == Init /\ [][Next]_vars

(* A write whose promise has not settled is still held or is being sent. *)
NoSilentDrop ==
  \A w \in Writes : outcome[w] = "pending" => (w \in Range(items) \/ w = inflight)

(* Writes go out in the order they were held: while the queue is the one the flush started on, what is being sent
   is the first write held. *)
SentInOrder ==
  (flushing /\ inflight # None /\ gen = flushGen) => (items # <<>> /\ Head(items) = inflight)

=============================================================================
