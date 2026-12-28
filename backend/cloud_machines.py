"""Tico cloud machines (phase B): the bots of a Tico Cloud company run on cloud machines, started when there is work
and stopped when there is none. Every bot shares the company's one Large machine (Base, which pauses after
PAUSE_MINUTES idle unless set Always on) unless a person
gives it its own; when Base is busy, bots spill onto Large overflow computers (compute_pool).

A machine is a boat.dev VM Tico HQ owns (tico-services); HQ keeps the boat key, billing, caps, the boat-side ttl and the
14-day keep-alive. This module is the server's half: it decides *when*. The contract (same key and auth as
`<Gateway URL>/billing`, JSON both ways, the Gateway error shape, `402 {"error": "frozen"|"locked"}` when credit is out):

    GET    machines                  {machines: [Machine], sizes: [Size], caps}
    POST   machines                  {key, size, enroll_token, hub_url} -> Machine   (idempotent on key)
    POST   machines/<id>/start       {size?} -> Machine      resume; a size resizes on the same disk
    POST   machines/<id>/stop        -> Machine
    POST   machines/<id>/heartbeat   -> {ttl_s}              every minute while this server wants it on
    DELETE machines/<id>             -> {ok} or {state: deleted}  deletes the disk
    GET    machines/support          -> {on, machines: [{id, key, helper, seen}]}
    PUT    machines/support          {on, revision} -> same   owner's support-helper switch, kept only by HQ

    Machine {id, key, size, state: starting|running|stopping|stopped|deleted|failed, started_at, stopped_at,
             cost_month_usd, starts_month, last_error, pending: delete|stop|start|null}
    Size    {name, cpu, memory_gb, usd_per_hour (the customer's price), start_usd, idle_stop_s (HQ's break-even; the
             server pauses by a machine's Pause after, not by this), available? (false: this company's plan cannot
             start it; missing is true), reason? (why not, for a person: "Needs a higher plan")}

`key` is a bot's id for its own machine and SHARED (`_shared`, never a bot id: ids are [a-z0-9-]) for the company's
shared one, so each is made once. HQ counts the shared machine as one machine against its caps.

One row per bot (`cloud_machines`): where it runs (`mode` cloud, or computer: any other Computer), on which cloud
machine (`placement` shared, the default, or own), its own machine's size, Always on and Pause after, and that machine
as HQ last described it. The shared machine is one more row, keyed SHARED, with the company's size, Always on and Pause
after for it: Large with Always on off when Tico makes it (`ensure_shared`), so Base pauses after PAUSE_MINUTES idle
instead of spending credit while idle; a person may turn Always on on with `tico cloud set --always-on` or `tico_cloud_set`. Every bot's placement defaults to `shared`
(`default_placement`), Builders and the Video Owner included: heavy turns spill onto the company's Large overflow
computers (`_burst:<n>`, compute_pool) when Base is busy. Only a company whose default provider makes a sandbox per
bot differs (cloud_machines_cluster.sandboxed). A person may still give a bot its own machine, and rows
already `own` keep it. Off a cloud company (cloud_access.state is None) there are no rows, the option
is hidden and nothing here runs; on one, the same until HQ has listed its sizes (`offered`). On one, a bot with no
computer defaults to a cloud machine (placement.auto_place; a setup that finished before HQ listed its sizes is placed
when they come, Onboarding.on_cloud_offered); choosing another computer for it (Execution.assign) sets `computer`, and
another bot's own machine is never one to choose (`check_host`).

A machine's runner is a normal Computer, enrolled with a one-time code minted here (the add-a-runner flow,
`enrollments`) that HQ hands the machine and never keeps. Execution.enroll recognises the code (`cloud_machine_codes`)
and names the computer: "<bot> (cloud)", owned by the bot's operator and closed to other bots, or "Shared cloud
machine", owned by the company owner and open to members' bots. Neither is ever placed by placement or onboarding:
each bot whose machine it is gets assigned to it (`bind`), now or at the manager's next look if a turn still holds it
elsewhere. A bot joining or leaving the shared machine is an assignment; the machine is not restarted for it. Bots on
the shared machine are one trust group (one disk, one user with sudo), like the bots sharing any computer; the runner's
own turns-at-once limit keeps one from crowding the rest.

The manager (`Manager.tick`, every TICK seconds, each look on a thread, never inside a transaction while HQ answers), per
machine; a shared machine's facts are its member bots' together:

    want     a bot of the machine is active and in cloud mode, and has a turn out, claimable queued work (the claim's
             own rule, execution.bot_claimable, on the machine's last report; a reason only a stopped machine leaves
             stale wakes it too), a watcher due (its last run plus its interval), or it waits to move here; or the
             machine is Always on. On the shared machine any member's want wakes it, the newest work first, and so
             does a person signing a plan in with no computer online (`signin_wake`: it is made for that if the
             company has none yet); the sign-in then holds it on until it ends (`signin_live`). Failing
             those, a stopped machine whose computer reports an older release than this server's is wanted to update
             (`update:<release>`, `runner_behind`: never for a blank, dev or unparsed release, nor pinned or blocked),
             once its `spread` (0..UPDATE_SPREAD_S, per runner and release) after this server first ran the release
             has passed (`update_due`): a release on a shared host starts no storm of machines at once.
    wake     a stopped machine with a want is started (created on first use); the size set since applies here
    keep     a running machine gets a heartbeat every HEARTBEAT seconds; HQ's ttl stops it if they stop coming
    idle     a machine pauses (stops) after its Pause after minutes (`pause_after`: 30 by default, 5 to 1440 if a person
             set one) with no turn out on it and no attempt or watcher activity on it, counted from the later of its
             start, its last activity and its want (a job queued for it, a watcher due: work its runner has not taken
             yet). Always on never pauses, and the shared machine pauses only once every member is idle. A watcher
             running often keeps it on by itself, and so does a runner still updating (`runner_updating`).
             With no active bot left on it, it stops, once no turn is out and no update under way: every stop but out
             of credit's waits for both.
    grow     a running machine whose disk is nearly full (`low_disk`: under GROW_FREE_PCT percent or GROW_FREE_GB free,
             by its runner's newest performance sample) and whose storage grows (`grows`: Grow storage automatically,
             on unless the company or the bot turned it off) is set to the next size with more disk (`grow_plan`), never
             past the largest HQ offers nor HQ's CPU cap. One that cannot grow says why (`disk_full`, on Health).
    resize   a running machine with another size chosen (a person's or grow's, `resizing`) drains: its runner takes no
             new turn (`held`), and once no turn is out and no update is under way it stops, Always on too, and starts
             again at that size (HQ resizes only on a start). Work queued meanwhile runs after. A turn is never cut: a
             drain that waits past DRAIN_WARN is on Health. HQ refusing the size (SIZE_REFUSALS) starts it at its own.
    restart  a running machine that cannot take the claimable work waiting for it is stopped, and that work's wake starts
             it again on the same disk (`restart_reason`; it is never replaced): an own machine whose runner has been
             silent, or an own machine or shared Base whose runner reports but has held every start for memory or load
             with no turn running (`start_held`), for OFFLINE_RESTART_DELAY. The stop first hands back the turns it was
             given and never started. Restarted once, it is not restarted again until a turn has started there: Agent
             Ops is told and its work goes to other computers (WEDGED).
    guard    a machine woken for one want that saw no activity is not woken again for that same want: a job its
             runner never takes would otherwise start (4 cents) and idle-stop it forever. New work wakes it. An update
             wake is held the same way, for its release, and flags nothing: no bot's work waits on it.
    enroll   a machine being made has until its newest code's expiry (ENROLL_MINUTES, plus ENROLL_GRACE) to enroll; it
             is not idle-stopped meanwhile. One that has not by then never can (a resume gets no new code), and it has
             nothing worth keeping: it is deleted, and the next want makes a new one with a fresh code. After
             ENROLL_TRIES such machines in a row nothing more is made ("no_enroll") until one enrolls or a person
             explicitly replaces the machine. Each failed id is counted durably before deletion or replacement.
             HQ's temporary create refusals consume no tries and back off even when HQ lists a failed machine.
    frozen   out of credit (cloud_access.frozen, or HQ's 402): nothing starts and the bot shows "Out of credit". HQ
             stops running machines and keeps their disks. A 402 is asked again once HQ says the company is open.
    errors   HQ not answering or refusing: the bot's queued work says so ("its cloud machine didn't start"), and the
             call is retried with backoff (BACKOFF to BACKOFF_MAX); one history event per streak, not per retry.
    fence    `decide` reads a snapshot, and a claim can lease work between it and HQ's stop. So a stop or delete is
             reserved first (`reserve`), in a write transaction, which the claim's own write serializes with: `decide`
             again on the facts read under that lock, and no turn leased or running on the machine's computer, or it
             is not sent. The reservation (`stop_until`, STOP_HOLD from the clock read under that lock) and HQ's
             stopping or stopped keep the claim from handing that computer work (`held`), every member bot's on the
             shared one, and its company-wide waiters too. HQ saying it did not stop lets it go at once; an answer
             that leaves it open (`stopped_unknown`) keeps it until HQ's next list says, and a server that died
             mid-stop lets it lapse.

`decide` is the whole policy as a pure function of the row, the facts and the clock, so the tests drive it directly.
"""

import hashlib
import json
import logging
import math
import re
import secrets
import threading as threading  # read by the manager as `CM.threading` (cloud_machines_manager.py)
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

import httpx

from clients import gateway as G
from clients.gateway import user_agent

from . import (
    cloud_access,
    cloud_machines_cluster as cluster,
    compute_pool,
    go_live,
    hybrid_cloud,
    outbound_tls,
    releases,
    runner_online,
    start_places,
)
from .compute_pool import burst_key
from .computers import mark_revoked
from .store import H, Problem, digest, encode
from .api_contract import api_v2, error
from . import api_routing
from .deps import Injected

if TYPE_CHECKING:
    from .config import Settings
    from .deps import Deps
    from .execution import Execution
    from .store import Store

# Split out by task 5041 (M-5a). cloud_machines re-exports every name, so `cloud_machines.Manager` and
# `from .cloud_machines import waiting` callers are unchanged; the modules import nothing from cloud_machines at
# load and read its names at call time (`CM.<name>`), so a patch of `cloud_machines.<name>` reaches them too.
from .cloud_machines_manager import (
    Manager as Manager,
)
from .cloud_machines_views import (
    ASLEEP as ASLEEP,
    WAKE_SPENT as WAKE_SPENT,
    problem_words as problem_words,
    OUT_OF_CREDIT_WAIT as OUT_OF_CREDIT_WAIT,
    credit_refused as credit_refused,
    any_credit_stop as any_credit_stop,
    out_of_credit as out_of_credit,
    waiting as waiting,
    _wake_spent as _wake_spent,
    COMING_ON_ITS_WAY as COMING_ON_ITS_WAY,
    COMING_HELD as COMING_HELD,
    coming_status as coming_status,
    coming_key as coming_key,
    coming as coming,
    coming_rows as coming_rows,
    homes as homes,
    view as view,
    shown_note as shown_note,
    machine_view as machine_view,
    shown as shown,
    change as change,
    size_fields as size_fields,
    shared_view as shared_view,
    pool_view as pool_view,
    change_summary as change_summary,
    apply_pool_machine_settings as apply_pool_machine_settings,
    change_shared as change_shared,
    manage as manage,
    removable as removable,
    present as present,
    deleted as deleted,
    remove as remove,
    _remove as _remove,
    machine_name as machine_name,
    disk_words as disk_words,
    health as health,
)

log = logging.getLogger(__name__)

MODES = ("cloud", "computer")
PLACEMENTS = ("shared", "own")
SHARED = "_shared"  # the shared machine's row and HQ key: no bot id has an underscore
SHARED_PREFIX = "_shared:"  # + n (2 and up): a numbered shared Base; SHARED itself is Base 1
SIZES = ("small", "default", "large", "xlarge")  # the names before HQ has listed its own
STATES = ("starting", "running", "stopping", "stopped", "deleted", "failed")
ON = ("starting", "running")
SIZES_KEY = "cloud-machine-sizes"
SUPPORT_REVISION_KEY = "cloud-machine-support-revision"
NAME_KEY = (
    "cloud-machine-name:"  # + machine key: the name a person gave its computer, kept when the machine is made again
)
REPLACES_KEY = (
    "cloud-machine-replaces:"  # + machine key: the computers it had before its row stopped naming one (`left`)
)
REPLACES_KEPT = 8
TICK = 10  # seconds between looks
SYNC = 60  # seconds between HQ lists
DELETION_BATCH = 4  # old ids reconciled per look, even when HQ's list cannot be read
DELETION_WARN = 24 * 60 * 60  # an unsettled disk may still cost money even after its bot has a fresh machine
HEARTBEAT = 60
HQ_CALLS = 4  # looks that may be waiting on HQ at once (cloud_machines_manager.HqCalls)
HQ_SLOW_CALLS = 2  # of those, the most that are HQ's list, a deletion, a create or a start: renewals keep the rest
HQ_PATIENCE = 0.5  # seconds a look has the manager to itself before the next one starts beside it
BURST_DRAIN_SECONDS = 60  # Leave time to stop and report before HQ takes the worker away.
BURST_WAIT = 15  # Base unable to take a turn this long before a pool computer takes its bot, or another is made
BURST_SIZE = "large"
BURST_NEXT = "burst-next-launch"
BURST_FAILURES = "burst-launch-failures"
BURST_FAILURE_WAIT = 15 * 60  # failed launches back off this long, then try again on their own
BURST_COOLDOWN_S = 60 * 60  # a pool computer with no guest and no turn this long is deleted
# An own machine HQ still runs whose runner has been silent this long while claimable work waits, or an own machine or
# shared Base whose runner reports but has held every start this long, is stopped, and the work's wake starts it again
# (HQ's start leaves a live machine as it is). At most one per OFFLINE_RESTART_GAP, and none again until a turn has
# started there since the last. A restart its runner has not checked in healthy from this long after the stop
# (OFFLINE_RESTART_DELAY again) has failed: it stops saying Restarting and Agent Ops gets a task (`restart_failed`).
OFFLINE_RESTART_DELAY = 15 * 60
OFFLINE_RESTART_GAP = 60 * 60
OFFLINE_RESTARTING = "offline_restarting"
OFFLINE_REASON = "offline_with_work"
WEDGED_REASON = "held_with_work"
# What the start after either says: a stop HQ never answered leaves no event of its own.
RESTARTED_REASON = "restarted"
WEDGED = "wedged"  # restarted once, and still no turn can start there: no second restart, its work goes elsewhere
WEDGED_OVER = ("", "stuck", "disk_full", WEDGED)  # the problems it may take the place of: retries key on the others
HELD_KEY = "cloud-machine-held:"  # + machine key: {since, seen, runner}, how long its runner has held every start
HELD_SEEN = 60  # a hold still there is written down this often, not at every look
HELD_LAPSE = 3 * 60  # a hold not seen this long was not continuous: a server that was away starts it over
PAUSE_MINUTES = 30  # a machine with no Pause after of its own pauses after this many idle minutes
PAUSE_MIN, PAUSE_MAX = 5, 1440  # the whole minutes a person may set
BACKOFF, BACKOFF_MAX = 15, 900
STOPPING_RETRY = 5  # boat answers 409 sandbox_stopping to a resume right after a stop
FROZEN_RETRY = 600  # a 402 is asked again this late, or as soon as HQ says the company is open
CREDIT_FRESH = 3 * FROZEN_RETRY  # a 402 older than this no longer says the company is out of credit (`credit_refused`)
ENROLL_MINUTES = 15
ENROLL_GRACE = 60  # past its newest code's expiry, a machine not enrolled yet never will be
CREATE_HOLD = ENROLL_MINUTES * 60 + ENROLL_GRACE  # give an unanswered create time to enroll before another request
ENROLL_TRIES = 3  # machines made in a row that never enrolled before it waits for a person
START_HOLD = 120  # an unanswered start can be retried this late, even without HQ's list
STOP_HOLD = 120  # a stop's reservation lapses this late: a server that died mid-stop strands no work
DEAD = ("deleted", "failed")  # HQ's word for an unusable machine: a want makes a new one
GOING = ("stopping", "stopped")  # HQ's word for a machine that is going down, or down: its runner takes no new turn
SIGNIN_WANT = "signin:"  # the shared machine's want while a person signs a plan in with no computer online
SIGNIN_KEY = "cloud-signin-want"  # {since, seen}: when that person first asked, and last asked (epoch seconds)
SIGNIN_ASK = 45  # the page asks every few seconds: a want not asked for again this long is over
SIGNIN_START = 5 * 60  # a machine not up this long after the first ask is not coming: the page stops waiting
UPDATE_WANT = "update:"  # a stopped machine's want to update, keyed "update:" and this server's release
SLOT_WANT = "slot:"  # + Base key: a Pool's Base with no computer yet, wanted because the Pool counts it
UNSAVED_WANT = "unsaved:"  # a Base's want while a moved bot's checkout on it is due to be saved: + computer[@retry]
COMPUTE_WANT = "compute:"  # a Base's want while a compute job waits for the room it has: + job
DRAINED_WANT = "drained-job:"  # a drained bot's waiting turn (`bot_want`): wakes its machine, never runs there yet
UPDATE_STALE = 15 * 60  # an update its runner reports with no progress this long has failed (runner-rs follow.rs)
UPDATE_RETRY = 6 * 3600  # a runner tries a failed update again this long after it failed (runner-rs follow.rs)
UPDATE_AGAIN = ":again"  # ends the want of a stopped machine's one more start to try a failed update again
UPDATE_SPREAD_S = 600  # update wakes spread over this long after a release (`update_due`): no start storm
GROW_FREE_PCT = 15  # a disk under this much free (percent), or under GROW_FREE_GB, grows (`low_disk`)
GROW_FREE_GB = 10
# The hard floor for new turns (`out_of_disk`, `claim_status`): a cloud or pool computer under this much free
# (percent), or under HOLD_FREE_GB, takes no new turn. Well under the grow line on purpose: a Large machine at 12% free
# cannot grow, and the turns that would free its space must still run.
HOLD_FREE_PCT = 5
HOLD_FREE_GB = 5
DISK_HELD = "This computer is low on disk space. New turns wait for free space."
BASES_KEY = "cloud-machine-bases"  # how many shared Bases the company runs (`bases`)
BASES_MOST = 8
BASES_POLICY_KEY = (
    "cloud-machine-bases-policy"  # {"mode": "auto"|"fixed", "min": n}: who sets the count (`bases_policy`)
)
BASES_CHANGE_KEY = "cloud-machine-bases-change"  # the count's last change: {at, from, to, reason, by} (`bases_change`)
BASES_MODES = ("auto", "fixed")
BASE_CPU = 8  # a Large Base's CPUs; `max_bases` also keeps this many free for one overflow machine
# Machine row `m` is a shared Base's: `_shared`, or `_shared:<n>` for a whole n of 2 and up (`shared_key`).
BASE_ROW = (
    "(m.bot='_shared' OR (m.bot GLOB '_shared:[1-9]*' AND m.bot<>'_shared:1' AND substr(m.bot,9) NOT GLOB '*[^0-9]*'))"
)
ROOMY_PCT = 25  # a Base with this much free (percent), or ROOMY_GB, takes a bot off a nearly full one (`roomy`)
ROOMY_GB = 25
PLACE_DISK_STEP = 10 * 1024**3  # free disk this close counts as the same when placing a bot: load breaks the tie
DRAIN_WARN = 30 * 60  # a resize still waiting for turns to finish this long is on Health; it never cuts them
GROW_RETRY = 60 * 60  # a size refused for now (HQ's CPU cap, a stop that kept failing) is tried again after this
STOP_TRIES = 3  # stops refused in a row before a resize gives up and lets the machine run at its size
STOP_REFUSED = "Stop refused"  # grow_note while a resize's stop is refused (Health says so; the drain still holds)
# HQ's refusals of a start that are about the size it asked for: the next start goes at the size the machine has.
SIZE_REFUSALS = ("cpu_cap", "plan_required", "too_small", "invalid_size")
SIZE_RETRIES = ("cpu_cap",)  # of those, the ones that may pass later (GROW_RETRY); the rest hold until a person acts
# Of those, the ones that say the company's plan cannot run the size at all: a machine with no smaller size to keep (a
# new or replaced one) falls back to the largest the plan allows (`fallback_size`), and the person who chose is told.
# HQ may pass the provider's own word ("machine_class_plan_required"), so a code or last_error is matched by its end.
PLAN_REFUSALS = {"plan_required": "needs a higher plan", "invalid_size": "isn't available on this plan"}
FALLBACK_NOTICE_S = 24 * 3600  # one notice per machine and refused size this often (`fall_back`)
# A claim refusal that only says the machine's last report is stale: a stopped machine is woken for it, and its
# runner reports afresh (the guard keeps a refusal that stays from waking it again).
STALE = ("readiness_unknown", "not_ready", "isolation_unknown", "lane_held", "maintaining")
WAIT = 15
ANSWER_CAP = 256 * 1024
TRANSPORT = None  # tests' fake HQ (httpx transport), never the live one
RELEASE_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")  # what HQ takes as `runner_release`
HEARTBEAT_RETRY_MAX = 15  # a heartbeat HQ rate-limited (429) is asked again this soon at most, never a HEARTBEAT later
STALE_IMAGE = "stale_image"  # a cloud machine whose runner reported a release below this server's floor


