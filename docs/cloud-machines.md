# Tico machines

A **Tico machine** is a Boat sandbox that Tico HQ starts, stops and deletes for the
server (`backend/cloud_machines.py` decides when; HQ talks to boat). This page is for whoever builds the machine
image: how the base snapshot is made and refreshed, and how a new machine becomes a runner.

## Pools and scaling

In **Settings → Computers**, [create a Pool](computers.md#pools) for each group of machines that can
share work. A Pool can combine your own enrolled computers with Tico machines. The default Pool holds
the existing shared fleet. Dedicated Tico machines and temporary overflow machines stay out of the picker.

Open a Pool’s **Settings** to set how many Tico machines it uses. **Off** leaves the Pool to your machines: nothing more
is made or started for it, whatever changed lately, and each Tico machine it has is emptied and deleted, a sleeping one
too. One that holds the only copy of something (a turn still running, a checkout not saved to GitHub, an agent no other
computer can take) stays until that is safe, and its row in the Pool says what it waits for. While the default Pool is
off or set to 0 machines, no agent can be put on the shared machine and no sign-in starts it.
**Fixed** sets a count from 0 to 8. **Automatic** sets a minimum from 0 to 8. A minimum of zero lets all
Tico machines scale down while your machines remain in the Pool. For example,
`tico pool set production --tico-machines auto --min 0` sets that policy for Production alone.
**Always on** keeps provisioned machines awake when idle. **Burst overflow** controls temporary capacity
separately. The default Pool shows active overflow machines and their visiting agents.

## Your own server with Cloud Burst

A server you host yourself never needs Tico Cloud. Link it to a Tico Cloud company in **Settings → General** to add
cloud machines to your own. Linking starts nothing: agents stay on your computers, and every Pool keeps
**Tico machines** and **Burst overflow** off, until an admin turns one on. An agent can still be given a Tico machine of
its own.
**Automatic** with a minimum of 0 suits most Pools.

Cloud machines need three things: a public `https://` address for the server (`TICO_PUBLIC_URL`), a payment method on
the Tico Cloud company, and credit above $0. **Settings → Computers** says which one is missing. When credit runs out,
cloud machines pause and your own computers keep working.

To turn overflow on, an admin switches on **Burst overflow** for a Pool in **Settings → Computers**; nothing else is
needed. From a script, `tico settings burst-rehome on` and then `tico settings burst-autoscale on` turn on the two company
settings behind it.

### Using your computers with cloud capacity

For a new Pool assignment, Tico looks for compatible online machines with disk space and room to start work.
It prefers your computers when they have room. A Tico machine that is running and **Always on** counts as one of
them: it runs, and costs the same, as long as any agent lives there. While one has at least twice the turn time of
another with room, an idle agent moves over, at most one every six hours from each. If your computers are busy, a
Tico machine that is already running can take the assignment. When all online choices are busy, Tico queues on one of
them before waking a sleeping machine. With no suitable online machine, it can wake a configured Tico machine.

For agents that already have a home, [overflow](#overflow-computers) checks each home separately. Work that
can run at home can prepare on an idle worker, but it cannot trigger a launch or hide a busy home’s queue.
If capacity returns before the launch, the wait resets. A disconnected computer follows a different rule.
After ten minutes offline, a published agent with eligible queued work can move to another machine in its
Pool. On recovery, Tico moves eligible idle agents back from paid machines that can pause at most once per
receiving computer every 30 minutes, subject to disk space and capacity. An idle agent with no unpublished work whose
online computer has been unable to start its queued work for ten minutes, such as for a missing sign-in, can also move,
at most once every six hours: only to an online computer in its Pool that has room and can run that work.

## Machine status

Machine status follows live runner contact: a runner seen within the normal online window shows **Running** when
HQ's last machine record still says **Starting**. **Stopping**, **Stopped**, **Deleted** and **Failed** stay as recorded,
even while a runner still checks in. Enrollment and subsequent heartbeats finish a
pending `starting` transition, so the next heartbeat repairs an old record too. A heartbeat does not cancel a stop
already reserved by the scheduler.

When HQ rate-limits a heartbeat (429), the scheduler asks again after its `Retry-After`, 15 seconds at most, rather
than at the next minute's heartbeat: a missed renewal can stop a machine under live work.
When HQ refuses a heartbeat because the machine is no longer running, the scheduler refreshes its machine list
on the next look. If HQ lists the machine as stopped, work can resume the same machine and disk. An HQ report
that the machine failed or was deleted allows a replacement.

A stopped machine stays asleep while its queued tasks wait for a person, a snooze, a prerequisite or a check.
Health and Computers show those waits. With no other reason, Computers says **asleep; starts when work can run**.
Samples and load from the last boot do not mean an asleep machine is failing to report. They still hold new starts
once it is running, but raise no load warning after a planned stop, even with recent runner contact. Last-boot
readiness can wake the machine for a fresh report too; stale samples and memory holds do not block that wake.
Health ages the next job that can run past those last-boot holds, so old task waits do not age newly queued work.
Work that can run but has waited over 15 minutes for the machine to start is a Health problem.

A machine started for work that then did not run there is not started for that same work again (**Started, but its
work did not run there**). On the shared machine that holds only for the work that was waiting at that start: another
bot's work that can run later, or new work, starts it again. **Run now** on a task whose run is already waiting starts
it again too.

## Shared or own

A bot in cloud mode is either on the company's shared **Tico machine** (Base) or on its **own**. Every new bot starts
on the shared one, Builders and the Video Owner included: Tico makes Base Large with **Always on** off (so it pauses after
30 minutes idle instead of spending credit while idle; owners and admins can turn **Always on** on anytime with
`tico cloud set --always-on` or the `tico_cloud_set` MCP tool), and when it is busy, heavy
turns spill onto the company's Large overflow computers (see [Overflow computers](#overflow-computers)) instead of each
bot keeping a machine of its own. That default is read once, when the bot first gets a cloud machine row; after that a
person can change placement under **Computer**, and a bot already
set to its own machine keeps it. A bot on **Your Computer** (a laptop or a server of your own) is never moved by any of
this.

- A bot set to its own machine that has no computer yet when it goes live (a new company's Builder) goes on the shared
  machine first: its own is made for work, and it has none before it is live. It stays on the shared machine until a
  person switches it to its own.
- Before a bot's cloud machine enrolls (a new company's first minutes), the bot waits for it rather than for a person:
  its task says "<bot> is waiting for Shared cloud machine to start" with a link to Settings > Computers, which lists
  the machine with its state (Being made, Starting, Stopped, Out of credit, or the problem). It asks nobody until the
  machine failed (Replace machine) or the company is out of credit (Add credit). A go-live meanwhile answers 202 and
  finishes once the machine is up and has the bot's repository, like `waiting_for_repository`; one on a failed machine
  is refused `cloud_computer_failed`, and out of credit `out_of_credit`.
- The shared machine is one row and one HQ machine, key `_shared` (a bot's own machine is keyed by the bot id, and no
  bot id has an underscore). It is on while any bot on it wants it (work, a move, a watcher's wake) and pauses once
  every bot on it has had no turn out and no activity for its Pause after (`pause_minutes`: 30 by default, whole
  minutes from 5 to 1440; Always on never pauses). Its size, Pause after and Always on are the
  company's, set by owners and admins (`POST /api/v2/cloud-machines/shared`, which takes `pause_minutes` too). They can
  also delete it, to replace a broken one (`DELETE /api/v2/cloud-machines/shared`): HQ deletes its disk, its computer is revoked, its size, Always on
  and members stay, and a member's next work makes a fresh one. The row keeps the old id as `deleted`: HQ keeps the
  machine live until boat confirms, and a create meanwhile answers with it, which is not taken for the new one. A bot's own machine is deleted once the bot runs
  elsewhere (`DELETE /api/v2/bots/{bot}/cloud-machine`).
  To replace it while the bot stays on its own cloud machine, use **Replace machine** under Computer in the bot editor,
  or `POST /api/v2/bots/{bot}/cloud-machine/replace` with an `Idempotency-Key`: it uses the same deletion, keeps size, Always on, Pause after and placement, and refuses while a turn is running (409).
  The next work makes a fresh machine; its first enrollment gets the company plan under the admin placement rule below.
  Explicit replacement of an own or shared machine resets its retry budget even while old ids still await deletion.
- **Several Bases.** A company's first shared Base comes with its default Pool, unless it has a Pool already, and that
  Pool moves agents between Bases, adds them and removes them. An agent Tico places on a Base there joins the Pool; in a
  Pool a person made, people choose its agents. A self-hosted server with no shared Base has no Pool until someone makes
  one. The default Pool accepts a count of 0 to 8 Tico machines (shared Bases). Base 1 is `_shared`; Base 2 and up are `_shared:2` and so
  on, each its own HQ machine named "Shared cloud machine 2" and so on. Base 1's machine is made with the first work that
  needs it. Any other machine a Pool counts is made whether or not a bot could move to it yet, and queued work moves
  there once it is up. A new Base starts
  with Base 1's size, Always on, Pause after and Grow storage, and a change to them changes every Base. In a named Pool,
  changing them (`PATCH /api/v2/pools/{pool}`) changes every machine that Pool rents, and no other. A removed Base's
  number stays free while the others make up the count, so the numbers may skip one.
  - **How many.** By default Tico chooses (`auto`, with a floor of 1 Base). Owners and admins may fix the count
    (`bases` on `POST /api/v2/cloud-machines/shared`, `tico cloud set --bases 2`) or go back to auto with a floor
    (`bases_mode: "auto"` and `bases_min`, `tico cloud set --bases auto --min 2`; a count under the floor rises to it
    now). The count and floor also accept zero (`tico cloud set --bases 0` or `tico pool set default --tico-machines auto --min 0`).
    A zero count preserves the shared settings. It does not automatically migrate bots to your computers.
    `GET /api/v2/cloud-machines` shows `bases`, `bases_mode`, `bases_min`, `bases_max` (the most auto adds: what
    HQ's CPU cap leaves after the company's own machines and one overflow machine, each Base at Base 1's size and at
    least 8 CPUs) and `bases_change`, the last change (`at`, `from`, `to`, `reason`: person, disk, disk_critical, load,
    job, work, disk_full, quiet, consolidated, off or create_failed; `by`). Each change is a `cloud_machine.bases_changed` event.
  - **What people see.** Settings → Computers lists all named Pools from `GET /api/v2/pools`.
    Each Pool shows working and assigned agents, machine status and free disk where reported.
    The default Pool also uses `shared.pool` from `GET /api/v2/cloud-machines` for machine state,
    disk warnings, overflow and the last scaling change. Self-hosted companies can use Pools without this data;
    `hybrid` there says whether the server is linked to Tico Cloud and what its cloud machines wait for (`reason`, `billing_url`).
  - **Auto adds a Base**, one at a time, when no Base is being made or emptied, 6 hours after the last change, and the
    company is open: when no Base has room to take another bot and one has been under 15% or 10 GB free for 6 hours
    (disk) or under 8% or 8 GB free for 2 hours (disk_critical). A missing disk reading keeps that time but never adds
    a Base itself. It also adds one when turns waited on a Base 60% of the last 3 hours, with overflow on or off
    (load, from the pool pressure ledger, `cloud-pool-pressure`). A Pool on Automatic also adds one when a compute job
    has waited 15 minutes for room that no computer has and a new machine would (job; one that needs Docker counts on
    the sizes HQ says run it), or when a bot has work that could start and no computer of the Pool can take it (work),
    or that is stuck under the disk floor while every computer is low (disk_full);
    the 6 hours then count only from the last machine added for any of these. Before that, a paused machine with the room is
    woken for a job. One idle bot from the fullest or busiest Base moves to a new Base at once, when one can.
  - **Auto removes a Base** above the floor 24 hours after any change, when each of the last 3
    days had no waiting turn and at most an hour of overflow, the Bases left would average at least 45% free disk with
    what its bots bring (their sessions, not its images and caches), and their turn places, without the one each keeps
    for people, would have held those days' busiest hour at 60%. With a floor of 0, the last one goes too once no bot
    lives there. A Pool gives up an empty Base first, then a sleeping one, then the one with the fewest bots, then the
    highest; Base 1 only goes last, since sign-ins run there. It is emptied as below, and is not kept when another add
    comes due meanwhile.
  - **Auto consolidates a sleeping Base** (`consolidated`), on the same 24 hours and one at a time, but without
    waiting for quiet days: a stopped Base above the floor with no turn, queued work or compute job, that is empty or
    under 15% or 10 GB free, when at least the floor's number of Bases is running and those with room can take every
    bot on it. The fullest goes first. One with a pinned bot or a checkout that was never published stays.
    Work queued for a paused bot does not hold it, and an archived bot still set to run there is let go, not moved.
    Before it is deleted it wakes to save the task checkouts left on its disk, an archived bot's too.
  - **Auto takes back a Base HQ will not make** at once, whatever the cooldowns: when a Base has no
    computer and HQ refused its create, it never enrolled, or the company is out of credit, its bot goes back and its
    row is deleted (`create_failed`). No bot is placed on such a Base meanwhile. Only the machine
    that failed goes, and one its minimum or fixed count asks for stays and is tried again. A create whose answer was lost
    keeps its place until HQ's list says whether the machine exists.
  - **CPU ceilings.** Every create and start, of a Base, a bot's own machine or an overflow machine, first adds up the
    CPUs in use: machines that run, start, stop without HQ having said they stopped, are asked for, or are replaced but not yet gone,
    each at its own provider's size. One that would pass the company's ceiling (`caps.max_cpu` on HQ's list) or its
    provider's (`max_cpu` beside that provider's sizes) is not asked for: it waits as if HQ had refused it (`cpu_cap`).
  - **Placement.** A pool skips computers reporting less than 15% or 10 GiB free, even if every computer
    is low. A compatible sleeping machine with space can wake. If none qualify, placement waits.
    Among otherwise equal choices, computers within 10 GiB of the most free space compete on least turn
    time this past week, then fewest bots.
  - **New turns.** Claims on cloud and pool computers, including bots already assigned there, stop only
    under a hard floor: less than 5% or 5 GiB free (`HOLD_FREE_PCT`, `HOLD_FREE_GB`), well under the 15% or
    10 GiB placement and grow line, so a full Large machine that cannot grow still runs the work that frees space.
    Running turns finish. Queued jobs can be claimed once space recovers. The newest recent disk sample since boot
    takes priority over the readiness report. A missing reading alone does not hold work. Health, the chat and
    the Turns line name the hold (`disk_full` in `backend/wait_reasons.py`). The old computer also checks for
    [generated files left after moves](worktrees.md#low-disk).
  - **Out of room.** Work never waits on an exhausted computer while another of the Pool has room and can run it.
    Under the hard disk floor, every look moves one bot with work that could start elsewhere, once its running turns
    end, to a computer that is up and has room. After 10 unbroken minutes such work also wakes a sleeping one with
    room, and on Auto adds a Tico machine (`disk_full`) when no computer with room can host the bot. A computer that has held new turns
    for its CPU, its memory or missing readings for 10 unbroken minutes gives up one such bot every five minutes, to a
    computer that is up. A computer takes at most one of these bots a minute, so its next disk reading counts what the
    last one brought. The bot's task worktrees follow it: the old computer saves each to GitHub and removes it, and a
    turn on that task starts after that.
  - **Saved sessions.** A queued turn that must go on in a session saved on the computer its bot left stays queued. The
    bot goes back for it, when idle, once that computer can take it, awake or asleep, with at least 8% and 8 GB free.
    Auto keeps a machine such a turn waits for, unless its disk is under that. If the computer is removed, the turn
    is offered where its bot is now, and is held for a person when the saved session cannot be resumed there.
  - **Moves.** A nearly full computer gives up at most one eligible bot an hour. Below 8% or 8 GB free it can
    move one every five minutes. The next check uses the current disk reading and the last successful move.
    An existing destination must have over 25% or at least 25 GB free and clear both low disk thresholds.
    Bots idle for 15 minutes go first, then the one whose sessions take the most space. Otherwise no bot leaves the computer
    where a queued turn must go on in its saved session. If that computer was removed, the turn starts fresh, or
    waits for a person when its run had already done some work.
    Gentle moves happen at most once every six hours per Base. A Base under 35% free gives a
    bot to a roomy one with 30 points more free, and a Base with at least twice another's turn time this week, while
    turns waited in the last day (with running **Always on** Tico machines, at any time and every half hour), gives it the bot that best evens them (never flipping which is busier). A bot moved
    gently stays 7 days (one moved off a silent or full computer goes home as soon as that computer is well); nothing moves gently while a Base is being made or emptied, or 6 hours after the count changed.
    Apart from **Out of room**, only a bot that loses nothing moves: no turn running, none queued that could start now or must resume there (a
    paused bot's or a held turn waits for it wherever it goes), no live call, no pin, its checkout published, and no
    task worktree.
  - **Fewer Bases** empties the highest ones the same way, one such bot a look, except that a bot with idle task
    worktrees goes too: the Base's computer saves each one to GitHub and removes it, and the bot's new Base sets it up
    again. Then it deletes each emptied Base's machine, never before those saves, and, once HQ confirms, its row. A
    save the computer refused waits for its retry, and the machine may pause until then. A Base still being emptied
    3 hours after the count went down, or whose computer has used up its quick retries of a save, shows "Waiting to
    finish moving bots or saving worktrees" and the pool needs attention.
    Overflow works per Base: a bot spills over when its own Base is busy and comes back to that Base.
- **Wake now.** A stopped machine is woken once for a bot's newest queued work; if that wake runs nothing, it is not
  woken for the same work again, and the bot's chat and Health's Turns line say so ("its cloud machine was woken at
  21:40 UTC and ran nothing"). Those who manage the bot get **Wake now** in the chat, which is
  `POST /api/v2/bots/{bot}/cloud-machine/wake` (`asked_again`): it forgets the spent wake, so the next look wakes the
  machine again. Newer work and an Always on machine are woken for anyway.
  Those old ids stay fenced until HQ settles them; they do not block the new machine.
- Its computer is "Shared cloud machine", owned by the company owner and open to member bots: a bot that joins is
  assigned to it, one that leaves (to its own machine or a computer) is unassigned, and the machine keeps running.
  When the last bot leaves it idles to a stop like any other.
- A bot's own machine pauses by the same rule, with its own Pause after (`pause_minutes` on `POST /api/v2/bots/{bot}/cloud-machine`).
- A new cloud machine gets the company's plan when an admin moves a bot onto it. Before this, the bot waited on "login required" until someone
  signed in to the machine by hand. The machine takes a plan only when all of these hold: the machine is that bot's own cloud
  machine; the admin's choice put the bot there, either by moving it or by the machine's first enrollment for a bot an admin placed; no other bot on that machine already runs the same tool; and the machine has no plan or working sign-in of its
  own for that tool, with no run in progress. The machine skips plans that need reconnecting, plans at their limit, and API keys. It
  prefers the plan on the shared machine, then one on another cloud machine, then the plan with the lowest known usage.
  Nothing is stopped or reset. A member's moves, and any other assignment, never give a plan. When no plan fits, nothing
  changes and the bot keeps its current message and its Tico model path.
- A plan added, connected or reconnected after the bots were placed goes on each cloud machine's computer that needs it
  (the computer Connect signed it in on first, then the shared machine's, then the others), by the same rules: a computer
  with a plan for that tool, a working sign-in of its own (one missing, failed or refused does not count), or a run in
  progress keeps what it has. On a self-hosted company with one computer, that computer gets it; with several, the
  person gives it under Settings > Computers (Connect's computer still gets it).
- When a person picks a cloud machine for a bot and the move is refused, the change is not saved. The server answers 409 with
  `repository_unpublished`. That happens when the bot's history exists only on its current computer, GitHub does not have it,
  and the new machine has no copy. If no cloud machine exists yet, the refusal comes before one is made, so nothing is billed.
  The message says what to do: create the bot's repository on GitHub, and the computer then publishes its history.
  The bot editor puts the machine back and shows the message in a toast.
- Move active bots before removing their computer. For urgent revocation of a lost or compromised computer,
  the revoke API accepts an explicit `confirm_assigned: true`. If a revoked computer's last report said the
  bot's repository was unpublished, assigning the bot elsewhere verifies that GitHub has a non-empty copy
  or uses a copy already on the destination. A task checkout on a still-registered computer is saved there
  before the new computer restores it. If the save fails, correct the error in the task's worktree and the
  old computer retries the handoff automatically.
- A move waits, with no error, while a run is still going on the bot's old computer. The change is saved, and the bot moves
  once that run ends.
- Bots on one machine share its disk and `sudo`: they are one trust group, like bots sharing a computer today. Put a
  bot that must not see the others' files on its own machine.
- Tico models run on a cloud machine even though its bots don't run as their own user: the runner keeps the company's
  Agent Tools key and hands each turn only a pass for its model calls, but a bot there could still read the key from the
  runner. That is the company's own key on its own machine, a trade-off accepted for cloud machines only.
- One noisy bot cannot starve the rest past the runner's turns-at-once limit (Settings > Computers); there is no
  separate CPU accounting.
- Billing and caps are HQ's: the shared machine is one machine against the company's machine cap, whatever the
  number of bots on it.

## Size and Grow storage automatically

HQ offers four sizes: Small and Default have a 51 GB disk, Large 111 GB and XLarge 251 GB. Settings shows each size's
disk and price.

**Large is the size Tico recommends.** XLarge stays on offer but costs about as much as three Large machines, which
also spread the load and the risk, so it reads "XLarge (not recommended)" in Settings, with the reason and both prices
under it when picked. `GET /api/v2/cloud-machines` gives every size `recommended`, and XLarge a `note` saying why;
setting it (Settings, `tico cloud set`, `tico settings set`, the API) works and the answer carries the same `note`.
When a machine needs more room, give its busiest bots their own Large machine (the bot's Settings, Computer: Own cloud
machine, Size: Large) rather than a bigger one. A shared machine's Performance page says which bots: the one or two
that ran in every overload in the window ("Give A its own Large machine."). In a Pool it says to run their heavy
commands on the Pool instead ([`tico compute run`](computers.md#run-a-command-on-a-pool)), which costs nothing more.
A disk cannot shrink, so a size with less disk than the machine has now is refused (422 `too_small`) and is off
in Settings; replace the machine to start smaller. HQ resizes a machine only when it starts it, so a size chosen while
the machine runs (by a person, or by growing) drains it first: its runner takes no new turn ("restarts at a new size
once its turns finish"), and once no turn is out and no update is under way it stops, Always on too, and starts again
at the new size. Work queued meanwhile runs after the restart. A turn is never cut; a drain still waiting after 30
minutes is on Health. A stop HQ refuses is on Health at once ("Stop refused"); after three refused stops the machine
runs on at its size, takes work again, and the new size is tried again an hour later.

**Grow storage** (Settings, next to Always on) is on by default. The company sets it for the shared machine
(`grow_storage` on `POST /api/v2/cloud-machines/shared`); an own machine follows the company until its bot chooses
(`grow_storage` on `POST /api/v2/bots/{bot}/cloud-machine`). When it is on and the runner's newest disk reading shows
under 15% or under 10 GB free, the machine is set to the next size with more disk (Small or Default to Large) and
restarts at it as above (event `cloud_machine.grew`). Only a reading taken since the machine last started counts (one
from before a restart is of the old disk), at most 10 minutes old.

It never grows past Large by itself (a person may still pick XLarge, and an XLarge machine grows on if a bigger size
is listed), nor past the company's CPU cap at HQ. That count includes booting machines and unanswered create or start
requests. An unanswered start counts at the size requested from HQ. Other machines count at the larger of their
current and configured sizes. At Large it
says what to do instead: "Disk 92% full at Large. Add another shared Base or move its busiest bots." for a shared
Base, "… Free space on it." for a bot's own. When it cannot grow (Large, the largest size, over the cap, a size HQ refused, or a disk that did not grow with its size:
"disk not resized"), the machine is marked **Disk nearly full** with the reason, on Health, until the disk has room
again (`cloud_machine.grow_blocked`). A size HQ refuses at the start goes back to the size the machine runs at. HQ's
CPU cap, or HQ starting it at another size, is tried again after an hour; any other refusal waits until a person
changes the size or the switch (the same value again changes nothing). Settings shows the note only while it needs
someone. Health's disk check for a cloud machine uses the same reading and says nothing of a stopped machine.

## Tico support

Each cloud machine comes with a support helper, on by default. Tico staff and the Support Agent can use it to read
and change files and run commands, including through the machine user's `sudo`. That can reach bot workspaces and
credentials on the disk. Each machine keeps an owner log of support actions and who acted.

The owner can turn **Tico support can reach our cloud machines** off or back on in **Settings > People**. HQ holds
the switch for all of the company's cloud machines; a failed call leaves no saved local choice. Changes appear in
Tico's audit log under the owner's name. **Settings > Computers** shows each machine's helper state. See
[Tico support on cloud machines](support.md#tico-support-on-cloud-machines) for how it differs from app support access.

HQ registers the helper on machine creation and start. Its one-time enrollment code travels in
`TICO_SUPPORT_ENROLL_CODE`, with `TICO_SUPPORT_HQ_URL`, as sandbox environment variables, never in command text.
On the machine, HQ's install command downloads the helper's signed release, checks its signature and checksum,
enrolls it through standard input and starts its service. A failed helper install leaves the runner working. Existing
machines receive it on their next start, even from an old base snapshot. With the company switch off, HQ supplies no
helper enrollment code.

The helper is never installed on a shared host serving several companies. The shared cloud machine described above
belongs to one company, so it can have the helper.

## A stop never lands under a turn

The server decides an idle stop on a read of the hub, and a runner can claim work between that read and HQ's stop.
So before it asks HQ to stop or delete a machine it reserves the stop in a write transaction, the lock the claim also
takes: it decides again on what it reads there, and finds no turn leased or running on the machine's computer, or it
sends nothing. While the reservation holds (`cloud_machines.stop_until`, two minutes from the clock read under that
lock), and while HQ says the machine is stopping or stopped, that computer's claims get no new turn (`paused`: "This
cloud machine is stopping"), for every bot on the shared one, and its company-wide waiters do not hold other
computers. HQ saying it did not stop (a 4xx) lets the reservation go at once. An answer that leaves it open (no
answer, one that cannot be read, a 5xx, 402, or 409 `sandbox_stopping`) keeps it two more minutes and asks HQ's list
at the next look: stopping or stopped there holds the claim from then on, running lets it lapse. A server that died
mid-stop lets it lapse, and a start clears it.

Before sending a create or start, the server rechecks demand while reserving the request in the same write
transaction. An unanswered start reserves capacity for up to two minutes, even across a server restart. HQ reporting
the machine running confirms the start and spends the wake. While HQ reports it starting, the wake stays available.
After the deadline, the server can ask again if work still waits, even if HQ's list is unavailable.

All three manual deletion routes use the same path. A deletion waits for the manager's current look, including any
start or stop awaiting HQ and its final write, before it reserves the machine. While it asks HQ, the manager cannot
start or stop that machine. The final write revokes the runner on the row at that moment, including one that enrolled
during the request, and invalidates all of the machine's enrollment codes. A code cannot enroll another runner after
the disk is deleted.

Before sending any DELETE, the server stores intent for that exact machine id in `cloud_machine_deletions`.
Only HQ's own state releases this hold: the machine is deleted, DELETE says 404 or `not_found`, or HQ reports it with `pending` other than
`delete`. A plain `{ok: true}` DELETE reply never releases it, nor does a first or retry 4xx such as 429 `starts_full`.
The hold survives restarts, unreadable lists, and lists that omit the machine or its `pending` field. A deleted
machine's current runner and codes are revoked under the write lock. A report that clears `pending` ends retries
without revoking a machine kept after an unanswered deletion.

Each manager look checks up to four due intents, including old ids no bot row names anymore, even if the full list
is unreadable or sizes are no longer offered. The HQ contract here has a full list, with no confirmed per-id read,
filter or paging. Cleanup retries DELETE for that id; a DELETE 404, `not_found` error or reply with `state: deleted`
settles it. Settled intent rows are removed. A failed or oversized list only waits
for the next list attempt; it cannot block these checks or a fresh machine.

Retries use the stored machine id and back off on errors, including 429 and 5xx, up to 15 minutes. Accepted retries
wait at least a minute; out of credit waits ten minutes. Extra lists, restarts, and repeated requests cannot rush
that clock. This rule also covers the manager's deletion of a machine that never enrolled.
Health names deletion fences older than 24 hours by machine id and bot (or shared machine), even after a fresh machine
runs or sizes are no longer offered. Old disks may still cost money. Existing fences take their age from the deletion
receipt when one exists; without a dated receipt, their age starts at upgrade.

Changing mode or placement never clears deletion intent. A bot can move to a shared machine or another computer
while its old own machine is being deleted. If it returns to own, the old computer gets no turn and is not bound
again. The fence is only on the old id: work can create a fresh machine and run on its new id before the old intent
settles. A create that returns a fenced id is refused as a replacement and tried again later. New enrollment codes
belong to the fresh request; unused old codes cannot enroll its runner. Settling the old id leaves the new runner
and its codes intact. The codes' `replacement_for` marker keeps fresh attempts together across a lost create reply,
so a machine that enrolls before the reply is recovered keeps its runner and code, even if the old id settles first.
Each new id gets its own state and enrollment deadline, whether a create reply or HQ's list first returns it.
The deadline comes from that attempt's saved code expiry; settling the old id cannot clear it. A late list does not
extend an expired code: that machine is deleted and the next work makes a fresh one with a new code.

When a code expires unused or HQ reports a failed machine, the server counts that exact machine id once in
`cloud_machine_enrollment_failures`. The count commits before DELETE or adoption of another id. Lost replies,
old deletion retries, unreadable lists and server restarts cannot skip or repeat it. Cleanup and adoption keep
the count, and every create checks the three-failure limit. A clear create refusal, such as 429 `starts_full`,
clears `create_asked_at` and retries with backoff. A timeout or 5xx keeps that marker until a readable HQ list,
fresh enrollment, or 16 minutes have passed. The wait survives restarts; an unreadable list cannot hold it forever.
Explicit **Replace machine** (or replacing the shared machine) clears the marker at once and keeps all old-id fences.

## How a machine becomes the bot's runner

1. The server mints a one-time enrollment code for the machine (15 minutes, single use; only its digest is kept, in
   `enrollments` and `cloud_machine_codes`, with the machine's key: the bot, or `_shared`) and asks HQ for a machine.
2. HQ runs the equivalent of `boat new --from <HQ_BOAT_BASE_SNAPSHOT>` (default `tico-runner-base`) with two
   per-sandbox variables: `TICO_ENROLL_TOKEN` (that code) and `TICO_HUB_URL` (the server). The create (and the start
   of a machine whose runner never enrolled) also sends `runner_release`, the server's own `X.Y.Z` release, which HQ
   passes on as `TICO_RUNNER_RELEASE`; a development or candidate server sends none.
3. At boot, `tico-cloud-machine.service` (`python -m runner_support.cloud_machine boot`) finds the two variables and
   moves the checkout to the server's release (`TICO_RUNNER_RELEASE` when it is newer than the release the image was
   saved on, else the `release` the server's public `/healthz` names, through
   `python -m runner_support.release_update` with no runner yet: forward only, nothing restarted), so nothing below
   the server's release enrolls. Then it enrolls the runner once with `tico-runner enroll` and runs
   `scripts/tico-computer install`, which starts the runner and its helper jobs as systemd user units. A disk still
   restoring from the snapshot can show checkout files as changed for a few minutes, so a refused update is tried
   again every 30 seconds, 12 times (six minutes, inside the code's 15). A refusal that outlasts that, or any other
   failure (a fetch that cannot reach GitHub, a timeout), is logged and the machine enrolls on its image's release;
   the runner follows the server by itself from there.
4. The server sees a cloud code. For a bot's own machine it names the computer "&lt;bot&gt; (cloud)", closes it to
   every other bot (`accepts_member_bots=0`, and placement never offers one bot's machine to another) and assigns
   the bot to it. For the shared machine it names it "Shared cloud machine", opens it to member bots and assigns
   every bot on it. A computer a person renamed keeps that name when its machine is made again.
5. Later boots (a resume after an idle stop) find `~/.config/tico/runner.json` and only start the units.

A retried enroll with the same code returns the same runner, so a boot that lost the server's answer just tries
again (systemd reruns a failed boot step every 30 seconds). A machine has until its code expires (plus a minute) to
enroll, and is not idle-stopped meanwhile. One that has not by then never can (a resume brings no new code), so the
server deletes it and the next work makes a new one with a fresh code. After three failed attempts in a row, it
waits for a person to replace the machine. Health names the shared machine when it reaches that limit because
its member bots cannot run. A successful enrollment clears the count, and a machine that already enrolled uses
none of its replacement's tries. A temporary HQ create refusal (`busy`, `removing` or `version_conflict`) uses
the normal retry backoff, even if HQ lists the machine as failed. It uses no enrollment tries.

Choose **Replace machine** to try again after the limit, or delete the shared machine to replace it. That explicit
request resets the count once, even if its reply is lost. Retrying the same request keeps the new count.
Changing size, Always on, Pause after or placement keeps the count. The replacement button stays available after
the failed disk is gone. Without the marker `/etc/tico/cloud-machine.json` the
boot step does nothing, and without a code it does nothing either: that is the base sandbox itself.

If an older server saved an unenrolled machine without a deadline, the next look restores it from its code.
An expired or missing code takes the same delete-and-replace path, even if the machine already says it is stuck.
For an enrolled machine stuck on work it never took, **Replace machine** makes a fresh one; a new task can wake the
same machine too.

The code never reaches a log or a command line. The enroll reads it from a 0600 file that is removed right after;
printed lines have it masked; the runner's own commands start with a clean environment; and once the runner is
enrolled, every line that sets `TICO_ENROLL_TOKEN` is taken out of `/etc/environment`, `~/.bashrc`, `~/.profile` and
the file `TICO_BOOT_ENV_FILE` names, at every boot. A code that survives somewhere still enrolls nothing: it is used
and expires in 15 minutes.

Saving the same mode and placement again keeps the machine's problem and any retry wait. A real change of mode or placement clears the problem, except for a machine that never connected: that one waits until it connects or a person chooses **Replace machine**. A retry wait already running still has to end.

## The runner on the machine

The machine runs the native Linux runner from a checkout of the release (docs/install.md, "A Linux checkout"), as
the sandbox's own user `user`, not the Docker runner. The bots on a machine (one on its own machine, several on the
shared one) are one trust group, and they may use `sudo` there: `apt-get install`, services, Docker. The Docker runner drops bot code to a user with
no capabilities, where `sudo` can never work. The base step writes `/etc/sudoers.d/tico-runner`
(`user ALL=(ALL) NOPASSWD:ALL`); no other install path writes it, so no other computer gets it. boat already gives
`user` passwordless sudo; the file keeps that true if boat's default changes.

The first boot moves the checkout to the server's release before the runner starts (step 3), so a machine made from
an older base does not enroll below the server's minimum runner version. That step is in bases built from a release
that has it; a base built earlier still starts its runner on its own release, which then updates on its first
heartbeat (docs/updates.md). Refreshing the base per release only saves that first update.

A cloud machine whose runner reports a release below the oldest this server works with (`runner_versions.floor`) is
marked `stale_image`: Health says "New cloud machines start an old runner; HQ has been told". Its runner still
updates itself, and its first report at or past the floor clears the mark. An overflow computer that comes up stale
counts as a failed launch, so launches back off 15 minutes instead of starting another stale one.

A stopped machine whose runner is behind the server's release is started once to update. That wake waits a fixed
0-10 minutes per runner and release after the server first ran the release (`update_due`: a hash of the runner id and
release, from `releases.history`), so a release on a shared host does not start every company's machines at once
against boat's start limits. Work, watchers and Always on never wait. A machine whose update to
this release failed is started once more, six hours after it failed (its runner tries again only while it runs), and is
on Health until it is on the server's release. No stop (idle, paused, drained, last bot gone)
lands while the runner reports a fresh `updating`, except out of credit (HQ stops those itself, so a paused machine
of a frozen company stops at once too) and a person's delete.

The runner knows it is on a cloud machine by the marker `/etc/tico/cloud-machine.json` (root's, naming the runner's
user), which the base step writes. Machines made before Tico models ran here have it too, so they take Tico models, and
keep their own harnesses current ([What's on a machine](#whats-on-a-machine)), once their runner updates.

Each harness process on a cloud machine runs in a systemd scope of its own (`tico-turn-<attempt>-<pid>.scope`, under
the user's manager, bound to the runner's unit) with a memory and CPU ceiling: at most max(4 GiB, 60% of RAM) and never
over 90% of RAM, no swap, and 75% of the cores. A turn that goes past its memory is killed with everything it started,
and fails with "This turn used more than N GB of memory and was stopped" (category `turn_memory_limit`); the runner
and the other turns go on, and the kernel picks a turn before the runner when the machine as a whole runs short.
Those scopes, and the ones of Pool jobs, are in `tico-work.slice`, which holds all of them together to 90% of RAM less
what `tico-docker.slice` has. A machine that cannot make that slice keeps the turns' own scopes without it.
`tico-docker.slice` holds Docker's containers together to 28% of RAM, without swap, so `tico-work.slice` has 62% on a
machine with Docker: more than the 60% one turn may use, so one runaway turn ends at its own limit and not at the one it
shares. The base step, each boot and each runner start set it up where Docker is installed (`cloud_machine
docker-slice`): the slice, then `cgroup-parent` in `/etc/docker/daemon.json`, whose other settings stay. Docker reads
that only when it starts, so it is restarted, but never while a container runs: then the containers have no limit until
Docker's next start, turns and jobs keep the memory, and each runner start tries again. A `daemon.json` that is not a
JSON object is left alone, with a warning in the runner's log. A machine without the slice still takes `--docker` jobs,
one at a time: the job's command is in `tico-work.slice`, but its containers have no memory limit.

A cloud machine also has a user `tico-job`, for compute jobs that do not ask for Docker. It is in no other user's group,
so it cannot open Docker's socket, it has no `sudo` rule, and the runner's home is `0700`, so it cannot read the runner's
token or a bot's files. Its jobs' folders go in `/var/lib/tico-jobs` (`0750`, `tico-job` and the runner's group, so the
runner can list them). `/etc/sudoers.d/tico-runner-job` lets the runner run commands as `tico-job` through `setpriv`,
without a terminal or a PAM session, so a job's data is not changed and it stays in `tico-work.slice`. The base step,
each boot and each runner start set it up (`cloud_machine job-user`); a runner start calls root only when something is
missing. Because the home is `0700`, a service a bot runs as another user (`postgres`, `www-data`) cannot read files
under `/home/user`: put them elsewhere, such as `/srv`. A home opened again is closed at the next boot or runner start.
Such jobs run as `tico-job` only while the runner's check of that user passes
([Computers](computers.md#run-a-command-on-a-pool)); until then they run as `user`.

`TICO_TURN_MEMORY_MAX` (`12G`, `70%`) and `TICO_TURN_CPU_QUOTA` (`400%`, `0` for none) in the runner's environment
change the ceiling, and `TICO_TURN_LIMITS=0` turns it off. When the scope cannot be made, the runner logs
`turn_limits_unavailable` once and turns run without limits, as they do on every other computer
(runner-rs/src/turn_limits.rs).

## What's on a machine

The base step (below) installs these, so every machine made from the snapshot has them:

- **Google Chrome stable**, headed (x86_64; arm64 gets the distro's Chromium, since Google ships no Linux arm64 Chrome).
- **Xvfb, x11vnc and matchbox-window-manager**: the same packages as the computer screen (`scripts/tico-computer screen on`),
  so Chrome can run headed on a virtual display. The runner picks the display (`:99` and up); nothing to configure.
  The screen is on by default on a cloud machine, so bots get a display, and the computer's operator and admins can
  open it in Settings > Computers. Screen Off there stops people opening it; the display stays up for bots.
  `scripts/tico-computer screen off` takes the display down.
  A bot whose browser should come from a home connection sets **Browse through** to a computer that shares its internet
  ([Share internet with bots](computers.md#share-internet-with-bots)).
- **Fonts** (`fonts-liberation`, `fonts-noto-core`, `fonts-noto-color-emoji`, `fonts-dejavu-core`).
- **Node.js 22 or newer** and npm, from NodeSource's apt repository (a newer Node already on the image is kept). The
  runner installs each harness its bots use (Claude Code, Codex, Pi) with npm, as below.
- **Common CLI and build tools**: `ripgrep` (`rg`), `fd-find` (`fd`), `jq`, `gh` (from GitHub CLI's apt repository),
  `git-lfs`, `tmux`, `build-essential`, `pkg-config`, `unzip`, `zip`, `sqlite3`, `ffmpeg`, `imagemagick`, `dnsutils`,
  and `file`.
- **Kernel tuning** (`/etc/sysctl.d/90-tico-cloud.conf`): raises `fs.inotify.max_user_watches` (524,288),
  `fs.inotify.max_user_instances` (1,024), and `vm.max_map_count` (1,048,576) for parallel agents and dev servers, and
  disables Ubuntu's AppArmor unprivileged user-namespace restriction so browser and Electron sandboxes run without
  `--no-sandbox`.

`base` installs no harness, but a machine can still start with one on `PATH`, as old as the snapshot. Tico owns this
disk and nobody else updates such a copy, so the runner treats it as missing when a bot here wants that harness: it
installs its own copy in its tools directory (`tools/` beside `runner.json`). Turns keep using the `PATH` copy until
the new one is switched in at a moment no turn uses that harness. From then on the runner's copy wins, because the tools
directory comes first on `PATH` here (last on any other computer), and it updates like any managed install
([Updating and pinning](harnesses.md#updating-and-pinning)). A failed install is retried after 30 minutes and leaves the
`PATH` copy working. A copy too old for its provider still fails turns until the install lands. A harness no bot here
wants stays as it is, and reports `source: path`.

Every runner start on a machine checks for new releases at once, so a machine that wakes does not wait out a saved
24 hours; a check that fails is asked again after 30 minutes.

Anything else a bot needs (for example a specific language toolchain) it installs itself with `sudo`; it stays on the
machine's disk across stops and resumes. On the shared machine, tools a bot installs are there for every bot on it.

Re-running the step is safe. A failed install stops `base` with the step's output, and no marker is written.

## Build the base snapshot

After each minor release, from a computer with the boat CLI signed in to the account HQ uses, in a checkout of tico.
The Release Owner, or anyone with that boat account, can run it. Give it the release the servers run and the stem
of the new name:

```sh
python3 -m runner_support.base_snapshot --release v0.6.81 --name tico-runner-base-0-6-81
```

It publishes under the stem plus a random suffix, such as `tico-runner-base-0-6-81-3f9a1c2e`, and prints that name.
`boat snapshot <id> <name>` replaces a snapshot that already has the name, and boat has no create-only save, so two
runs given the same name would otherwise both find it free and the second would replace the first one's image. It
also looks the name up before the build and again just before the save, and refuses a name that exists or an answer
from boat that does not say clearly that the name is free. The snapshot HQ boots from stays as it was until a person
switches it, and a bad image rolls back by switching back. Stems take lowercase letters, digits and hyphens, no dots,
at most 54 characters. The script:

1. Makes a build sandbox with `boat new --no-env`. `--no-env` keeps the account's stored secrets out of the sandbox,
   and so out of the snapshot: a saved snapshot hands its variables to every machine made from it. Never pass `-e`
   secrets to it.
2. Clones the release there and runs `sudo python3 -m runner_support.cloud_machine base --user user`: the runner is
   installed, not enrolled. `base` also removes boat's box-scoped `export ASCII_TOKEN=` line from `~/.bashrc`. The
   script writes a random stamp of this run to `/etc/tico/base-snapshot.stamp`.
3. Checks the sandbox: the marker names the release, the stamp is this run's, the checkout is on its tag, the
   runner's Python, `/etc/sysctl.d/90-tico-cloud.conf`, and pre-baked CLI tools are there, no `runner.json` (not
   enrolled), `tico-cloud-machine.service` enabled, lingering on, no `/.dockerenv`, and no `ASCII_TOKEN` or
   `TICO_ENROLL_TOKEN` line on the disk. Any failure stops it before anything is saved.
4. Looks at the name again, saves the snapshot under it, and makes a second sandbox from the saved snapshot, again
   with no secrets and no enroll code, so its boot service does nothing. It runs the same check there, stamp
   included: what HQ will boot is the image this run built. boat gives that sandbox a box token of its own, so there
   the check is that none of its token lines is the build sandbox's (compared by hash, never by value). When this
   step fails the snapshot is saved but unusable: the script says so, and says not to point HQ at it.
5. Deletes both sandboxes (`--keep` leaves them to look at), each on its own even when another delete fails or times
   out, and names any it could not delete with the command that does. A create that did not answer in time is
   named by its sandbox name, to look for in `boat list`. Then it prints the person's step below.

`base` refuses a computer that is already enrolled (every machine made from it would be that one runner) and a
checkout that is not on a release tag. It builds the venv and the release's Rust runner as `user` (the same steps as
`scripts/setup-runner.sh`), makes the user `tico-job`, writes the sudoers files, turns on lingering so the user's systemd
starts at boot, writes the marker and enables the boot service.

### Point HQ at the new snapshot (a person's step)

HQ boots new machines from `HQ_BOAT_BASE_SNAPSHOT` (default `tico-runner-base`), set on HQ in tico-services. The
script does not change it.

1. Write down the current value of `HQ_BOAT_BASE_SNAPSHOT` on HQ (unset means `tico-runner-base`).
2. Set it to the name the script printed, for example
   `HQ_BOAT_BASE_SNAPSHOT=tico-runner-base-0-6-81-3f9a1c2e`, and apply it the way HQ's settings are applied.
3. Watch the next new or replaced machine: it enrolls and shows its computer in Settings > Computers within a few
   minutes (see the checks below).
4. To roll back, set it to the value from step 1. Machines that exist keep running whatever they have; only new and
   replaced machines start from the snapshot.

Delete an old snapshot (`boat snapshot rm <name>`) only once HQ no longer points at it and a newer one has booted.

## Verify on the first live machine

The boat docs say per-sandbox variables reach `boat exec`, `boat ssh` and every shell (managed `~/.bashrc` blocks);
they do not say what a systemd service sees. The boot step therefore reads its own environment, then
`TICO_BOOT_ENV_FILE`, `/etc/environment`, `~/.bashrc` and `~/.profile` (parsed, never sourced). On the first machine
HQ makes, check:

- `journalctl -u tico-cloud-machine` says "enrolling with ... (the code from ...)": where the code was found. If it
  says "no enroll code here yet", find where boat put it (`sudo grep -rl TICO_ENROLL_TOKEN /etc /home/user`) and set
  `TICO_BOOT_ENV_FILE` in the unit, or add that place to `env_files()`.
- `grep -r TICO_ENROLL_TOKEN /etc/environment ~/.bashrc ~/.profile` finds nothing after the enroll, and again after a
  stop and resume (boat may write its block again; the next boot takes it out again).
- `systemctl --user status tico-bot` is active, and the computer shows as "&lt;bot&gt; (cloud)" (or "Shared cloud
  machine") in Settings > Computers.
- `test ! -e /.dockerenv`: the runner takes a machine with that file for a container and would not update itself.
- HQ creates the machines without the account's stored secrets (the API's equivalent of `--no-env`); otherwise every
  bot machine gets them.

## Other providers

Boat makes every cloud machine unless an owner or admin chooses otherwise. `GET /api/v2/cloud-machines` answers
`cluster` (null where cloud machines are not offered): the default provider, each provider's `enabled` (here),
`available` (HQ offers it), runtime, sizes and machine count, and the routing. `POST /api/v2/cloud-machines/cluster` changes it
(`default_provider`, `providers.{id}.{enabled,runtime,size}`, `routing.docker_or_heavy_provider`), as do `tico cloud set
--enable-provider agent37 --default-provider agent37` and `--disable-provider`. `tico cloud show` prints it.

- **Providers.** `boat` (a VM, always enabled: overflow runs there), `agent37` (a sandbox per bot, gVisor or a VM) and
  `aws` (a VM). One HQ does not offer is refused with 409 `provider_unavailable`.
- **Which one.** With Agent37 the default, each bot nobody placed gets its own sandbox. The shared Bases, Engineering
  bots and the Video Owner need a VM, so they go to the routing's `docker_or_heavy_provider` (`boat` or `aws`). A bot's
  own choice (`provider` and `runtime` on `POST /api/v2/bots/{bot}/cloud-machine`, `auto` for the default) comes first.
- **Machines that exist never move.** A change decides where the next machine is made. A bot whose own machine is live
  is refused another provider (409 `machine_exists`): put it on the shared machine and delete its own first.
- A row with no `provider` is Boat's, and HQ is then asked with no provider at all, as before there was a choice.

### A sandbox without systemd

Where nothing runs `tico-cloud-machine.service`, the sandbox's entry command is
`python -m runner_support.cloud_machine sandbox`, as the bots' user (never root). It reads the same `TICO_ENROLL_TOKEN`,
`TICO_HUB_URL` and `TICO_RUNNER_RELEASE`, catches up and enrolls like a first boot, then keeps the runner running: it
starts it again after an update (exit 75) or a crash, and passes a SIGTERM on. The image needs the checkout, the
runner's venv and the marker `/etc/tico/cloud-machine.json`; `base` itself still expects systemd.

- `TICO_IDLE_EXIT_SECS`: after this many seconds with no turn, queued work, watcher, sign-in or background command, the
  runner and the entry command both exit 0, so the provider can stop the sandbox. Unset or 0, they never do. Any
  failed request to the server starts the time over.
- `TICO_SANDBOX_RUNTIME=gvisor`: Chrome and Chromium start with `--no-sandbox`, since gVisor has no user namespaces for
  their own sandbox and is the isolation boundary itself. A turn also gets it in `CHROMIUM_FLAGS`, and
  `PLAYWRIGHT_MCP_SANDBOX=false`.
- Without systemd there are no per-turn scopes and no memory-pressure (PSI) reading; the runner logs nothing about
  either. The sandbox's own size is the limit.

## Overflow computers

Overflow needs two company settings, both off at first: `burst-rehome` and `burst-autoscale`. How a company owner or admin
turns them on depends on the server:

- **A self-hosted server linked to its company:** switch on **Burst overflow** for a Pool in **Settings → Computers**. Both
  company settings go on with it, and off again with the last Pool that has it.
- **A company Tico hosts:** the Pool's switch does not change them. Run `tico settings burst-rehome on`, then
  `tico settings burst-autoscale on`.

Either way, turning **Burst overflow** off for one Pool stops lending its bots at once and sends the ones already out home
when their turns end. Turning it on again lends them again.

Overflow computers are ordinary Large (8 vCPU) cloud machines keyed `_burst:<n>`, owned by the company like Base. A bot's cloud placement still names the shared machine; only its assignment moves.

- **When a bot moves.** Only when its Base has been unable to take its queued turn for 15 seconds in a row (it is busy at
  its turn, live, memory or CPU limits). A free Base is never drained. Pinned bots, task turns, call and voice turns,
  bots with a live or unresolved turn, a routed personal plan, or a checkout GitHub lacks stay on Base. A bot with task
  worktrees spills its other turns; the worktrees stay on Base, which keeps backing them up, and its task turns send
  it home to them.
- **Packing.** One overflow computer takes several bots, up to its own turn, live, memory, CPU and build limits and
  while it reports at least 15 GB of free disk. The busiest computer with room is filled first, so the last ones empty
  out.
- **Staying.** The bot's first turn there prepares and publishes its checkout. Once it settles cleanly the bot stays
  and runs its ordinary turns there until it has been idle 20 minutes with its checkout published, then returns to
  Base.
- **Going home early.** A turn only Base runs (a task's, a call's, a routed personal plan's, or any once either computer
  is the browser host or kept for inbox bots) sends the bot back to Base, where that same turn runs; nothing is
  canceled. Choosing the bot's own machine sends it back too, and then on to that machine. A computer that drains, goes
  offline, runs short of a confirmed HQ lease or is out of credit sends all its bots back once their turns end, before
  it is stopped or deleted. Out of credit, no bot moves and no computer is launched. A computer cannot be made the
  browser host or kept for inbox bots while bots it would not take are out on overflow and due back to it.
  Turns that may have changed a lost computer's checkout are held for recovery on Base: review the stopped run, recover
  any changes, and run `tico run restart JOB --acknowledge-uncertain-effects` (`POST /api/v2/jobs/{jid}/retry` with
  `"acknowledge_uncertain_effects": true`, and `"fresh_session": true` when the saved session is gone).
- **Leases.** Every turn on an overflow computer needs a confirmed HQ lease with at least three minutes to start and one
  minute to drain; the runner keeps the final minute for publishing and settlement.
- **Launches.** A new computer is requested once a turn has waited 15 seconds with no room on Base or on an overflow
  computer. A launch that fails to enroll or confirm a lease backs off 15 minutes, then tries again on its own; after
  three in a row the company owner is told once. No daily budget is needed (HQ may still refuse with `429
  daily_budget`). A dead key is made again rather than a new one.
- **Cooldown.** A computer with no bots and no turns for 60 minutes is deleted, once HQ confirms the deletion, so no
  stopped disk waits to expire or resume on an old release. One drained sooner (overflow turned off, out of credit,
  unhealthy, its lease running low) is stopped instead: its runner pushes a finished turn's checkout after reporting
  the turn, so its disk is kept and it is started again for the next bot that needs room. So is one that still holds a
  task checkout not saved to GitHub.
- **Deleting a stopped one.** With overflow off, for the company, for the Pool that borrowed it or for every Pool, a
  stopped computer is deleted once all of these hold: no bot is out on it or placed on it, no run on it waits for
  recovery, no launch is under way, HQ's latest list has it stopped with nothing pending, and its work is on GitHub. That last one is certain when every turn there was a bot's
  first (it publishes before it ends), or when the computer then stayed up an hour without a stop. Otherwise its disk is
  kept.

`tico settings burst-autoscale off` drains the overflow computers: their bots go home and the computers are stopped, then
deleted as above.
`tico settings burst-rehome off` also sends every bot home once its turns end. To pin a bot, include `"pinned": true` when setting its assignment through
`POST /api/v2/bots/{bot}/assignment`. Send `"pinned": false` to clear the pin.
