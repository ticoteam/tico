-------------------------- MODULE PoolAutoscale --------------------------
(* One Pool, two slots for a paid Base and room for one machine's CPUs.
   A slot is a cloud_machine_pools row, made or not. Look is one pass of
   cloud_machines_autoscale.pool_scale with pool_scheduler.drain; a slot's
   own calls are cloud_machines_manager._act, whose write transaction reads
   the Pool's mode and every machine's CPUs (cloud_machines.cpu_over) before
   it asks HQ. Inventory is a complete read of HQ's list (sync).
   'up' counts the machines that use CPU at the provider under a key, known
   to the server or not. 'late' counts looks in a row that left a thing
   undone though nothing stood in its way.
   ApplyFixes = FALSE leaves out each guard: the gates main had around off,
   rollback and the first machine, and also the two it kept already (a lost
   answer holds its slot, unsaved work holds its disk), so that every
   promise is seen to rest on its guard.
   Abstracts which bot moves where, sizes, several providers, disk readings
   and the length of a cooldown. A replacement waits here for the old machine's
   CPUs, since one machine fills the ceiling. *)
EXTENDS Naturals, FiniteSets
CONSTANTS ApplyFixes
VARIABLES mode, slot, up, unsaved, need, idle, cool, late, broke
vars == <<mode, slot, up, unsaved, need, idle, cool, late, broke>>

Keys == {1, 2}
Cap == 1
Slots == {"none", "want", "asked", "unknown", "refused",
          "ready", "stopping", "asleep", "deleting"}

Init == /\ mode = "on" /\ slot = [k \in Keys |-> "none"]
        /\ up = [k \in Keys |-> 0] /\ unsaved = [k \in Keys |-> FALSE]
        /\ need = FALSE /\ idle = FALSE /\ cool = FALSE
        /\ late = [off |-> 0, roll |-> 0, seed |-> 0]
        /\ broke = {}

In(states) == {k \in Keys : slot[k] \in states}
Coming == In({"want", "asked", "unknown"})
(* What the commit counts against the ceiling. A machine that is stopping or
   being deleted, or whose create was never answered, may still run. *)
Held == IF ApplyFixes
        THEN Cardinality(In({"asked", "unknown", "ready", "stopping"})
                         \cup {k \in In({"deleting"}) : up[k] > 0})
        ELSE Cardinality(In({"asked", "ready"}))
Room == Held + 1 <= Cap

(* People and work. *)
Switch == /\ mode' = IF mode = "on" THEN "off" ELSE "on"
          /\ cool' = TRUE
          /\ UNCHANGED <<slot, up, unsaved, need, idle, late, broke>>
(* A placement, a sign-in or a count asks for a key, whatever the Pool is set to. *)
Count(k) == /\ slot[k] = "none"
            /\ slot' = [slot EXCEPT ![k] = "want"] /\ cool' = TRUE
            /\ UNCHANGED <<mode, up, unsaved, need, idle, late, broke>>
Queue == /\ mode = "on" /\ ~need /\ need' = TRUE
         /\ UNCHANGED <<mode, slot, up, unsaved, idle, cool, late, broke>>
BotTurns == /\ idle' = ~idle
            /\ UNCHANGED <<mode, slot, up, unsaved, need, cool, late, broke>>
CoolOver == /\ cool /\ cool' = FALSE
            /\ UNCHANGED <<mode, slot, up, unsaved, need, idle, late, broke>>
Work(k) == /\ slot[k] = "ready"
           /\ unsaved' = [unsaved EXCEPT ![k] = ~unsaved[k]]
           /\ UNCHANGED <<mode, slot, up, need, idle, cool, late, broke>>

(* A create or a wake is committed under the write lock, then HQ is asked. *)
Commit(k) ==
    /\ slot[k] = "want" /\ Room
    /\ ApplyFixes => mode = "on"
    /\ slot' = [slot EXCEPT ![k] = "asked"]
    /\ broke' = IF mode = "off" THEN broke \cup {"off"} ELSE broke
    /\ UNCHANGED <<mode, up, unsaved, need, idle, cool, late>>
(* A Base of a Pool that is off wakes only to save what its disk alone has. *)
Wake(k) ==
    /\ slot[k] = "asleep" /\ Room
    /\ ApplyFixes => mode = "on" \/ unsaved[k]
    /\ slot' = [slot EXCEPT ![k] = "ready"] /\ up' = [up EXCEPT ![k] = 1]
    /\ broke' = IF mode = "off" /\ ~unsaved[k] THEN broke \cup {"off"} ELSE broke
    /\ UNCHANGED <<mode, unsaved, need, idle, cool, late>>

(* A machine being deleted is replaced: its key is asked for again beside it. The
   fix counts the old one too; without it, a key left out all it runs. *)
Replace(k) ==
    /\ slot[k] = "deleting"
    /\ ApplyFixes => (Room /\ mode = "on")
    /\ slot' = [slot EXCEPT ![k] = "asked"]
    /\ broke' = IF mode = "off" THEN broke \cup {"off"} ELSE broke
    /\ UNCHANGED <<mode, up, unsaved, need, idle, cool, late>>

Made(k) == /\ slot[k] = "asked" /\ up[k] < 2
           /\ slot' = [slot EXCEPT ![k] = "ready"]
           /\ up' = [up EXCEPT ![k] = @ + 1]
           /\ UNCHANGED <<mode, unsaved, need, idle, cool, late, broke>>
Refuse(k) == /\ slot[k] = "asked" /\ slot' = [slot EXCEPT ![k] = "refused"]
             /\ UNCHANGED <<mode, up, unsaved, need, idle, cool, late, broke>>