def now():
    """Epoch seconds: the tests' clock. A test replaces this, not time.time for the whole process."""
    return time.time()


now_ns = time.time_ns  # support writes' ordering clock


class Refused(Exception):
    """HQ refused or did not answer. `status` 0 is no answer; `code` is stable and holds no HQ text. `retry_after` is
    a 429's Retry-After in whole seconds, or None. `billing_url` is the https page a 402 sends people to, or None."""

    def __init__(self, code, status=0, on=None, retry_after=None, billing_url=None):
        super().__init__(code)
        self.code, self.status = code, status
        self.on = on
        self.retry_after = retry_after
        self.billing_url = billing_url


def retry_after(value):
    """A Retry-After header's delay in whole seconds, or None for a date or anything unreadable."""
    text = str(value or "").strip()
    return min(int(text), 3600) if text.isascii() and text.isdecimal() else None


# ----------------------------------------------------------------------------- HQ
def _number(value, low=0):
    if type(value) not in (int, float) or value != value or value < low:
        raise ValueError("a number")
    return value


def _text(value, cap=100):
    return value[:cap] if isinstance(value, str) else None


def parse_machine(value):
    """HQ's Machine, field by field; ValueError for any other shape."""
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("id"), str)
        or not 0 < len(value["id"]) <= 100
        or value.get("state") not in STATES
        or not isinstance(value.get("key"), str)
    ):
        raise ValueError("not a machine")
    starts = value.get("starts_month") or 0
    if type(starts) is not int or starts < 0:
        raise ValueError("starts")
    pending = {"pending": value["pending"]} if "pending" in value else {}
    if pending:
        if value["pending"] is not None and not isinstance(value["pending"], str):
            raise ValueError("pending")
        if value["pending"] == "create":
            pending["pending"] = "start"
    return {
        "id": value["id"],
        "key": value["key"][:100],
        "size": _text(value.get("size"), 20) or "",
        "state": value["state"],
        "started_at": _text(value.get("started_at"), 40),
        "stopped_at": _text(value.get("stopped_at"), 40),
        "cost_month_usd": float(_number(value.get("cost_month_usd") or 0)),
        "starts_month": starts,
        "last_error": _text(value.get("last_error"), 200) or "",
        "managed": value.get("managed") is True,
        **pending,
    }


def parse_size(value):
    if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not 0 < len(value["name"]) <= 20:
        raise ValueError("not a size")
    idle = value.get("idle_stop_s")
    if type(idle) is not int or idle <= 0:
        raise ValueError("idle_stop_s")
    disk = value.get("disk_gb")
    return {
        "name": value["name"],
        "cpu": _number(value.get("cpu"), 1),
        "memory_gb": _number(value.get("memory_gb")),
        "usd_per_hour": float(_number(value.get("usd_per_hour"))),
        "start_usd": float(_number(value.get("start_usd") or 0)),
        "idle_stop_s": idle,
        **({"disk_gb": disk} if type(disk) in (int, float) and disk > 0 else {}),
        # A size HQ says the plan cannot start; a missing mark (an older HQ) is available, as before.
        **(
            {"available": False, "reason": _text(value.get("reason"), 60) or "Needs a higher plan"}
            if value.get("available") is False
            else {}
        ),
        # Only HQ's own word that a machine of this size runs Docker counts: jobs that need it buy a Base on it.
        **({"docker": True} if value.get("docker") is True else {}),
    }


def plan_refusal(code):
    """The PLAN_REFUSALS code that refusal code or HQ's `last_error` ends with, or None."""
    text = (code or "").strip().lower()
    return next((known for known in PLAN_REFUSALS if text == known or text.endswith("_" + known)), None)


def unavailable(offered, name):
    """Why HQ says the company's plan cannot start size `name` (its `reason`), or None when it can or has not said."""
    found = next((s for s in offered if s["name"] == name), None)
    if not found or found.get("available") is not False:
        return None
    return found.get("reason") or "Needs a higher plan"


def fallback_size(offered, name):
    """The size to start at once HQ refused `name` for the plan: the largest the plan can start that is smaller than
    it (fewer CPUs, else earlier in HQ's list). Where HQ marks no size unavailable, the next smaller listed one: each
    refusal steps down one. None at the smallest, or for a size HQ did not list."""
    order = {s["name"]: (s.get("cpu") or 0, i) for i, s in enumerate(offered)}
    if name not in order:
        return None
    smaller = [s for s in offered if order[s["name"]] < order[name] and s.get("available") is not False]
    return max(smaller, key=lambda s: order[s["name"]])["name"] if smaller else None


def fallback_words(offered, name, code):
    """Why size `name` could not start, in a person's words: HQ's reason for it when it marked it, else the code's."""
    why = unavailable(offered, name)
    return why[:1].lower() + why[1:] if why else PLAN_REFUSALS.get(code or "", "refused by the provider")


def fallback_note(offered, name, code):
    """The machine's status note after a fallback, until a person changes its size: "XLarge needs a higher plan"."""
    return f"{cloud_size_name(name)} {fallback_words(offered, name, code)}"


def bot_name(c, key):
    found = H.bot(c, key) or {}
    return found.get("display_name") or found.get("slug") or key


class HQ:
    """The machines routes at `<Gateway URL>/machines`, with the install's gateway key. Raises Refused."""

    def __init__(self, key, base):
        self.key, self.base = key, base

    def call(self, method, path="", body=None, idempotency_key=None):
        headers = {"Authorization": "Bearer " + self.key, "User-Agent": user_agent(), "Accept-Encoding": "identity"}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        try:
            with httpx.Client(
                transport=TRANSPORT,
                timeout=WAIT,
                trust_env=False,
                follow_redirects=False,
                verify=outbound_tls.context(trust_env=False),
            ) as client:
                with client.stream(method, f"{self.base}/machines{path}", json=body, headers=headers) as response:
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > ANSWER_CAP:
                            raise Refused("oversized")
                    status = response.status_code
                    wait = retry_after(response.headers.get("retry-after")) if status == 429 else None
        except httpx.HTTPError:
            raise Refused("unreachable") from None
        try:
            answer = json.loads(bytes(raw) or b"{}")
        except ValueError:
            answer = {}
        answer = answer if isinstance(answer, dict) else {}
        if status == 401:
            raise Refused("key_refused", 401)
        if status >= 400:
            error = answer.get("error", answer.get("code"))
            error = error.get("code") if isinstance(error, dict) else error
            if isinstance(error, str) and error.lower() == "not found":
                error = "not_found"
            if status == 409 and error == "stale_revision":
                if type(answer.get("on")) is not bool:
                    raise Refused("bad_answer")
                raise Refused("stale_revision", 409, on=answer["on"])
            ok = isinstance(error, str) and 0 < len(error) <= 40 and error.replace("_", "").isalnum()
            raise Refused(
                error.lower() if ok else f"http_{status}",
                status,
                retry_after=wait,
                billing_url=cloud_access._url(answer.get("billing_url")),
            )
        return answer

    def machine(self, answer):
        try:
            return parse_machine(answer)
        except ValueError:
            raise Refused("bad_answer") from None

    def list(self):
        answer = self.call("GET")
        machines, sizes = [], []
        for row in answer.get("machines") or []:
            try:
                machines.append(parse_machine(row))
            except ValueError:
                continue
        for row in answer.get("sizes") or []:
            try:
                sizes.append(parse_size(row))
            except ValueError:
                continue
        raw_caps = answer.get("caps")
        caps: dict[Any, Any] = raw_caps if isinstance(raw_caps, dict) else {}
        budget = caps.get("daily_budget_usd")
        return {
            "machines": machines,
            "sizes": sizes,
            "caps": {
                **{k: v for k, v in caps.items() if isinstance(k, str) and type(v) is int},
                **(
                    {"daily_budget_usd": budget}
                    if isinstance(budget, (int, float)) and not isinstance(budget, bool) and 0 <= budget <= 100_000
                    else {}
                ),
            },
            # An HQ from before providers sends none: the key is then absent, and Boat is the only one.
            **({"providers": cluster.parse_providers(answer["providers"])} if "providers" in answer else {}),
        }

    def create(self, key, size, enroll_token, hub_url, provider=None, runtime=None, **options):
        """Make machine `key`. `provider` and `runtime` are sent only when given: HQ makes a Boat VM without them."""
        chosen = {name: value for name, value in (("provider", provider), ("runtime", runtime)) if value}
        return self.machine(
            self.call(
                "POST",
                "",
                {"key": key, "size": size, "enroll_token": enroll_token, "hub_url": hub_url, **chosen, **options},
            )
        )

    def start(self, machine_id, size=None, **options):
        return self.machine(self.call("POST", f"/{machine_id}/start", {**({"size": size} if size else {}), **options}))

    def stop(self, machine_id):
        return self.machine(self.call("POST", f"/{machine_id}/stop"))

    def heartbeat(self, machine_id):
        ttl = self.call("POST", f"/{machine_id}/heartbeat").get("ttl_s")
        return ttl if type(ttl) is int else None

    def delete(self, machine_id):
        return self.call("DELETE", f"/{machine_id}")

    def support(self, on=None, revision=None, idempotency_key=None):
        answer = self.call(
            "GET" if on is None else "PUT",
            "/support",
            None if on is None else {"on": on, "revision": revision},
            idempotency_key=idempotency_key,
        )
        try:
            return CloudSupportState.model_validate(answer).model_dump()
        except ValueError:
            raise Refused("bad_answer") from None


def client_of(c, vault, settings):
    """The HQ client for the connected gateway key, or None."""
    from . import gateway_connection

    key, base, _ = gateway_connection.target(c, vault, settings)
    if not key:
        return None
    try:
        return HQ(key, G.safe_base(base))
    except ValueError:
        return None


# ----------------------------------------------------------------------------- rows
def cloud_company(c, settings=None):
    """A Tico Cloud company, outside a demo or rehearsal: its bots run on cloud machines unless someone moves them. A
    self-hosted server that only borrows machines is not one (`cloud_compute_enabled`)."""
    if settings is not None and (getattr(settings, "demo", False) or getattr(settings, "rehearsal", False)):
        return False
    return cloud_access.state(c) is not None


def cloud_compute_enabled(c, settings=None):
    """Whether the manager asks HQ about machines: a Tico Cloud company, or a self-hosted server linked to its company
    that may borrow them (hybrid_cloud.py)."""
    return cloud_company(c, settings) or hybrid_cloud.enabled(c, settings)


def offered(c, settings=None):
    """Whether bots here may run on cloud machines: HQ makes them for this server and has listed machine sizes.
    Until HQ answers GET machines, nothing defaults to a machine HQ cannot make, and the option stays hidden."""
    return cloud_compute_enabled(c, settings) and bool(sizes(c))


def hosted_offered(c, settings=None):
    """Whether a bot nobody placed goes on a cloud machine: only a Tico Cloud company's. A self-hosted server's waits
    for its own computers, and borrows a cloud machine only for a Pool or a bot someone chose it for."""
    return cloud_company(c, settings) and bool(sizes(c))


def runner_release():
    """The release a new cloud machine installs before it enrolls (`runner_release` on HQ's create and first start,
    TICO_RUNNER_RELEASE on the machine: runner_support/cloud_machine.py `catch_up`): this server's own release, or ""
    on a server with no plain X.Y.Z release (a development build or a candidate), which sends none."""
    from . import runner_versions

    release = runner_versions.desired()["version"]
    return release if RELEASE_RE.fullmatch(release) else ""


MACHINE_COLUMNS = "m.*,coalesce(l.managed,0) AS burst_managed,l.launch_at AS burst_launch_at,cp.provider,cp.runtime"
MACHINE_FROM = (
    "FROM cloud_machines m LEFT JOIN burst_launches l ON l.bot=m.bot "
    "LEFT JOIN cloud_machine_providers cp ON cp.bot=m.bot"
)
MACHINE_SQL = f"SELECT {MACHINE_COLUMNS} {MACHINE_FROM}"
ROW_SQL = MACHINE_SQL + " WHERE m.bot=?"
DELETING_SQL = "SELECT 1 FROM cloud_machine_deletions WHERE machine_id=?"


def shared_key(key):
    """Whether machine `key` is a shared Base: SHARED (Base 1) or `_shared:<n>` for a whole n of 2 and up."""
    if key == SHARED:
        return True
    number = key.removeprefix(SHARED_PREFIX) if key.startswith(SHARED_PREFIX) else ""
    return number.isascii() and number.isdecimal() and not number.startswith("0") and int(number) >= 2


def base_keys(count):
    """The keys of a company's first `count` shared Bases, Base 1 (SHARED) first; none for a count below 1."""
    return [SHARED] + [f"{SHARED_PREFIX}{n}" for n in range(2, count + 1)] if count >= 1 else []


def base_slots(c, pid="default"):
    """The shared Bases Pool `pid` runs: its slots, without those being emptied (all of them, in a Pool that is Off).
    Their numbers may skip some, since any Base can be the one removed. A company without a default Pool runs its first
    `bases`."""
    if pid == "default" and not c.execute("SELECT 1 FROM compute_pools WHERE id='default'").fetchone():
        return base_keys(bases(c))
    return [
        r[0]
        for r in c.execute(
            f"""SELECT m.bot FROM cloud_machine_pools s JOIN cloud_machines m ON m.bot=s.bot
            JOIN compute_pools p ON p.id=s.pool_id AND p.tico_machines_mode<>'off'
            LEFT JOIN compute_pool_members x ON x.runner_id=m.runner_id
            WHERE s.pool_id=? AND {BASE_ROW} AND coalesce(x.draining,0)=0 ORDER BY length(m.bot),m.bot""",
            (pid,),
        )
    ]


def due_bases(c):
    """`base_slots` of the default Pool and, only while it has fewer than the company counts, the lowest numbers no
    Pool has. The number of a removed Base stays free while the others make up the count. A Pool that is Off is due
    none, whatever the company counts."""
    if c.execute("SELECT 1 FROM compute_pools WHERE id='default' AND tico_machines_mode='off'").fetchone():
        return []
    keys = base_slots(c)
    short = bases(c) - len(keys)
    if short <= 0:
        return keys
    taken = {r[0] for r in c.execute("SELECT bot FROM cloud_machine_pools")}
    return keys + [k for k in base_keys(BASES_MOST) if k not in taken][:short]


def base_label(key):
    """The name a shared Base's computer enrolls with when nobody has named it: Base 1 keeps its single-Base name."""
    return "Shared cloud machine" if key == SHARED else f"Shared cloud machine {key.removeprefix(SHARED_PREFIX)}"


def bases(c):
    """How many shared Bases the company runs (BASES_KEY, 0 to BASES_MOST): 1 until a person or the
    autoscaler (cloud_machines_autoscale, on `auto`) chooses more."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (BASES_KEY,)).fetchone()
    try:
        count = json.loads(found[0]) if found else 1
    except (ValueError, TypeError):
        count = 1
    return count if type(count) is int and 0 <= count <= BASES_MOST else 1


def set_bases(c, count):
    """A person's choice of how many shared Bases the company runs. More: each new Base's row is made now, and its
    machine with its first bot's work. Fewer: the manager moves the highest Bases' bots onto the others, one idle bot
    at a time, then deletes each emptied Base (pool_scheduler.drain)."""
    if type(count) is not int or not 0 <= count <= BASES_MOST:
        raise Problem("validation", f"Bases takes a whole number from 0 to {BASES_MOST}", 422)
    _put(c, BASES_KEY, count)
    ensure_bases(c)


def put_meta(c, key, text):
    """Store `text` under registry_metadata `key`, replacing what was there."""
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, text)
    )


def meta_float(c, key):
    """The number stored under registry_metadata `key`, or None when there is none or it is not a finite number."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    try:
        value = float(found[0]) if found else None
    except (TypeError, ValueError):
        return None
    return value if value is not None and math.isfinite(value) else None


def _put(c, key, value):
    put_meta(c, key, json.dumps(value, separators=(",", ":")))


def _stored_json(c, key):
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(found[0]) if found else None
    except (ValueError, TypeError):
        return None


def bases_policy(c):
    """How the count of shared Bases is chosen: `auto` (Tico adds a Base when the ones it has are full or busy every day
    and removes one after a quiet week, never below `min`), or `fixed` (a person's count, `set_bases`). Absent or
    unreadable reads as auto with a floor of 1, whatever count a person chose before."""
    value = _stored_json(c, BASES_POLICY_KEY)
    value = value if isinstance(value, dict) else {}
    floor = value.get("min")
    return {
        "mode": value["mode"] if value.get("mode") in BASES_MODES else "auto",
        "min": floor if type(floor) is int and 0 <= floor <= BASES_MOST else 1,
    }


def set_bases_policy(c, mode, floor):
    if mode not in BASES_MODES:
        raise Problem("validation", "Bases mode is auto or fixed", 422)
    if type(floor) is not int or not 0 <= floor <= BASES_MOST:
        raise Problem("validation", f"The least number of Bases is a whole number from 0 to {BASES_MOST}", 422)
    _put(c, BASES_POLICY_KEY, {"mode": mode, "min": floor})


def bases_change(c):
    """The count's last change ({at, from, to, reason, by}), or None before any was recorded."""
    value = _stored_json(c, BASES_CHANGE_KEY)
    if not isinstance(value, dict) or not isinstance(value.get("at"), (int, float)) or isinstance(value["at"], bool):
        return None
    if not all(type(value.get(k)) is int for k in ("from", "to")):
        return None
    return {
        "at": float(value["at"]),
        "from": value["from"],
        "to": value["to"],
        "reason": str(value.get("reason") or ""),
        "by": str(value.get("by") or ""),
    }


def record_bases_change(c, was, count, reason, by, at):
    """Remember a change of the count, for the autoscaler's cooldowns and the reason Settings shows."""
    _put(c, BASES_CHANGE_KEY, {"at": at, "from": was, "to": count, "reason": reason, "by": by})
    H.event(c, by, "cloud_machine.bases_changed", SHARED, {"from": was, "to": count, "reason": reason})


def max_bases(c, caps=None):
    """The most shared Bases Tico runs by itself: what HQ's CPU cap (`listed_caps`) leaves after the company's own
    machines and one overflow machine, each Base the size of Base 1 (every Base's, `ensure_bases`) and at least Large,
    at most BASES_MOST. 1 before HQ has listed a CPU cap."""
    caps = listed_caps(c) if caps is None else caps
    most = caps.get("max_cpu")
    if type(most) is not int:
        return 1
    by = cpus_by_size(c)
    own = sum(cpus for key, _, cpus, _ in cpu_rows(c, now()) if not shared_key(key) and not burst_key(key))
    first = row(c, SHARED)
    per_base = max(BASE_CPU, cpus_of(by, first, "size"), cpus_of(by, first, "machine_size")) if first else BASE_CPU
    return min(BASES_MOST, max(1, (most - own - BASE_CPU) // per_base))


def ensure_bases(c):
    """The rows of the company's shared Bases from 2 up (`due_bases`), made once. A new one starts with Base 1's size,
    Always on, Pause after and Grow storage: they are the company's (`change_shared`)."""
    slots = base_slots(c)
    keys = [key for key in due_bases(c) if key != SHARED]
    if keys:
        ensure_shared(c)
    for key in keys:
        current = row(c, key)
        if current and key not in slots and not has_machine(current):
            # Left from a Base removed earlier: its size and refusals are not the new one's.
            c.execute("DELETE FROM cloud_machines WHERE bot=?", (key,))
            current = None
        if current is None:
            ensure_shared(c, key)
            c.execute(
                "UPDATE cloud_machines SET (size,always_on,pause_minutes,grow_storage)=(SELECT size,always_on,"
                "pause_minutes,grow_storage FROM cloud_machines WHERE bot=?) WHERE bot=?",
                (SHARED, key),
            )


def base_disks(c, keys, at=None):
    """{key: disk} of these shared Bases' computers ({free_bytes, total_bytes}): the newest one-minute reading since it
    last started, else its readiness report's; None for a Base with no computer, one being deleted, or no reading."""
    from . import performance
    from .store import readiness_document

    all_rows = rows(c)
    found = {key: all_rows.get(key) for key in keys}
    live = {key: r for key, r in found.items() if r and r["runner_id"] and not r["deleting"]}
    fresh = performance.latest_disks(c, [r["runner_id"] for r in live.values()], now() if at is None else at)
    disks = {key: fresh_disk(r, fresh.get(r["runner_id"])) for key, r in live.items()}
    # A Base with no fresh reading falls back to its readiness report's: one read for all of them.
    stale = sorted({live[key]["runner_id"] for key, disk in disks.items() if disk is None})
    reported = (
        {
            r["id"]: readiness_document(r["readiness"]).get("disk")
            for r in c.execute(
                f"SELECT id,readiness FROM runners_with_state WHERE id IN ({','.join('?' * len(stale))})", stale
            )
        }
        if stale
        else {}
    )
    out = {}
    for key in found:
        disk = disks.get(key)
        if key in live and disk is None:
            disk = reported.get(live[key]["runner_id"])
        out[key] = disk if isinstance(disk, dict) and disk.get("total_bytes") and "free_bytes" in disk else None
    return out


def roomy(disk):
    """A low disk cannot take another Base's bot, even if it meets one of the two room thresholds."""
    if not disk or low_disk(disk):
        return False
    free, total = disk["free_bytes"], disk["total_bytes"]
    return free * 100 > ROOMY_PCT * total or free >= ROOMY_GB * 1024**3


def has_machine(current):
    """Whether a shared Base's row stands for a machine: one with a computer, one HQ has, or one asked for."""
    return bool(
        current["runner_id"]
        or current["deleting"]
        or current["create_asked_at"] is not None
        or current["state"] not in ("none", "deleted")
    )


def base_open(current):
    """Whether shared Base row `current` can take another bot: it is not being deleted or WEDGED, and one with no
    computer yet is not stuck making it (it never enrolled, the company is out of credit, or HQ refused to make it)."""
    if not current or current["deleting"]:
        return False
    problem = current["problem"] or ""
    if problem == WEDGED:
        return False
    return current["runner_id"] is not None or not (
        problem in ("no_enroll", "out_of_credit") or problem.startswith("hq:")
    )


def roomiest_base(c, keys=None, at=None):
    """Which of shared Bases `keys` (`base_slots`, by default) a bot goes on: one that can take it (`base_open`) before
    one being deleted or stuck, then one with room before one nearly full (`low_disk`), then the most free disk in
    PLACE_DISK_STEP steps (a Base with no reading yet, such as one not made, counts as a fresh disk), then the least
    turn time this past week of the bots on it (`cloud_machines_bases.turn_minutes`), then the fewest bots, then the lowest
    number."""
    from .cloud_machines_autoscale import critical_disk
    from .cloud_machines_bases import turn_minutes

    keys = list(keys or base_slots(c) or [SHARED])
    if len(keys) == 1:
        return keys[0]
    at = now() if at is None else at
    disks = base_disks(c, keys, at)
    all_rows = rows(c)
    found = {key: all_rows.get(key) for key in keys}

    def rank(key):
        return not base_open(found[key]), critical_disk(disks[key]), low_disk(disks[key])

    best = min(map(rank, keys))
    tied = [key for key in keys if rank(key) == best]
    fresh = [key for key in tied if not disks[key]]
    if fresh:
        tied = fresh
    else:
        most = max(disks[key]["free_bytes"] for key in tied)
        tied = [key for key in tied if most - disks[key]["free_bytes"] < PLACE_DISK_STEP]
    # Only read a week of turn history if disk and availability leave a tie.
    if len(tied) == 1:
        return tied[0]
    assigned = {key: members(c, key) for key in tied}
    minutes = turn_minutes(c, [b for bots in assigned.values() for b in bots], at)
    return min(tied, key=lambda k: (sum(minutes.get(b, 0) for b in assigned[k]), len(assigned[k])))


def to_base(c, bot):
    """A bot newly set to run on a shared machine keeps the Base it is on while the company still runs it, else goes on
    the roomiest (`roomiest_base`). Its Base's row is made. Writes only a change."""
    current = row(c, bot)
    key = current.get("base")
    if key == SHARED or key not in base_slots(c):  # no Base chosen (Base 1, NULL), or one the company no longer runs
        key = roomiest_base(c)
    if (current.get("base") or SHARED) != key:
        save(c, bot, base=None if key == SHARED else key)
    ensure_shared(c, key)
    return key


def row(c, bot):
    # Kept for the read snapshot (read_cache: a write starts it again); `prime_rows` reads many bots' together.
    from . import read_cache

    found = read_cache.one(c, ROW_SQL, (bot,))
    return {**dict(found), "deleting": deleting(c, found["machine_id"])} if found else None


def prime_rows(c, bots):
    """`row` of each of these bots and of the shared machine (a cloud bot with no computer waits for one of them), in
    two statements, for the reads that follow in this snapshot: "can this bot run" asks it of every such bot."""
    from . import read_cache

    if read_cache.cache(c) is None:
        return
    keys = sorted({str(b) for b in bots if b} | {SHARED})
    found = {
        r["bot"]: r
        for r in c.execute(MACHINE_SQL + " WHERE m.bot IN (SELECT value FROM json_each(?))", (json.dumps(keys),))
    }
    read_cache.prime(c, ROW_SQL, {(k,): found.get(k) for k in keys})
    machines = sorted({r["machine_id"] for r in found.values() if r["machine_id"] is not None})
    gone = (
        {
            r[0]
            for r in c.execute(
                "SELECT machine_id FROM cloud_machine_deletions WHERE machine_id IN (SELECT value FROM json_each(?))",
                (json.dumps(machines),),
            )
        }
        if machines
        else set()
    )
    read_cache.prime(c, DELETING_SQL, {(m,): (1,) if m in gone else None for m in machines})


ROWS_SQL = (
    f"SELECT {MACHINE_COLUMNS},d.machine_id IS NOT NULL AS deleting {MACHINE_FROM} "
    "LEFT JOIN cloud_machine_deletions d ON d.machine_id=m.machine_id"
)


def rows(c):
    """Every bot's machine row, {bot: row}. Read once in a snapshot (read_cache: a write starts it again): Health's
    page asks for them four times. Each call gets its own dicts."""
    from . import read_cache

    return {r["bot"]: {**dict(r), "deleting": bool(r["deleting"])} for r in read_cache.rows(c, ROWS_SQL)}


def deleting(c, machine_id):
    """A sent DELETE fences this id until HQ reports it gone or no longer pending deletion."""
    from . import read_cache

    return bool(read_cache.one(c, DELETING_SQL, (machine_id,)))


def deletion_settled(answer, machine_id, refusal=None):
    """A DELETE can report final state, rather than just accepting the request."""
    if refusal:
        return refusal.status == 404 or refusal.code == "not_found"
    return isinstance(answer, dict) and answer.get("state") == "deleted" and answer.get("id", machine_id) == machine_id


def intend_delete(c, current, reason="manual"):
    """Persist before HTTP under the claim's write lock; placement changes cannot erase this intent."""
    c.execute(
        "INSERT OR IGNORE INTO cloud_machine_deletions(machine_id,bot,runner_id,reason,created_at) VALUES(?,?,?,?,?)",
        (current["machine_id"], current["bot"], current["runner_id"], reason, now()),
    )


def count_enrollment_failure(c, key, machine_id, last_error=None):
    """Spend one try per unenrolled id before HTTP or adoption can lose the attempt. Temporary HQ and plan
    refusals leave the enrollment budget intact."""
    current = row(c, key)
    tracked = current if current and current["machine_id"] == machine_id else None
    if last_error is None:
        last_error = tracked["last_error"] if tracked else ""
    counted = c.execute(
        "SELECT bot FROM cloud_machine_enrollment_failures WHERE machine_id=?", (machine_id,)
    ).fetchone()
    if last_error in TEMPORARY_REFUSALS:
        # An older server may already have charged this id and stopped trying. Only the tracked id's error is known.
        if tracked and tracked["enroll_fails"] and counted and counted["bot"] == key:
            c.execute("DELETE FROM cloud_machine_enrollment_failures WHERE machine_id=?", (machine_id,))
            save(c, key, enroll_fails=tracked["enroll_fails"] - 1)
            return row(c, key)
        return current
    if plan_refusal(last_error) or (tracked and tracked["runner_id"]):
        return current
    if not counted:
        c.execute("INSERT INTO cloud_machine_enrollment_failures(machine_id,bot) VALUES(?,?)", (machine_id, key))
        c.execute("UPDATE cloud_machines SET enroll_fails=enroll_fails+1 WHERE bot=?", (key,))
    current = row(c, key)
    if current and current["enroll_fails"] >= ENROLL_TRIES:
        save_changes(c, key, problem="no_enroll", problem_at=current["problem_at"] or H.now())
    return row(c, key)


def retry_backoff(current, at):
    failures = current["failures"] + 1
    return {"failures": failures, "next_try_at": at + min(BACKOFF_MAX, BACKOFF * 2 ** min(failures - 1, 6))}


def temporary_create_retry(current, machine, at):
    """A failed create's list entry can be the only report or follow an HTTP refusal for the same attempt."""
    code = machine["last_error"]
    if machine["state"] != "failed" or code not in TEMPORARY_REFUSALS or current["enroll_fails"] >= ENROLL_TRIES:
        return {}
    problem = "hq:" + code
    retry_at = current["next_try_at"]
    asked_at = current["create_asked_at"] or at
    if (
        current["problem"] == problem
        and retry_at is not None
        and (current["machine_id"] == machine["id"] or retry_at > asked_at)
    ):
        return {field: current[field] for field in ("failures", "next_try_at", "problem", "problem_at")}
    return {**retry_backoff(current, at), "problem": problem, "problem_at": H.now()}


def deletion_retry(c, machine_id, refused=None):
    """A DELETE response sets only the retry clock. HQ's machine state owns the fence."""
    intent = c.execute("SELECT failures FROM cloud_machine_deletions WHERE machine_id=?", (machine_id,)).fetchone()
    if intent is None:
        return
    failures = intent["failures"] + 1 if refused else 0
    delay = min(BACKOFF_MAX, BACKOFF * 2 ** min(failures - 1, 6)) if refused else SYNC
    if refused and refused.status == 402:
        delay = FROZEN_RETRY
    c.execute(
        "UPDATE cloud_machine_deletions SET failures=?,next_try_at=? WHERE machine_id=?",
        (failures, now() + delay, machine_id),
    )


def replacement_runner(c, key, old_id):
    """A fresh attempt can enroll before HQ's create reply arrives, including after a lost reply."""
    found = c.execute(
        "SELECT e.runner_id FROM enrollments e JOIN cloud_machine_codes m USING(code_hash) "
        "WHERE m.bot=? AND m.replacement_for IS ? AND e.runner_id IS NOT NULL "
        "ORDER BY e.consumed_at DESC,e.code_hash LIMIT 1",
        (key, old_id),
    ).fetchone()
    return found["runner_id"] if found else None


def overflow_runner_ids(c):
    """Runner ids currently backing non-deleted overflow (`_burst:*`) cloud machines (uses cached `rows(c)`)."""
    return {
        r["runner_id"] for r in rows(c).values() if r["runner_id"] and r["state"] != "deleted" and burst_key(r["bot"])
    }


def visible_rows(c):
    """Live runner contact proves a boot finished, but cannot undo HQ's stop or deletion."""
    online = {
        r["id"]
        for r in c.execute(
            "SELECT id FROM runners_with_state WHERE revoked_at IS NULL AND last_seen_at>?",
            (runner_online.cutoff(),),
        )
    }
    return {
        key: {
            **current,
            **({"state": "running"} if current["state"] == "starting" and current["runner_id"] in online else {}),
        }
        for key, current in rows(c).items()
    }


def checked_in(c, runner_id, release=None):
    """A boot reached this server. Repair old starting rows too, without undoing a stop reservation. A heartbeat's
    `release` (None from an enroll, which reports none) that this server works with clears a stale image's problem: its
    runner updated past the floor. A restart is over only once its stop is confirmed, a start has followed it
    (`restart_begun`) and its computer takes starts again: a beat sent before the stop can arrive long after it."""
    from . import runner_versions

    # Every heartbeat reaches here: one read of the small cloud_machines table (a row per cloud bot at most).
    fresh = int(release is not None and not runner_versions.incompatible(release))
    restarting = c.execute(
        "SELECT woke_at,start_asked_at,problem_at FROM cloud_machines WHERE runner_id=? AND problem=?",
        (runner_id, OFFLINE_RESTARTING),
    ).fetchone()
    over = OFFLINE_RESTARTING if restarting and restart_begun(restarting) and not start_held(c, runner_id) else None
    moved = c.execute(
        "UPDATE cloud_machines SET state=CASE WHEN state='starting' THEN 'running' ELSE state END,"
        "problem=CASE WHEN problem=? OR (problem=? AND ?) THEN '' ELSE problem END,"
        "problem_at=CASE WHEN problem=? OR (problem=? AND ?) THEN NULL ELSE problem_at END,updated_at=? "
        "WHERE runner_id=? AND (state='starting' OR problem=? OR (problem=? AND ?)) RETURNING bot",
        (
            *(over, STALE_IMAGE, fresh) * 2,
            H.now(),
            runner_id,
            over,
            STALE_IMAGE,
            fresh,
        ),
    ).fetchall()
    for found in moved:
        _status_moved(c, found[0])


# Problems a stale image's own replaces: none or one a clean look clears by itself. A machine out of credit, replacing,
# being deleted or restarting says more, and its retries key on it.
STALE_OVER = ("", "stuck")


def release_reported(c, execution, runner_id, release, at=None):
    """A runner's heartbeat reported `release`. On a cloud machine below this server's floor (`runner_versions.
    incompatible`: a saved image older than the releases this server works with) its row says `stale_image` until a
    report at or past the floor clears it (`checked_in`), and an overflow machine's launch counts as failed, so the
    manager backs off (BURST_FAILURE_WAIT) instead of making another stale one every BURST_WAIT. Its runner still
    updates itself; nothing is stopped here."""
    from . import runner_versions

    if not runner_versions.incompatible(release):
        return
    current = c.execute(MACHINE_SQL + " WHERE m.runner_id=? LIMIT 1", (runner_id,)).fetchone()
    if not current or current["problem"] == STALE_IMAGE:
        return
    if current["problem"] not in STALE_OVER and not current["problem"].startswith("error:"):
        return
    current = dict(current)
    save(c, current["bot"], problem=STALE_IMAGE, problem_at=H.now())
    H.event(
        c,
        H.TICO_ACTOR,
        "cloud_machine.stale_image",
        current["bot"],
        {"runner": runner_id, "release": runner_versions.clean(release), "floor": runner_versions.floor()},
    )
    if burst_key(current["bot"]) and current["burst_managed"]:
        from .cloud_machines_manager import finish_burst_launch

        at = now() if at is None else at
        # A launch already counted ready still failed: its computer runs nothing this server gives out.
        finish_burst_launch(
            c, execution, {**current, "burst_launch_at": current["burst_launch_at"] or at}, at, failed=True
        )


# What a task's status line reads of a machine (task_reads.waking, task_wakes.cannot_run): a change to one of them sends
# the tasks of the bots that wait on it again, so a start that fails before any lease shows on their cards at once.
SHOWN = ("state", "problem", "start_asked_at", "runner_id", "mode", "placement", "base")


def _save_burst_launch(c, key, **fields):
    columns = ",".join(fields)
    marks = ",".join("?" for _ in fields)
    updates = ",".join(f"{column}=excluded.{column}" for column in fields)
    c.execute(
        f"INSERT INTO burst_launches(bot,{columns}) SELECT bot,{marks} FROM cloud_machines WHERE bot=? "
        f"ON CONFLICT(bot) DO UPDATE SET {updates}",
        (*fields.values(), key),
    )


def _save_provider(c, key, **fields):
    """Machine `key`'s provider and runtime; a row of neither goes, since no row is the company's default."""
    columns = ",".join(fields)
    c.execute(
        f"INSERT INTO cloud_machine_providers(bot,{columns}) SELECT bot,{','.join('?' for _ in fields)} "
        "FROM cloud_machines WHERE bot=? "
        f"ON CONFLICT(bot) DO UPDATE SET {','.join(f'{column}=excluded.{column}' for column in fields)}",
        (*fields.values(), key),
    )
    c.execute("DELETE FROM cloud_machine_providers WHERE bot=? AND provider IS NULL AND runtime IS NULL", (key,))


def save(c, key, **fields):
    burst = {
        column: fields.pop(field)
        for field, column in (("burst_managed", "managed"), ("burst_launch_at", "launch_at"))
        if field in fields
    }
    placed_on = {field: fields.pop(field) for field in ("provider", "runtime") if field in fields}
    fields["updated_at"] = H.now()
    if "start_asked_at" in fields and fields["start_asked_at"] is None:
        fields["start_asked_size"] = None
    shown = [k for k in SHOWN if k in fields]
    before = (
        c.execute(f"SELECT {','.join(shown)} FROM cloud_machines WHERE bot=?", (key,)).fetchone() if shown else None
    )
    c.execute(
        "UPDATE cloud_machines SET " + ",".join(k + "=?" for k in fields) + " WHERE bot=?", (*fields.values(), key)
    )
    if burst:
        _save_burst_launch(c, key, **burst)
    if placed_on:
        _save_provider(c, key, **placed_on)
    if before is not None and any(fields[k] != before[i] for i, k in enumerate(shown)):
        _status_moved(c, key)


def save_changes(c, key, **fields):
    """`save`, when one of `fields` differs from the row: what HQ lists again unchanged writes nothing."""
    current = row(c, key)
    if current and any(current[k] != value for k, value in fields.items()):
        save(c, key, **fields)


def _status_moved(c, key):
    """The bots that run on machine `key`, or wait for it (a cloud bot with no computer waits for the shared one): their
    tasks are sent again on the live stream (task_reads.status_moved)."""
    from . import task_reads

    bots = (
        [
            r[0]
            for r in c.execute(
                "SELECT bot FROM cloud_machines WHERE bot NOT GLOB '_*' AND mode='cloud' "
                "AND ((placement='shared' AND COALESCE(base,?)=?) OR (? AND runner_id IS NULL))",
                (SHARED, key, key == SHARED),
            )
        ]
        if shared_key(key)
        else [key]
    )
    task_reads.status_moved(c, bots)


def default_placement(c, bot):
    """Where a bot's cloud machine is when nobody has chosen: the shared one (Base) for every bot, Builders and the
    Video Owner included. Heavy turns spill onto the company's Large overflow computers (compute_pool) instead of each
    bot keeping a machine of its own. A person may still give a bot its own; rows set to `own` keep it. Where the
    company's default provider makes a sandbox per bot, a bot whose work fits one gets its own (`cluster.sandboxed`)."""
    return "own" if cluster.sandboxed(c, bot) else "shared"


def adopt(c, bot, actor=H.TICO_ACTOR):
    """A bot of a cloud company with no computer and no choice yet: a cloud machine (the default), shared or its own by
    its role. Returns whether it is in cloud mode now. A bot someone moved to a computer keeps that; an external agent's
    has no computer at all, and a shared machine its Pool does not rent (`unrented`) is none to wait for."""
    from .agents import external_harness

    if external_harness(c, bot):
        return False
    current = row(c, bot)
    if current is None:
        placement = default_placement(c, bot)
        base = roomiest_base(c) if placement == "shared" else SHARED
        if placement == "shared" and unrented(c, base):
            return False
        c.execute(
            "INSERT OR IGNORE INTO cloud_machines(bot,placement,base,changed_by,updated_at) VALUES(?,?,?,?,?)",
            (bot, placement, None if base == SHARED else base, actor, H.now()),
        )
        if placement == "shared":
            ensure_shared(c, base)
        current = row(c, bot)
    if current["mode"] == "cloud" and current["placement"] == "shared":
        return not unrented(c, current["base"] or SHARED)
    return current["mode"] == "cloud"


def ensure_shared(c, key=SHARED):
    """Shared Base `key`'s row, made once: Large with Always on off, so a Base pauses after PAUSE_MINUTES idle instead
    of spending credit while idle. A person may turn Always on on with `tico cloud set --always-on` or `tico_cloud_set`.
    The row alone rents nothing, and never changes what a Pool is set to rent. Base 1's comes with the default Pool, which
    is what moves, adds and removes the company's Bases (`hubdb_pools.ensure_default`)."""
    from . import hubdb_pools

    if not shared_key(key):
        raise ValueError(f"not a shared Base key: {key!r}")
    c.execute(
        "INSERT OR IGNORE INTO cloud_machines(bot,mode,placement,size,always_on,changed_by,updated_at) "
        "VALUES(?,?,?,?,0,?,?)",
        (key, "cloud", "shared", BURST_SIZE, H.TICO_ACTOR, H.now()),
    )
    if key == SHARED:
        hubdb_pools.ensure_default(c)


def members(c, key=None):
    """The bots set to run on a shared Base, in id order: every Base's when `key` is None, else Base `key`'s (a NULL
    `base` is Base 1, SHARED). A machine's own row (a shared Base, an overflow computer: keys start with `_`, which
    no bot id has) is never one of them."""
    return [
        r["bot"]
        for r in c.execute(
            "SELECT bot FROM cloud_machines WHERE bot NOT GLOB '_*' AND mode='cloud' AND placement='shared' "
            "AND (? IS NULL OR COALESCE(base,?)=?) ORDER BY bot",
            (key, SHARED, key),
        )
    ]


def base_of(c, runner_id):
    """The key of the shared Base whose computer `runner_id` is, or None when it is no shared Base's."""
    for found in c.execute("SELECT bot FROM cloud_machines WHERE runner_id=? ORDER BY bot", (runner_id,)):
        if shared_key(found["bot"]):
            return found["bot"]
    return None


def hosted(c, key):
    """The bots set to run on machine `key`: a shared Base's members, or the bot whose own machine it is."""
    if shared_key(key):
        return members(c, key)
    if burst_key(key):
        return []
    current = row(c, key)
    return [key] if current and current["mode"] == "cloud" and current["placement"] == "own" else []


def home(c, bot, current=None):
    """The row of the machine a cloud-mode bot runs on (its own, or the shared one), or None in computer mode."""
    current = current or row(c, bot)
    if not current or current["mode"] != "cloud":
        return None
    return row(c, current.get("base") or SHARED) if current["placement"] == "shared" else current


def states(c, bots):
    """{bot: "waking" or "failed"} of these bots whose cloud machine (their own, or the shared one: `home`) has its
    computer and is not up (`start_state`). Their tasks say Starting, or Paused with Settings > Computers
    (task_reads.machine). One statement for every bot, each read once a snapshot."""
    from . import read_cache

    wanted = sorted(set(bots))
    values = read_cache.cache(c)
    kept = {} if values is None else values
    unread = [bot for bot in wanted if ("cloud_machine_state", bot) not in kept]
    if unread:
        said_of = {r["bot"]: start_state(r) for r in _start_rows(c, unread)}
        kept.update({("cloud_machine_state", bot): said_of.get(bot) for bot in unread})
    return {bot: said for bot in wanted if (said := kept[("cloud_machine_state", bot)])}


def _start_rows(c, bots):
    """What `start_state` reads of each of these bots' cloud machines."""
    return c.execute(
        "SELECT b.value AS bot, m.state, m.problem, m.problem_at, m.updated_at, m.start_asked_at, m.woke_at, "
        "rs.last_seen_at AS seen, (SELECT max(e.created_at) FROM events e WHERE e.action = "
        "'cloud_machine.restart_failed' AND e.target = m.bot) AS restart_failed FROM json_each(?) b "
        "JOIN cloud_machines own ON own.bot = b.value AND own.mode = 'cloud' "
        "JOIN cloud_machines m ON m.bot = "
        "CASE WHEN own.placement = 'shared' THEN COALESCE(own.base, ?) ELSE own.bot END "
        "LEFT JOIN runner_states rs ON rs.runner_id = m.runner_id WHERE m.runner_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM cloud_machine_deletions d WHERE d.machine_id = m.machine_id)",
        (json.dumps(bots), SHARED),
    ).fetchall()


def start_state(r):
    """What a machine with a computer says of its start, from its own state and its computer's last check-in (`seen`):
    "failed" when its start failed (HQ says `failed`, or one of `coming_status`'s failed problems) and its computer has
    not checked in since that was recorded, or its offline restart failed (`restart_failed`) with no check-in and no
    start since; "waking" when it was started again since that failed restart, was woken for work and HQ is starting it
    or was asked to, or is restarting after going offline; None when it is up, or asleep with nothing asked of it."""
    seen = r["seen"] or ""
    problem = r["problem"] or ""
    bad = problem.startswith(("hq:", "error:")) or problem in ("stuck", "no_enroll")
    recorded = r["problem_at"] or r["updated_at"]  # when the failure was written; unknown: it stands
    if (r["state"] == "failed" or (r["state"] != "running" and bad)) and (not recorded or seen <= recorded):
        return "failed"
    restart = r["restart_failed"]
    if restart and seen <= restart:
        started = max(r["start_asked_at"] or 0, r["woke_at"] or 0)
        # A start since the failed restart supersedes it: on its way until its computer checks in.
        return "waking" if started >= (epoch(restart) or 0) else "failed"
    if problem == OFFLINE_RESTARTING or (
        not problem and r["state"] != "running" and (r["state"] == "starting" or r["start_asked_at"] is not None)
    ):
        return "waking"
    return None


def first_home(c, bot):
    """The computer (`runners_with_state` row) a cloud-mode bot with no computer goes on first (place_now), or None:
    its own machine's when that has enrolled, else the shared machine's. A bot set to its own machine has none until
    it has work, and it has no work until it is live; Agent Ops builds its repository on the shared machine, so it
    starts there, and its want to move (`bot_want`) makes its own machine and moves it once its history is on GitHub."""
    current = row(c, bot)
    if not current or current["mode"] != "cloud":
        return None
    machine, shared = home(c, bot, current), row(c, SHARED)
    for found in (machine, shared):
        if found and found["runner_id"] and not found.get("deleting"):
            runner = c.execute(
                "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (found["runner_id"],)
            ).fetchone()
            if runner and not disk_holds_work(c, found["runner_id"], found):
                return runner
    return None


def asked_again(c, bot):
    """A person asked for `bot`'s waiting work again (Run now on a task whose run is already queued): the wake its
    stopped machine spent on that work is forgotten, so the next look starts it once more. Nothing changes for a
    machine that is up, was never woken, or is held for another reason (out of credit, never connected, a refusal)."""
    machine = home(c, bot)
    if machine and machine["wake_key"] and machine["state"] not in ON and machine["problem"] in ("", "stuck"):
        save(c, machine["bot"], wake_key=None, problem="", problem_at=None)
        return True
    return False


def cloud_runners(c, but=None):
    """Computer ids that are a cloud machine (other than `but`'s own): never offered as a computer to choose. A bot
    goes on the shared one by choosing it as its cloud machine."""
    return {
        r["runner_id"]
        for r in c.execute("SELECT bot,runner_id FROM cloud_machines WHERE runner_id IS NOT NULL")
        if r["bot"] != but
    }


def resting(c):
    """Computer ids of cloud machines that are off on purpose: stopped when idle, or stopping, with no problem. Their
    runners are offline by design, including a machine whose bot moved to another computer, so Health does not call
    them offline or silent. A machine with a problem (out of credit, stuck, never enrolled) is not resting, and neither is one
    starting: a start that never comes up is an outage Health must still name."""
    from .read_cache import value

    return value(
        c,
        "cloud_machines.resting",
        lambda: {
            r["runner_id"]
            for r in c.execute(
                "SELECT runner_id FROM cloud_machines WHERE runner_id IS NOT NULL AND problem='' "
                "AND state IN ('stopped','stopping')"
            )
        },
        shared=True,
    )


def credit_stopped(c):
    """Computer ids of cloud machines Tico stopped because the company is out of credit, only while HQ says access is
    frozen: Health names one account-wide cause for them, not one outage per machine (task #423). Unknown, stale or
    unfrozen access is no claim, so a machine there keeps its own diagnosis."""
    if cloud_access.access(c) != "frozen":
        return set()
    return {
        r["runner_id"]
        for r in c.execute(
            "SELECT runner_id FROM cloud_machines WHERE runner_id IS NOT NULL AND problem='out_of_credit'"
        )
    }


def label_for(c, key):
    """The name machine `key`'s computer enrolls with: the one a person gave it (`named`), else its bot's."""
    chosen = c.execute("SELECT value FROM registry_metadata WHERE key=?", (NAME_KEY + key,)).fetchone()
    if chosen:
        try:
            given = json.loads(chosen[0])
        except (ValueError, TypeError):
            given = None
        if isinstance(given, str) and given:
            return given[:100]
    if shared_key(key):
        return base_label(key)
    found = H.bot(c, key)
    return f"{(found or {}).get('display_name') or (found or {}).get('slug') or key} (cloud)"[:100]


def named(c, runner_id, label):
    """A person renamed computer `runner_id`: when it is a cloud machine's computer, the machine keeps that name for the
    computer it enrolls next (a machine made again after its disk was deleted)."""
    for found in c.execute("SELECT bot FROM cloud_machines WHERE runner_id=?", (runner_id,)).fetchall():
        put_meta(c, NAME_KEY + found["bot"], json.dumps(label))


def sizes(c, provider=cluster.BOAT):
    """HQ's sizes for `provider` as last listed, or [] before it has said."""
    if provider != cluster.BOAT:
        return cluster.sizes(c, provider)
    from .read_cache import metadata

    found = metadata(c, SIZES_KEY)
    try:
        value = json.loads(found[0]) if found else {}
    except (ValueError, TypeError):
        value = {}
    return value.get("sizes") or [] if isinstance(value, dict) else []


def size_names(c, provider=cluster.BOAT):
    return [s["name"] for s in sizes(c, provider)] or (list(SIZES) if provider == cluster.BOAT else [])


def machine_sizes(c, current):
    """The sizes machine row `current` can have: those of the provider it is on, or of its next machine's."""
    return sizes(c, cluster.placed(c, current["bot"], current)[0])


def cpus_by_size(c):
    """{(provider, size): CPUs} of every size HQ lists: two providers may give one name to different sizes."""
    return {(p, s["name"]): s.get("cpu") or 0 for p in cluster.LABELS for s in sizes(c, p)}


def cpus_of(by, r, column):
    """The CPUs (`cpus_by_size`) of the size in `column` of a machine row: Boat's where it names no provider."""
    return by.get((r["provider"] or cluster.BOAT, r[column]), 0)


def listed_caps(c):
    """HQ's caps for this company as last listed ({max_running, max_cpu, ...}), or {} before it has said."""
    from .read_cache import metadata

    found = metadata(c, SIZES_KEY)
    try:
        caps = (json.loads(found[0]) or {}).get("caps") or {} if found else {}
    except (ValueError, TypeError, AttributeError):
        caps = {}
    return caps if isinstance(caps, dict) else {}


def resizing(current):
    """Whether machine row `current` is on at one size with another chosen (a person's, or `grow_plan`'s): its runner
    takes no new turn (`held`) and, once no turn is out, it stops and starts again at the chosen size (`decide`)."""
    return bool(
        current["state"] in ON
        and current["machine_id"]
        and current["machine_size"]
        and current["size"] != current["machine_size"]
    )


def grows(current, shared=None):
    """Whether machine row `current` grows its storage when its disk is nearly full: its own choice, else the company's
    (the shared machine's row), else on."""
    for found in (current, shared):
        if found is not None and found.get("grow_storage") is not None:
            return bool(found["grow_storage"])
    return True


def low_disk(disk):
    """Whether a disk reading ({free_bytes, total_bytes}) is under GROW_FREE_PCT percent or GROW_FREE_GB free."""
    if not disk or not disk.get("total_bytes"):
        return False
    free, total = disk["free_bytes"], disk["total_bytes"]
    return free * 100 < GROW_FREE_PCT * total or free < GROW_FREE_GB * 1024**3


def out_of_disk(disk):
    """Whether a disk reading ({free_bytes, total_bytes}) is under the new-turn floor: HOLD_FREE_PCT percent or
    HOLD_FREE_GB free."""
    if not disk or not disk.get("total_bytes"):
        return False
    free, total = disk["free_bytes"], disk["total_bytes"]
    return free * 100 < HOLD_FREE_PCT * total or free < HOLD_FREE_GB * 1024**3


# The largest size Tico recommends. A bigger one is still offered, but costs about as much as several of these, which
# also spread the load and the risk: Tico marks it not recommended (`with_advice`), says why to whoever picks it (people
# in Settings, agents in the API answer) and never grows a machine into it by itself (`grow_plan`).
RECOMMENDED_TOP = "large"
NUMBER_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six"}


def recommended(offered, name):
    """Whether Tico recommends size `name`: True unless it has more CPUs than RECOMMENDED_TOP in HQ's list `offered`
    (True when either is not listed or has no CPU count)."""
    top = next((s for s in offered if s["name"] == RECOMMENDED_TOP), None)
    here = next((s for s in offered if s["name"] == name), None)
    return not (top and here and top.get("cpu") and here.get("cpu") and here["cpu"] > top["cpu"])


def size_note(offered, name):
    """Why Tico does not recommend size `name`, with HQ's prices: "Costs about as much as three Large machines ($0.25/h
    vs $0.09/h). For more room, give busy bots their own Large machine." '' for a recommended size."""
    if recommended(offered, name):
        return ""
    top = next(s for s in offered if s["name"] == RECOMMENDED_TOP)
    here = next(s for s in offered if s["name"] == name)
    advice = f"For more room, give busy bots their own {cloud_size_name(RECOMMENDED_TOP)} machine."
    price, top_price = here.get("usd_per_hour"), top.get("usd_per_hour")
    if not price or not top_price:
        return f"Costs more than {cloud_size_name(RECOMMENDED_TOP)} machines. {advice}"
    prices = f"(${_hourly(price)}/h vs ${_hourly(top_price)}/h)"
    many = round(price / top_price)
    if many < 2:  # HQ's prices can change without a release: never "about as much as 1 Large machines"
        return f"Costs more than a {cloud_size_name(RECOMMENDED_TOP)} machine {prices}. {advice}"
    count = NUMBER_WORDS.get(many, str(many))
    return f"Costs about as much as {count} {cloud_size_name(RECOMMENDED_TOP)} machines {prices}. {advice}"


def _hourly(usd):
    return f"{usd:.6f}".rstrip("0").rstrip(".") if round(usd, 2) != usd else f"{usd:.2f}"


def with_advice(offered):
    """HQ's sizes, each with `recommended` and, for one Tico does not recommend, the `note` that says why."""
    out = []
    for s in offered:
        note = size_note(offered, s["name"])
        out.append({**s, "recommended": not note, **({"note": note} if note else {})})
    return out


def note_field(c, size, provider=cluster.BOAT):
    """{"note": ...} for a size answer when `size` is one Tico does not recommend, else {}."""
    note = size_note(sizes(c, provider), size) if size else ""
    return {"note": note} if note else {}


def bigger(offered, name):
    """The next size up from `name` that has more disk (the least disk above its own, the fewest CPUs among those), or
    None at the largest, for a size HQ did not list, or without HQ's disk sizes."""
    here = next((s for s in offered if s["name"] == name), None)
    if not here or not here.get("disk_gb"):
        return None
    up = [s for s in offered if (s.get("disk_gb") or 0) > here["disk_gb"]]
    return min(up, key=lambda s: (s["disk_gb"], s["cpu"]))["name"] if up else None


def fresh_disk(current, disk):
    """`disk` (latest_disks' reading) if it was taken since the machine last started (`woke_at`), else None: a reading
    from before a restart at a bigger size is of the old disk."""
    if not disk or current.get("woke_at") and (disk.get("at") or 0) < current["woke_at"]:
        return None
    return disk


def unresized(current, disk, offered):
    """Whether reading `disk` is clearly smaller than the disk of the size HQ says the machine runs at: HQ changed the
    size but the disk did not grow with it."""
    here = next((s for s in offered if s["name"] == current["machine_size"]), None)
    return bool(here and here.get("disk_gb") and disk["total_bytes"] < 0.8 * here["disk_gb"] * 1e9)


def grow_plan(current, disk, offered, caps, others_cpu, at=0, shared=False):
    """(size, why, full) for a running machine row `current` whose storage grows, from its runner's newest disk reading
    `disk`: `size` the next one with more disk to grow to, or None; `why` the words for a machine that cannot grow (the
    largest offered, or past HQ's CPU cap with `others_cpu` the CPUs of the company's other running or booting machines,
    or a size HQ refused before and not yet due again, or a disk that did not grow with its size), else None; `full` the disk's
    percent used. (None, None, None) while the disk has room, and while a size is already waiting for the restart. It
    grows only into a size Tico recommends: at RECOMMENDED_TOP `why` says what to do instead, for the `shared` machine
    or a bot's own. Pure: the clock is `at`."""
    if not low_disk(disk) or resizing(current):
        return None, None, None
    full = round(100 * (1 - disk["free_bytes"] / disk["total_bytes"]))
    here = current["machine_size"] or current["size"]
    if unresized(current, disk, offered):
        return None, f"Disk {full}% full: disk not resized to {cloud_size_name(here)}", full
    target = bigger(offered, here)
    if target is not None and not recommended(offered, target) and recommended(offered, here):
        instead = "Add another shared Base or move its busiest bots" if shared else "Free space on it"
        return None, f"Disk {full}% full at {cloud_size_name(here)}. {instead}", full
    if target is None:
        return None, f"Disk {full}% full: {cloud_size_name(here)} is the largest size", full
    until = current.get("grow_blocked_until")
    if target == current.get("grow_refused_size") and not (until and at >= until):
        return None, f"Disk {full}% full: Tico refused {cloud_size_name(target)}", full
    cpu = next(s["cpu"] for s in offered if s["name"] == target)
    if type(caps.get("max_cpu")) is int and others_cpu + cpu > caps["max_cpu"]:
        return (
            None,
            f"Disk {full}% full: {cloud_size_name(target)} is over the company's {caps['max_cpu']} CPU cap",
            full,
        )
    return target, None, full


def cloud_size_name(name):
    if name == "xlarge":
        return "XLarge"
    return (name or "")[:1].upper() + (name or "")[1:]


def cpu_rows(c, at):
    """(key, provider, CPUs, current) of every machine that uses CPU at its provider or may: on, stopping with no word
    that it stopped, or asked for with no answer yet (a create, or a start for START_HOLD). A reserved start counts at
    its requested size, any other at the larger of the reported and configured sizes. A machine another has replaced
    counts too, until HQ confirms it is gone. A stopped or deleted one uses none. `current`: it is what the key runs or
    asks for now, not a machine of it being deleted; a key being replaced can have both."""
    by = cpus_by_size(c)
    cutoff = at - START_HOLD
    found = []

    def count(r, current):
        size = cpus_of(by, r, "reserved_size") if r["reserved_size"] else 0
        size = size or max(cpus_of(by, r, "machine_size"), cpus_of(by, r, "size"))
        found.append((r["bot"], r["provider"] or cluster.BOAT, size, current))

    for r in c.execute(
        """SELECT m.bot,m.size,m.machine_size,p.provider,CASE WHEN m.start_asked_at>? THEN m.start_asked_size END
            AS reserved_size,m.create_asked_at IS NOT NULL AS asked,
            m.state IN ('starting','running','stopping') OR coalesce(m.start_asked_at>?,0) AS live,
            EXISTS (SELECT 1 FROM cloud_machine_deletions d WHERE d.machine_id=m.machine_id) AS deleting
        FROM cloud_machines m LEFT JOIN cloud_machine_providers p ON p.bot=m.bot
        WHERE m.state IN ('starting','running','stopping') OR m.create_asked_at IS NOT NULL OR m.start_asked_at>?""",
        (cutoff, cutoff, cutoff),
    ).fetchall():
        if r["live"] and r["deleting"]:
            count(r, False)
        if r["asked"] or not r["deleting"]:
            count(r, True)
    for r in c.execute(
        """SELECT m.bot,m.size,m.machine_size,p.provider,NULL AS reserved_size FROM cloud_machine_deletions d
        JOIN cloud_machines m ON m.bot=d.bot LEFT JOIN cloud_machine_providers p ON p.bot=m.bot
        WHERE m.machine_id IS NULL OR m.machine_id<>d.machine_id OR m.state='deleted'"""
    ).fetchall():
        count(r, False)
    return found


def others_cpu(c, key):
    """The CPUs of every machine but `key`'s current one (`cpu_rows`), on every provider."""
    return sum(cpus for bot, _, cpus, current in cpu_rows(c, now()) if not (current and bot == key))


def size_cpu(c, provider, size, unknown=0):
    """The CPUs of `size` as `provider` offers it, or `unknown` for one HQ does not list."""
    return cpus_by_size(c).get((provider, size)) or unknown


def burst_cpu(c, at):
    """The CPUs the overflow machines use now (`cpu_rows`)."""
    return sum(cpus for key, _, cpus, _ in cpu_rows(c, at) if burst_key(key))


def cpu_over(c, key, provider, size, at, promised=None):
    """Whether one more machine of `size` on `provider`, for `key` (None for a new one), breaks a CPU ceiling: the
    company's over every provider (`listed_caps`), or the one HQ lists for `provider` alone. `promised` is what is set
    aside besides the machines there are, as {provider: CPUs}. Asked in the write transaction that commits the create
    or start, so two at once cannot both take the last room. Only what `key` runs or asks for now is left out, since
    this call takes its place: a machine of `key` being deleted runs beside the one that replaces it."""
    held = dict(promised or {})
    for bot, where, cpus, current in cpu_rows(c, at):
        if not (current and bot == key):
            held[where] = held.get(where, 0) + cpus
    # A new Base of a size HQ does not list counts as a usual one. For a machine there is, HQ knows better: ask it.
    more = size_cpu(c, provider, size, 0 if key else BASE_CPU)
    if not more:
        return False
    most, own = listed_caps(c).get("max_cpu"), cluster.max_cpu(c, provider)
    return bool(
        type(most) is int and sum(held.values()) + more > most or own is not None and held.get(provider, 0) + more > own
    )


def start_pending(current, at):
    asked = current.get("start_asked_at")
    return asked is not None and at < asked + START_HOLD


def pause_after(current):
    """Seconds machine row `current` pauses after with no turn out and no activity: its Pause after minutes, or
    PAUSE_MINUTES when none is set (NULL)."""
    return (current["pause_minutes"] or PAUSE_MINUTES) * 60


def checked_pause(value):
    """A person's Pause after: a whole number of minutes from PAUSE_MIN to PAUSE_MAX. Anything else is refused before a
    change is written."""
    if type(value) is not int or not PAUSE_MIN <= value <= PAUSE_MAX:
        raise Problem("validation", f"Pause after takes whole minutes from {PAUSE_MIN} to {PAUSE_MAX}", 422)
    return value


# ----------------------------------------------------------------------------- enrollment
def mint(c, key, owner=None):
    """A one-time runner enrollment code for machine `key`: the add-a-runner flow's, with the bot's operator as the
    computer's, or `owner` (the company's) for the shared machine. Only its digest is kept, with the key it binds to."""
    if shared_key(key) or burst_key(key):
        operator = owner
    else:
        config = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (key,)).fetchone()
        operator = config["owner_id"] if config else None
    if not operator or not H.human(c, operator):
        raise Problem("operator", "Nobody on the roster to own this cloud machine's computer", 409)
    code = secrets.token_urlsafe(32)
    made_at = stamp(now())
    c.execute(
        "INSERT INTO enrollments(code_hash,owner_id,expires_at) VALUES(?,?,?)",
        (digest(code), operator, H.shift(made_at, minutes=ENROLL_MINUTES)),
    )
    current = row(c, key)
    replacement_for = current["machine_id"] if current and (current["deleting"] or current["state"] in DEAD) else None
    c.execute(
        "INSERT INTO cloud_machine_codes(code_hash,bot,created_at,replacement_for) VALUES(?,?,?,?)",
        (digest(code), key, made_at, replacement_for),
    )
    return code


def enrollment_deadline(c, key, at):
    """The current attempt's codes own its deadline, even before HQ has returned a machine id.
    With no unused code left it needs replacement now; a resume cannot give it another code."""
    expires = c.execute(
        "SELECT max(e.expires_at) FROM enrollments e JOIN cloud_machine_codes m USING(code_hash) "
        "WHERE m.bot=? AND e.consumed_at IS NULL",
        (key,),
    ).fetchone()[0]
    return epoch(expires) + ENROLL_GRACE if expires else at


def enrolling(c, code_hash):
    """The machine key (a bot, or SHARED) an enrollment code was minted for, or None for any other code."""
    found = c.execute("SELECT bot FROM cloud_machine_codes WHERE code_hash=?", (code_hash,)).fetchone()
    return found["bot"] if found and row(c, found["bot"]) else None


def opens(key):
    """Whether machine `key`'s computer takes members' bots (`accepts_member_bots`): a shared Base hosts everyone's."""
    return shared_key(key)


def enrolled(c, execution, runner_id, key):
    """Machine `key`'s runner is in: it becomes that machine's computer (a machine made again after its disk was
    deleted replaces the old one), and each bot set to run there is assigned to it now, or by the manager's next look
    if it is busy. Each bot keeps its own Paid by choices across an automatic replacement."""

    current = row(c, key)
    old = current.get("runner_id")
    burst = burst_key(key)
    if old and old != runner_id:
        mark_revoked(c, old, execution=execution if burst else None)
    gone = [] if burst else replaced(c, key, old, runner_id)
    if not burst:
        from . import performance

        # Its overloads, points and turns follow the machine, newest computer first: a minute both reported keeps
        # the newer reading. Not a computer a bot merely was assigned to (a person's own, removed).
        for source in dict.fromkeys([old, *were(c, key)]):
            if source and source != runner_id:
                performance.carry_over(c, source, runner_id)
    save(c, key, runner_id=runner_id, enroll_by=0, enroll_fails=0)
    if shared_key(key):
        from . import hubdb_pools

        mapping = c.execute("SELECT pool_id FROM cloud_machine_pools WHERE bot=?", (key,)).fetchone()
        pid = mapping["pool_id"] if mapping else "default"
        if c.execute("SELECT 1 FROM compute_pools WHERE id=?", (pid,)).fetchone():
            if old and old != runner_id:
                c.execute("DELETE FROM compute_pool_members WHERE runner_id=? AND tier=1", (old,))
            hubdb_pools.add(c, pid, runner_id, H.TICO_ACTOR)
    checked_in(c, runner_id)
    H.event(c, H.TICO_ACTOR, "cloud_machine.enrolled", key, {"runner": runner_id})
    if gone:
        from .worktrees import follow_replacement

        # The old disk is gone: its task checkouts are rebuilt here, not left for each bot to add again (#3448).
        moved, closed = follow_replacement(c, gone, runner_id, hosted(c, key))
        if moved or closed:
            H.event(
                c,
                H.TICO_ACTOR,
                "cloud_machine.checkouts_moved",
                key,
                {"runner": runner_id, "from": gone, "moved": moved, "closed": closed},
            )
    if not burst:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (REPLACES_KEY + key,))
    for bot in hosted(c, key):
        bind(c, execution, bot)