LostReply(k) == /\ slot[k] = "asked" /\ up[k] < 2
                /\ slot' = [slot EXCEPT ![k] = "unknown"]
                /\ \E made \in {0, 1} : up' = [up EXCEPT ![k] = @ + made]
                /\ UNCHANGED <<mode, unsaved, need, idle, cool, late, broke>>
Inventory(k) == /\ slot[k] = "unknown"
                /\ slot' = [slot EXCEPT ![k] = IF up[k] > 0 THEN "ready" ELSE "refused"]
                /\ UNCHANGED <<mode, up, unsaved, need, idle, cool, late, broke>>
Forget(k) == /\ ~ApplyFixes /\ slot[k] = "unknown"
             /\ slot' = [slot EXCEPT ![k] = "want"]
             /\ UNCHANGED <<mode, up, unsaved, need, idle, cool, late, broke>>
Pause(k) == /\ slot[k] = "ready" /\ slot' = [slot EXCEPT ![k] = "stopping"]
            /\ UNCHANGED <<mode, up, unsaved, need, idle, cool, late, broke>>
Stopped(k) == /\ slot[k] = "stopping"
              /\ slot' = [slot EXCEPT ![k] = "asleep"] /\ up' = [up EXCEPT ![k] = 0]
              /\ UNCHANGED <<mode, unsaved, need, idle, cool, late, broke>>
Gone(k) == /\ slot[k] = "deleting"
           /\ slot' = [slot EXCEPT ![k] = "none"] /\ up' = [up EXCEPT ![k] = 0]
           /\ unsaved' = [unsaved EXCEPT ![k] = FALSE]
           /\ UNCHANGED <<mode, need, idle, cool, late, broke>>

(* What a look could do now: nothing outside the server stands in its way. *)
Unwanted == In({"want", "refused"}) \cup {k \in In({"ready", "asleep"}) : ~unsaved[k]}
Wanting == need /\ Coming = {} /\ In({"refused"}) = {} /\ In({"none"}) /= {} /\ Room
Empty(S, all) == [k \in Keys |->
    IF k \notin S THEN slot[k]
    ELSE IF slot[k] \in {"want", "refused"} THEN "none"
    ELSE IF slot[k] \in {"ready", "asleep"} /\ (all \/ ~unsaved[k]) THEN "deleting"
    ELSE slot[k]]

LookOff == IF ApplyFixes THEN Empty(Keys, FALSE)
           ELSE IF cool THEN slot ELSE Empty(Keys, TRUE)
(* Main took back only the highest slot, and only one an earlier add made. *)
LookFailed == IF ApplyFixes THEN Empty(In({"refused"}), FALSE)
              ELSE Empty(In({"refused"}) \cap {2}, FALSE)
LookAdd == LET k == CHOOSE f \in In({"none"}) : TRUE
           IN IF ApplyFixes \/ (idle /\ ~cool) THEN [slot EXCEPT ![k] = "want"] ELSE slot
Later(n, stuck) == IF ~stuck THEN 0 ELSE IF n < 2 THEN n + 1 ELSE n

Look ==
    LET offers == mode = "off"
        failed == mode = "on" /\ In({"refused"}) /= {}
        adds == mode = "on" /\ ~failed /\ Wanting
        next == IF offers THEN LookOff
                ELSE IF failed THEN LookFailed
                ELSE IF adds THEN LookAdd ELSE slot
        same(S) == \E k \in S : next[k] = slot[k]
    IN /\ slot' = next
       /\ broke' = IF \E k \in Keys : next[k] = "deleting" /\ slot[k] /= "deleting" /\ unsaved[k]
                   THEN broke \cup {"disk"} ELSE broke
       /\ need' = IF adds /\ next /= slot THEN FALSE
                  ELSE IF failed /\ next /= slot THEN TRUE ELSE need
       /\ cool' = (cool \/ next /= slot)
       /\ late' = [off |-> Later(late.off, offers /\ same(Unwanted)),
                   roll |-> Later(late.roll, failed /\ same(In({"refused"}))),
                   seed |-> Later(late.seed, adds /\ next = slot)]
       /\ UNCHANGED <<mode, up, unsaved, idle>>

Next == \/ Switch \/ Queue \/ BotTurns \/ CoolOver \/ Look
        \/ \E k \in Keys : \/ Count(k) \/ Work(k) \/ Commit(k) \/ Wake(k)
                           \/ Replace(k)
                           \/ Made(k) \/ Refuse(k) \/ LostReply(k)
                           \/ Inventory(k) \/ Forget(k) \/ Pause(k)
                           \/ Stopped(k) \/ Gone(k)
Spec == Init /\ [][Next]_vars

TypeOK == /\ mode \in {"on", "off"} /\ slot \in [Keys -> Slots]
          /\ up \in [Keys -> 0..2] /\ unsaved \in [Keys -> BOOLEAN]
          /\ need \in BOOLEAN /\ idle \in BOOLEAN /\ cool \in BOOLEAN
          /\ late \in [off : 0..2, roll : 0..2, seed : 0..2]
          /\ broke \subseteq {"off", "disk"}
(* One machine at most runs under a key. *)
UniqueCurrentKey == \A k \in Keys : up[k] <= 1
(* What runs and what was asked for stay within the ceiling. *)
FundedCapacity == up[1] + up[2] + Cardinality(In({"asked"})) <= Cap
OffNoNewCommit == "off" \notin broke
NoUnsafeDelete == "disk" \notin broke
(* One look is enough: off empties what it can, a refused slot is taken back
   wherever it is, and waiting work gets its slot with no idle bot to seed it. *)
OffProgress == late.off = 0
RollbackProgress == late.roll = 0
SeedlessProgress == late.seed = 0
=============================================================================