def left(c, key):
    """Machine `key`'s row is about to stop naming its computer (made again: `adopt`, or deleted for a Replace:
    `deleted`) before the next one enrolls. Kept, newest first, so `replaced` still finds it when the bots set to run there are no
    longer assigned to it by then: otherwise the new computer gets only what the company lends, and a person's plans
    given to the old one are lost (Tico Team, 2026-11-18: Reviewer 1 and Reviewer 2 lost Chris's Claude set)."""
    if burst_key(key):
        return
    runner_id = (row(c, key) or {}).get("runner_id")
    if not runner_id:
        return
    earlier = were(c, key)
    value = json.dumps([runner_id, *(r for r in earlier if r != runner_id)][:REPLACES_KEPT])
    put_meta(c, REPLACES_KEY + key, value)


def were(c, key):
    """The computers machine `key` had before its row stopped naming one, newest first (`left`)."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (REPLACES_KEY + key,)).fetchone()
    try:
        ids = json.loads(found["value"]) if found else []
    except ValueError:
        return []
    return [r for r in ids if isinstance(r, str)] if isinstance(ids, list) else []


def replaced(c, key, old, runner_id):
    """The computers machine `key`'s new computer `runner_id` takes the place of, newest first: the one the machine
    still names (`old`), the ones it named before it was made again or deleted (`left`), and the ones the bots set to
    run there are still assigned to, when that computer is gone
    (revoked: a replaced or deleted machine's, or one a person removed). Their plans follow the bots
    (model_subscriptions.carry_over), so a Replace keeps every runtime the old machine signed in, a person's plans
    included, and not only the ones the company would lend it now. A computer still in use keeps its plans to itself.
    """
    placed_on = []
    for bot in hosted(c, key):
        found = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
        if found:
            placed_on.append(found["runner_id"])
    out = []
    for source in dict.fromkeys([old, *were(c, key), *placed_on]):
        if not source or source == runner_id:
            continue
        gone = c.execute("SELECT revoked_at FROM runners WHERE id=?", (source,)).fetchone()
        if gone and gone["revoked_at"]:
            out.append(source)
    return out


PLACED_ON = (
    "SELECT a.runner_id,a.generation,g.return_pending FROM assignments a "
    "LEFT JOIN burst_guests g ON g.bot=a.bot AND g.runner_id=a.runner_id WHERE a.bot=?"
)


def unplaced(c, bot):
    """Whether a cloud-mode bot's machine has a computer the bot is not assigned to yet."""
    machine = home(c, bot) or {}
    target = machine.get("runner_id")
    if not target:
        return False
    # Its own machine's computer was revoked: `bind` deletes that machine once no turn is out on it, a return from a
    # burst computer pending or not (that return resumes when the new machine enrolls and binds it).
    if (
        machine.get("bot") == bot
        and not machine.get("deleting")
        and not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (target,)).fetchone()
    ):
        return True
    placed_on = c.execute(PLACED_ON, (bot,)).fetchone()
    if placed_on and placed_on["return_pending"] == compute_pool.STICKY:
        # A guest living on a pool computer is placed while its placement stays shared; choosing its own machine
        # sends it home (`bind`).
        return machine.get("bot") == bot
    if placed_on and placed_on["return_pending"]:
        return machine["state"] not in DEAD and bool(
            c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (target,)).fetchone()
        )
    return not placed_on or (placed_on["runner_id"] != target and placed_on["return_pending"] != "")


TEMPORARY_REFUSALS = ("busy", "continuation_home", "removing", "version_conflict")


def bind(c, execution, bot, lasting=False):
    """Assign a cloud-mode bot to its machine's computer if it is not on it. False while it can't be (a turn still out
    on the old computer): asked again at the next look, and meanwhile the bot takes no new turn on the old computer
    (`move_drain`), so a bot that is never idle there still moves once its running turns end. With `lasting` (a
    person's choice of a machine), any other refusal raises its Problem; the looks keep it to False. With no machine
    made yet, a lasting choice is refused before one is made (and billed) when the bot's history exists only on its
    computer now (`stranded`)."""
    machine = home(c, bot) or {}
    if machine.get("deleting"):
        moving(c, bot, False)
        return False
    target = machine.get("runner_id")
    if target and not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (target,)).fetchone():
        # A machine whose computer was revoked since (a person removed it in Settings > Computers) is no computer to
        # go to (#3587: binding to it was refused "Computer is not registered"), and it can never check in again. The
        # bot waits where it is; its own such machine is deleted, and its want makes a new one. Not while a turn is
        # still out on that computer: its work is on that disk, so the deletion waits for a later look, as a person's
        # removal waits (`remove`). Never when that computer last said the bot's history is not on GitHub
        # (`stranded`): the disk is its only copy, so it stays for a person to recover.
        from .execution import stranded

        if (
            machine["bot"] == bot
            and machine.get("machine_id")
            and not c.execute(
                "SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running') LIMIT 1", (target,)
            ).fetchone()
            and not stranded(c, execution.store.settings, bot, target, None)
        ):
            intend_delete(c, machine, "computer_revoked")
        target = None
    placed_on = c.execute(PLACED_ON, (bot,)).fetchone()
    if placed_on and placed_on["return_pending"] is not None:
        from .compute_pool import STICKY, resume_return, send_home

        if placed_on["return_pending"] == STICKY and machine.get("bot") == bot:
            # Its own machine was chosen while it lived on a pool computer: it goes back once its turns there end,
            # and a later look moves it on to that machine once its computer is there.
            send_home(c, placed_on["runner_id"], bot, "placement")
        elif target:
            resume_return(c, execution, placed_on["runner_id"], placed_on["return_pending"])
        return False
    if not target:
        moving(c, bot, False)
        if lasting and placed_on:
            from .execution import stranded

            if blocked := stranded(c, execution.store.settings, bot, placed_on["runner_id"], None):
                raise Problem("repository_unpublished", blocked, 409)
        return False
    if placed_on and placed_on["runner_id"] == target:
        moving(c, bot, False)
        return True
    if disk_holds_work(c, target, machine):
        moving(c, bot, False)
        return False
    from types import SimpleNamespace

    c.execute("SAVEPOINT cloud_bind")
    try:
        execution.assign(
            c,
            execution.auth.owner_identity(c),
            bot,
            SimpleNamespace(runner_id=target, expected_generation=placed_on["generation"] if placed_on else 0),
        )
    except Problem as exc:
        c.execute("ROLLBACK TO cloud_bind")
        c.execute("RELEASE cloud_bind")
        # Only a turn still out holds the move: any other refusal is not lifted by the bot taking no turns, so it goes
        # on taking them where it is.
        moving(c, bot, exc.code == "busy")
        if lasting and exc.code not in TEMPORARY_REFUSALS:
            raise
        return False
    c.execute("RELEASE cloud_bind")
    from . import hubdb_pools

    hubdb_pools.join_base(c, bot, machine["bot"])
    return True


def moving(c, bot, on):
    """Set or lift a bot's drain for its move (`move_drain`, when it began): while set, the claim gives it no new turn
    on the computer it is leaving (execution.DRAINING_SQL, reason "moving"). Set only when its running turns hold the
    move up; lifted the moment it moves (`placed`) or the move is not waiting on them any more. Writes only a change."""
    found = c.execute("SELECT move_drain FROM cloud_machines WHERE bot=?", (bot,)).fetchone()
    if found and bool(found["move_drain"]) != on:
        save(c, bot, move_drain=now() if on else None)


def check_host(c, bot, runner_id):
    """Execution.assign's check, whoever assigns: a bot's own cloud machine's computer takes that bot only. Placement
    never offers it to another, and this keeps the assignment API from putting another bot there. The shared machine's
    takes any bot: choosing it is choosing the shared cloud machine (`placed`). Any numbered shared Base's does too."""
    found = c.execute("SELECT bot FROM cloud_machines WHERE runner_id=?", (runner_id,)).fetchone()
    if found and found["bot"] != bot and not shared_key(found["bot"]):
        raise Problem(
            "cloud_machine",
            "That computer is another bot's own cloud machine. Choose the shared cloud machine or another computer",
            409,
        )


def going_live_to_sandbox(c, bot, current):
    """Whether a bot not live yet has a sandbox of its own for a home: it goes live on the shared machine first
    (`first_home`), which is no choice of it, and moves to its own once it has work."""
    found = H.bot(c, bot)
    return (
        current["placement"] == "own"
        and bool(found and found["state"] != "active")
        and cluster.placed(c, bot, current)[0] == cluster.AGENT37
    )


def placed(c, bot, runner_id, actor):
    """Execution.assign put the bot on a computer: its own machine's keeps cloud mode on its own, a shared Base's on
    that Base (`base`, NULL for Base 1), and any other is the person's choice of computer; a machine left without its
    bot stops at the next look. A bot with no row yet that is put on a shared Base's computer gets one there. Any move
    lifts the bot's drain for a move (`moving`): it has moved."""
    moving(c, bot, False)
    current = row(c, bot)
    if not current:
        base = base_of(c, runner_id)
        if base:
            c.execute(
                "INSERT OR IGNORE INTO cloud_machines(bot,mode,placement,base,changed_by,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (bot, "cloud", "shared", None if base == SHARED else base, actor, H.now()),
            )
        return
    if runner_id == current["runner_id"]:
        fields = {"mode": "cloud", "placement": "own"}
    elif base_of(c, runner_id) and going_live_to_sandbox(c, bot, current):
        fields = {"mode": "cloud"}
    elif base := base_of(c, runner_id):
        fields = {"mode": "cloud", "placement": "shared", "base": None if base == SHARED else base}
    else:
        fields = {"mode": "computer"}
    if any(current[k] != v for k, v in fields.items()):
        save(c, bot, **fields, changed_by=actor)


# ----------------------------------------------------------------------------- the policy
def epoch(value):
    at = H.parse_ts(value) if isinstance(value, str) else None
    if at is None:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def stamp(at):
    """Epoch seconds `at` as the hub writes a timestamp (H.now's format)."""
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


FACTS_TURNS_SQL = (
    "SELECT 1 FROM attempts INDEXED BY attempts_runner_state "
    "WHERE runner_id=? AND state IN ('leased','running') AND +bot_id IN (SELECT value FROM json_each(?)) LIMIT 1"
)
FACTS_LATEST_FINISHED_SQL = (
    "SELECT finished_at FROM attempts INDEXED BY attempts_runner_finished "
    "WHERE runner_id=? AND finished_at IS NOT NULL AND +bot_id IN (SELECT value FROM json_each(?)) "
    "ORDER BY finished_at DESC LIMIT 1"
)
FACTS_LATEST_OPEN_SQL = (
    "SELECT max(coalesce(started_at,created_at)) FROM attempts INDEXED BY attempts_runner_finished "
    "WHERE runner_id=? AND finished_at IS NULL AND +bot_id IN (SELECT value FROM json_each(?))"
)
# Two halves, one seek each: the turns still out, then those finished since.
FACTS_RAN_SQL = (
    "SELECT 1 FROM attempts INDEXED BY attempts_runner_finished WHERE runner_id=? AND finished_at IS NULL "
    "AND started_at>? UNION ALL SELECT 1 FROM attempts INDEXED BY attempts_runner_finished "
    "WHERE runner_id=? AND finished_at>? AND started_at>? LIMIT 1"
)
FACTS_WATCHER_SQL = (
    "SELECT max(finished_at) FROM watcher_runs WHERE runner_id=? AND bot IN (SELECT value FROM json_each(?))"
)


def facts(c, settings, current, at):
    """What `decide` needs about machine `current` (a bot's own, or the shared one), read from the hub: whether any
    bot of it should be on it at all, whether a turn is out on it, the last attempt or watcher activity on it (epoch
    seconds), its first want (a stable key, or None): the newest claimable job of any of its bots, else a bot
    waiting to move here, else a watcher due, and `want_at`, the latest moment any of its bots' wants arose (epoch
    seconds; 0 for none, or a move). `update`: a stopped machine's want to update to this server's release
    (`runner_behind`), or None; `updating`: its runner is part-way through an update (`runner_updating`). For a running
    machine, `last_seen`: its runner's last beat, `restarted_at`: Tico's last restart of it, `ran_since`: whether a turn
    has started there since, `held`: its runner reports but holds the work waiting for it (`held_up`), and `held_since`:
    since when, without a break (`note_hold` keeps it). For a WEDGED one, `holding`: its computer still holds its starts."""
    key = current["bot"]
    runner_id = None if current.get("deleting") else current["runner_id"]
    bots = hosted(c, key)
    # Turns and activity on its computer: its bots', and a bot's that just left with a turn still out there.
    seen = set(bots) | (
        {r["bot"] for r in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (runner_id,))}
        if runner_id
        else set()
    )
    turns, activity = False, 0
    if runner_id and seen:
        bots_json = json.dumps(sorted(seen))
        turns = bool(c.execute(FACTS_TURNS_SQL, (runner_id, bots_json)).fetchone())
        finished_row = c.execute(FACTS_LATEST_FINISHED_SQL, (runner_id, bots_json)).fetchone()
        latest_finished = finished_row[0] if finished_row else None
        latest_open = c.execute(FACTS_LATEST_OPEN_SQL, (runner_id, bots_json)).fetchone()[0]
        ran = c.execute(FACTS_WATCHER_SQL, (runner_id, bots_json)).fetchone()[0]
        activity = max([0, *[t for t in (epoch(latest_finished), epoch(latest_open), epoch(ran)) if t]])
    out = {
        "active": False,
        "turns": turns,
        "activity": activity,
        "want": None,
        "want_at": 0,
        "frozen": cloud_access.frozen(c),
        "retry_now": False,
        "update": None,
        "updating": False,
        "last_seen": None,
        "restarted_at": None,
        "ran_since": False,
        "held": False,
        "held_since": None,
        "holding": False,
    }
    if runner_id and current["state"] == "running" and not burst_key(key):
        heard = c.execute("SELECT last_seen_at FROM runner_states WHERE runner_id=?", (runner_id,)).fetchone()
        out["last_seen"] = epoch(heard["last_seen_at"]) if heard else None
        restarted = c.execute(
            "SELECT created_at FROM events WHERE actor=? AND action IN ('cloud_machine.stopped','cloud_machine.started') "
            "AND target=? AND (detail LIKE ? OR detail LIKE ? OR detail LIKE ?) "
            "AND json_extract(detail,'$.machine')=? ORDER BY created_at DESC LIMIT 1",
            (
                H.TICO_ACTOR,
                key,
                *(f'%"{reason}"%' for reason in (OFFLINE_REASON, WEDGED_REASON, RESTARTED_REASON)),
                current["machine_id"],  # a replacement under the same key has had no restart of its own
            ),
        ).fetchone()
        if restarted:
            since = restarted["created_at"]
            out["restarted_at"] = epoch(since)
            out["ran_since"] = bool(c.execute(FACTS_RAN_SQL, (runner_id, since, runner_id, since, since)).fetchone())
    if current["problem"] == "out_of_credit" and not out["frozen"]:
        said = cloud_access.state(c) or {}
        out["retry_now"] = bool(
            said.get("checked") and current["problem_at"] and said["checked"] > current["problem_at"]
        )
    ranked = []
    for bot in bots:
        active, want, rank, since = bot_want(c, settings, bot, runner_id, at, bool(current["always_on"]))
        out["active"] = out["active"] or active
        out["want_at"] = max(out["want_at"], since)
        if want:
            ranked.append((rank, want))
    # Every bot's want, first one first: a list, so one bot's want that a wake was already spent on never hides
    # another's (`wake_for`), and a want of another kind can join it.
    out["wants"] = [want for _, want in sorted(ranked, key=lambda found: found[0], reverse=True)]
    if key == SHARED:
        # A person signing a plan in comes before its bots' work: they are waiting at the page. The want lasts while
        # the page asks, and a sign-in running on its computer is activity until it ends, so neither idles under them.
        asked = _signin_asked(c, at)
        if asked:
            out["wants"].insert(0, SIGNIN_WANT + str(int(asked["since"])))
        if asked or (runner_id and signin_live(c, runner_id, at)):
            out["active"], out["want_at"] = True, max(out["want_at"], at)
    if runner_id and shared_key(key):
        from . import compute_jobs
        from .cloud_machines_bases import unsaved_due

        # A job running there keeps it on as a turn does. One waiting for the room it has wakes it once.
        if compute_jobs.busy(c, runner_id):
            out["active"] = out["turns"] = True
        for want, since in compute_jobs.woken_for(c, key):
            out["wants"].append(want)
            out["active"], out["want_at"] = True, max(out["want_at"], epoch(since) or 0)

        # A bot moved off this Base left a task checkout only its disk holds: it runs, or wakes, until it has saved
        # it for the bot's new computer (`worktrees.left_behind`); stopped first, nothing would ever save it. A save
        # its computer refused waits for its retry: until then the machine may pause, and the retry wakes it, a want
        # of its own each time.
        due = unsaved_due(c, runner_id)
        if due is not None and due <= at:
            out["wants"].append(UNSAVED_WANT + runner_id + (f"@{int(due)}" if due else ""))
            out["active"], out["want_at"] = True, max(out["want_at"], at)
    if shared_key(key):
        if unrented(c, key):
            # Its Pool rents nothing: it is never made or started but to save work only its disk holds, and one that is
            # up with bots on it has its usual pause to publish theirs, so they can move.
            out["wants"] = [w for w in out["wants"] if w.startswith(UNSAVED_WANT)]
            last = max(activity, current["active_at"] or 0)
            out["active"] = bool(out["wants"] or bots and current["state"] in ON and at - last < pause_after(current))
        elif not current["runner_id"] and slot_mode(c, key) and slot_due(c, current, at):
            # The slot itself is what has it made: queued work moves here once it is up, not before.
            out["wants"].append(SLOT_WANT + key)
            out["active"], out["want_at"] = True, max(out["want_at"], at)
    out["want"] = out["wants"][0] if out["wants"] else None
    if (
        out["active"]
        and runner_id
        and current["state"] == "stopped"
        and current["machine_id"]
        and runner_behind(c, runner_id)
        and at >= update_due(c, runner_id, releases.version())
    ):
        out["update"] = UPDATE_WANT + releases.version()
    elif (
        out["active"]
        and runner_id
        and current["state"] == "stopped"
        and current["machine_id"]
        and (failed := update_failed(c, runner_id))
        and at - (epoch(failed["update_since"]) or at) >= UPDATE_RETRY
    ):
        # Its runner tries a failed update again after UPDATE_RETRY, but only while it runs: a stopped machine with no
        # work would stay on the old release for good. One more start per release, under a key of its own.
        out["update"] = UPDATE_WANT + releases.version() + UPDATE_AGAIN
    out["updating"] = bool(runner_id) and runner_updating(c, runner_id, at)
    if runner_id and out["last_seen"] is not None and not out["updating"]:
        out["held"] = held_up(c, runner_id, out, at)
        noted = _hold_noted(c, key, runner_id, at) if out["held"] else None
        out["held_since"] = noted["since"] if noted else None
        out["holding"] = current["problem"] == WEDGED and start_held(c, runner_id)
    return out


def slot_mode(c, key):
    """How the Pool that shared Base `key` is a slot of rents machines (off, auto or fixed), or None outside a Pool."""
    found = c.execute(
        "SELECT p.tico_machines_mode FROM cloud_machine_pools s JOIN compute_pools p ON p.id=s.pool_id WHERE s.bot=?",
        (key,),
    ).fetchone()
    return found[0] if found else None


def slot_due(c, current, at):
    """Whether a slot with no computer is made for being a slot. Each is, but for a Base 1 nobody ever had or counted:
    every company on Tico Cloud has that one, so it waits for a compute job, or work no other computer takes. A bot set
    to run on it asks for it by itself (`bot_want`)."""
    if current["bot"] != SHARED or current["machine_id"] or current["state"] != "none" or bases_change(c):
        return True
    from . import pool_scheduler
    from .cloud_machines_autoscale import _unhoused

    pool = c.execute(
        "SELECT p.* FROM cloud_machine_pools s JOIN compute_pools p ON p.id=s.pool_id WHERE s.bot=?", (SHARED,)
    ).fetchone()
    if not pool["is_default"] or pool["tico_machines_count"] > 1:
        return True
    if c.execute("SELECT 1 FROM compute_jobs WHERE pool_id=? AND state='queued'", (pool["id"],)).fetchone():
        return True
    others = {k: m for k, m in pool_scheduler.fleet(c, pool["id"], at).items() if k != SHARED}
    return bool(_unhoused(c, pool["id"], others, at))


def unrented(c, key):
    """Whether shared Base `key` is one its Pool does not rent, so nothing makes or wakes it for a bot, a person or a
    sign-in: the Pool it is a slot of is off, or it is no slot and the default Pool, whose numbers the company's own
    Bases use, is off or counts none. Without a default Pool the company's own count decides (`bases`)."""
    mode = slot_mode(c, key)
    if mode:
        return mode == "off"
    if key not in base_keys(BASES_MOST):
        return False
    pool = c.execute(
        "SELECT tico_machines_mode,tico_machines_count,tico_machines_min FROM compute_pools WHERE id='default'"
    ).fetchone()
    if not pool:
        return False
    floor = pool["tico_machines_min"] if pool["tico_machines_mode"] == "auto" else 0
    return pool["tico_machines_mode"] == "off" or not max(pool["tico_machines_count"], floor)


PARKED_SQL = (
    "SELECT id FROM attempts INDEXED BY attempts_runner_state WHERE runner_id=? AND state='leased' "
    "AND started_at IS NULL AND NOT coalesce(writes,0)>0 "
    "AND NOT EXISTS (SELECT 1 FROM attempt_events e WHERE e.attempt_id=attempts.id AND e.kind='tool') "
    "AND EXISTS (SELECT 1 FROM start_places p WHERE p.attempt_id=attempts.id AND p.managed=1 "
    "AND (p.start_until IS NULL OR p.start_until<=?)) ORDER BY id"
)


def parked(c, runner_id):
    """The turns computer `runner_id` was given and never started, nor has a place to start now: nothing of them has run,
    so they can go back. One claimed by a runner that asks for no start place (no managed row) starts as it is claimed,
    before the server hears of it, so it counts as running."""
    return [r["id"] for r in c.execute(PARKED_SQL, (runner_id, stamp(now())))]


def start_held(c, runner_id):
    """Whether computer `runner_id` reports that memory or load holds its new starts (`start_places.computer_hold`). One
    that sends no fresh reading is not: silence is `last_seen`'s."""
    from .start_places import NOT_REPORTING, computer_hold

    hold = computer_hold(c, runner_id, now())
    return bool(hold) and hold[0] != NOT_REPORTING


def held_up(c, runner_id, found, at):
    """Whether computer `runner_id` is up and still starts none of the work waiting for it: its runner reports, memory or
    load holds its starts (`start_held`, or a turn it was given waits for that with none running), and nothing runs
    there. A turn, a compute job or a sign-in running there would be lost by a restart, and may be what holds it."""
    from . import compute_jobs, runner_online

    waiting = parked(c, runner_id)
    if not waiting and not any(w.startswith("job:") for w in found["wants"]):
        return False
    if at - found["last_seen"] >= runner_online.ONLINE_SECONDS:
        return False
    out = c.execute(
        "SELECT count(*) FROM attempts WHERE runner_id=? AND state IN ('leased','running')", (runner_id,)
    ).fetchone()[0]
    if out > len(waiting) or compute_jobs.busy(c, runner_id) or signin_live(c, runner_id, at):
        return False
    return start_held(c, runner_id) or bool(
        c.execute(
            "SELECT 1 FROM attempts a JOIN start_places p ON p.attempt_id=a.id WHERE a.runner_id=? "
            "AND a.state='leased' AND p.wait_reason LIKE 'computer busy%' LIMIT 1",
            (runner_id,),
        ).fetchone()
    )


def _hold_noted(c, key, runner_id, at):
    """The hold written down for machine `key` (`note_hold`) if it is this computer's and has not lapsed, else None."""
    value = _stored_json(c, HELD_KEY + key)
    try:
        return value if value["runner"] == runner_id and at - value["seen"] < HELD_LAPSE else None
    except (TypeError, KeyError):
        return None


def hold_due(c, key, runner_id, found, at):
    """Whether `note_hold` has something to write: a hold new, over, or not written down for HELD_SEEN."""
    if not found.get("held"):
        return _stored_json(c, HELD_KEY + key) is not None
    noted = _hold_noted(c, key, runner_id, at)
    return noted is None or at - noted["seen"] >= HELD_SEEN


def note_hold(c, key, runner_id, found, at):
    """Write down that machine `key`'s computer holds its waiting work (`held_up`), kept since it was first seen, or
    forget it: a hold that let go once starts over. Kept in the database, so a server restart does not lose it. The
    machine is idle from the end of a hold, not from before it: the work that waited is about to start."""
    if not found.get("held"):
        c.execute("DELETE FROM registry_metadata WHERE key=?", (HELD_KEY + key,))
        save(c, key, active_at=at)
        return
    noted = _hold_noted(c, key, runner_id, at)
    _put(c, HELD_KEY + key, {"since": noted["since"] if noted else at, "seen": at, "runner": runner_id})


def runner_behind(c, runner_id):
    """Whether computer `runner_id` reports a release older than this server's and will follow the server's: not one its
    owner pinned, nor one whose update to this same release failed or was blocked (a failed one waits hours before it
    tries again, a blocked one until its checkout changes: a wake now would be spent on nothing). A block names the
    release it stopped at, so a newer release wakes the machine once more: what blocked it may be gone by then. A blank
    or unparsed release, and a development server, are never behind: nothing is woken for what cannot be compared."""
    found = c.execute(
        "SELECT release,update_state,update_target FROM runner_versions WHERE runner_id=?", (runner_id,)
    ).fetchone()
    have, want = releases.parse(found["release"]) if found else None, releases.parse(releases.version())
    if not (have and want and have < want) or found["update_state"] == "pinned":
        return False
    target = releases.parse(found["update_target"])
    if found["update_state"] == "blocked":
        return bool(target and target < want)
    return not (found["update_state"] in ("failed", "rolled_back") and target == want)


def update_failed(c, runner_id):
    """Computer `runner_id`'s runner_versions row when it is behind this server's release and its update to that same
    release failed or was rolled back, else None."""
    found = c.execute(
        "SELECT release,update_state,update_target,update_error,update_since FROM runner_versions WHERE runner_id=?",
        (runner_id,),
    ).fetchone()
    have, want = releases.parse(found["release"]) if found else None, releases.parse(releases.version())
    if not (have and want and have < want) or found["update_state"] not in ("failed", "rolled_back"):
        return None
    return found if releases.parse(found["update_target"]) == want else None


def spread(runner_id, release):
    """A machine's update wake's offset, 0..UPDATE_SPREAD_S seconds: the same for a computer and a release, whatever
    restarts, and different across computers. Keyed by the runner (unique across companies), not the machine's key:
    every company's shared machine is SHARED, and those would all wake together."""
    return int.from_bytes(hashlib.sha256(f"{runner_id}:{release}".encode()).digest()[:8], "big") % UPDATE_SPREAD_S


def update_due(c, runner_id, release):
    """When computer `runner_id`'s machine may be woken to update to `release` (epoch seconds): its `spread` after this
    server first ran that release (releases.history, written at startup, so a restart does not move it). A release
    landing on a shared host updates many companies at once, and their stopped machines would all start together
    against the one boat account's per-minute start limits. A release with no history (none recorded yet) waits for
    nothing: there is no moment to spread from."""
    since = next((epoch(r.get("since")) for r in reversed(releases.history(c)) if r.get("version") == release), None)
    return since + spread(runner_id, release) if since else 0


def _signin_asked(c, at):
    """{since, seen} of the sign-in want still being asked for, or None."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (SIGNIN_KEY,)).fetchone()
    try:
        value = json.loads(found["value"]) if found else None
        return value if value and at - value["seen"] < SIGNIN_ASK else None
    except (ValueError, TypeError, KeyError):
        return None


def signin_wake(c, settings):
    """A person is signing a plan in (Settings > Providers, backend/model_subscriptions.py `connect`) and no computer is
    online to run the sign-in: the shared machine is wanted for it (`facts`), made first if the company has none yet,
    for as long as the page keeps asking. Returns whether it is on its way: never out of credit, off a cloud company,
    after machines that never enrolled, once it is up (it is online and still cannot run the sign-in), SIGNIN_START
    after the first ask, or when its Pool does not rent it (`unrented`)."""
    if not hosted_offered(c, settings) or cloud_access.frozen(c) or unrented(c, SHARED):
        return False
    ensure_shared(c)
    current = row(c, SHARED)
    if not current or current["enroll_fails"] >= ENROLL_TRIES or current["problem"] in ("no_enroll", "replacing"):
        return False
    if (
        current["runner_id"]
        and c.execute(
            "SELECT 1 FROM runners_with_state WHERE id=? AND revoked_at IS NULL AND last_seen_at>?",
            (current["runner_id"], runner_online.cutoff()),
        ).fetchone()
    ):
        return False
    at = now()
    asked = _signin_asked(c, at)
    if asked and at - asked["since"] >= SIGNIN_START:
        return False
    _ask_signin(c, at)
    return True


def _ask_signin(c, at):
    """The sign-in want, asked for again now: kept since it was first asked for, else from now."""
    asked = _signin_asked(c, at)
    put_meta(c, SIGNIN_KEY, json.dumps({"since": asked["since"] if asked else at, "seen": at}))


def keep_signin_asked(c, settings):
    """A Connect waits while the shared machine, already up, installs the sign-in's CLI: it stays wanted for as long as
    the page keeps asking, as for a sign-in (`signin_wake`), however long the install takes."""
    if hosted_offered(c, settings) and not cloud_access.frozen(c):
        _ask_signin(c, now())


def signin_live(c, runner_id, at):
    """Whether a plan's sign-in is running on computer `runner_id`: a person is at the provider's page, so its machine
    stays on until that ends (done, failed, canceled, or its lifetime)."""
    return bool(
        c.execute(
            "SELECT 1 FROM model_logins WHERE runner_id=? AND kind='connect' "
            "AND state IN ('requested','starting','waiting','finishing') AND expires_at>=? LIMIT 1",
            (runner_id, stamp(at)),
        ).fetchone()
    )


def covers(woke_for, key):
    """Whether a machine woken for `woke_for` was woken for `key`: an update wake names the work want it stood in for
    ("update:0.5.21 job:..."), so neither is woken for again while nothing runs."""
    return bool(key) and key in (woke_for or "").split(" ")


def wake_for(current, found):
    """(key, stuck) for a stopped machine: what to wake it for, or None, and whether its bots' work waits on a wake
    already spent. Always on first, then its work, then an update. Work woken for once with nothing run is not woken
    for again; an update can still stand in for it (its runner may be too old to take the work), once per release."""
    if current["always_on"]:
        return "always_on", False
    fresh = (found["activity"] or 0) > (current["woke_at"] or 0)
    # Other work on the machine since says nothing about a compute job, which wakes it once.
    again = lambda k: fresh and not k.startswith(COMPUTE_WANT)
    spent = lambda k: covers(current["wake_key"], k) and current["state"] not in DEAD and not again(k)
    update = found.get("update")
    wants = found.get("wants") or ([found["want"]] if found["want"] else [])
    # The key names the want it wakes for first, then every other bot's queued work waiting at this moment: all of it
    # is woken for now, so none of it is woken for again if nothing runs, and work that turns up later still is.
    also = [w for w in wants if w.startswith(("job:", COMPUTE_WANT)) or w == wants[0]]
    rest = lambda first: " ".join([first] + [w for w in also if w != first])
    for want in wants:
        if not spent(want):
            return rest(want), False
    if update and not spent(update):
        return rest(update), False
    # A drained bot's turn is not expected to run where it was woken for: it is waiting, not stuck. Nor is a compute job.
    return None, any(not w.startswith((DRAINED_WANT, COMPUTE_WANT)) for w in wants)


def runner_updating(c, runner_id, at):
    """Whether computer `runner_id` reports an update under way that is still fresh. One that has gone quiet for
    UPDATE_STALE is a dead runner's last word, and holds nothing up."""
    found = c.execute(
        "SELECT reported_at FROM runner_versions WHERE runner_id=? AND update_state='updating'", (runner_id,)
    ).fetchone()
    return bool(found) and at - (epoch(found["reported_at"]) or 0) < UPDATE_STALE


def bot_want(c, settings, bot, runner_id, at, always_on=False):
    """(active, want, rank, since) for one bot of a machine whose computer is `runner_id` (None before its first
    enroll). `rank` orders wants across the shared machine's bots: newer work first, then a move, then a watcher.
    `since` is when the want arose (the job's queueing, the watcher's due time; 0 for a move or none), epoch seconds.
    `always_on`: the machine is Always on, which a drained bot (not a paused one) keeps it."""
    from .execution import bot_claimable
    from .lifecycle import claim_message_sql, is_onboarding

    found = H.bot(c, bot)
    if not found:
        return False, None, None, 0
    if found["state"] != "active":
        # A planned bot waiting for its repository needs its cloud machine up so readiness can finish going live.
        pending_row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (go_live.PREFIX + bot,)).fetchone()
        pending = H._json(pending_row["value"], {}) if pending_row else None
        if (
            isinstance(pending, dict)
            and not pending.get("failed")
            and not go_live.expired(pending, datetime.fromtimestamp(at, tz=timezone.utc))
            and (not pending.get("runner_id") or not runner_id or pending.get("runner_id") == runner_id)
        ):
            requested = str(pending.get("requested_at") or "")
            return True, f"go_live:{bot}:{requested}", (1, requested), epoch(requested) or 0
        return False, None, None, 0
    placed_on = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    if placed_on and placed_on["runner_id"] != runner_id:
        return True, "move:" + bot, (1, ""), 0  # chosen while on another computer: its machine is made now
    # Keyed by the newest queued job, so new work wakes a machine the guard holds for older work.
    newest = c.execute(
        "SELECT j.id,j.created_at FROM jobs j JOIN messages m ON m.id=j.message_id "
        "WHERE j.bot_id=? AND j.state='queued' AND j.held=0 "
        f"AND {claim_message_sql()} ORDER BY j.created_at DESC,j.id DESC LIMIT 1",
        (bot,),
    ).fetchone()
    if c.execute("SELECT 1 FROM bot_control WHERE bot=? AND draining=1", (bot,)).fetchone():
        # Drained, it takes no work now, but a move (above) and a waiting turn still start its machine: the machine
        # reports the bot's repository then, and is up for the resume. Else only Always on keeps the machine on.
        # Its key is its own (DRAINED_WANT): the wake spent on it is never the one the resume needs for `job:<id>`.
        if newest:
            return True, DRAINED_WANT + newest["id"], (2, newest["created_at"]), epoch(newest["created_at"]) or 0
        return always_on, None, None, 0
    if newest and runner_id:
        # Performance holds belong to start admission, not this wake: only a running machine can refresh its samples.
        why, _, _, job = bot_claimable(c, settings, runner_id, bot, with_job=True)
        if (why is None and job) or why in STALE:
            # Key the wake to the newest job so fresh work gets another try past a spent key, but age the wait using
            # the actual job this claim would hand out (an older claimable job can precede a newer held one).
            since = job["created_at"] if isinstance(job, dict) else newest["created_at"]
            return True, "job:" + newest["id"], (2, newest["created_at"]), epoch(since) or 0
    elif newest:
        return True, "job:" + newest["id"], (2, newest["created_at"]), epoch(newest["created_at"]) or 0
    if runner_id and not is_onboarding(c, bot):
        for watcher in c.execute(
            "SELECT name,finished_at,every FROM watcher_runs WHERE bot=? ORDER BY finished_at", (bot,)
        ):
            done = epoch(watcher["finished_at"])
            if done is not None and watcher["every"] and done + watcher["every"] <= at:
                return (
                    True,
                    f"watcher:{bot}:{watcher['name']}:{watcher['finished_at']}",
                    (0, ""),
                    done + watcher["every"],
                )
    return True, None, None, 0


def decide(current, found, at, idle_s):
    """(action, problem) for one machine: action is None, "create", "start", "heartbeat", "stop" or "delete" (a
    machine that never enrolled, made again at the next want); problem is what its bots' queued work waits on when
    nothing is done ("stuck", "no_enroll"), or None to leave the row's as it is. Pure: the clock is `at`. `found` is
    `facts`: on the shared machine every member's at once, so any want wakes it and only all idle stop it."""
    if current["problem"] == "replacing" and (current.get("stop_until") or 0) > at:
        return None, None  # a person's replacement is already at HQ
    deleting = current.get("deleting")
    on = current["state"] in ON and current["machine_id"] and not deleting
    # A machine being made that has not enrolled yet (enroll_by is its deadline; 0 once it enrolled).
    booting = bool(current["enroll_by"] and current["machine_id"] and current["state"] not in DEAD)
    if current["next_try_at"] and at < current["next_try_at"] and not found["retry_now"]:
        return None, None  # refused stops back off even after the last bot leaves
    if not found["active"]:
        # Paused, drained, archived or moved (every member, on the shared one): stopped, but never under a turn still
        # out (a drain lets it finish), nor mid-update (a cut-short update is a broken runner at the next start). Only
        # out of credit and a person's delete stop it under one: HQ stops a frozen company's machines itself (and the
        # fence, `reserve`, still sends no stop while an attempt is leased or running there).
        if found["frozen"]:
            return ("stop" if on else None), "out_of_credit"
        if on and (found["turns"] or found["updating"]):
            return ("heartbeat" if at - (current["heartbeat_at"] or 0) >= HEARTBEAT else None), None
        return ("stop" if on else None), None
    if found["frozen"]:
        return ("stop" if on else None), "out_of_credit"
    if deleting:
        # The fence belongs to the old id. A create may return a fresh one while HQ still settles the old deletion.
        key, _ = wake_for({**current, "state": "deleted"}, found)
        if key and current["enroll_fails"] >= ENROLL_TRIES:
            return None, "no_enroll"
        return ("create" if key else None), None
    if booting and at >= current["enroll_by"]:
        return "delete", None  # its code expired unused: it can never enroll
    if on:
        if restart_ready(current, found, at):
            return "stop", None
        # Work queued for it that its runner has not taken yet is activity: stopping now would only start it again.
        # So is an update under way: stopping it would cut the update short, and the wake for it would be spent. A
        # restart not back yet is not idle either: it has until its deadline (`restart_failed`) to check in. Nor is a
        # machine whose computer holds the work waiting for it: a pause and a wake would restart it past the guard.
        last = max(found["activity"] or 0, current["active_at"] or 0, found["want_at"] or 0)
        restarting = current["problem"] == OFFLINE_RESTARTING
        settled = not found["turns"] and not found["updating"] and not booting and not restarting
        if settled and resizing(current):
            return "stop", None  # drained (`held`): the next start is at the size chosen
        if settled and not current["always_on"] and not found.get("held") and at - last >= idle_s:
            return "stop", None
        if at - (current["heartbeat_at"] or 0) >= HEARTBEAT:
            return "heartbeat", None
        return None, (WEDGED if restart_spent(current, found, at) and current["problem"] in WEDGED_OVER else None)
    key, stuck = wake_for(current, found)
    if not key:
        # Woken for this once already, and nothing ran. A spent update flags nothing: no bot's work waits on it.
        return None, ("stuck" if stuck else None)
    # (A dead machine never ran it: the next is made, and enroll_fails caps how many.)
    if not current["machine_id"] or current["state"] in DEAD:
        if current["enroll_fails"] >= ENROLL_TRIES:
            return None, "no_enroll"  # its last machines never enrolled: a person looks first
        return "create", None
    if start_pending(current, at):
        return None, None
    return "start", None


def restart_begun(current):
    """Whether HQ was asked to start machine row `current` since the stop of its restart (`problem_at`)."""
    stopped = epoch(current["problem_at"]) or 0
    asked = max(current["woke_at"] or 0, current["start_asked_at"] or 0)
    return asked >= stopped - 0.001  # a timestamp keeps microseconds, the clock more


def restart_reason(current, found, at):
    """Why running machine `current` cannot take the claimable work that has waited OFFLINE_RESTART_DELAY for it, or None:
    OFFLINE_REASON for an own machine gone silent, WEDGED_REASON for an own machine or shared Base whose runner reports
    but holds every start (`held_up`)."""
    if (
        current["state"] != "running"
        or not current["runner_id"]
        or current["problem"] == OFFLINE_RESTARTING
        or resizing(current)
        or (current.get("stop_until") or 0) > at
        or found["updating"]
        or found["frozen"]
        or found.get("last_seen") is None
    ):
        return None
    own = current["bot"] != SHARED and current.get("placement", "own") == "own"
    if found.get("held") and (own or shared_key(current["bot"])):
        since = found.get("held_since")
        return WEDGED_REASON if since is not None and at - since >= OFFLINE_RESTART_DELAY else None
    if not own or found["turns"] or not (found["want"] or "").startswith("job:"):
        return None
    waited_since = max(found["last_seen"], found["want_at"] or 0)
    return OFFLINE_REASON if at - waited_since >= OFFLINE_RESTART_DELAY else None


def restart_ready(current, found, at):
    """Whether machine `current` is restarted now: it cannot take its work (`restart_reason`), and its last restart, if
    any, is OFFLINE_RESTART_GAP old and a turn has started there since: one that brought nothing back is no reason for
    another."""
    restarted = found.get("restarted_at")
    if restarted and (not found.get("ran_since") or at - restarted < OFFLINE_RESTART_GAP):
        return False
    return restart_reason(current, found, at) is not None


def restart_spent(current, found, at):
    """Whether machine `current` was restarted, came back, and has started no turn since, yet needs a restart again: a
    person looks, and its work goes elsewhere. It stays so while its computer still holds its starts, though the work
    has gone and nothing waits there. One that never came back is `restart_failed`'s."""
    restarted = found.get("restarted_at")
    return bool(
        restarted
        and not found.get("ran_since")
        and (found.get("last_seen") or 0) > restarted
        and (restart_reason(current, found, at) or current["problem"] == WEDGED and found.get("holding"))
    )


def reserve(c, settings, key, action, machine_id, execution=None):
    """Hold machine `key` for a stop or delete (`action`) before HQ is asked, in the write transaction a claim also
    takes, so the two serialize: the row as it is now, or None to send nothing. `decide` must still say `action` on
    the facts read here, at the clock read here (a look's own clock may be minutes old by now: HQ's list and other
    machines' calls come first), and no attempt may be leased or running on its computer, whichever bot's: a claim
    that came first has its turn out, and one that comes after finds the reservation (`held`) and takes nothing. The
    reservation lapses STOP_HOLD after this clock.

    A restart of a machine whose computer holds its starts (WEDGED_REASON) first hands back the turns it was given and
    never started (`execution` does), here, so no claim comes between; and a restart says so from here on, whether or not
    HQ answers the stop."""
    at = now()
    current = row(c, key)
    if not current or current["machine_id"] != machine_id:
        return None
    found = facts(c, settings, current, at)
    if decide(current, found, at, pause_after(current))[0] != action:
        return None
    from . import compute_jobs

    ready = action == "stop" and restart_ready(current, found, at)
    restart = restart_reason(current, found, at) if ready else None
    if restart == WEDGED_REASON and execution is not None:
        give_back(c, execution, current["runner_id"])
    if current["runner_id"] and (
        c.execute(
            "SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running') LIMIT 1",
            (current["runner_id"],),
        ).fetchone()
        or compute_jobs.busy(c, current["runner_id"])
    ):
        return None
    # The work it was woken for never ran there: the wake key goes, so that work starts it again.
    marked = {"problem": OFFLINE_RESTARTING, "problem_at": stamp(at), "wake_key": None} if restart else {}
    save(c, key, stop_until=at + STOP_HOLD, start_asked_at=None, **marked)
    if action == "delete":
        current = count_enrollment_failure(c, key, machine_id)
        intend_delete(c, current, "never_enrolled")
    return {**current, **marked, "stop_until": at + STOP_HOLD, "restart": restart}


def give_back(c, execution, runner_id):
    """Hand back every turn computer `runner_id` was given and never started (`parked`): their work is queued again for
    whichever computer takes it, and a runner that asks to start one is refused."""
    return [
        aid
        for aid in parked(c, runner_id)
        if execution.return_payer_claim(c, runner_id, aid, cancel_stopped=True, why=GIVEN_BACK)
    ]


GIVEN_BACK = "Its computer could not start it. It is queued again."


RESIZE_HELD = "This cloud machine restarts at a new size once its turns finish. Its bots' work waits for it."


def held(c, runner_id):
    return claim_status(c, runner_id)[0]


def burst_managed(c, runner_id):
    current = c.execute(
        f"SELECT m.bot,coalesce(l.managed,0) AS burst_managed {MACHINE_FROM} WHERE m.runner_id=? LIMIT 1",
        (runner_id,),
    ).fetchone()
    return bool(current and burst_key(current["bot"]) and current["burst_managed"])


def burst_work(c, runner_id, *, include_settled=False):
    return (
        runner_id
        and c.execute(
            "SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running') "
            "UNION ALL SELECT 1 FROM burst_guests WHERE runner_id=? AND (? OR return_pending<>'settled') LIMIT 1",
            (runner_id, runner_id, include_settled),
        ).fetchone()
    )


def burst_idle_since(c, machine, at):
    finished = c.execute(
        "SELECT max(finished_at) FROM attempts WHERE runner_id=?",
        (machine["runner_id"],),
    ).fetchone()[0]
    return max(machine["active_at"] or at, epoch(finished) or 0)


def confirmed_until(machine):
    return (machine["heartbeat_at"] or 0) + (machine["ttl_s"] or 0)


def lease_low(machine, at):
    return confirmed_until(machine) < at + start_places.START_SECONDS + BURST_DRAIN_SECONDS


def burst_lease_supported(c, runner_id):
    return (
        runner_id
        and c.execute(
            "SELECT 1 FROM runner_states r,json_each(r.capabilities) k WHERE r.runner_id=? AND k.value=?",
            (runner_id, compute_pool.LEASE),
        ).fetchone()
    )


def burst_lease(c, runner_id):
    current = c.execute(MACHINE_SQL + " WHERE m.runner_id=? AND l.managed=1 LIMIT 1", (runner_id,)).fetchone()
    if not current or not burst_key(current["bot"]):
        return None
    return {
        "confirmed_at_ms": int((current["heartbeat_at"] or 0) * 1000) if current["ttl_s"] is not None else 0,
        "run_seconds": max(0, int(confirmed_until(current) - now() - BURST_DRAIN_SECONDS)),
        "draining": current["drain_started_at"] is not None or current["state"] != "running",
    }


def burst_start_fence(c, attempt):
    """Why a turn on a managed pool computer may not start now, or None: every turn there, a guest's sticky turns as
    much as a borrowed one, needs a confirmed lease long enough to start and drain."""
    lease = burst_lease(c, attempt["runner_id"])
    if lease is None:
        return None
    if lease["draining"] or not lease["run_seconds"]:
        return "burst_draining"
    if c.execute(
        "SELECT 1 FROM cloud_machines WHERE runner_id=? AND next_try_at IS NOT NULL", (attempt["runner_id"],)
    ).fetchone():
        return "start_wait"
    return None


def drain_burst(c, machine, at):
    from . import events

    save(c, machine["bot"], drain_started_at=at, next_try_at=None)
    if machine["runner_id"]:
        # Its guests go back to Base once their turns end; it is deleted only after (`burst_work`).
        compute_pool.recall(c, machine["runner_id"])
    events.tell_runners(c, "assignments", "SELECT ? AS rid", (machine["runner_id"],))


def drain_managed_burst(c):
    at = now()
    for machine in c.execute(MACHINE_SQL + " WHERE l.managed=1").fetchall():
        if machine["state"] in (*ON, "stopping") or any(
            machine[field] is not None for field in ("create_asked_at", "start_asked_at")
        ):
            if machine["drain_started_at"] is None:
                drain_burst(c, machine, at)


def burst_backoff(c, at):
    # Keep the later deadline as Python wrote it. A max() computed in SQL is a REAL stored back into this TEXT column,
    # and SQLite 3.45 (Ubuntu 24.04) writes that with 15 digits: 1795546269.9122357 became 1795546269.91224, a few
    # microseconds late, so the scaler looking exactly at the deadline saw it still closed.
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
        "WHERE CAST(excluded.value AS REAL)>CAST(registry_metadata.value AS REAL)",
        (BURST_NEXT, str(at)),
    )


def burst_failures(c):
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (BURST_FAILURES,)).fetchone()
    return int(found[0]) if found else 0


# A manual deletion waiting on this runner's machine: one named by the runner, or by the machine its row names. Two
# index lookups (cloud_machine_deletions_runner, then cloud_machines_runner and the deletions' key): the LEFT JOIN with
# an OR scanned every deletion and built a temporary index on cloud_machines(machine_id) on every claim.
CLAIM_DELETION_SQL = (
    "SELECT 1 FROM cloud_machine_deletions WHERE runner_id=? UNION ALL "
    "SELECT 1 FROM cloud_machines m JOIN cloud_machine_deletions d ON d.machine_id=m.machine_id "
    "WHERE m.runner_id=? LIMIT 1"
)


def computer_disks(c, machines):
    """{runner_id: disk reading} for the cloud and pool computers of `machines` ({runner_id: its cloud machine row, or
    None}) that have a reading with a free size: the one that places and holds work there. A newer sample since boot
    wins over readiness. The same few reads however many computers."""
    from . import performance
    from .store import readiness_document

    others = [rid for rid, machine in machines.items() if not machine]
    pooled = (
        {
            r[0]
            for r in c.execute(
                "SELECT runner_id FROM compute_pool_members WHERE runner_id IN (SELECT value FROM json_each(?))",
                (json.dumps(others),),
            )
        }
        if others
        else set()
    )
    ids = [rid for rid, machine in machines.items() if machine or rid in pooled]
    if not ids:
        return {}
    disks = performance.latest_disks(c, ids, now())
    for rid in ids:
        if machines[rid]:
            disks[rid] = fresh_disk(dict(machines[rid]), disks.get(rid))
    if stale := [rid for rid in ids if disks.get(rid) is None]:
        for row in c.execute(
            "SELECT runner_id,readiness FROM runner_states WHERE runner_id IN (SELECT value FROM json_each(?))",
            (json.dumps(stale),),
        ):
            disks[row["runner_id"]] = readiness_document(row["readiness"]).get("disk")
    return {rid: d for rid, d in disks.items() if isinstance(d, dict) and isinstance(d.get("free_bytes"), int)}


def computer_disk(c, runner_id, machine):
    """`computer_disks` for one computer (`machine`: its cloud machine row, or None), or None."""
    return computer_disks(c, {runner_id: machine}).get(runner_id)


def disk_holds_work(c, runner_id, machine):
    """Whether placement and binding pass over this cloud or pool computer: under the grow line (`low_disk`)."""
    return low_disk(computer_disk(c, runner_id, machine))


CLAIM_MACHINE_COLUMNS = (
    "m.state,m.stop_until,m.machine_id,m.size,m.machine_size,m.bot,m.heartbeat_at,m.ttl_s,m.next_try_at,m.woke_at,"
    "coalesce(l.managed,0) AS burst_managed,m.drain_started_at"
)


def claim_status(c, runner_id):
    """Why the claim gives computer `runner_id` no new turn, or "": it is a cloud machine reserved for a stop
    (`reserve`, until its reservation lapses), awaiting reconciliation of an unanswered manual deletion, one HQ
    says is stopping or stopped, or one draining to restart at another size (`resizing`): its turns out finish, and the
    work queued meanwhile runs after the restart. Cloud and pool computers under the disk floor (`out_of_disk`:
    HOLD_FREE_PCT or HOLD_FREE_GB, not the grow line, so work that frees space still runs) also hold new claims, even
    for bots already assigned there."""
    intent = c.execute(CLAIM_DELETION_SQL, (runner_id, runner_id)).fetchone()
    found = c.execute(
        f"SELECT {CLAIM_MACHINE_COLUMNS} {MACHINE_FROM} WHERE m.runner_id=? LIMIT 1", (runner_id,)
    ).fetchone()
    why = _claim_hold(
        c,
        found,
        intent,
        leases=lambda: burst_lease_supported(c, runner_id),
        disk=lambda: computer_disk(c, runner_id, found),
    )
    return why, found["bot"] if found else ""


def disk_held(c, runner_ids):
    """{runner_id: disk reading} for the computers among `runner_ids` whose `claim_status` is DISK_HELD, in the same few
    reads however many there are and however many are full."""
    ids = json.dumps(sorted(runner_ids))
    machines = dict.fromkeys(runner_ids)
    for row in c.execute(
        f"SELECT m.runner_id,{CLAIM_MACHINE_COLUMNS} {MACHINE_FROM} "
        "WHERE m.runner_id IN (SELECT value FROM json_each(?)) ORDER BY m.rowid DESC",
        (ids,),
    ):
        machines[row["runner_id"]] = row  # the first row of a computer last, as claim_status takes it
    disks = {rid: disk for rid, disk in computer_disks(c, machines).items() if out_of_disk(disk)}
    if not disks:
        return {}
    ids = json.dumps(sorted(disks))
    deleting = {
        r[0]
        for r in c.execute(
            "SELECT runner_id FROM cloud_machine_deletions WHERE runner_id IN (SELECT value FROM json_each(?1)) "
            "UNION ALL SELECT m.runner_id FROM cloud_machines m JOIN cloud_machine_deletions d "
            "ON d.machine_id=m.machine_id WHERE m.runner_id IN (SELECT value FROM json_each(?1))",
            (ids,),
        )
    }
    leasing = {
        r[0]
        for r in c.execute(
            "SELECT r.runner_id FROM runner_states r,json_each(r.capabilities) k "
            "WHERE r.runner_id IN (SELECT value FROM json_each(?)) AND k.value=?",
            (ids, compute_pool.LEASE),
        )
    }

    def why(rid):
        return _claim_hold(c, machines[rid], rid in deleting, leases=lambda: rid in leasing, disk=lambda: disks[rid])

    return {rid: disk for rid, disk in disks.items() if why(rid) == DISK_HELD}


def _claim_hold(c, found, intent, *, leases, disk):
    """The one rule of `claim_status` and `disk_held`, from what each has read: the computer's machine row or None,
    whether a deletion waits on it, and, asked only when it comes to that, whether its runner supports Burst leases and
    its disk reading."""
    burst = bool(found) and burst_key(found["bot"])
    if burst and found["burst_managed"] and (found["drain_started_at"] is not None or not leases()):
        return "This Burst machine is draining or has yet to confirm lease support."
    if (
        burst
        and compute_pool.enabled(c)
        and (found["state"] != "running" or found["next_try_at"] is not None or lease_low(found, now()))
    ):
        return "This Burst machine has no confirmed renewal for new turns."
    if intent or (found and (found["state"] in GOING or (found["stop_until"] or 0) > now())):
        return "This cloud machine is stopping. Its bots' work waits for it to start again."
    if found and resizing(found):
        return RESIZE_HELD
    return DISK_HELD if out_of_disk(disk()) else ""


def stopped_unknown(refused):
    """Whether HQ's answer to a stop leaves open that the machine is going down: no answer or one this
    server could not read (status 0: a timeout, an oversized or malformed answer), HQ's own failure (5xx), out of
    credit (402: HQ stops it itself) or already stopping (409 sandbox_stopping). Any other 4xx is HQ saying it did
    not, and a 404 that it has no such machine."""
    return (
        refused.status == 0
        or refused.status >= 500
        or refused.status == 402
        or (refused.status == 409 and refused.code == "sandbox_stopping")
    )


# ------------------------------------------------------------------- what people see (cloud_machines_views.py)
# Kept here: it names OFFLINE_RESTARTING at load, and the views read it as `CM.PROBLEMS`.
PROBLEMS = {
    "out_of_credit": "Out of credit",
    "replacing": "Replacing machine",
    "delete_unknown": "Checking machine deletion",
    "stuck": "Started, but its work did not run there",
    "no_enroll": "Made, but it never connected to this server",
    "disk_full": "Disk nearly full",
    OFFLINE_RESTARTING: "Restarting",
    WEDGED: "Restarted, but still can't start work",
    STALE_IMAGE: "New cloud machines start an old runner; HQ has been told",
}


# ----------------------------------------------------------------------------- routes
from pydantic import BaseModel, ConfigDict, Field  # with the routes that use them
from fastapi import Request


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str | None = Field(None, max_length=20)
    placement: str | None = Field(None, max_length=20)
    size: str | None = Field(None, max_length=20)
    always_on: bool | None = None
    pause_minutes: int | None = None
    grow_storage: bool | None = None
    provider: str | None = Field(None, max_length=20)
    runtime: str | None = Field(None, max_length=20)


class SharedChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    size: str | None = Field(None, max_length=20)
    always_on: bool | None = None
    pause_minutes: int | None = None
    grow_storage: bool | None = None
    bases: int | None = Field(None, ge=0, le=BASES_MOST)
    bases_mode: Literal["auto", "fixed"] | None = None
    bases_min: int | None = Field(None, ge=0, le=BASES_MOST)


ProviderId = Literal["boat", "agent37", "aws"]


class ProviderChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = Field(None, strict=True)
    runtime: Literal["vm", "gvisor"] | None = None
    size: str | None = Field(None, min_length=1, max_length=20)


class RoutingChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    docker_or_heavy_provider: Literal["boat", "aws"] | None = None


class ClusterChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_provider: ProviderId | None = None
    providers: dict[ProviderId, ProviderChange] | None = None
    routing: RoutingChange | None = None


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CloudSupportChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool = Field(strict=True)


class CloudSupportMachine(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    key: str = Field(min_length=1, max_length=100)
    helper: Literal["on", "off", "offline", "none"]
    seen: str | None = Field(max_length=40)


class CloudSupportState(BaseModel):
    on: bool = Field(strict=True)
    machines: list[CloudSupportMachine] = Field(max_length=1000)


class CloudSupportView(BaseModel):
    available: bool
    on: bool | None
    machines: list[CloudSupportMachine] = Field(max_length=1000)


CLOUD_SUPPORT_DESCRIPTION = (
    "HQ is the source of the switch and helper states; no local copy is kept. "
    "GET returns available false, on null and an empty machines list off Tico Cloud "
    "or when HQ answers 404 not_cloud. Demo and rehearsal never contact HQ. "
    "PUT accepts a boolean on, needs the owner and refuses support sessions. "
    "Core assigns an increasing revision and keeps it for retries of the same "
    "Idempotency-Key. A 409 stale_revision is final and carries HQ's current boolean "
    "on in the error. After an uncertain PUT, read HQ again before showing a saved state."
)
CLOUD_SUPPORT_ERRORS = {
    "403": error("People only; changing the switch needs the owner"),
    "502": error("Didn't reach Tico HQ, or HQ's answer could not be used"),
}


def wire(app, settings: "Settings", store: "Store", execution: "Execution") -> None:
    """The cloud machines' manager on `app` (`app.state.cloud_machines`, started by the lifespan), where the old install
    call stood: it reads the app's vault when it needs one, and tells onboarding when a cloud machine is offered."""
    service = Manager(store, settings, execution)
    service.vault_of = lambda: getattr(app.state, "vault", None)
    onboarding = getattr(app.state, "onboarding", None)
    service.on_offered = onboarding.on_cloud_offered if onboarding is not None else None
    app.state.cloud_machines = service
    app.state.cloud_machines_services = Services(service=service, execution=execution)


@dataclass(frozen=True)
class Services:
    """The manager and the execution the routes were set up with, kept as the old install's closure kept them."""

    service: Manager
    execution: "Execution"


def _services(request: Request) -> Services:
    services: Services = request.app.state.cloud_machines_services
    return services


def _service(request: Request) -> Manager:
    return _services(request).service


def _support_state(
    store: "Store", settings: "Settings", service: Manager, on=None, revision=None, idempotency_key=None
):
    # Read the current gateway key, and release the database before waiting for HQ. No local switch is kept.
    with store.read() as c:
        cloud = cloud_company(c, settings)
        hq = service.hq(c) if cloud else None
    if cloud:
        if hq is None:
            raise Problem("hq_unreachable", "Didn't reach Tico HQ. Try again.", 502)
        try:
            return {"available": True, **hq.support(on, revision=revision, idempotency_key=idempotency_key)}
        except Refused as exc:
            if exc.status == 409 and exc.code == "stale_revision":
                raise Problem(
                    "stale_revision", "A newer change already reached Tico HQ.", 409, extra={"on": exc.on}
                ) from None
            if exc.status != 404 or exc.code != "not_cloud":
                raise Problem("hq_unreachable", "Didn't reach Tico HQ. Try again.", 502) from None
    if on is not None:
        raise Problem("not_cloud", "Tico support on cloud machines is not available here", 404)
    return {"available": False, "on": None, "machines": []}


router = api_routing.router()


@router.get(
    "/api/v2/cloud-machines/support",
    response_model=CloudSupportView,
    **api_v2(
        "Computers",
        "getCloudMachineSupport",
        "Read Tico support's cloud-machine switch and helper states from HQ; unavailable off Tico Cloud",
        description=CLOUD_SUPPORT_DESCRIPTION,
        responses=CLOUD_SUPPORT_ERRORS,
    ),
)
def cloud_machine_support(request: Request, deps: Injected):
    """The switch and each machine's helper state, read from HQ every time. Unavailable off Tico Cloud.
    Signed-in people only; demo and rehearsal never contact HQ."""
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    if who.role not in ("owner", "human"):
        raise Problem("forbidden", "Only people see Tico support on cloud machines", 403)
    return _support_state(deps.store, deps.settings, _service(request))


@router.put(
    "/api/v2/cloud-machines/support",
    response_model=CloudSupportView,
    **api_v2(
        "Computers",
        "setCloudMachineSupport",
        "Let Tico support reach the company's cloud machines, or stop it; owner only",
        description=CLOUD_SUPPORT_DESCRIPTION,
        responses={
            **CLOUD_SUPPORT_ERRORS,
            "404": error("not_cloud: cloud-machine support is not available"),
        },
    ),
)
def cloud_machine_support_set(request: Request, body: CloudSupportChange, deps: Injected):
    """Let Tico support reach this company's cloud machines, or stop it, at HQ. Owner only; support sessions
    cannot change their own access. Retries keep the same revision; HQ refuses a change older than its latest."""
    auth, service = deps.auth, _service(request)
    who = request.state.identity
    auth.domain(who)
    if who.role != "owner" or who.support:
        raise Problem("forbidden", "Only the owner changes Tico support on cloud machines", 403)
    # One manager belongs to one company. Order its writes through HQ and their receipts, so a delayed enable
    # cannot overtake a disable. Reads and the database writer remain free while HQ answers.
    with service.support_lock:
        return _change_support(deps, service, request, body, who)


def _change_support(deps: "Deps", service: Manager, request: Request, body, who):
    store, mutate = deps.store, deps.mutate
    claimed = False

    def claim(c):
        nonlocal claimed
        if body.on:
            cloud_access.require_unlocked(store)
        previous = c.execute("SELECT value FROM registry_metadata WHERE key=?", (SUPPORT_REVISION_KEY,)).fetchone()
        # Keep ordering across restarts and a clock moving back, including writes whose HQ answer was lost.
        revision = max(now_ns(), int(previous[0]) + 1 if previous else 1)
        put_meta(c, SUPPORT_REVISION_KEY, str(revision))
        claimed = True
        return {"pending": True, "revision": revision}

    def result(answer):
        if answer.get("error") == "stale_revision":
            raise Problem("stale_revision", "A newer change already reached Tico HQ.", 409, extra={"on": answer["on"]})
        return answer

    # Reserve through the same receipt helper as other v2 writes, then release its transaction before HQ.
    # A lost HQ answer leaves its revision in the receipt: HQ can refuse a retry older than a later disable.
    receipt = mutate(request, body, claim)
    if not claimed:
        if not receipt.get("pending"):
            return result(receipt)
        if body.on:
            cloud_access.require_unlocked(store)
    revision = receipt.get("revision")
    if type(revision) is not int or not 0 < revision < 2**63:
        # Receipts from before revisions cannot be retried safely after a newer choice.
        raise Problem("hq_unconfirmed", "Could not confirm the change at Tico HQ. Read the switch again.", 409)
    try:
        # HQ allows only 1-200 printable characters without spaces; a digest keeps any key core accepts stable and valid.
        hq_key = "core-" + hashlib.sha256(request.headers["idempotency-key"].encode()).hexdigest()
        answer = _support_state(store, deps.settings, service, body.on, revision=revision, idempotency_key=hq_key)
    except Problem as exc:
        if exc.code != "stale_revision":
            raise
        answer = {"error": "stale_revision", "on": exc.extra["on"]}

    def finish(c):
        c.execute(
            "UPDATE idempotency SET response=? WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
            (encode(answer), who.actor, request.url.path, request.headers["idempotency-key"]),
        )
        if answer.get("error") != "stale_revision":
            H.event(c, who.actor, "access.rules_updated", "", {"after": {"cloud_machine_support": answer["on"]}})

    store.write(who, finish)
    return result(answer)


@router.get("/api/v2/cloud-machines")
def cloud_machine_sizes(request: Request, deps: Injected):
    """Whether bots here may run on cloud machines, the sizes HQ offers (CPUs, memory, `disk_gb`, its customer price
    per hour and one start's price), and the shared machine (`shared`: its size, Always on, Pause after,
    `grow_storage` (on unless turned off; every own machine's too until its bot chooses), state and the bots set to
    run there). `cluster`: the compute providers (Boat, Agent37, AWS), which are enabled, and the default. `offered`
    false until HQ offers machines here. `hybrid`: whether this server is on Tico Cloud, self-hosted and linked, or
    standalone, and what a linked one still needs (hybrid_cloud.status)."""
    store, auth, settings = deps.store, deps.auth, deps.settings
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        hybrid = hybrid_cloud.status(c, settings)
        if not offered(c, settings):
            return {"offered": False, "sizes": [], "caps": {}, "shared": None, "cluster": None, "hybrid": hybrid}
        return {
            "offered": True,
            "hybrid": hybrid,
            "sizes": with_advice(sizes(c) or [{"name": n} for n in SIZES]),
            "caps": listed_caps(c),
            "shared": shared_view(c),
            "cluster": cluster.view(c),
        }


@router.post("/api/v2/cloud-machines/cluster")
def cloud_machine_cluster_set(request: Request, body: ClusterChange, deps: Injected):
    """The compute providers new cloud machines are made on: `default_provider`, `providers` (each provider's `enabled`,
    and the `runtime` and `size` its new machines get) and `routing` (`docker_or_heavy_provider`: where the shared
    Bases and bots that need a VM run while the default is the sandbox provider). What is left out stays, and no
    machine that exists moves. Owners and admins only."""
    auth, mutate, settings = deps.auth, deps.mutate, deps.settings
    who = request.state.identity
    auth.domain(who)

    def run(c):
        if not offered(c, settings):
            raise Problem("not_cloud", "Cloud machines are for Tico Cloud companies", 409)
        return {"cluster": cluster.change(c, auth, who, body.model_dump(exclude_none=True))}

    return mutate(request, body, run)


@router.post(
    "/api/v2/cloud-machines/shared", **api_v2("Computers", "setSharedMachines", "Set default Pool Tico machines")
)
def cloud_machine_shared_set(request: Request, body: SharedChange, deps: Injected):
    """The shared cloud machines' `size` (a running one restarts at it once its turns finish), `always_on`,
    `pause_minutes` (5 to 1440), `grow_storage` (the company's: also each own machine's until its bot chooses) and how
    many shared Bases the company runs: `bases` (0 to 8) alone fixes the count; `bases_mode` auto lets Tico add and
    remove Bases, never below `bases_min` (0 to 8), and fixed keeps today's count. Owners and admins only."""
    auth, mutate, settings = deps.auth, deps.mutate, deps.settings
    who = request.state.identity
    auth.domain(who)

    def run(c):
        if not offered(c, settings):
            raise Problem("not_cloud", "Cloud machines are for Tico Cloud companies", 409)
        from . import hubdb_pools

        shared = change_shared(
            c,
            auth,
            who,
            body.size,
            body.always_on,
            body.pause_minutes,
            body.grow_storage,
            body.bases,
            body.bases_mode,
            body.bases_min,
        )
        hubdb_pools.sync_default(c)
        return {"shared": shared, **note_field(c, body.size)}

    return mutate(request, body, run)


@router.delete("/api/v2/cloud-machines/shared")
def cloud_machine_shared_delete(request: Request, deps: Injected):
    """Delete the shared cloud machine (its disk) and the computer it was, to replace a broken one: a member's next
    work makes a new one. Its size, Always on and Pause after stay. Owners and admins only."""
    store, auth, mutate, settings, service = deps.store, deps.auth, deps.mutate, deps.settings, _service(request)
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        if not auth.bot_admin(who):
            raise Problem("forbidden", "Only owners and admins delete the shared cloud machine", 403)
        if not offered(c, settings):
            raise Problem("not_cloud", "Cloud machines are for Tico Cloud companies", 409)
    return remove(service, who, auth, SHARED, request, mutate)


@router.post("/api/v2/bots/{bot}/cloud-machine")
def cloud_machine_set(bot: str, request: Request, body: Change, deps: Injected):
    """Where the bot runs and how: `mode` cloud puts it on a cloud machine (another computer is chosen with a
    machine transition), `placement` on the shared one or its own; its own machine's `size` (a running one
    restarts at it once its turns finish), `always_on` keeps it running, `pause_minutes` (5 to 1440)
    pauses it after that many idle minutes, and `grow_storage` (until set, the company's) moves it to the next size
    with more disk when its disk is nearly full. `provider` (auto, boat, agent37 or aws) and `runtime` (vm or gvisor)
    choose where its own machine is made; auto is the company's default, and one with a live machine on another
    provider is refused. Those who manage the bot only; Tico Cloud only."""
    auth, mutate = deps.auth, deps.mutate
    execution = _services(request).execution
    who = request.state.identity
    auth.domain(who)

    def run(c):
        changed = change(
            c,
            execution,
            who,
            _known(c, bot),
            body.mode,
            body.size,
            body.always_on,
            body.placement,
            body.pause_minutes,
            body.grow_storage,
            body.provider,
            body.runtime,
        )
        return {
            "cloud_machine": changed,
            **note_field(c, body.size, (changed or {}).get("provider") or cluster.BOAT),
        }

    return mutate(request, body, run)


@router.delete("/api/v2/bots/{bot}/cloud-machine")
def cloud_machine_delete(bot: str, request: Request, deps: Injected):
    """Delete the bot's own cloud machine (its disk) and the computer it was, once the bot runs elsewhere."""
    store, auth, mutate, service = deps.store, deps.auth, deps.mutate, _service(request)
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        bot = _known(c, bot)
        if not (auth.bot_admin(who) or auth.bot_manager(c, who, bot)):
            raise Problem("forbidden", "You do not manage this bot's computer", 403)
    return remove(service, who, auth, bot, request, mutate)


@router.post("/api/v2/bots/{bot}/cloud-machine/wake")
def cloud_machine_wake(bot: str, request: Request, deps: Injected):
    """Wake now: wake the bot's stopped cloud machine once more for work a wake already ran nothing for (#3967).
    Those who manage the bot only. `woken` false: there was no spent wake to forget (it is up, or held for
    another reason the status names)."""
    store, auth = deps.store, deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.transaction() as c:
        bot = _known(c, bot)
        manage(c, auth, who, bot)
        return {"woken": asked_again(c, bot)}


@router.post("/api/v2/bots/{bot}/cloud-machine/replace")
def cloud_machine_replace(bot: str, request: Request, deps: Injected):
    """Replace a bot's own cloud machine and disk. Its settings stay; its next work makes a fresh machine.
    Those who manage the bot only. Wait for its current turn to finish."""
    store, auth, mutate, settings, service = deps.store, deps.auth, deps.mutate, deps.settings, _service(request)
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        bot = _known(c, bot)
        manage(c, auth, who, bot)
        if not offered(c, settings):
            raise Problem("not_cloud", "Cloud machines are for Tico Cloud companies", 409)
    return remove(service, who, auth, bot, request, mutate, replace=True)


def _known(c, bot):
    found = H.resolve_bot(c, bot)
    if not found:
        raise Problem("not_found", "No such bot", 404)
    return found["id"]
